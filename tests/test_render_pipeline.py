# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Конвейер набора «Один на всё» (SV4): таймлайны параллельно, части After Effects по мере
готовности роликов, аренды `ae_build` и `ae_render`, «Стоп» снимает всё сразу.

AE не запускается: AfterFX и aerender подменены (`tests/ae_fake.py` отвечает по тексту
мастера), сборка одного таймлайна и предполёт подменены тоже. Аренды — настоящий путь
конвейера, но очередь сервиса заменена `GatedLease`: допуск выдаёт тест, а не сервис.

Таймлайны подменяются без сборки XML: они пишут короткий исходник с номером ролика, поэтому
проверки порядка («по порядку роликов, а не по готовности») читают номера из файлов.

Запуск: py -3.10 -m pytest tests/test_render_pipeline.py -q
"""
from __future__ import annotations

import itertools
import os
import re
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import ae_fake  # noqa: E402
import api.render as render  # noqa: E402
from core import aerender, jobstate, model_service, render_job  # noqa: E402
from core.xml2ae import build as xbuild  # noqa: E402
from core.xml2ae.parse import Cancelled  # noqa: E402
from core import verify_jsx  # noqa: E402

TICK = 0.01
WAIT_S = 20.0


def _stem(i: int) -> str:
    """Имя ролика набора по индексу: 01_C0233, 02_C0234, ..."""
    return "%02d_C%04d" % (i + 1, 233 + i)


def _comp(i: int) -> str:
    """Имя главной композиции ролика: C0233, C0234, ..."""
    return "C%04d" % (233 + i)


def _batch(tmp_path, outdir: str, n: int) -> list[dict[str, Any]]:
    return [{"xml_path": str(tmp_path / (_stem(i) + ".xml")), "outdir": outdir, "roto": False}
            for i in range(n)]


class FakeTimelines:
    """Подмена сборки одного таймлайна: короткий исходник «// timeline <i>» и имя композиции.

    delay[i] — сколько ролик «собирается»; gates[i] — Event, на котором он ждёт (как долгая
    сборка); bad — индексы, у которых предполёт не пройдёт; entered — сигнал «сборка пошла».
    Отмена учитывается, как у настоящей сборки: `Cancelled` на первом же такте.
    """

    def __init__(self, delay: dict[int, float] | None = None,
                 gates: dict[int, threading.Event] | None = None,
                 bad: set[int] | None = None) -> None:
        self.delay = delay or {}
        self.gates = gates or {}
        self.bad = bad or set()
        self.entered = threading.Event()

    def __call__(self, j: dict[str, Any], idx: int, total: int, *, emit: Callable[..., Any],
                 cancel: Callable[[], bool], comps_global: bool,
                 comp_names_out: list[str] | None, timeline_filter: bool | None) -> tuple[str, int, int]:
        self.entered.set()
        stem = os.path.splitext(os.path.basename(j["xml_path"]))[0]
        emit("[{cur}/{total}] {stem} — сборка таймлайна…", cur=idx + 1, total=total, stem=stem)
        gate = self.gates.get(idx)
        if gate is not None:
            while not gate.wait(TICK):
                if cancel():
                    raise Cancelled()
        t_end = time.time() + self.delay.get(idx, 0.0)
        while time.time() < t_end:
            if cancel():
                raise Cancelled()
            time.sleep(TICK)
        if cancel():
            raise Cancelled()
        if comp_names_out is not None:
            comp_names_out.append(_comp(idx))
        return ("// timeline %d %s\n" % (idx, stem), 1, 0)


_PIDS = itertools.count(40000)   # у каждого подставного процесса свой PID, как у настоящего


class _Proc:
    """Подставной процесс AfterFX/aerender: жив до `t_end` или до «убийства»; вывод — пустой."""

    def __init__(self, afx: "FakeAfx", counted: bool, alive_s: float | None, lines: list[str]) -> None:
        self.afx = afx
        self.counted = counted
        self.t_end = float("inf") if alive_s is None else time.time() + alive_s
        self.killed = False
        self.returncode: int | None = None
        self.pid = next(_PIDS)
        self.stdout = iter(lines)
        self._done = False

    def is_alive_now(self) -> bool:
        return self.poll() is None

    def poll(self) -> int | None:
        if not self.killed and time.time() < self.t_end:
            return None
        if not self._done:
            self._done = True
            if self.counted:
                self.afx._release()
        self.returncode = -9 if self.killed else 0
        return self.returncode

    def wait(self) -> int:
        while self.poll() is None:
            time.sleep(TICK)
        return self.returncode


class FakeAfx:
    """AfterFX по тексту скрипта (`ae_fake.respond`) и aerender с заданными композициями.

    alive_s — сколько «живёт» процесс AfterFX (None — пока его не снимут); hook(content) —
    вызывается при запуске, до ответа (тест смотрит состояние аренд в этот момент)."""

    def __init__(self, names: list[str], alive_s: float | None = 0.0,
                 hook: Callable[[str], None] | None = None,
                 aer_names: list[str] | None = None) -> None:
        self.names = names
        self.aer_names = aer_names if aer_names is not None else names
        self.alive_s = alive_s
        self.hook = hook
        self.procs: list[_Proc] = []
        self.parts: list[list[int] | None] = []
        self.merges: list[str] = []
        self.aer_launches = 0
        self.aer_gate_states: list[bool] = []
        self.max_alive = 0
        self._alive = 0
        self.lock = threading.Lock()

    def _release(self) -> None:
        with self.lock:
            self._alive -= 1

    def popen(self, cmd: Any, *args: Any, **kwargs: Any) -> _Proc:
        exe = os.path.basename(str(cmd[0])).lower()
        if "afterfx" in exe:
            content = ae_fake.respond(cmd, self.names)
            if ae_fake.is_merge(content):
                self.merges.append(content)
            else:
                self.parts.append(ae_fake.only_indices(content))
            if self.hook is not None:
                self.hook(content)
            with self.lock:
                self._alive += 1
                self.max_alive = max(self.max_alive, self._alive)
            p = _Proc(self, True, self.alive_s, ["AfterFX finished"])
        else:
            self.aer_launches += 1
            self.aer_gate_states.append(GatedLease.gates["ae_render"].is_set())
            lines = ["PROGRESS: Launching After Effects..."]
            for n in self.aer_names:
                lines.extend([f"PROGRESS:  Output To: {os.path.join(self.render_dir, n + '.mov')}",
                              f'PROGRESS:  Finished composition "{n}".'])
            p = _Proc(self, False, 0.0, lines)
        self.procs.append(p)
        return p

    render_dir = ""


class GatedLease:
    """Аренда под подменённой очередью: допуск по событию (`GatedLease.gates[consumer]`).

    Интерфейс тот же, что у `model_service.Lease`, который зовёт конвейер: open/poll/wait/close.
    `instances` — все открытые аренды теста: по ним проверяется, что после «Стопа» ни одна не
    осталась открытой."""

    gates: dict[str, threading.Event] = {}
    instances: list["GatedLease"] = []

    def __init__(self, consumer: str, job: str = "", units: float = 1.0) -> None:
        self.consumer = consumer
        self.job = job
        self.units = float(units)
        self.state = "waiting"
        self.offline = False
        self.closed = False
        self.lease_id = "gated-" + consumer
        GatedLease.instances.append(self)

    def open(self) -> "GatedLease":
        self.poll()
        return self

    def poll(self) -> str:
        if self.state in ("closed", "cancelled"):
            return self.state
        gate = GatedLease.gates.get(self.consumer)
        if gate is not None and gate.is_set():
            self.state = "granted"
        return self.state

    def wait(self, cancel: Callable[[], bool] | None = None, every: float = 1.0) -> bool:
        while True:
            if cancel is not None and cancel():
                return False
            st = self.poll()
            if st == "granted":
                return True
            if st in ("cancelled", "closed"):
                return False
            time.sleep(TICK)

    def close(self) -> None:
        self.closed = True
        self.state = "closed"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Окружение конвейера: два ролика-потолка, AE «закрыт», такт опроса сокращён, аренды — свои."""
    monkeypatch.setenv("REELSI_RENDER_STATS", str(tmp_path / "stats.json"))
    monkeypatch.setattr(render_job, "find_ae",
                        lambda: ("fake_AfterFX.exe", "fake_aerender.exe", "Adobe After Effects 2026"))
    monkeypatch.setattr(render_job, "ae_running", lambda *_a, **_k: False)
    monkeypatch.setattr(render_job, "PIPELINE_TICK_S", TICK)
    monkeypatch.setattr(render_job, "comp_frames", lambda text: 10)
    monkeypatch.setattr(model_service, "Lease", GatedLease)
    granted_build, granted_render = threading.Event(), threading.Event()
    granted_build.set()
    granted_render.set()
    GatedLease.gates = {"ae_build": granted_build, "ae_render": granted_render}
    GatedLease.instances = []
    cancelled_tags: list[str] = []
    monkeypatch.setattr(model_service, "cancel_job", lambda tag: cancelled_tags.append(tag))
    killed: list[_Proc] = []

    def fake_kill(p: Any) -> None:
        killed.append(p)
        p.killed = True
    monkeypatch.setattr(render_job, "kill_proc", fake_kill)
    # Предполёт: исходник таймлайна читается по номеру файла tl_<i>.jsx
    bad: set[int] = set()

    def fake_verify(path: str, *a: Any, **k: Any) -> Any:
        m = re.search(r"tl_(\d+)\.jsx$", path.replace("\\", "/"))
        idx = int(m.group(1)) if m else -1

        class Rep:
            errors = (["предполётная проверка: тестовый отказ"] if idx in bad else [])
        return Rep()
    monkeypatch.setattr(verify_jsx, "verify", fake_verify)
    state = {"bad": bad, "cancelled_tags": cancelled_tags, "killed": killed,
             "outdir": str(tmp_path / "jsx"), "render_dir": str(tmp_path / "exp"),
             "tmp": tmp_path}
    os.makedirs(state["outdir"], exist_ok=True)
    os.makedirs(state["render_dir"], exist_ok=True)
    return state


