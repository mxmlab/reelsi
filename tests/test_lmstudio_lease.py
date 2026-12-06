# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""SV7a: модель LM Studio — потребитель сервиса ресурсов под арендой `lmstudio`.

Сервис здесь НАСТОЯЩИЙ (как в `tests/test_lease.py`): слушатель в своём потоке, адрес в файле,
планировщик, сторож аренд и клиентский `Lease`. Процесс сервиса не заводится (`_spawn` подменён).
Выгрузка `lms unload` подменена, распознавание — подменой `asr_words`: `lms` и HTTP LM Studio
не трогаем вовсе.
"""
from __future__ import annotations

import contextlib
import itertools
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from core import asr_backends, model_service, resources, transcribe
from core import aicut
from core.aicut import llm
from core.umsg import ReelsiError

_KEY_COUNTER = itertools.count(1)
Lease = model_service.Lease


def _no_spawn(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("тест завёл бы процесс сервиса — он должен ходить в свой слушатель")


def _quiet(*_args: Any, **_kwargs: Any) -> None:
    """Журнал в тестах молчит: строки проверяются по поведению, а не по тексту."""


@pytest.fixture
def lm_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Файл адреса и профиль — во временной папке; память — подставная; процесс — не заводится."""
    monkeypatch.setenv("REELSI_MODEL_SERVICE_DEVICE", "cpu")
    monkeypatch.delenv("REELSI_MODEL_SERVICE_SLOTS", raising=False)
    settings = tmp_path / "job.lock.modelsvc.json"
    profile = tmp_path / "lmstudio.resprofile.json"
    monkeypatch.setattr(model_service, "_settings_path", lambda: str(settings))
    monkeypatch.setattr(model_service, "profile_path", lambda lock_path=None: str(profile))
    monkeypatch.setattr(model_service, "_spawn", _no_spawn)
    monkeypatch.setattr(model_service, "PING_TIMEOUT_S", 5.0)
    monkeypatch.setattr(model_service, "device_free_vram_mib", lambda: None)
    monkeypatch.setattr(model_service, "_free_ram_mib", lambda: 10 ** 6)
    monkeypatch.setattr(resources, "POLL_S", 0.02)
    # «Стоп» глобальный: тест, которому он нужен, ставит его сам (monkeypatch снимет).
    monkeypatch.setattr(llm, "CANCEL", False)
    key = ("lmstudio-test-%d-%d" % (os.getpid(), next(_KEY_COUNTER))).encode("ascii")
    state: dict[str, Any] = {"tmp": tmp_path, "settings": settings, "key": key, "services": []}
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
    threading.Thread(target=service.serve_thread, daemon=True).start()
    state["services"].append(service)
    return service


