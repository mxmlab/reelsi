# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""SV6b: внешние программы и встроенный рендер — под арендой сервиса моделей.

Сервис здесь НАСТОЯЩИЙ: слушатель в своём потоке, адрес в файле, планировщик и клиентский
`Lease` — тот же путь, что у боевого процесса (как в `tests/test_lease.py`). Программы не
запускаются: RoFormer, Omni, whisper.cpp и `headtrack.track` подменены, и каждая подмена
проверяет, что аренда в момент вызова выдана (`granted`) — то есть программа стартовала
ПОСЛЕ допуска сервиса, а не до него.
"""
from __future__ import annotations

import contextlib
import itertools
import json
import os
import subprocess
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from core import (aicut, asr_backends, gigaam_cut, headtrack, model_service, podcast_cams,
                  render_job, resources, voicefx, voicefx_sep, whisper_cpp)
from core.umsg import ReelsiError

_KEY_COUNTER = itertools.count(1)
Lease = model_service.Lease
# Настоящие функции — запомнены при импорте, до того как `conftest` подменит их на время теста.
_REAL_LEASE_OPEN = model_service.Lease.open
_REAL_RVM_HEAD = model_service.rvm_head
_REAL_ALIGN_FULL = model_service.align_full


def _no_spawn(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("тест завёл бы процесс сервиса — он должен ходить в свой слушатель")


@pytest.fixture
def ext(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Файл адреса и профиль — во временной папке; аренда — настоящая; процесс — не заводится."""
    monkeypatch.setenv("REELSI_MODEL_SERVICE_DEVICE", "cpu")
    monkeypatch.delenv("REELSI_MODEL_SERVICE_SLOTS", raising=False)
    settings = tmp_path / "job.lock.modelsvc.json"
    profile = tmp_path / "ext.resprofile.json"
    monkeypatch.setattr(model_service, "_settings_path", lambda: str(settings))
    monkeypatch.setattr(model_service, "profile_path", lambda lock_path=None: str(profile))
    monkeypatch.setattr(model_service, "_spawn", _no_spawn)
    monkeypatch.setattr(model_service, "PING_TIMEOUT_S", 5.0)
    # На процессоре видеопамять не решает допуск; её опрос не должен ходить в nvidia-smi.
    monkeypatch.setattr(model_service, "device_free_vram_mib", lambda: None)
    monkeypatch.setattr(model_service, "_free_ram_mib", lambda: 10 ** 6)
    monkeypatch.setattr(resources, "POLL_S", 0.02)
    # conftest заменяет открытие аренды заглушкой «всегда выдана»; здесь нужна настоящая очередь.
    monkeypatch.setattr(model_service.Lease, "open", _REAL_LEASE_OPEN)
    key = ("ext-test-%d-%d" % (os.getpid(), next(_KEY_COUNTER))).encode("ascii")
    state: dict[str, Any] = {"tmp": tmp_path, "settings": settings, "profile": profile,
                             "key": key, "services": []}
    yield state
    for service in state["services"]:
        service.stop()
        service.wait_until_stopped(timeout=30)
    with contextlib.suppress(FileNotFoundError):
        settings.unlink()


def _server(state: dict[str, Any]) -> Any:
    """Слушатель в своём потоке и файл адреса к нему — как у боевого `main`."""
    port = model_service._pick_port()
    service = model_service._Service(port, state["key"], idle_s=None)
    service.open_listener()             # адрес публикуем ПОСЛЕ слушателя — как боевой путь
    model_service._write_settings(str(state["settings"]), {
        "version": model_service.SETTINGS_VERSION, "host": "127.0.0.1",
        "port": port, "pid": os.getpid(),
        "created": model_service._process_create_time(os.getpid()),
        "authkey": state["key"].hex(), "idle": service.idle_s,
        "build": model_service._code_fingerprint(),
        "device": model_service._service_device(),
    })
    service.start_thread()
    state["services"].append(service)
    return service