def _patch(monkeypatch, env_state, timelines: FakeTimelines, afx: FakeAfx) -> None:
    """Подменить сборку таймлайнов, процессы AE и запомнить каталог рендера для aerender."""
    monkeypatch.setattr(xbuild, "timeline_source", timelines)
    afx.render_dir = env_state["render_dir"]
    real_popen = render_job.subprocess.Popen

    def popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        exe = os.path.basename(str(cmd[0])).lower()
        if "afterfx" not in exe and "aerender" not in exe:
            return real_popen(cmd, *args, **kwargs)
        return afx.popen(cmd, *args, **kwargs)
    monkeypatch.setattr(render_job.subprocess, "Popen", popen)


def _reset(n: int) -> None:
    render.RJOB.update(running=True, done=False, log=[], pct=None, cur="", ae="", out_dir="",
                       result=[], failed=[], cancel=False, items=[], stage_label=None)
    jobstate.items_init(render.RJOB, render.RLOCK, [_stem(i) for i in range(n)])


def _run_thread(tmp_path, env_state, n: int) -> threading.Thread:
    """Запустить набор в потоке (как сервер) и вернуть поток."""
    batch = _batch(tmp_path, env_state["outdir"], n)
    _reset(n)
    t = threading.Thread(target=render_job.run_render_job,
                         args=(render.RJOB, batch, env_state["outdir"], env_state["render_dir"]),
                         daemon=True)
    t.start()
    return t


