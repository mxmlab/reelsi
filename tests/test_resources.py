# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Тесты `core/resources.py`: планировщик ресурсов без GPU, без сервиса и без nvidia-smi.

Память и часы подставные (Mem, Clock), профиль лежит во tmp_path, nvidia-smi
подменяется через monkeypatch. Тесты с потоками ждут событий с таймаутами и
сокращают POLL_S до 0.02 с, чтобы не тянуть секунды.

Проверяется: перцентиль; профиль на диске и чужой ключ машины; адаптация предела;
допуск незнакомого потребителя; очередь по голове и память; SETTLE_S; загрузка весов
отдельно от цены; исключения (OOM — предел, Cancelled — без замера); снятие задания;
status/idle с приоритетом; ключ машины.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from core import resources as R
from core.resources import Cancelled, ConsumerStats, Profile, Sample, Scheduler


class Mem:
    """Подставная свободная память: тест меняет .v, планировщик читает её как функцию."""

    def __init__(self, v: int | None):
        self.v = v

    def __call__(self) -> int | None:
        return self.v


class Clock:
    """Подставные часы: время меняет только тест."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "POLL_S", 0.02)


def _profile(tmp_path: Any, key: str = "cuda|test") -> Profile:
    p = Profile(str(tmp_path / "profile.json"), key)
    p.load()
    return p


def _seed(profile: Profile, consumer: str, vram: float, *, ram: float = 0.0, n: int = 3,
          k: int = 1, sec: float = 1.0, units: float = 1.0) -> None:
    for _ in range(n):
        profile.record(consumer, Sample(vram, ram, sec, units, k))


def _sched(profile: Profile, *, vram: Mem | None = None, clock: Clock | None = None,
           cap: Callable[[str], int | None] | None = None, device: str = "cuda") -> Scheduler:
    kw: dict[str, Any] = {}
    if cap is not None:
        kw["cap"] = cap
    return Scheduler(profile, device=device,
                     free_vram=vram if vram is not None else Mem(10_000),
                     free_ram=Mem(10**6),
                     clock=clock if clock is not None else Clock(), **kw)


def _wait_for(cond: Callable[[], bool], timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class _Call:
    """Вызов потребителя в отдельном потоке.

    admitted — вызов допущен; release — отпустить (без body вызов ждёт этого события);
    done — поток вышел; exc — исключение, с которым вышел блок."""

    def __init__(self, sched: Scheduler, consumer: str, *, job: str = "",
                 priority: int = R.PRIO_DEFAULT,
                 body: Callable[[R.Ticket], None] | None = None,
                 abort: threading.Event | None = None) -> None:
        self.sched = sched
        self.consumer = consumer
        self.kw: dict[str, Any] = {"job": job, "priority": priority, "abort": abort}
        self.body = body
        self.admitted = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()
        self.exc: BaseException | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            with self.sched.admit(self.consumer, **self.kw) as t:
                self.admitted.set()
                if self.body is not None:
                    self.body(t)
                else:
                    self.release.wait(5)
        except BaseException as ex:
            self.exc = ex
        finally:
            self.done.set()

    def start(self) -> _Call:
        self.thread.start()
        return self


def _drain(*calls: _Call) -> None:
    for c in calls:
        c.release.set()
    for c in calls:
        assert c.done.wait(5), f"вызов {c.consumer} завис"
        c.thread.join(5)


# -- 1. перцентиль --------------------------------------------------------------

def test_p95_empty_single_and_twenty():
    assert R.p95([]) is None
    assert R.p95([7.5]) == 7.5
    assert R.p95(range(1, 21)) == 19  # ceil(0.95·20) = 19-е по величине
    assert ConsumerStats().cost_vram() is None
    assert ConsumerStats().load_cost_vram() == 0.0


# -- 2. профиль -----------------------------------------------------------------

def test_profile_roundtrip_and_foreign_key(tmp_path):
    path = str(tmp_path / "profile.json")
    p = Profile(path, "cuda|A")
    p.load()
    _seed(p, "model", 1200.0, n=3)
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    assert raw["key"] == "cuda|A" and raw["v"] == R.PROFILE_VERSION
    assert "model" in raw["consumers"]

    same = Profile(path, "cuda|A")
    same.load()
    assert same.stats("model").cost_vram() == 1200.0
    assert len(same.stats("model").samples) == 3

    # Чужой ключ (другая карта или драйвер) — профиль пустой, учимся заново.
    other = Profile(path, "cuda|B")
    other.load()
    assert other.snapshot() == {}


def test_profile_unreadable_file_is_empty(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text("{ не json", encoding="utf-8")
    p = Profile(str(path), "cuda|A")
    p.load()  # битый файл не роняет загрузку
    assert p.snapshot() == {}


def test_own_vram_is_stubbed_in_tests():
    """Своя видеопамять в тестах — «меры нет» (заглушка `conftest.no_own_vram_by_default`).

    Без неё на машине владельца цена вызова зависела бы от живой карты. Мутация: убрать
    заглушку из conftest — на Windows с карткой этот тест краснеет (мера вернёт число).
    """
    from core import device
    assert device.own_vram_mib() is None, "тест читает живую видеопамять процесса"


def test_profile_version_1_is_not_read(tmp_path):
    """Версия 1 мерила падение памяти всей карты: её цены не сравнимы с новыми, учимся заново.

    Тот же ключ машины и те же данные: пустой профиль из-за одной только версии файла.
    """
    body = {"consumers": {"model": {"limit": 2, "ceiling": None, "samples": [
        {"vram_mib": 1200.0, "ram_mib": 0.0, "sec": 1.0, "units": 1.0, "k": 1}] * 3,
        "load_vram": [], "load_ram": []}}}
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({"key": "cuda|A", "v": 1, **body}), encoding="utf-8")
    p = Profile(str(path), "cuda|A")
    p.load()
    assert p.snapshot() == {}, "профиль версии 1 прочитан: цены старой меры попали в планировщик"

    path.write_text(json.dumps({"key": "cuda|A", "v": 2, **body}), encoding="utf-8")
    p2 = Profile(str(path), "cuda|A")
    p2.load()
    assert p2.stats("model").cost_vram() == 1200.0, "профиль версии 2 не прочитан"


# -- 3. адаптация предела -------------------------------------------------------

def test_throughput_skips_nonpositive_seconds():
    s = ConsumerStats()
    for _ in range(3):
        s.samples.append(Sample(1.0, 0.0, 0.0, 1.0, 1))
    assert s.throughput(1) is None  # ни одного пригодного замера


def test_limit_probes_up_and_rolls_back(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "m", 500.0, n=3, k=1, sec=1.0)  # throughput(1) = 1.0
    assert p.snapshot()["m"]["limit"] == 2   # три замера по одному — пробуем два

    for _ in range(3):  # throughput(2) = 2/1.6 = 1.25 ≥ 1.15 → растём
        p.record("m", Sample(500.0, 0.0, 1.6, 1.0, 2))
    assert p.snapshot()["m"]["limit"] == 3

    _seed(p, "r", 500.0, n=3, k=1, sec=1.0)  # limit 2
    for _ in range(3):  # throughput(2) = 2/2.0 = 1.0 < 1.05 → откат и потолок
        p.record("r", Sample(500.0, 0.0, 2.0, 1.0, 2))
    snap = p.snapshot()["r"]
    assert snap["limit"] == 1 and snap["ceiling"] == 1

    _seed(p, "r", 500.0, n=5, k=1)           # потолок 1: снова не пробуем
    assert p.snapshot()["r"]["limit"] == 1


def test_oom_lowers_limit_and_sets_ceiling(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "m", 500.0, n=3, k=1)  # limit 2
    p.record_oom("m")
    snap = p.snapshot()["m"]
    assert snap["limit"] == 1 and snap["ceiling"] == 1
    p.record_oom("m")                # ниже одного не опускаемся
    assert p.snapshot()["m"]["limit"] == 1


# -- 4. незнакомый потребитель --------------------------------------------------

def test_unknown_consumer_runs_alone_then_shares(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "a", 1000.0)
    sched = _sched(p)

    a1 = _Call(sched, "a").start()
    assert a1.admitted.wait(2)
    b1 = _Call(sched, "b").start()
    assert not b1.admitted.wait(0.15)     # незнакомый не входит к работающему
    a1.release.set()
    assert a1.done.wait(5)
    assert b1.admitted.wait(2)            # остался один — пошёл
    b1.release.set()
    assert b1.done.wait(5)
    assert p.stats("b").cost_vram() is not None  # замер записан

    a2 = _Call(sched, "a").start()
    assert a2.admitted.wait(2)
    b2 = _Call(sched, "b").start()
    assert b2.admitted.wait(2)            # после первого замера — рядом с известным
    _drain(a2, b2)


# -- 5. память, очередь и приоритет ---------------------------------------------

def test_head_waits_for_memory_and_blocks_lower_priority(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "big", 3000.0)
    _seed(p, "small", 500.0)
    vram = Mem(2000)  # big (3000) не влезает; small (500) влезал бы, но он не голова
    sched = _sched(p, vram=vram)

    big = _Call(sched, "big", priority=R.PRIO_AE_RENDER).start()
    assert _wait_for(lambda: len(sched.status()["waiting"]) == 1)
    small = _Call(sched, "small").start()
    assert _wait_for(lambda: len(sched.status()["waiting"]) == 2)
    assert not big.admitted.is_set()
    assert not small.admitted.wait(0.15)  # не обгоняет голову

    vram.v = 4100                         # big влезает: 4100 - 3000 ≥ 1024
    assert big.admitted.wait(2)
    # big ещё «в воздухе» (часы стоят): small не влезает рядом, 4100-3000-500 < 1024
    assert not small.admitted.wait(0.15)

    big.release.set()
    assert big.done.wait(5)
    assert small.admitted.wait(2)         # голова ушла — small пошёл
    _drain(small)


def test_consumer_at_its_limit_does_not_hold_queue(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "capped", 100.0)
    _seed(p, "free", 100.0)
    sched = _sched(p, cap=lambda c: 1 if c == "capped" else None)

    a1 = _Call(sched, "capped").start()
    assert a1.admitted.wait(2)
    a2 = _Call(sched, "capped", priority=R.PRIO_AE_RENDER).start()
    assert _wait_for(lambda: len(sched.status()["waiting"]) == 1)
    b = _Call(sched, "free").start()
    assert b.admitted.wait(2)             # a2 упёрся в свой предел и очередь не держит
    assert not a2.admitted.is_set()
    _drain(a1, a2, b)


# -- 6. SETTLE_S ----------------------------------------------------------------

def test_settle_counts_recently_admitted_memory(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "c", 1000.0)                 # limit 2: два вызова рядом допустимы
    clock = Clock()
    vram = Mem(2524)
    sched = _sched(p, vram=vram, clock=clock)

    c1 = _Call(sched, "c").start()
    assert c1.admitted.wait(2)
    c2 = _Call(sched, "c").start()
    # Живая мера ещё не видит c1: 2524 - 1000 (c1, в «воздухе») - 1000 (c2) < 1024.
    assert not c2.admitted.wait(0.15)

    clock.t += R.SETTLE_S                 # c1 уже «осел»: его учитывает живая мера
    vram.v = 2600
    assert c2.admitted.wait(2)            # 2600 - 1000 ≥ 1024, без двойного счёта c1
    _drain(c1, c2)


# -- 7. загрузка весов отдельно от цены -----------------------------------------

def test_mark_load_goes_to_load_not_cost(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "m", 1000.0)
    vram = Mem(10_000)
    sched = _sched(p, vram=vram)

    with sched.admit("m") as t:
        t.mark_load()
        vram.v = 9_500                    # загрузка «заняла» 500 МиБ
        time.sleep(0.1)                   # фоновый замер успевает увидеть падение

    s = p.stats("m")
    assert s.cost_vram() == 1000.0        # цена вызова не сдвинулась
    assert len(s.samples) == 3            # замера вызова не добавилось
    assert len(s.load_vram) == 1
    assert s.load_vram[-1] == pytest.approx(500.0)


# -- 8. исключения --------------------------------------------------------------

class OutOfMemoryError(RuntimeError):
    """Имитация torch.cuda.OutOfMemoryError: признак — имя класса."""


@pytest.mark.parametrize("exc", [
    RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB"),
    OutOfMemoryError("allocation failed"),
])
def test_oom_lowers_limit(tmp_path, exc):
    p = _profile(tmp_path)
    _seed(p, "m", 500.0)                  # limit 2
    sched = _sched(p)
    with pytest.raises(type(exc)) as info:
        with sched.admit("m"):
            raise exc
    assert info.value is exc              # исходное исключение пробрасывается как есть
    snap = p.snapshot()["m"]
    assert snap["limit"] == 1 and snap["ceiling"] == 1


def test_cancelled_gives_no_sample(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "m", 500.0)
    sched = _sched(p)
    before = p.snapshot()["m"]["n"]
    with pytest.raises(Cancelled):
        with sched.admit("m"):
            raise Cancelled()
    assert p.snapshot()["m"]["n"] == before


# -- 9. снятие задания ----------------------------------------------------------

def test_cancel_job_wakes_waiting_and_marks_running(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "m", 1000.0)
    vram = Mem(100)                       # ждущий не влезает
    sched = _sched(p, vram=vram)
    assert sched.cancel_job("") == 0      # пустое задание ничего не снимает

    waiter = _Call(sched, "m", job="j1").start()
    assert _wait_for(lambda: len(sched.status()["waiting"]) == 1)
    t0 = time.monotonic()
    assert sched.cancel_job("j1") == 1
    assert waiter.done.wait(1.0)
    assert time.monotonic() - t0 < 1.0    # ждущий уходит сразу, не по таймауту
    assert isinstance(waiter.exc, Cancelled)
    assert sched.status()["waiting"] == []

    vram.v = 10_000
    seen: dict[str, bool] = {}

    def body(t: R.Ticket) -> None:
        for _ in range(250):              # страховка: до 2.5 с
            if t.cancelled():
                break
            time.sleep(0.01)
        seen["cancelled"] = t.cancelled()
        t.raise_if_cancelled()

    n_before = p.snapshot()["m"]["n"]
    runner = _Call(sched, "m", job="j2", body=body).start()
    assert runner.admitted.wait(2)
    assert sched.cancel_job("j2") == 1
    assert runner.done.wait(3)
    assert seen["cancelled"] is True      # бегущий увидел отмену
    assert isinstance(runner.exc, Cancelled)
    assert p.snapshot()["m"]["n"] == n_before


# -- 10. status и idle ----------------------------------------------------------

def test_status_and_idle_with_priority(tmp_path):
    p = _profile(tmp_path)
    _seed(p, "render", 100.0)
    _seed(p, "wait", 9000.0)
    sched = _sched(p, vram=Mem(5000))
    assert sched.idle()

    run = _Call(sched, "render", job="r", priority=R.PRIO_AE_RENDER).start()
    assert run.admitted.wait(2)
    wt = _Call(sched, "wait", job="w", priority=R.PRIO_DEFAULT).start()
    assert _wait_for(lambda: len(sched.status()["waiting"]) == 1)

    st = sched.status()
    assert [r["consumer"] for r in st["running"]] == ["render"]
    assert st["running"][0]["priority"] == R.PRIO_AE_RENDER
    assert st["running"][0]["sec"] >= 0
    assert st["waiting"] == [{"consumer": "wait", "job": "w", "priority": R.PRIO_DEFAULT}]
    assert not sched.idle()
    assert not sched.idle(below_priority=R.PRIO_AE_BUILD)  # ждущий (0) ниже 50
    assert sched.idle(below_priority=R.PRIO_DEFAULT)       # ниже 0 билетов нет

    sched.cancel_job("w")
    assert wt.done.wait(2)
    assert sched.idle(below_priority=R.PRIO_AE_BUILD)      # остался только рендер (100)
    assert not sched.idle()
    _drain(run)
    assert sched.idle()


# -- 11. ключ машины ------------------------------------------------------------

def test_machine_key_parses_nvidia_smi(monkeypatch):
    seen: dict[str, Any] = {}

    def fake_run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kw)
        seen["args"] = args
        return subprocess.CompletedProcess(
            args, 0, stdout="NVIDIA GeForce RTX 3060, 555.85, 12288 MiB\n", stderr="")

    monkeypatch.setattr(R.subprocess, "run", fake_run)
    assert R.machine_key("cuda") == "cuda|NVIDIA GeForce RTX 3060|555.85|12288 MiB"
    assert seen["timeout"] == 10
    assert seen["args"][0] == "nvidia-smi"


@pytest.mark.parametrize("behaviour", ["missing", "failed", "garbage"])
def test_machine_key_unknown_on_error(monkeypatch, behaviour):
    def fake_run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if behaviour == "missing":
            raise FileNotFoundError("nvidia-smi")
        if behaviour == "failed":
            return subprocess.CompletedProcess(args, 9, stdout="", stderr="boom")
        return subprocess.CompletedProcess(args, 0, stdout="не csv\n", stderr="")

    monkeypatch.setattr(R.subprocess, "run", fake_run)
    assert R.machine_key("cuda") == "cuda|unknown"


def test_machine_key_cpu_does_not_call_nvidia_smi(monkeypatch):
    def forbidden(*a: Any, **kw: Any) -> None:
        raise AssertionError("для процессора nvidia-smi не нужен")

    monkeypatch.setattr(R.subprocess, "run", forbidden)
    assert R.machine_key("cpu") == f"cpu|{os.cpu_count()}"


# -- 9. запас памяти, отчёт о долгом ожидании, предел для потребителя -------------

def test_admit_keeps_vram_reserve(tmp_path):
    """Вызов допускается, только если после его цены останется запас (VRAM_RESERVE_MIB = 1024).

    Цена 512: при 1535 МиБ свободных ждёт (1535 - 512 < 1024), при 1536 — проходит.
    Мутация: запас 0 — вызов пройдёт на 1535, тест краснеет.
    """
    p = _profile(tmp_path)
    _seed(p, "asr:x", 512.0)
    vram = Mem(1535)
    sched = _sched(p, vram=vram)
    call = _Call(sched, "asr:x").start()
    assert not call.admitted.wait(0.3), "вызов прошёл без запаса видеопамяти"
    vram.v = 1536
    assert call.admitted.wait(2)
    _drain(call)


def test_long_wait_is_reported_once(tmp_path, monkeypatch):
    """Билет, простоявший дольше WAIT_REPORT_S, сообщается ОДИН раз — не на каждом опросе.

    Порог обнулён, чтобы не ждать 30 с. Мутация: слать отчёт на каждом опросе — журнал
    засыпает, и число отчётов растёт, тест краснеет.
    """
    monkeypatch.setattr(R, "WAIT_REPORT_S", 0.0)
    p = _profile(tmp_path)
    _seed(p, "asr:x", 512.0)
    vram = Mem(100)                       # карта занята: вызов ждёт
    reports: list[tuple[str, float]] = []
    sched = Scheduler(p, device="cuda", free_vram=vram, free_ram=Mem(10**6),
                      on_wait=lambda t, sec: reports.append((t.consumer, sec)))
    call = _Call(sched, "asr:x").start()
    assert _wait_for(lambda: len(reports) >= 1), "долгое ожидание не сообщено"
    time.sleep(0.2)                       # несколько опросов подряд
    assert len(reports) == 1, reports
    assert reports[0][0] == "asr:x"
    vram.v = 5000
    assert call.admitted.wait(2)
    _drain(call)


def test_failing_wait_report_does_not_break_admission(tmp_path, monkeypatch):
    """Сбой записи отчёта не срывает допуск: журнал — не условие работы планировщика."""
    monkeypatch.setattr(R, "WAIT_REPORT_S", 0.0)
    p = _profile(tmp_path)
    _seed(p, "asr:x", 512.0)
    vram = Mem(100)

    def broken(t, sec):
        raise OSError("журнал недоступен")

    sched = Scheduler(p, device="cuda", free_vram=vram, free_ram=Mem(10**6), on_wait=broken)
    call = _Call(sched, "asr:x").start()
    time.sleep(0.1)
    vram.v = 5000
    assert call.admitted.wait(2), "сбой отчёта сорвал допуск"
    _drain(call)


def test_effective_limit_respects_cap_and_cpu(tmp_path, monkeypatch):
    """Предел для потребителя: профиль, сжатый перемычкой; на процессоре — не больше половины ядер."""
    p = _profile(tmp_path)
    p.stats("asr:x").limit = 6
    assert Scheduler(p, device="cuda", free_vram=Mem(None), free_ram=Mem(None)).effective_limit("asr:x") == 6
    capped = Scheduler(p, device="cuda", free_vram=Mem(None), free_ram=Mem(None),
                       cap=lambda c: 2)
    assert capped.effective_limit("asr:x") == 2
    monkeypatch.setattr(R.os, "cpu_count", lambda: 4)
    cpu = Scheduler(p, device="cpu", free_vram=Mem(None), free_ram=Mem(None))
    assert cpu.effective_limit("asr:x") == 2


# -- 10. аренда (open/close): не блокирует, состояния, замер, отмена ------------------

def test_open_does_not_block_and_grants_later(tmp_path):
    """`open` возвращается сразу, даже когда памяти нет; состояние идёт waiting → granted → closed."""
    vram = Mem(10)                       # памяти нет: билет ждёт
    sched = _sched(_profile(tmp_path), vram=vram)
    started = time.monotonic()
    t = sched.open("ae_render", priority=R.PRIO_AE_RENDER)
    assert time.monotonic() - started < 1.0, "open ждёт допуска — должен возвращаться сразу"
    assert t.state() == "waiting"
    vram.v = 10_000
    assert _wait_for(lambda: t.state() == "granted")
    sched.close(t)
    assert t.state() == "closed"
    assert t._left.wait(5), "поток аренды не вышел после close"


def test_close_of_waiting_lease_is_cancel(tmp_path):
    """`close` ждущей аренды — отмена: состояние «cancelled», очередь пуста, замера нет."""
    prof = _profile(tmp_path)
    sched = _sched(prof, vram=Mem(10))
    t = sched.open("ae_build")
    assert _wait_for(lambda: len(sched.status()["waiting"]) == 1)
    sched.close(t)
    assert t.state() == "cancelled"
    assert t._left.wait(5)
    assert sched.status()["waiting"] == []
    assert len(prof.stats("ae_build").samples) == 0, "отмена дала замер"


def test_lease_sample_is_recorded_on_close(tmp_path):
    """Замер аренды (падение свободной памяти за время аренды) уходит в профиль после close."""
    prof = _profile(tmp_path)
    vram = Mem(10_000)
    sched = _sched(prof, vram=vram)
    t = sched.open("ae_render", units=5.0)
    assert _wait_for(lambda: t.state() == "granted")
    vram.v = 9_000                       # «AE съел» 1000 МиБ, пока аренда открыта
    assert _wait_for(lambda: t.vmin is not None and t.vmin <= 9_000.0), "фоновый замер не увидел расход"
    sched.close(t)
    samples = list(prof.stats("ae_render").samples)
    assert len(samples) == 1, samples
    assert samples[0].vram_mib == pytest.approx(1000.0)
    assert samples[0].units == 5.0


def test_cancelled_running_lease_gives_no_sample(tmp_path):
    """Аренда, снятая «Стопом» задания на ходу, замера не даёт: прерванный счёт портил бы цену."""
    prof = _profile(tmp_path)
    sched = _sched(prof, vram=Mem(10_000))
    t = sched.open("ae_render", job="stop-me")
    assert _wait_for(lambda: t.state() == "granted")
    assert sched.cancel_job("stop-me") == 1
    assert t.state() == "cancelled"
    assert t._left.wait(5)
    assert list(prof.stats("ae_render").samples) == []


def test_evict_when_head_does_not_fit_and_nothing_runs(tmp_path):
    """Голова не влезает, бегущих нет — зовём evict с именем потребителя головы, и очередь идёт дальше."""
    vram = Mem(10)                       # памяти нет: в ней держатся простаивающие модели
    calls: list[str] = []

    def evict(consumer: str) -> None:
        calls.append(consumer)
        vram.v = 10_000                  # выгрузка освободила видеопамять

    sched = Scheduler(_profile(tmp_path), device="cuda", free_vram=vram, free_ram=Mem(10**6),
                      clock=Clock(), evict=evict)
    t = sched.open("ae_render", priority=R.PRIO_AE_RENDER)
    assert _wait_for(lambda: t.state() == "granted")
    assert calls == ["ae_render"]
    sched.close(t)


def test_evict_not_called_while_something_runs(tmp_path):
    """Пока бегущий билет есть, выгрузку не просим: веса могут считать прямо сейчас."""
    vram = Mem(10_000)
    calls: list[str] = []

    def evict(consumer: str) -> None:
        calls.append(consumer)
        vram.v = 10_000

    sched = Scheduler(_profile(tmp_path), device="cuda", free_vram=vram, free_ram=Mem(10**6),
                      clock=Clock(), evict=evict)
    running = sched.open("ae_build")     # незнакомый: идёт один, памяти хватает
    assert _wait_for(lambda: running.state() == "granted")
    vram.v = 10                          # голова не влезает, но бегущий есть
    waiting = sched.open("ae_render", priority=R.PRIO_AE_RENDER)
    assert _wait_for(lambda: len(sched.status()["waiting"]) == 1)
    time.sleep(0.2)                      # несколько проходов ожидания
    assert calls == [], "выгрузка при бегущих билетах"
    sched.close(running)
    assert _wait_for(lambda: waiting.state() == "granted")
    assert calls == ["ae_render"]
    sched.close(waiting)


def test_evict_is_rate_limited(tmp_path):
    """Выгрузку просим не чаще EVICT_GAP_S: на одном и том же времени — один раз."""
    clock = Clock()
    calls: list[str] = []
    sched = Scheduler(_profile(tmp_path), device="cuda", free_vram=Mem(10), free_ram=Mem(10**6),
                      clock=clock, evict=lambda c: calls.append(c))
    t = sched.open("ae_render", priority=R.PRIO_AE_RENDER)
    assert _wait_for(lambda: len(calls) == 1)
    time.sleep(0.1)
    assert len(calls) == 1, "выгрузка повторена без прошедшего срока"
    clock.t += R.EVICT_GAP_S
    assert _wait_for(lambda: len(calls) == 2)
    sched.close(t)


def test_failing_evict_does_not_break_admission(tmp_path):
    """Сбой выгрузки — предупреждение: допуск головы от него не рушится."""
    vram = Mem(10)

    def evict(consumer: str) -> None:
        vram.v = 10_000
        raise RuntimeError("тест: выгрузка упала")

    sched = Scheduler(_profile(tmp_path), device="cuda", free_vram=vram, free_ram=Mem(10**6),
                      clock=Clock(), evict=evict)
    t = sched.open("ae_render", priority=R.PRIO_AE_RENDER)
    assert _wait_for(lambda: t.state() == "granted")
    sched.close(t)


# -- 11. отключение клиента: флаг abort и снятие всех билетов ------------------

def test_abort_takes_waiting_ticket_out_of_queue(tmp_path):
    """Клиент ушёл, пока его вызов ждал допуска: билет уходит с Cancelled, очередь пуста, замера нет."""
    p = _profile(tmp_path)
    _seed(p, "m", 1000.0)
    sched = _sched(p, vram=Mem(100))           # не влезает: билет ждёт допуска
    abort = threading.Event()
    waiter = _Call(sched, "m", job="j1", abort=abort).start()
    assert _wait_for(lambda: len(sched.status()["waiting"]) == 1)
    before = p.snapshot()["m"]["n"]
    t0 = time.monotonic()
    abort.set()
    assert waiter.done.wait(2.0)
    assert time.monotonic() - t0 < 2.0    # снимается по опросу, а не по сроку ожидания
    assert isinstance(waiter.exc, Cancelled)
    assert sched.status()["waiting"] == []
    assert p.snapshot()["m"]["n"] == before, "снятый ждущий дал замер"


def _polling_body(seen: dict[str, bool]) -> Callable[[R.Ticket], None]:
    """Бегущий вызов: крутится, пока билет не отменят; запоминает, видел ли отмену."""
    def body(t: R.Ticket) -> None:
        for _ in range(250):              # страховка: до 2.5 с
            if t.cancelled():
                break
            time.sleep(0.01)
        seen["cancelled"] = t.cancelled()
        t.raise_if_cancelled()
    return body


def test_abort_marks_running_ticket_cancelled(tmp_path):
    """Клиент ушёл во время счёта: бегущий билет видит cancelled() и замера не даёт."""
    p = _profile(tmp_path)
    _seed(p, "m", 1000.0)
    sched = _sched(p, vram=Mem(10_000))
    abort = threading.Event()
    seen: dict[str, bool] = {}
    n_before = p.snapshot()["m"]["n"]
    runner = _Call(sched, "m", job="j2", body=_polling_body(seen), abort=abort).start()
    assert runner.admitted.wait(2)
    abort.set()
    assert runner.done.wait(3)
    assert seen["cancelled"] is True      # бегущий увидел отмену через abort
    assert isinstance(runner.exc, Cancelled)
    assert p.snapshot()["m"]["n"] == n_before


def test_cancel_all_takes_waiting_and_running(tmp_path):
    """Владелец сервиса ушёл: снимаются и бегущие, и ждущие билеты, без учёта задания."""
    p = _profile(tmp_path)
    _seed(p, "r", 10.0)
    _seed(p, "m", 1000.0)
    vram = Mem(10_000)
    sched = _sched(p, vram=vram)
    seen: dict[str, bool] = {}
    runner = _Call(sched, "r", body=_polling_body(seen)).start()
    assert runner.admitted.wait(2)
    vram.v = 100                          # ждущий «m» не влезает, пока «r» идёт
    waiter = _Call(sched, "m").start()
    assert _wait_for(lambda: len(sched.status()["waiting"]) == 1)
    assert sched.cancel_all() == 2
    assert waiter.done.wait(3) and runner.done.wait(3)
    assert isinstance(waiter.exc, Cancelled)
    assert isinstance(runner.exc, Cancelled)
    assert sched.status() == {"running": [], "waiting": []}


# -- 12. цена по видеопамяти СВОЕГО процесса; цена больше карты ----------------

def test_cost_is_own_process_growth_not_card_drop(tmp_path):
    """Цена вызова — прирост памяти СВОЕГО процесса; чужой процесс, съевший карту, в цену не идёт.

    Свой процесс +500, карта −7000 (съел чужой). В профиль должно лечь 500.
    Мутация: брать падение свободной памяти карты (`_vram_cost` → `_grew(t.vram0, t.vmin)`) —
    запишется 7000, тест краснеет.
    """
    p = _profile(tmp_path)
    vram = Mem(10_000)
    own = Mem(1000)
    sched = Scheduler(p, device="cuda", free_vram=vram, free_ram=Mem(10**6),
                      clock=Clock(), own_vram=own)
    t = sched.open("m")
    assert _wait_for(lambda: t.state() == "granted")
    own.v = 1500                          # свой процесс занял 500 МиБ
    vram.v = 3000                         # карта опустела на 7000: съел чужой процесс
    assert _wait_for(lambda: t.omax == 1500), "фоновый замер не увидел рост своей памяти"
    sched.close(t)
    samples = list(p.stats("m").samples)
    assert len(samples) == 1, samples
    assert samples[0].vram_mib == pytest.approx(500.0)


def test_cost_falls_back_to_card_when_own_is_none(tmp_path):
    """Своя память не отвечает (None) — прежний замер по карте: падение свободной памяти."""
    p = _profile(tmp_path)
    vram = Mem(10_000)
    sched = Scheduler(p, device="cuda", free_vram=vram, free_ram=Mem(10**6),
                      clock=Clock(), own_vram=Mem(None))
    t = sched.open("m")
    assert _wait_for(lambda: t.state() == "granted")
    vram.v = 9_000
    assert _wait_for(lambda: t.vmin is not None and t.vmin <= 9_000.0)
    sched.close(t)
    samples = list(p.stats("m").samples)
    assert len(samples) == 1, samples
    assert samples[0].vram_mib == pytest.approx(1000.0)


def test_oversize_cost_is_admitted_alone_on_empty_card(tmp_path):
    """Цена 16 680 МиБ на карте 16 376 не влезет никогда: на пустой карте её пускаем одну.

    Мутация: убрать ветку «цена больше карты» в `_fits` — билет висит, `admitted.wait`
    даёт False, тест краснеет (вместо вечного ожидания — явный провал).
    """
    p = _profile(tmp_path)
    _seed(p, "big", 16680.0)              # профиль этого не фильтрует: цену пишем напрямую
    sched = Scheduler(p, device="cuda", free_vram=Mem(16_000), free_ram=Mem(10**6),
                      clock=Clock(), total_vram=lambda: 16376)
    call = _Call(sched, "big").start()
    assert call.admitted.wait(2), "цена больше карты держит очередь вечно"
    _drain(call)


def test_oversize_cost_waits_while_card_is_busy(tmp_path):
    """Цена больше карты пускается только на почти пустую карту: при 6000 свободных ждёт."""
    p = _profile(tmp_path)
    _seed(p, "big", 16680.0)
    vram = Mem(6_000)
    sched = Scheduler(p, device="cuda", free_vram=vram, free_ram=Mem(10**6),
                      clock=Clock(), total_vram=lambda: 16376)
    call = _Call(sched, "big").start()
    assert not call.admitted.wait(0.2), "пустила на занятую карту"
    vram.v = 16_000
    assert call.admitted.wait(2), "не пустила на пустую карту"
    _drain(call)


def test_oversize_rule_needs_known_total(tmp_path):
    """Полный объём неизвестен (None) — правило не действует: обычный допуск по свободной памяти."""
    p = _profile(tmp_path)
    _seed(p, "big", 16680.0)
    sched = Scheduler(p, device="cuda", free_vram=Mem(16_000), free_ram=Mem(10**6),
                      clock=Clock(), total_vram=lambda: None)
    call = _Call(sched, "big").start()
    assert not call.admitted.wait(0.2), "правило сработало без известного объёма карты"
    sched.cancel_all()
    assert call.done.wait(3)


def test_sample_above_card_is_not_recorded(tmp_path):
    """Замер больше всей карты (чужая память или сбой меры) в профиль не пишется.

    Свой процесс «вырос» на 16 680 при карте 16 376. Мутация: убрать `_over_card` в `_leave` —
    замер попадёт в профиль, тест краснеет.
    """
    p = _profile(tmp_path)
    own = Mem(1000)
    sched = Scheduler(p, device="cuda", free_vram=Mem(10**6), free_ram=Mem(10**6),
                      clock=Clock(), own_vram=own, total_vram=lambda: 16376)
    t = sched.open("m")
    assert _wait_for(lambda: t.state() == "granted")
    own.v = 1000 + 16_680
    assert _wait_for(lambda: t.omax == 1000 + 16_680)
    sched.close(t)
    assert list(p.stats("m").samples) == []


def test_profile_load_drops_samples_above_card(tmp_path):
    """Профиль с диска: замеры больше карты отбрасываются, нормальные остаются.

    Мутация: не вызывать `_drop_oversize` в `Profile.load` — записи 16 680 и 17 000 вернутся,
    тест краснеет.
    """
    path = str(tmp_path / "profile.json")
    p = Profile(path, "cuda|test")
    p.load()
    _seed(p, "big", 16680.0)
    p.record_load("big", 17_000.0, 0.0)
    _seed(p, "ok", 500.0)
    p.record_load("ok", 512.0, 0.0)
    q = Profile(path, "cuda|test")
    q.load(max_mib=16376)
    big = q.stats("big")
    assert list(big.samples) == []
    assert list(big.load_vram) == []
    assert q.stats("ok").cost_vram() == pytest.approx(500.0)
    assert list(q.stats("ok").load_vram) == [512.0]


# -- завышенная цена загрузки (19.11: whisper 14 062 МБ при обычных 4 100) -----------

_INFLATED_LOADS = [4114.0] * 17 + [7562.0, 9726.0, 14062.0]


def test_load_cost_vram_is_p75_not_max():
    """p75 замеров загрузки, а не максимум: одиночные выбросы соседних вызовов в цену не попадают.

    Мутация: вернуть `max(self.load_vram)` — результат станет 14062, тест краснеет.
    """
    st = ConsumerStats()
    st.load_vram.extend(_INFLATED_LOADS)
    cost = st.load_cost_vram()
    assert cost < 5000
    assert cost != 14062
    assert ConsumerStats().load_cost_vram() == 0.0


def test_inflated_load_cost_does_not_hang_queue(tmp_path):
    """Завышенная загрузка не вешает очередь: whisper с p75 влезает, w2 пускается как одиночный.

    w2: все замеры загрузки 14 062 МБ, p75 = 14062, цена с загрузкой не влезает в карту, но карта
    почти пуста и бегущих нет — правило «пускаем одного» (`_lone_ok`) должно допустить.
    Мутация: вернуть максимум в `load_cost_vram` или убрать `_lone_ok` из `_await` — вызов висит.
    """
    p = _profile(tmp_path)
    _seed(p, "whisper", 1250)
    for v in _INFLATED_LOADS:
        p.record_load("whisper", v, 0)
    for _ in range(3):
        p.record_load("w2", 14062, 0)
    _seed(p, "w2", 1250)
    sched = Scheduler(p, device="cuda", free_vram=Mem(14_500), free_ram=Mem(10**6),
                      clock=Clock(), loaded=lambda c: False, total_vram=lambda: 16_376)
    first = _Call(sched, "whisper").start()
    assert first.admitted.wait(5), "whisper с p75 не допущен"
    _drain(first)
    second = _Call(sched, "w2").start()
    assert second.admitted.wait(5), "w2 с завышенной загрузкой повесила очередь"
    _drain(second)


def test_lone_admit_needs_near_empty_card(tmp_path):
    """Тот же w2, но карта занята (8000 из 16 376 свободно): одного не пускаем.

    Мутация: убрать проверку `OVERSIZE_FREE_SHARE` в `_lone_ok` — вызов пройдёт, тест краснеет.
    """
    p = _profile(tmp_path)
    _seed(p, "w2", 1250)
    for _ in range(3):
        p.record_load("w2", 14062, 0)
    sched = Scheduler(p, device="cuda", free_vram=Mem(8_000), free_ram=Mem(10**6),
                      clock=Clock(), loaded=lambda c: False, total_vram=lambda: 16_376)
    c = _Call(sched, "w2").start()
    assert not c.admitted.wait(0.3), "пустила одного на занятую карту"
    sched.cancel_all()
    assert c.done.wait(3)


def test_lone_admit_waits_for_running(tmp_path):
    """Пока бежит незнакомый вызов, завышенный w2 не допускается; после его выхода — допускается.

    Мутация: убрать условие `self._running` в `_lone_ok` — w2 пройдёт рядом с бегущим, тест краснеет.
    """
    p = _profile(tmp_path)
    _seed(p, "w2", 1250)
    for _ in range(3):
        p.record_load("w2", 14062, 0)
    sched = Scheduler(p, device="cuda", free_vram=Mem(14_500), free_ram=Mem(10**6),
                      clock=Clock(), loaded=lambda c: False, total_vram=lambda: 16_376)
    running = sched.open("other")
    assert _wait_for(lambda: running.state() == "granted")
    c = _Call(sched, "w2").start()
    assert not c.admitted.wait(0.3), "пустила одного рядом с бегущим"
    sched.close(running)
    assert c.admitted.wait(5), "после выхода бегущего не допущена"
    _drain(c)