def _until(cond: Callable[[], bool], timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _running(svc: Any) -> list[str]:
    """Потребители, чьи аренды (и вызовы) идут прямо сейчас."""
    return [t["consumer"] for t in svc._sched.status()["running"]]


def _waiting(svc: Any) -> list[str]:
    return [t["consumer"] for t in svc._sched.status()["waiting"]]


def _noop_emit(*_a: Any, **_k: Any) -> None:
    return None


# --------------------------------------------------------------------------- #
# 1. RoFormer: программа стартует только после выдачи аренды
# --------------------------------------------------------------------------- #
def _fake_roformer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seen: dict[str, Any]) -> None:
    """Программа RoFormer подменена: запись «что было выдано в момент старта», без процесса."""
    monkeypatch.setattr(voicefx_sep, "require", lambda engine: None)
    monkeypatch.setattr(voicefx_sep, "separate_cmd", lambda i, o, e: ["fake-separator"])
    monkeypatch.setattr(voicefx_sep, "separated_wav", lambda out_dir: str(tmp_path / "sep.wav"))
    monkeypatch.setattr(voicefx, "_mono48", lambda src, dst, emit: src)

    def child(cmd: list[str], what: str, timeout: int, emit: Any = None, cancelled: Any = None,
              progress: Any = None, pid_of: Any = None) -> Any:
        seen["started"] = True
        seen["running"] = list(seen.get("svc_running", lambda: [])())
        return types.SimpleNamespace(errors=[], returncode=0)

    monkeypatch.setattr(voicefx, "_run_child", child)


def test_roformer_стартует_под_арендой_и_без_gpu_lock(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                                     tmp_path: Path) -> None:
    svc = _server(ext)
    seen: dict[str, Any] = {"svc_running": lambda: _running(svc)}
    _fake_roformer(monkeypatch, tmp_path, seen)
    locked: list[str] = []

    @contextlib.contextmanager
    def spy_lock(what: str, emit: Any = None) -> Iterator[None]:
        locked.append(what)
        yield

    # `raising=False`: модуль замка больше не импортирует; шпион ловит возврат `gpu_lock` в RoFormer.
    monkeypatch.setattr(voicefx, "gpu_lock", spy_lock, raising=False)
    out = voicefx._denoise_roformer(str(tmp_path / "in.wav"), "roformer", str(tmp_path / "w"),
                                    _noop_emit, None)
    assert seen.get("started") is True
    assert seen["running"] == ["roformer"], "программа стартовала без выданной аренды"
    assert locked == [], "при сервисе файловый замок не нужен: аренда и есть допуск"
    assert out == str(tmp_path / "sep.wav")
    assert svc._leases == {}, "аренда не отпущена после программы"


def test_roformer_без_сервиса_не_запускается(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                            tmp_path: Path) -> None:
    """Сервиса нет: аренда `offline` — ошибка `roformer_no_service`, программа не стартует.

    Файловый замок не запасной путь: он не видит моделей сервиса (см. `voicefx._roformer_slot`).
    """
    seen: dict[str, Any] = {"svc_running": list}
    _fake_roformer(monkeypatch, tmp_path, seen)
    locked: list[str] = []

    @contextlib.contextmanager
    def spy_lock(what: str, emit: Any = None) -> Iterator[None]:
        locked.append(what)
        yield

    monkeypatch.setattr(voicefx, "gpu_lock", spy_lock, raising=False)
    with pytest.raises(ReelsiError) as e:
        voicefx._denoise_roformer(str(tmp_path / "in.wav"), "roformer", str(tmp_path / "w"),
                                  _noop_emit, None)
    assert e.value.code == "roformer_no_service"
    assert "started" not in seen, "программа RoFormer стартовала без сервиса моделей"
    assert locked == [], "RoFormer взял файловый замок вместо аренды сервиса"