def _log_text() -> str:
    parts = []
    for e in render.RJOB["log"]:
        if isinstance(e, str):
            parts.append(e)
        else:
            t = e.get("t", "")
            v = e.get("v") or {}
            try:
                parts.append(t.format(**v))
            except Exception:
                parts.append(t)
    return "\n".join(parts)


def _movs(env_state, idxs) -> list[str]:
    out = []
    for i in idxs:
        mov = os.path.join(env_state["render_dir"], _comp(i) + ".mov")
        with open(mov, "wb") as fh:
            fh.write(b"quicktime")
        out.append(mov)
    return out


def _merge_comp_names(merge_text: str) -> list[str]:
    m = re.search(r"_compNames = \[(.*?)\];", merge_text, re.S)
    return re.findall(r'"([^"]*)"', m.group(1)) if m else []


# ------------------------------------------------------------------------- #
# 1. Ролик 2 из 3 готов раньше роликов 1 и 3 — часть с ним стартует сразу
# ------------------------------------------------------------------------- #

def test_ready_timeline_starts_part_before_others_finish(env, tmp_path, monkeypatch):
    """Ролик 1 (индекс 1) готов первым: его часть стартует, пока роликов 0 и 2 ещё нет.

    Роликам 0 и 2 сборка «держится» событием; в момент запуска первой части они ещё не
    собраны. После запуска события отпускаются, и набор доходит до конца.
    """
    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "3")
    gates = {0: threading.Event(), 2: threading.Event()}
    timelines = FakeTimelines(gates=gates)
    seen_at_first_part = {}

    def hook(content: str) -> None:
        if "first" not in seen_at_first_part and not ae_fake.is_merge(content):
            seen_at_first_part["first"] = [g.is_set() for g in gates.values()]
            for g in gates.values():
                g.set()
    afx = FakeAfx([_comp(i) for i in range(3)], alive_s=0.0, hook=hook)
    _patch(monkeypatch, env, timelines, afx)
    _movs(env, range(3))
    t = _run_thread(tmp_path, env, 3)
    t.join(WAIT_S)
    assert not t.is_alive(), "набор не завершился"
    assert afx.parts[0] == [1], f"первая часть должна быть из готового ролика 1: {afx.parts}"
    assert seen_at_first_part["first"] == [False, False], (
        f"ролики 0 и 2 уже были собраны к запуску первой части: {seen_at_first_part}")
    assert not render.RJOB["failed"], render.RJOB["failed"]