def _until(cond: Callable[[], bool], timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_параллельные_запросы_делят_одну_аренду(lm_env: dict[str, Any]) -> None:
    """Два параллельных запроса к одной модели держат ОДНУ аренду; она закрывается после второго."""
    svc = _server(lm_env)
    first_in, second_in = threading.Event(), threading.Event()
    release_first, release_second = threading.Event(), threading.Event()

    def request(entered: threading.Event, release: threading.Event) -> None:
        with llm.hold_local_model("model-a", _quiet):
            entered.set()
            release.wait(10)

    th1 = threading.Thread(target=request, args=(first_in, release_first), daemon=True)
    th1.start()
    assert first_in.wait(10), "первый запрос не вошёл в аренду"
    lease_ids = set(svc._leases)
    assert len(lease_ids) == 1, lease_ids

    th2 = threading.Thread(target=request, args=(second_in, release_second), daemon=True)
    th2.start()
    assert second_in.wait(10), "второй запрос не вошёл"
    assert set(svc._leases) == lease_ids, "второй запрос открыл вторую аренду"

    release_first.set()
    th1.join(10)
    assert set(svc._leases) == lease_ids, "аренда закрылась раньше второго запроса"

    release_second.set()
    th2.join(10)
    assert _until(lambda: svc._leases == {}), "аренда не закрылась после последнего запроса"
    assert llm._HOLDS == {}


def test_без_сервиса_запрос_идёт_без_аренды(lm_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервиса нет и поднять его не вышло — запрос идёт как раньше, аренды нет."""
    monkeypatch.setattr(model_service, "ensure_started", lambda *_a, **_k: False)
    ran: list[bool] = []
    with llm.hold_local_model("model-b", _quiet):
        ran.append(True)
    assert ran == [True]
    assert llm._HOLDS == {}


def test_стоп_во_время_ожидания_аренды_не_отправляет_запрос(lm_env: dict[str, Any],
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """«Стоп», пока аренда ждёт очереди: ReelsiError с причиной, тело запроса не выполняется."""
    svc = _server(lm_env)
    holder = Lease("ae_build", job="держит").open()     # занимает карту, пока не закроем
    assert _until(lambda: holder.poll() == "granted")
    entered: list[bool] = []
    out: dict[str, Any] = {}

    def run() -> None:
        try:
            with llm.hold_local_model("model-c", _quiet):
                entered.append(True)
        except ReelsiError as ex:
            out["exc"] = ex

    th = threading.Thread(target=run, daemon=True)
    th.start()
    assert _until(lambda: len(svc._leases) == 2), "запрос не встал в очередь аренды"
    monkeypatch.setattr(llm, "CANCEL", True)            # «Стоп»
    th.join(10)
    assert not th.is_alive(), "запрос завис после «Стопа»"
    assert entered == [], "запрос ушёл, хотя «Стоп» пришёл до выдачи аренды"
    assert isinstance(out.get("exc"), ReelsiError), out
    assert _until(lambda: len(svc._leases) == 1), "ждущая аренда не закрыта"
    assert llm._HOLDS == {}
    holder.close()


def test_evict_выгружает_только_простаивающую_модель_своей_аренды(lm_env: dict[str, Any],
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """Под чужую нужду выгружается модель без открытой аренды; занятую и чужую — нет."""
    svc = _server(lm_env)
    unloaded: list[str] = []
    monkeypatch.setattr(model_service, "unload_models", lambda: None)
    monkeypatch.setattr(llm, "unload_model", unloaded.append)

    idle = Lease("lmstudio", job="простой", meta={"model": "простая"}).open()
    assert _until(lambda: idle.poll() == "granted")
    idle.close()                                        # модель осталась загруженной, аренды нет

    busy = Lease("lmstudio", job="занята", meta={"model": "занятая"}).open()
    assert _until(lambda: busy.poll() == "granted")     # аренда открыта: модель занята

    svc._evict_idle("ae_render")
    assert unloaded == ["простая"], unloaded            # занятая не тронута, чужая не появлялась
    assert "занятая" in svc._lm_resident
    assert "простая" not in svc._lm_resident
    busy.close()


def test_whisper_на_сервисном_пути_не_выгружает_lm_studio(lm_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                                          tmp_path: Path) -> None:
    """При живом сервисе модели LM Studio не выгружаются (`unload_ours` не зовётся). Запасного пути нет (30.10):
    при отказе сервиса распознавание падает `ReelsiError`, а не грузит модель в процессе клиента."""
    calls: list[str] = []
    monkeypatch.setattr(aicut, "unload_ours", lambda *_a, **_k: calls.append("unload"))
    monkeypatch.setattr(aicut, "warn_foreign_models", lambda *_a, **_k: None)
    words = [{"w": "слово", "start": 0.0, "end": 0.5}]
    monkeypatch.setattr(model_service, "asr_words", lambda *_a, **_k: list(words))
    assert asr_backends._whisper(str(tmp_path / "clip.wav")) == words
    assert calls == [], "сервисный путь выгрузил модели LM Studio"

    def no_service(*_a: Any, **_k: Any) -> None:
        raise model_service.ServiceUnavailable("сервиса нет")

    # Запасного пути нет (30.10): сервиса нет — `ReelsiError`, модель Whisper в процессе клиента
    # не грузится и LM Studio не трогаем (прежний запасной путь с выгрузкой снят).
    local: list[str] = []
    monkeypatch.setattr(model_service, "asr_words", no_service)
    monkeypatch.setattr(transcribe, "transcribe", lambda *_a, **_k: local.append("local") or list(words))
    monkeypatch.setattr(transcribe, "release_model", lambda *_a, **_k: None)
    with pytest.raises(ReelsiError):
        asr_backends._whisper(str(tmp_path / "clip.wav"))
    assert local == [], "Whisper грузился в процессе клиента мимо сервиса"
    assert calls == [], "при отказе сервиса LM Studio выгружен"