def test_roformer_стоп_в_ожидании_аренды_не_стартует(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                                    tmp_path: Path) -> None:
    """Чужая сборка держит карту; «Стоп» приходит в ожидании — программа не стартует вовсе."""
    svc = _server(ext)
    build = Lease("ae_build", job="чужая сборка").open()
    assert _until(lambda: build.poll() == "granted")
    seen: dict[str, Any] = {"svc_running": lambda: _running(svc)}
    _fake_roformer(monkeypatch, tmp_path, seen)
    t0 = time.monotonic()
    try:
        with pytest.raises(ReelsiError):
            voicefx._denoise_roformer(str(tmp_path / "in.wav"), "roformer", str(tmp_path / "w"),
                                      _noop_emit, lambda: time.monotonic() - t0 > 0.3)
    finally:
        build.close()
    assert "started" not in seen, "программа стартовала при «Стопе» в ожидании аренды"
    assert svc._leases == {}, "аренда roformer осталась открытой после «Стопа»"


# --------------------------------------------------------------------------- #
# 2. Omni и whisper.cpp: запуск под арендой
# --------------------------------------------------------------------------- #
def test_omni_запускается_под_арендой(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                      tmp_path: Path) -> None:
    svc = _server(ext)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(aicut, "unload_ours", lambda *a, **k: None)
    monkeypatch.setattr(aicut, "warn_foreign_models", lambda *a, **k: None)

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        seen["running"] = _running(svc)
        out = cmd[cmd.index("--out") + 1]
        with open(out, "w", encoding="utf-8") as fh:
            json.dump([{"text": "привет мир", "start": 0.0, "end": 1.0}], fh, ensure_ascii=False)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(asr_backends.subprocess, "run", fake_run)
    words = asr_backends._omni(str(tmp_path / "clip.wav"), engine="qwen")
    assert seen["running"] == ["omni"], "Omni стартовал без выданной аренды"
    assert [w["w"] for w in words] == ["привет", "мир"]
    assert svc._leases == {}


def test_whisper_cpp_запускается_под_арендой(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                             tmp_path: Path) -> None:
    svc = _server(ext)
    seen: dict[str, Any] = {}

    def fake_transcribe(wav: str, size: str = "large-v3") -> list[dict[str, Any]]:
        seen["running"] = _running(svc)
        seen["size"] = size
        return [{"w": "тест", "start": 0.0, "end": 0.5}]

    monkeypatch.setattr(whisper_cpp, "transcribe", fake_transcribe)
    words = asr_backends._whisper_cpp(str(tmp_path / "clip.wav"), size="small")
    assert seen == {"running": ["whisper_cpp"], "size": "small"}
    assert words == [{"w": "тест", "start": 0.0, "end": 0.5}]
    assert svc._leases == {}


# --------------------------------------------------------------------------- #
# 3. Неизвестный потребитель аренды — отказ
# --------------------------------------------------------------------------- #
def test_неизвестный_потребитель_аренды_отказ(ext: dict[str, Any]) -> None:
    _server(ext)
    resp = model_service.call("lease_open", {"consumer": "мусор", "job": "t"}, raise_on_error=False)
    assert resp["ok"] is False, resp
    # Новые потребители из списка выдаются обычным образом.
    ok = model_service.call("lease_open", {"consumer": "web_render", "job": "t", "units": 2},
                            raise_on_error=False)
    assert ok["ok"] is True and ok["state"] in ("granted", "waiting"), ok


# --------------------------------------------------------------------------- #
# 4. Выравнивание текста по звуку — через сервис, при отказе сервиса — локально
# --------------------------------------------------------------------------- #
def test_align_full_через_сервис(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                 tmp_path: Path) -> None:
    _server(ext)
    monkeypatch.setattr(model_service, "align_full", _REAL_ALIGN_FULL)   # конфтест заглушил бы его
    seen: dict[str, Any] = {}

    def fake_align(wav: str, text: str, emit: Any = None, device: str = "cuda") -> list[dict[str, Any]]:
        seen["args"] = (os.path.basename(wav), text)
        return [{"w": "привет", "start": 0.1, "end": 0.6}]

    monkeypatch.setattr(gigaam_cut, "align_full", fake_align)
    wav = tmp_path / "clip.wav"
    wav.write_bytes(b"x")
    got = model_service.align_full(str(wav), "привет мир")
    assert got == [{"w": "привет", "start": 0.1, "end": 0.6}]
    assert seen["args"] == ("clip.wav", "привет мир")