# ------------------------------------------------------------------------- #
# 2. Плохой предполёт у одного ролика — выпадает он, остальные отрендерены
# ------------------------------------------------------------------------- #

def test_bad_preflight_drops_only_that_clip(env, tmp_path, monkeypatch):
    """Ролик 1 не проходит предполёт: в failed он один, роликов 0 и 2 рендер доделывает."""
    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "3")
    env["bad"].add(1)
    timelines = FakeTimelines()
    afx = FakeAfx([_comp(i) for i in range(3)], alive_s=0.0,
                  aer_names=[_comp(0), _comp(2)])     # в очередь рендера идут только удачные
    _patch(monkeypatch, env, timelines, afx)
    movs = _movs(env, (0, 2))
    t = _run_thread(tmp_path, env, 3)
    t.join(WAIT_S)
    assert not t.is_alive(), "набор не завершился"
    failed = {f["name"]: f["reason"] for f in render.RJOB["failed"]}
    assert list(failed) == [_stem(1)], failed
    assert "предполётная" in failed[_stem(1)]
    used = sorted(i for part in afx.parts for i in (part or []))
    assert used == [0, 2], f"в частях должны быть только удачные ролики: {afx.parts}"
    assert render.RJOB["result"] == movs, render.RJOB["result"]


# ------------------------------------------------------------------------- #
# 3. Потолок частей: 2 — не больше двух одновременно; 1 — по одной
# ------------------------------------------------------------------------- #

@pytest.mark.parametrize("ceiling", [1, 2])
def test_part_ceiling_limits_parallel_afx(env, tmp_path, monkeypatch, ceiling):
    """Потолок — жёсткий: одновременно живых частей AfterFX не больше числа из настройки.

    При потолке 2 и четырёх роликах каждая часть берёт не больше двух роликов, значит частей
    будет не меньше двух. Одновременность (хотя бы две живые) по времени не гарантируется,
    поэтому её не проверяем.
    """
    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", str(ceiling))
    timelines = FakeTimelines(delay={0: 0.05, 1: 0.1, 2: 0.15, 3: 0.2})
    afx = FakeAfx([_comp(i) for i in range(4)], alive_s=0.15)
    _patch(monkeypatch, env, timelines, afx)
    movs = _movs(env, range(4))
    t = _run_thread(tmp_path, env, 4)
    t.join(WAIT_S)
    assert not t.is_alive(), "набор не завершился"
    assert afx.max_alive <= ceiling, f"частей одновременно больше потолка {ceiling}: {afx.max_alive}"
    used = sorted(i for part in afx.parts for i in (part or []))
    assert used == [0, 1, 2, 3], f"части не покрывают набор по разу: {afx.parts}"
    if ceiling == 2:
        assert len(afx.parts) >= 2, afx.parts
    assert render.RJOB["result"] == movs, render.RJOB["result"]


