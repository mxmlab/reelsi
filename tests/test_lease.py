# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""SV3: аренда ресурсов под внешние программы (After Effects) через сервис моделей.

Сервис здесь НАСТОЯЩИЙ: слушатель в своём потоке, адрес в файле, планировщик, сторож аренд и
клиентский `Lease` — тот же путь, что у боевого процесса (как в `tests/test_rvm_service.py`).
Процесс сервиса не заводится (`_spawn` подменён). Устройство — процессор, поэтому видеопамять
не мерится, а оперативная память подменяется. Опрос планировщика сокращён до 0.02 с.
"""
from __future__ import annotations

import contextlib
import itertools
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from core import model_service, resources
from core.xml2ae.parse import Cancelled

_KEY_COUNTER = itertools.count(1)
Lease = model_service.Lease


def _no_spawn(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("тест завёл бы процесс сервиса — он должен ходить в свой слушатель")


@pytest.fixture
def lease_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Файл адреса и профиль — во временной папке; память — подставная; процесс — не заводится."""
    monkeypatch.setenv("REELSI_MODEL_SERVICE_DEVICE", "cpu")
    monkeypatch.delenv("REELSI_MODEL_SERVICE_SLOTS", raising=False)
    settings = tmp_path / "job.lock.modelsvc.json"
    profile = tmp_path / "lease.resprofile.json"
    monkeypatch.setattr(model_service, "_settings_path", lambda: str(settings))
    monkeypatch.setattr(model_service, "profile_path", lambda lock_path=None: str(profile))
    monkeypatch.setattr(model_service, "_spawn", _no_spawn)
    monkeypatch.setattr(model_service, "PING_TIMEOUT_S", 5.0)
    # На процессоре видеопамять не решает допуск; её опрос не должен ходить в nvidia-smi.
    monkeypatch.setattr(model_service, "device_free_vram_mib", lambda: None)
    ram = {"mib": 10 ** 6}                 # оперативной памяти с запасом: допуск решает очередь
    monkeypatch.setattr(model_service, "_free_ram_mib", lambda: ram["mib"])
    monkeypatch.setattr(resources, "POLL_S", 0.02)
    key = ("lease-test-%d-%d" % (os.getpid(), next(_KEY_COUNTER))).encode("ascii")
    state: dict[str, Any] = {"tmp": tmp_path, "settings": settings, "profile": profile,
                             "key": key, "services": [], "ram": ram}
    yield state
    for service in state["services"]:
        service.stop()
        service.wait_until_stopped(timeout=30)
    with contextlib.suppress(FileNotFoundError):
        settings.unlink()


def _server(state: dict[str, Any], idle: float | None = None, monitor: bool = True) -> Any:
    """Слушатель в своём потоке и файл адреса к нему — как у боевого `main`.

    `monitor=False` — без сторожа простоя: тогда простой и сторож аренд проверяются вызовом,
    а не фоновым потоком, который мог бы погасить сервис посреди проверки.
    """
    port = model_service._pick_port()
    service = model_service._Service(port, state["key"], idle_s=idle)
    service.open_listener()             # адрес публикуем ПОСЛЕ слушателя — как боевой путь
    model_service._write_settings(str(state["settings"]), {
        "version": model_service.SETTINGS_VERSION, "host": "127.0.0.1",
        "port": port, "pid": os.getpid(),
        "created": model_service._process_create_time(os.getpid()),
        "authkey": state["key"].hex(), "idle": service.idle_s,
        "build": model_service._code_fingerprint(),
        "device": model_service._service_device(),
    })
    if monitor:
        service.start_thread()
    else:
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


def test_аренда_выдана_и_закрывается_с_замером(lease_env: dict[str, Any]) -> None:
    """Аренда выдана сервисом; `close` возвращается, когда замер уже в профиле сервиса."""
    svc = _server(lease_env)
    lease = Lease("ae_render", job="t-выдача", units=3.0).open()
    assert lease.offline is False and lease.lease_id, lease.state
    assert _until(lambda: lease.poll() == "granted"), lease.state
    lease.close()
    assert lease.state == "closed"
    samples = list(svc._profile.stats("ae_render").samples)
    assert len(samples) == 1, samples        # close ждёт выхода потока аренды: замер уже записан
    assert samples[0].units == 3.0
    assert svc._leases == {}


def test_вторая_аренда_того_же_потребителя_ждёт_первую(lease_env: dict[str, Any]) -> None:
    """Потребитель без замеров идёт один: вторая аренда ждёт, пока первую не закрыли."""
    _server(lease_env)
    first = Lease("ae_build", job="первая").open()
    assert _until(lambda: first.poll() == "granted")
    second = Lease("ae_build", job="вторая").open()
    time.sleep(0.2)
    assert second.poll() == "waiting", "вторая аренда выдана при занятой первой"
    first.close()
    assert _until(lambda: second.poll() == "granted"), second.state
    second.close()