def test_omni_refine_выравнивает_через_сервис(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                              tmp_path: Path) -> None:
    """`_omni(refine=True)` отдаёт текст Omni на выравнивание сервису и берёт слова от него
    (запасного локального выравнивания нет, 30.10: сервиса нет — ошибка, а не своя модель)."""
    _server(ext)     # аренда omni обязательна: без сервиса Omni не запускается (required=True)
    monkeypatch.setattr(aicut, "unload_ours", lambda *a, **k: None)
    monkeypatch.setattr(aicut, "warn_foreign_models", lambda *a, **k: None)
    seen: dict[str, Any] = {}

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        out = cmd[cmd.index("--out") + 1]
        with open(out, "w", encoding="utf-8") as fh:
            json.dump([{"text": "привет мир", "start": 0.0, "end": 1.0}], fh, ensure_ascii=False)
        return subprocess.CompletedProcess(cmd, 0)

    def fake_align(wav: str, text: str) -> list[dict[str, Any]]:
        seen["text"] = text
        return [{"w": "сервис", "start": 0.0, "end": 0.5}]

    monkeypatch.setattr(asr_backends.subprocess, "run", fake_run)
    monkeypatch.setattr(model_service, "align_full", fake_align)   # подмена сервиса выравнивания
    words = asr_backends._omni(str(tmp_path / "clip.wav"), engine="qwen", refine=True)
    assert seen["text"] == "привет мир"
    assert words == [{"w": "сервис", "start": 0.0, "end": 0.5}]


# --------------------------------------------------------------------------- #
# 5. Трек голов подкаста — через сервис: по вызову на участок, heads=True
# --------------------------------------------------------------------------- #
def test_трек_голов_через_сервис_два_участка(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                             tmp_path: Path) -> None:
    _server(ext)
    monkeypatch.setattr(model_service, "rvm_head", _REAL_RVM_HEAD)   # конфтест заглушил бы его
    calls: list[tuple[tuple[float, float], bool]] = []
    lock = threading.Lock()

    def fake_track(video: str, ranges: Any, **kwargs: Any) -> dict[str, Any]:
        a, b = float(ranges[0][0]), float(ranges[0][1])
        with lock:
            calls.append(((a, b), bool(kwargs.get("heads"))))
        return {"v": 1, "fps": kwargs["fps"], "w": 64, "h": 36, "heads": True,
                "pts": [[a, 0.5, [[0.1, 0.2]]], [round(a + 0.2, 3), 0.6, [[0.3, 0.4]]]]}

    monkeypatch.setattr(headtrack, "track", fake_track)
    res = podcast_cams._track_heads(str(tmp_path / "src.mp4"), [(0.0, 1.0), (2.0, 3.0)],
                                    _noop_emit, None)
    assert sorted(calls) == [((0.0, 1.0), True), ((2.0, 3.0), True)], calls
    assert res["heads"] is True
    assert [p[0] for p in res["pts"]] == [0.0, 0.2, 2.0, 2.2], res["pts"]
    assert all(len(p) == 3 for p in res["pts"]), "формат точек с макушками сохранён"


def test_трек_голов_сервис_пустой_трек_по_участку_с_макушками(ext: dict[str, Any],
                                                             monkeypatch: pytest.MonkeyPatch,
                                                             tmp_path: Path) -> None:
    """Сервис отвечает пустым треком: один вызов на каждый участок, все с `heads=True`, точек нет.
    (Отказ сервиса без подмены — `ReelsiError`, а не локальный `track`: см. test_podcast_cams.)"""
    calls: list[dict[str, Any]] = []

    def fake_rvm_head(video: str, ranges: Any, fps: int, cancel: Any, job: Any, heads: bool = False) -> dict[str, Any]:
        calls.append({"ranges": [tuple(r) for r in ranges], "heads": heads})
        return {"v": 1, "fps": fps, "w": 64, "h": 36, "heads": True, "pts": []}

    monkeypatch.setattr(model_service, "rvm_head", fake_rvm_head)   # подмена сервиса RVM
    monkeypatch.setattr(headtrack, "track",
                        lambda *a, **k: pytest.fail("трек голов считается в процессе клиента"))
    res = podcast_cams._track_heads(str(tmp_path / "src.mp4"), [(0.0, 1.0), (2.0, 3.0)],
                                    _noop_emit, None)
    assert calls == [{"ranges": [(0.0, 1.0)], "heads": True},
                     {"ranges": [(2.0, 3.0)], "heads": True}], calls
    assert res["pts"] == []