# ------------------------------------------------------------------------- #
# 4. Аренда сборки ждёт — новая часть не стартует, пока не выдана
# ------------------------------------------------------------------------- #

def test_part_waits_for_build_lease_grant(env, tmp_path, monkeypatch):
    """Пока аренда `ae_build` ждёт допуска, ни одна часть не стартует: AfterFX не запущен."""
    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "2")
    GatedLease.gates["ae_build"].clear()
    gate_at_launch = []
    afx = FakeAfx([_comp(0), _comp(1)], alive_s=0.0,
                  hook=lambda c: gate_at_launch.append(GatedLease.gates["ae_build"].is_set()))
    _patch(monkeypatch, env, FakeTimelines(), afx)
    movs = _movs(env, (0, 1))
    t = _run_thread(tmp_path, env, 2)
    time.sleep(0.4)
    assert afx.parts == [] and not gate_at_launch, "часть стартовала до допуска аренды"
    waiting = [ls for ls in GatedLease.instances if ls.consumer == "ae_build" and not ls.closed]
    assert waiting and waiting[-1].state == "waiting", "аренда сборки не ждёт"
    GatedLease.gates["ae_build"].set()
    t.join(WAIT_S)
    assert not t.is_alive(), "набор не завершился"
    assert gate_at_launch and all(gate_at_launch), "часть стартовала не после допуска"
    assert render.RJOB["result"] == movs, render.RJOB["result"]


# ------------------------------------------------------------------------- #
# 5. «Стоп» — во время сборки таймлайнов, во время частей AE и во время ожидания аренды
# ------------------------------------------------------------------------- #

@pytest.mark.parametrize("stage", ["timelines", "parts", "render_lease"])
def test_stop_clears_everything_in_each_stage(env, tmp_path, monkeypatch, stage):
    """«Стоп» через `render_kill`: за ≤ 2 с нет живых процессов, задание снято в сервисе,
    аренды закрыты, `_parts` удалена, ролики — «остановлено»."""
    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "2")
    gates = {}
    if stage == "timelines":
        gates = {0: threading.Event()}                 # первый ролик «собирается» бесконечно
    timelines = FakeTimelines(gates=gates)
    alive = None if stage == "parts" else 0.0
    if stage == "render_lease":
        GatedLease.gates["ae_render"].clear()          # рендер ждёт допуска
    afx = FakeAfx([_comp(0), _comp(1)], alive_s=alive)
    _patch(monkeypatch, env, timelines, afx)
    _movs(env, (0, 1))
    t = _run_thread(tmp_path, env, 2)

    if stage == "timelines":
        assert timelines.entered.wait(WAIT_S)
        time.sleep(0.05)
    elif stage == "parts":
        deadline = time.time() + WAIT_S
        while not afx.procs and time.time() < deadline:
            time.sleep(TICK)
        assert afx.procs, "часть AE не запустилась"
    else:
        deadline = time.time() + WAIT_S
        while render.RJOB.get("stage_label") != "ждёт ресурсы" and time.time() < deadline:
            time.sleep(TICK)
        assert render.RJOB.get("stage_label") == "ждёт ресурсы", render.RJOB.get("stage_label")

    t0 = time.time()
    render_job.render_kill(render.RJOB)
    t.join(2.0)
    elapsed = time.time() - t0
    assert not t.is_alive(), "«Стоп» не завершил набор за 2 с"
    assert elapsed <= 2.0, elapsed
    assert not [p for p in afx.procs if p.is_alive_now()], "остались живые процессы AE"
    assert render.RJOB.tag and render.RJOB.tag in env["cancelled_tags"], (render.RJOB.tag, env["cancelled_tags"])
    assert all(ls.closed for ls in GatedLease.instances), "аренда не закрыта после «Стопа»"
    assert not os.path.exists(os.path.join(env["outdir"], "_parts")), "_parts не удалена"
    stages = {it["stage"] for it in render.RJOB["items"]}
    assert "stopped" in stages and not (stages - {"stopped", "error", "done"}), stages
    assert "Остановлено" in _log_text()
    if stage == "render_lease":
        assert afx.aer_launches == 0, "aerender стартовал во время ожидания аренды"


# ------------------------------------------------------------------------- #
# 6. Порядок композиций — по порядку роликов, а не по готовности
# ------------------------------------------------------------------------- #