@pytest.mark.parametrize("consumer", ["ae_render", "web_render"])
def test_рендер_строго_один_даже_с_выученным_пределом(lease_env: dict[str, Any],
                                                     monkeypatch: pytest.MonkeyPatch,
                                                     consumer: str) -> None:
    """Правило владельца (2026-10-02): рендер строго один. Профиль выучил `limit = 2`, памяти с запасом,
    перемычка слотов велика — вторая аренда всё равно ждёт закрытия первой.

    Один замер нужен, чтобы потребитель был ИЗВЕСТЕН: незнакомый идёт один и без потолка, и тест
    тогда проверял бы не потолок, а это правило.
    """
    monkeypatch.setenv("REELSI_MODEL_SERVICE_SLOTS", "4")
    key = resources.machine_key(model_service._service_device())
    sample = {"vram_mib": 0.0, "ram_mib": 1000.0, "sec": 10.0, "units": 3.0, "k": 1}
    lease_env["profile"].write_text(json.dumps({"key": key, "v": 2, "consumers": {consumer: {
        "limit": 2, "ceiling": None, "samples": [sample], "load_vram": [], "load_ram": []}}}),
        encoding="utf-8")
    svc = _server(lease_env)
    assert svc._profile.stats(consumer).limit == 2, "предел из профиля не прочитан"
    first = Lease(consumer, job="рендер-первый").open()
    assert _until(lambda: first.poll() == "granted")
    second = Lease(consumer, job="рендер-второй").open()
    time.sleep(0.2)
    assert second.poll() == "waiting", "вторая аренда рендера выдана при занятой первой"
    first.close()
    assert _until(lambda: second.poll() == "granted"), second.state
    second.close()


def test_аренда_рендера_обгоняет_ждущий_вызов_модели(lease_env: dict[str, Any]) -> None:
    """Рендер (приоритет выше) забирает освободившееся место раньше ждущего вызова модели."""
    svc = _server(lease_env)
    build = Lease("ae_build", job="сборка").open()
    assert _until(lambda: build.poll() == "granted")
    model = svc._sched.open("asr:v3")            # ждущий вызов модели: приоритет обычный
    assert _until(lambda: model.state() == "waiting")
    render = Lease("ae_render", job="рендер").open()
    assert _until(lambda: len(svc._sched.status()["waiting"]) == 2)
    build.close()
    assert _until(lambda: render.poll() == "granted"), "аренда рендера не обогнала модель"
    assert model.state() == "waiting", "модель выпущена раньше рендера"
    render.close()
    assert _until(lambda: model.state() == "granted")
    svc._sched.close(model)


def test_аренда_без_опроса_снимает_сторож(lease_env: dict[str, Any],
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """Держатель умер и не опрашивает аренду — сторож снимает её и освобождает очередь."""
    monkeypatch.setattr(model_service, "LEASE_TIMEOUT_S", 0.5)
    monkeypatch.setattr(model_service, "LEASE_KEEPALIVE_S", 60.0)   # держатель «молчит»
    svc = _server(lease_env)
    lease = Lease("ae_render", job="без-опроса").open()
    assert _until(lambda: svc._leases == {}, timeout=5.0), "сторож не снял аренду"
    assert _until(lambda: svc._sched.status()["running"] == []), "аренда держит очередь"
    assert lease.poll() == "closed"
    lease.close()


def test_открытая_аренда_не_даёт_простоя(lease_env: dict[str, Any]) -> None:
    """Пока аренда открыта, сервис не уходит по простою; после закрытия — может."""
    svc = _server(lease_env, idle=0.0, monitor=False)
    lease = Lease("ae_render", job="простой").open()
    assert _until(lambda: lease.poll() == "granted")
    assert svc._idle_expired() is False, "сервис с открытой арендой ушёл бы по простою"
    lease.close()
    assert svc._idle_expired() is True


def test_cancel_job_снимает_аренду(lease_env: dict[str, Any]) -> None:
    """«Стоп» задания снимает его аренду: состояние «cancelled», очередь пуста, замера нет."""
    svc = _server(lease_env)
    lease = Lease("ae_render", job="стоп-1").open()
    assert _until(lambda: lease.poll() == "granted")
    assert model_service.cancel_job("стоп-1") == 1
    assert _until(lambda: lease.poll() == "cancelled"), lease.state
    assert _until(lambda: svc._sched.status()["running"] == []), "снятая аренда держит очередь"
    lease.close()
    assert list(svc._profile.stats("ae_render").samples) == [], "снятая аренда дала замер"


def test_with_снятая_до_допуска_поднимает_cancelled(lease_env: dict[str, Any]) -> None:
    """`with Lease`: снятая «Стопом» до допуска аренда не входит в блок, а бросает Cancelled."""
    svc = _server(lease_env)
    holder = Lease("ae_build", job="держит").open()
    assert _until(lambda: holder.poll() == "granted")
    out: dict[str, Any] = {}

    def run() -> None:
        try:
            with Lease("ae_render", job="ждёт"):
                out["entered"] = True
        except Exception as ex:  # проверяем тип ниже: тест должен видеть, что именно поднято
            out["exc"] = ex

    th = threading.Thread(target=run, daemon=True)
    th.start()
    assert _until(lambda: len(svc._sched.status()["waiting"]) == 1)
    assert model_service.cancel_job("ждёт") == 1
    th.join(10)
    assert not th.is_alive(), "with повис после снятия"
    assert "entered" not in out, out
    assert isinstance(out.get("exc"), Cancelled), out
    holder.close()


def test_без_сервиса_аренда_выдана_сразу(lease_env: dict[str, Any],
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервиса нет и поднять его не вышло — аренда «выдана сразу», работа идёт как без сервиса."""
    monkeypatch.setattr(model_service, "ensure_started", lambda *_a, **_k: False)
    lease = Lease("ae_build", job="без-сервиса").open()
    assert lease.offline is True
    assert lease.state == "granted"
    assert lease.poll() == "granted"
    lease.close()
    with Lease("ae_render", job="без-сервиса") as render:
        assert render.offline is True
    assert render.state == "closed"