# --------------------------------------------------------------------------- #
# 6. Встроенный рендер — под арендой `web_render`
# --------------------------------------------------------------------------- #
def _render_job(tag: str) -> render_job.RenderJob:
    job = render_job.RenderJob({"running": True, "done": False, "log": [], "pct": None, "cur": "",
                                "ae": "", "out_dir": "", "result": [], "failed": [], "cancel": False,
                                "items": [], "eta": None, "eta_phase": None, "eta_total": None,
                                "eta_preliminary": False, "stage_label": None, "stage_done": 0,
                                "stage_total": 0})
    job.tag = tag
    return job


def _spy_render(monkeypatch: pytest.MonkeyPatch, svc: Any, seen: dict[str, Any]) -> None:
    """Съёмщик подменён: запоминает, что выдано в момент старта, и пишет непустой файл."""
    def render(xml_path: str, out: str, **_kw: Any) -> dict[str, Any]:
        seen["running"] = _running(svc)
        with open(out, "wb") as fh:
            fh.write(b"mp4")
        return {"ok": True, "out": out, "frames": 1, "fps": 30, "w": 1080, "h": 1920}

    seen.setdefault("called", 0)

    def counted(xml_path: str, out: str, **kw: Any) -> dict[str, Any]:
        seen["called"] += 1
        return render(xml_path, out, **kw)

    monkeypatch.setattr("core.webrender.render", counted)


def test_встроенный_рендер_ждёт_аренду(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                      tmp_path: Path) -> None:
    svc = _server(ext)
    build = Lease("ae_build", job="чужая сборка").open()
    assert _until(lambda: build.poll() == "granted")
    seen: dict[str, Any] = {}
    _spy_render(monkeypatch, svc, seen)
    job = _render_job("rt-выдача")
    xml = str(tmp_path / "clip.xml")
    worker = threading.Thread(target=render_job.run_render_builtin,
                              args=(job, [{"xml_path": xml}], str(tmp_path), str(tmp_path / "out")),
                              daemon=True)
    worker.start()
    try:
        assert _until(lambda: "web_render" in _waiting(svc)), "встроенный рендер не встал в очередь"
        time.sleep(0.2)
        assert seen.get("called", 0) == 0, "съёмщик стартовал до выдачи аренды"
        assert job["stage_label"] == "ждёт ресурсы"
    finally:
        build.close()
    worker.join(timeout=30)
    assert not worker.is_alive()
    assert seen["called"] == 1
    assert seen["running"] == ["web_render"], seen
    assert svc._leases == {}, "аренда web_render не отпущена"
    assert job["result"], "клип не записан как готовый"


def test_стоп_в_ожидании_аренды_рендер_не_стартует(ext: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                                  tmp_path: Path) -> None:
    svc = _server(ext)
    build = Lease("ae_build", job="чужая сборка").open()
    assert _until(lambda: build.poll() == "granted")
    seen: dict[str, Any] = {}
    _spy_render(monkeypatch, svc, seen)
    job = _render_job("rt-стоп")
    xml = str(tmp_path / "clip.xml")
    worker = threading.Thread(target=render_job.run_render_builtin,
                              args=(job, [{"xml_path": xml}], str(tmp_path), str(tmp_path / "out")),
                              daemon=True)
    worker.start()
    try:
        assert _until(lambda: "web_render" in _waiting(svc))
        # Ровно тот путь, что у «Стопа» в интерфейсе: флаг задания и снятие его вызовов сервиса.
        job["cancel"] = True
        model_service.cancel_job(job.tag)
        worker.join(timeout=30)
        assert not worker.is_alive()
    finally:
        build.close()
    assert seen.get("called", 0) == 0, "рендер стартовал после «Стопа» в ожидании аренды"
    assert svc._leases == {}, "аренда web_render осталась открытой после «Стопа»"