def test_merge_and_jsx_follow_clip_order_not_readiness(env, tmp_path, monkeypatch):
    """Ролики готовы в обратном порядке (2, 1, 0): слияние, общий .jsx и очередь рендера —
    по порядку роликов набора."""
    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "1")
    timelines = FakeTimelines(delay={0: 0.3, 1: 0.15, 2: 0.0})
    afx = FakeAfx([_comp(i) for i in range(3)], alive_s=0.0)
    _patch(monkeypatch, env, timelines, afx)
    movs = _movs(env, range(3))
    t = _run_thread(tmp_path, env, 3)
    t.join(WAIT_S)
    assert not t.is_alive(), "набор не завершился"
    assert len(afx.merges) == 1, f"слияние — один запуск: {len(afx.merges)}"
    assert _merge_comp_names(afx.merges[0]) == [_comp(0), _comp(1), _comp(2)], (
        "композиции слияния идут не по порядку роликов")
    with open(os.path.join(env["outdir"], "Reelsi_all.jsx"), encoding="utf-8-sig") as fh:
        combined = fh.read()
    order = [int(m) for m in re.findall(r"// timeline (\d+) ", combined)]
    assert order == [0, 1, 2], f"общий .jsx собран не по порядку роликов: {order}"
    assert render.RJOB["result"] == movs, render.RJOB["result"]


# ------------------------------------------------------------------------- #
# 7. Рендер не стартует, пока аренда ae_render не выдана
# ------------------------------------------------------------------------- #

def test_render_waits_for_render_lease_grant(env, tmp_path, monkeypatch):
    """aerender не запускается, пока сервис не выдал `ae_render`; сборка частей при этом идёт."""
    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "2")
    GatedLease.gates["ae_render"].clear()
    afx = FakeAfx([_comp(0), _comp(1)], alive_s=0.0)
    _patch(monkeypatch, env, FakeTimelines(), afx)
    movs = _movs(env, (0, 1))
    t = _run_thread(tmp_path, env, 2)
    time.sleep(0.4)
    assert afx.parts, "сборка частей должна идти, пока рендер ждёт аренду"
    assert afx.aer_launches == 0, "aerender стартовал до выдачи аренды ae_render"
    assert render.RJOB.get("stage_label") == "ждёт ресурсы", render.RJOB.get("stage_label")
    GatedLease.gates["ae_render"].set()
    t.join(WAIT_S)
    assert not t.is_alive(), "набор не завершился"
    assert afx.aer_launches >= 1, "aerender не стартовал после выдачи аренды"
    assert all(afx.aer_gate_states), f"aerender стартовал без допуска: {afx.aer_gate_states}"
    assert render.RJOB["result"] == movs, render.RJOB["result"]


# ------------------------------------------------------------------------- #
# 8. Свои части — не «открытый After Effects» (SV4g)
# ------------------------------------------------------------------------- #

FOREIGN_PID = 4242   # чужой AfterFX: человек открыл After Effects сам


def _fake_ae_running(afx: FakeAfx, foreign: bool) -> Callable[..., bool]:
    """Подмена `ae_running` с семантикой tasklist: True, если среди живых AfterFX есть PID не из
    exclude_pids. Живые — части набора (`afx.procs`) и, при foreign, чужой процесс.
    Все вызовы пишутся в `.calls`: по ним видно, какие PID конвейер исключил."""
    calls: list[tuple[int, ...]] = []

    def fake(exclude_pids: Any = ()) -> bool:
        own = set(exclude_pids)
        calls.append(tuple(sorted(own)))
        live = [p.pid for p in afx.procs if p.is_alive_now()]
        if foreign:
            live.append(FOREIGN_PID)
        return any(pid not in own for pid in live)
    fake.calls = calls            # type: ignore[attr-defined]
    return fake


def test_second_part_starts_while_first_is_alive(env, tmp_path, monkeypatch):
    """Часть 1 ещё бежит, когда готов ролик 2: её AfterFX не мешает части 2 стартовать.

    Раньше `ae_running()` видел бы живую часть 1 как открытый After Effects и вторая часть
    не стартовала бы — ролик 2 уходил в failed. Теперь PID части 1 передаётся в exclude_pids.
    """
    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "2")
    timelines = FakeTimelines(delay={0: 0.0, 1: 0.15})
    alive_at_second: list[bool] = []

    def hook(content: str) -> None:
        # Хук зовётся до регистрации процесса: если один AfterFX уже есть — это запуск части 2.
        if len(afx.procs) == 1:
            alive_at_second.append(afx.procs[0].is_alive_now())
    afx = FakeAfx([_comp(0), _comp(1)], alive_s=1.0, hook=hook)
    fake = _fake_ae_running(afx, foreign=False)
    monkeypatch.setattr(render_job, "ae_running", fake)
    _patch(monkeypatch, env, timelines, afx)
    movs = _movs(env, (0, 1))
    t = _run_thread(tmp_path, env, 2)
    t.join(WAIT_S)
    assert not t.is_alive(), "набор не завершился"
    assert len(afx.parts) == 2, f"частей должно быть две: {afx.parts}"
    assert alive_at_second == [True], f"вторая часть стартовала не при живой первой: {alive_at_second}"
    assert afx.procs[0].pid in {pid for call in fake.calls for pid in call}, fake.calls
    assert not render.RJOB["failed"], render.RJOB["failed"]
    assert render.RJOB["result"] == movs, render.RJOB["result"]


def test_foreign_afterfx_still_stops_parts(env, tmp_path, monkeypatch):
    """Открыт чужой After Effects: ни одна часть не стартует, ролики — в failed, как раньше."""
    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "2")
    afx = FakeAfx([_comp(0), _comp(1)], alive_s=0.0)
    monkeypatch.setattr(render_job, "ae_running", _fake_ae_running(afx, foreign=True))
    _patch(monkeypatch, env, FakeTimelines(), afx)
    t = _run_thread(tmp_path, env, 2)
    t.join(WAIT_S)
    assert not t.is_alive(), "набор не завершился"
    assert afx.procs == [], "часть запущена при открытом чужом After Effects"
    failed = {f["name"]: f["reason"] for f in render.RJOB["failed"]}
    assert set(failed) == {_stem(0), _stem(1)}, failed
    assert all("After Effects открыт" in r for r in failed.values()), failed
    assert not render.RJOB["result"]


# ------------------------------------------------------------------------- #
# 9. Разбор tasklist и исключение PID в aerender.ae_running (SV4g)
# ------------------------------------------------------------------------- #

def test_aerender_afterfx_pids_parses_csv_rows():
    """Строки tasklist /FO CSV /NH — по строке на процесс; PID берём из второго поля."""
    out = (b'"AfterFX.exe","12345","Console","1","1 234 567 K"\r\n'
           b'"AfterFX.exe","777","Console","1","900 K"\r\n')
    assert aerender._afterfx_pids(out) == {12345, 777}


@pytest.mark.parametrize("out", [
    b"",
    b"INFO: No tasks are running which match the specified criteria.\r\n",
    "Информация: задачи не найдены.\r\n".encode("cp866"),   # tasklist в русской Windows (OEM-кодировка)
])
def test_aerender_afterfx_pids_empty_output(out):
    """Процессов нет — пустое множество, а не исключение и не ложный PID."""
    assert aerender._afterfx_pids(out) == set()


def test_aerender_ae_running_excludes_own_pid(monkeypatch):
    """Единственный AfterFX — свой: открытым AE он не считается. Чужой — считается."""
    seen_cmd: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        seen_cmd.append(cmd)
        return SimpleNamespace(stdout=b'"AfterFX.exe","4000","Console","1","1 K"\r\n')
    monkeypatch.setattr(aerender.subprocess, "run", fake_run)
    assert aerender.ae_running(exclude_pids={4000}) is False
    assert aerender.ae_running(exclude_pids={9999}) is True
    assert aerender.ae_running() is True
    assert "/FO" in seen_cmd[0] and "CSV" in seen_cmd[0], seen_cmd[0]


def test_aerender_ae_running_tasklist_failure_is_false(monkeypatch):
    """tasklist не запустился — прогон не блокируем (как и раньше)."""
    def boom(cmd: list[str], **kwargs: Any) -> Any:
        raise OSError("tasklist не найден")
    monkeypatch.setattr(aerender.subprocess, "run", boom)
    assert aerender.ae_running() is False
    assert aerender.ae_running(exclude_pids={1}) is False
