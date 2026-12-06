# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""SV2: маски рото и трек головы считает сервис моделей — разом, по планировщику.

Сервис здесь НАСТОЯЩИЙ: слушатель в своём потоке, адрес в файле, планировщик и обработчики —
тот же путь, что у боевого процесса (см. `tests/test_model_service.py`). Настоящий RVM не грузится:
`roto.alpha_for_video` и `headtrack.track` подменяются, а сервис в этом же процессе вызывает
их через модуль — подмена попадает в обработчики. Два теста (отмена без полуфайла и однократная
загрузка весов) идут через настоящие тела функций с заглушкой `torch`.
"""
from __future__ import annotations

import contextlib
import io
import itertools
import os
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

from core import headtrack, model_service, resources, roto
from core.xml2ae.parse import Cancelled

_KEY_COUNTER = itertools.count(1)
_FRAME_BYTES = 64 * 36 * 3          # кадр заглушечного видео: 64x36, rgb24
# Настоящие клиентские обёртки — запомнены ДО автоматической заглушки (`conftest`), которая
# на время каждого теста подменяет их отказом «сервиса нет». Здесь сервис нужен настоящий.
_REAL_RVM_MASK = model_service.rvm_mask
_REAL_RVM_HEAD = model_service.rvm_head


@pytest.fixture
def rvm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Свой слушатель на тест: файл адреса и профиль — во временной папке, ключ — свой.

    Запуск процесса сервиса в этих тестах — ошибка: `_spawn` подменён, и ходить можно только в
    свой слушатель. Видео — пустой файл (`_probe` подменён), кадры тоже подменены.
    """
    monkeypatch.setenv("REELSI_MODEL_SERVICE_DEVICE", "cpu")
    monkeypatch.delenv("REELSI_MODEL_SERVICE_SLOTS", raising=False)
    settings = tmp_path / "job.lock.modelsvc.json"
    profile = tmp_path / "res.resprofile.json"
    monkeypatch.setattr(model_service, "_settings_path", lambda: str(settings))
    monkeypatch.setattr(model_service, "profile_path", lambda lock_path=None: str(profile))
    monkeypatch.setattr(model_service, "_spawn", _no_spawn)
    monkeypatch.setattr(model_service, "rvm_mask", _REAL_RVM_MASK)
    monkeypatch.setattr(model_service, "rvm_head", _REAL_RVM_HEAD)
    monkeypatch.setattr(model_service, "PING_TIMEOUT_S", 5.0)
    monkeypatch.setattr(roto, "_probe", lambda video: (64, 36, 25.0, "25"))
    monkeypatch.setattr(roto, "_has_frames", lambda path: os.path.isfile(path))
    monkeypatch.setattr(roto, "_pick_device", lambda force=None: "cpu")
    video = tmp_path / "cam.mp4"
    video.write_bytes(b"x")
    key = ("rvm-test-%d-%d" % (os.getpid(), next(_KEY_COUNTER))).encode("ascii")
    services: list[Any] = []
    state: dict[str, Any] = {"tmp": tmp_path, "settings": settings, "profile": profile,
                             "video": str(video), "key": key, "services": services}
    yield state
    for service in services:
        service.stop()
        service.wait_until_stopped(timeout=30)
    model_service.unload_models()
    with contextlib.suppress(FileNotFoundError):
        settings.unlink()


def _no_spawn(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("тест завёл бы процесс сервиса — он должен ходить в свой слушатель")


def _server(state: dict[str, Any], slots: int | None = None, idle: float | None = None) -> Any:
    """Слушатель в своём потоке и файл адреса к нему — как у боевого `main`."""
    port = model_service._pick_port()
    service = model_service._Service(port, state["key"], idle_s=idle, slots=slots)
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


def _seed_profile(state: dict[str, Any], consumer: str = "rvm", samples: int = 3) -> None:
    """Замеры цены в профиле: без них потребитель «незнакомый» и идёт один, без соседей."""
    prof = resources.Profile(str(state["profile"]), resources.machine_key("cpu"))
    for _ in range(samples):
        prof.record(consumer, resources.Sample(0.0, 0.0, 1.0, 1.0, 1))


def _fake_mask(counter: dict[str, Any] | None = None, pause: float = 0.0) -> Any:
    """Подмена `roto.alpha_for_video`: пишет файл маски, считает одновременные вызовы."""
    lock = threading.Lock()

    def fake(video: str, out_mask: str, *, bottom_pct: float = 0.0, device: str | None = None,
             seq_chunk: int | None = None, emit: Any = None, start: float = 0.0,
             n_frames: int | None = None, cancel: Any = None) -> tuple[str, float]:
        if counter is not None:
            with lock:
                counter["now"] = counter.get("now", 0) + 1
                counter["peak"] = max(counter.get("peak", 0), counter["now"])
                counter.setdefault("calls", []).append((start, n_frames))
                counter.setdefault("cancel_seen", False)
            try:
                waited = 0.0
                while waited < pause:
                    if cancel is not None and cancel():
                        counter["cancel_seen"] = True
                        raise Cancelled()
                    time.sleep(0.02)
                    waited += 0.02
            finally:
                with lock:
                    counter["now"] -= 1
        Path(out_mask).write_bytes(b"mask")
        return out_mask, 1.0

    return fake


def test_маска_и_трек_через_сервис(rvm: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Клиентские обёртки доходят до обработчиков и отдают ответ в прежней форме."""
    _server(rvm)
    monkeypatch.setattr(roto, "alpha_for_video", _fake_mask())
    seen: dict[str, Any] = {}

    def fake_track(video: str, ranges: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"v": 1, "fps": kwargs["fps"], "w": 64, "h": 36,
                "pts": [[float(ranges[0][0]), 0.5]]}

    monkeypatch.setattr(headtrack, "track", fake_track)
    out = str(rvm["tmp"] / "m.mp4")
    got = model_service.rvm_mask(rvm["video"], out, start=1.0, n_frames=10, bottom_pct=0.0,
                                 device=None, job="t-маска")
    assert got == (os.path.abspath(out), 1.0), got
    assert os.path.isfile(out)

    track = model_service.rvm_head(rvm["video"], [(2.0, 3.0)], 10, None, "t-трек")
    assert track == {"v": 1, "fps": 10, "w": 64, "h": 36, "pts": [[2.0, 0.5]]}, track
    assert seen["release"] is False, "модель общая: выгружать после одного участка нельзя"


def test_куски_уходят_разом_закэшированные_не_уходят(rvm: dict[str, Any],
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """N незакэшированных кусков — N вызовов сервиса; кэш в сервис не попадает; порядок — по ranges."""
    _server(rvm)
    counter: dict[str, Any] = {}
    monkeypatch.setattr(roto, "alpha_for_video", _fake_mask(counter))
    sent: list[str] = []
    real_rvm_mask = model_service.rvm_mask

    def spy(video: str, out: str, *args: Any, **kwargs: Any) -> Any:
        sent.append(out)
        return real_rvm_mask(video, out, *args, **kwargs)

    monkeypatch.setattr(model_service, "rvm_mask", spy)
    cache = rvm["tmp"] / "cache"
    cache.mkdir()
    ranges = [(0.0, 1.0), (2.0, 3.0), (4.0, 5.0), (6.0, 7.0)]
    cached = cache / ("roto_%s.mp4" % roto._mask_key(rvm["video"], 2.0, 3.0, 0.0, 1))
    cached.write_bytes(b"old")                   # кусок (2, 3) уже посчитан
    res = roto.alpha_for_ranges(rvm["video"], ranges, str(rvm["tmp"] / "out"), cache_dir=str(cache),
                                emit=lambda *a, **k: None)
    assert len(sent) == 3, sent                 # кэшированный кусок в сервис не ушёл
    assert str(cached) not in sent
    assert [r["start"] for r in res] == [0.0, 2.0, 4.0, 6.0], res
    assert res[1]["mask"] == str(cached)
    assert sorted(c[0] for c in counter["calls"]) == [0.0, 4.0, 6.0]


@pytest.mark.parametrize("slots,expected_peak", [(2, 2), (1, 1)])
def test_потолок_слотов_держит_одновременные_вызовы(rvm: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                                  slots: int, expected_peak: int) -> None:
    """Потолок 2 — два куска разом (и не больше); потолок 1 — по одному."""
    _seed_profile(rvm)
    _server(rvm, slots=slots)
    counter: dict[str, Any] = {}
    monkeypatch.setattr(roto, "alpha_for_video", _fake_mask(counter, pause=0.3))
    res = roto.alpha_for_ranges(rvm["video"], [(0.0, 1.0), (2.0, 3.0), (4.0, 5.0), (6.0, 7.0)],
                                str(rvm["tmp"] / "out"), cache_dir=str(rvm["tmp"] / "cache"),
                                emit=lambda *a, **k: None)
    assert len(res) == 4, res
    assert counter["peak"] <= slots, counter["peak"]
    assert counter["peak"] == expected_peak, counter["peak"]


def test_стоп_снимает_ждущие_и_бегущие_куски(rvm: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """«Стоп» посреди: ждущие уходят с отказом, бегущий видит флаг, вызов возвращается быстро."""
    _server(rvm)
    counter: dict[str, Any] = {}
    monkeypatch.setattr(roto, "alpha_for_video", _fake_mask(counter, pause=30.0))
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    started = time.monotonic()
    res = roto.alpha_for_ranges(rvm["video"], [(0.0, 1.0), (2.0, 3.0), (4.0, 5.0)],
                                str(rvm["tmp"] / "out"), cache_dir=str(rvm["tmp"] / "cache"),
                                cancel=stop.is_set, emit=lambda *a, **k: None)
    elapsed = time.monotonic() - started
    assert elapsed < 3.0, "«Стоп» не снял вызовы сервиса: ждали %.1f с" % elapsed
    assert res == [], res
    assert counter.get("cancel_seen") is True, "подменённая функция не получила взведённый cancel"


def test_сервис_недоступен_ReelsiError_без_локального_счёта(rvm: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервиса нет — `ReelsiError` с причиной; куски здесь не считаются (запасного пути нет, 30.10).

    Мутация: вернуть локальный счёт на отказе сервиса — `counter` станет непустым, тест красный.
    """
    from core.umsg import ReelsiError

    def недоступен(*_args: Any, **_kwargs: Any) -> Any:
        raise model_service.ServiceUnavailable("тест: сервиса нет")

    monkeypatch.setattr(model_service, "rvm_mask", недоступен)
    counter: dict[str, Any] = {}
    monkeypatch.setattr(roto, "alpha_for_video", _fake_mask(counter))
    with pytest.raises(ReelsiError) as ei:
        roto.alpha_for_ranges(rvm["video"], [(0.0, 1.0), (2.0, 3.0), (4.0, 5.0)],
                              str(rvm["tmp"] / "out"), cache_dir=str(rvm["tmp"] / "cache"),
                              failures=[], emit=lambda *a, **k: None)
    assert "тест: сервиса нет" in str(ei.value)
    assert counter.get("calls", []) == [], counter


def test_трек_головы_без_сервиса_ReelsiError_и_track_здесь_не_зовётся(rvm: dict[str, Any],
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервиса нет → `ReelsiError` с причиной; `track()` (RVM в этом процессе) не зовётся (решение 30.10).

    Мутация: вернуть `track()` на отказе в `_track_via_service` — тест красный.
    """
    from core.umsg import ReelsiError

    def недоступен(*_args: Any, **_kwargs: Any) -> Any:
        raise model_service.ServiceUnavailable("тест: сервиса нет")

    monkeypatch.setattr(model_service, "rvm_head", недоступен)
    monkeypatch.setattr(headtrack, "track",
                        lambda *a, **k: pytest.fail("трек головы считается в процессе клиента"))
    with pytest.raises(ReelsiError) as ei:
        headtrack.load_or_track(None, rvm["video"], [(0.0, 1.0)], cam=1)
    assert "тест: сервиса нет" in str(ei.value)


def test_трек_головы_через_сервис_склеивает_участки(rvm: dict[str, Any],
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Три участка — три вызова; `pts` склеены по порядку; `.head.json` записан во временной папке."""
    _server(rvm)
    calls: list[tuple[float, float]] = []
    lock = threading.Lock()

    def fake_track(video: str, ranges: Any, **kwargs: Any) -> dict[str, Any]:
        with lock:
            calls.append((float(ranges[0][0]), float(ranges[0][1])))
        a = float(ranges[0][0])
        return {"v": 1, "fps": kwargs["fps"], "w": 64, "h": 36,
                "pts": [[round(a + k / 10.0, 4), a] for k in range(3)]}

    monkeypatch.setattr(headtrack, "track", fake_track)
    xml = str(rvm["tmp"] / "cam.xml")
    data = headtrack.load_or_track(xml, rvm["video"], [(0.0, 1.0), (2.0, 3.0), (4.0, 5.0)],
                                   emit=lambda *a, **k: None, fps=10, cam=1)
    assert sorted(calls) == [(0.0, 1.0), (2.0, 3.0), (4.0, 5.0)], calls
    assert [p[1] for p in data["pts"]] == [0.0] * 3 + [2.0] * 3 + [4.0] * 3, data["pts"]
    assert [p[0] for p in data["pts"]] == [0.0, 0.1, 0.2, 2.0, 2.1, 2.2, 4.0, 4.1, 4.2]
    assert os.path.isfile(headtrack.head_cache_path(xml, 1))


def test_отмена_не_оставляет_полуфайла(rvm: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Настоящий `alpha_for_video` при «Стопе» удаляет временный файл и не кладёт итоговую маску.

    Энкодер заглушен: его временный файл создаётся при старте, как у настоящего ffmpeg. Декодер
    отдаёт один полный кадр — пачка есть, и проверка «Стопа» срабатывает до работы с кадрами.
    """
    stub_torch = types.ModuleType("torch")
    stub_torch.inference_mode = contextlib.nullcontext      # type: ignore[attr-defined]
    stub_torch.float16 = object()                           # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "torch", stub_torch)
    monkeypatch.setattr(roto, "_load", lambda force_device=None: (object(), "cpu", None))

    class _Dec:
        def __init__(self) -> None:
            self.stdout: Any = io.BytesIO(bytes(_FRAME_BYTES))

        def poll(self) -> int:
            return 0

        def kill(self) -> None:
            pass

        def wait(self, timeout: Any = None) -> int:
            return 0

    class _Enc:
        def __init__(self, path: str) -> None:
            self.stdin: Any = io.BytesIO()
            self.returncode = 0
            Path(path).write_bytes("частичная маска".encode("utf-8"))  # как у ffmpeg, начавшего писать

        def poll(self) -> int:
            return 0

        def kill(self) -> None:
            pass

        def wait(self, timeout: Any = None) -> int:
            return 0

    def fake_popen(cmd: list[str], **_kwargs: Any) -> Any:
        return _Enc(cmd[-1]) if "pipe:0" in cmd else _Dec()

    monkeypatch.setattr(roto.subprocess, "Popen", fake_popen)
    out = str(rvm["tmp"] / "roto_x.mp4")
    with pytest.raises(Cancelled):
        roto.alpha_for_video(rvm["video"], out, emit=lambda *a, **k: None, cancel=lambda: True)
    assert not os.path.exists(out), "итоговая маска появилась при отмене"
    assert not os.path.exists(out[:-4] + ".part.mp4"), "полуфайл остался на диске"


def test_выгрузка_после_участка_не_в_сервисе(monkeypatch: pytest.MonkeyPatch, rvm: dict[str, Any]) -> None:
    """`track(release=False)` не выгружает модель; по умолчанию (`release=True`) выгружает."""
    stub_torch = types.ModuleType("torch")
    stub_torch.inference_mode = contextlib.nullcontext      # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "torch", stub_torch)
    loads: list[Any] = []
    releases: list[Any] = []

    def fake_load(force_device: Any = None) -> tuple[Any, str, Any]:
        loads.append(force_device)
        return object(), "cpu", None

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("тест: ffmpeg не запущен")

    monkeypatch.setattr(roto, "_load", fake_load)
    monkeypatch.setattr(roto, "release", lambda emit=None: releases.append(1) or True)
    monkeypatch.setattr(headtrack.subprocess, "Popen", boom)
    with pytest.raises(OSError):
        headtrack.track(rvm["video"], [(0.0, 1.0)], release=False, device="cpu")
    assert releases == [], "модель выгружена, хотя сервис делит её между вызовами"
    assert loads == ["cpu"], "устройство не дошло до загрузки весов"
    with pytest.raises(OSError):
        headtrack.track(rvm["video"], [(0.0, 1.0)])
    assert releases == [1], "по умолчанию модель должна выгружаться"


def test_веса_читаются_один_раз_на_два_потока(monkeypatch: pytest.MonkeyPatch) -> None:
    """Два вызова разом (сервис гоняет куски параллельно) читают веса RVM один раз.

    Мутация: убрать `_LOAD_LOCK` — оба потока увидят пустой `_MODEL` и прочитают веса дважды.
    """
    reads: list[int] = []

    class _Model:
        def to(self, *_args: Any) -> _Model:
            return self

        def eval(self) -> _Model:
            return self

    def hub_load(*_args: Any, **_kwargs: Any) -> _Model:
        reads.append(1)
        time.sleep(0.2)                       # второй поток успевает прийти, пока первый читает
        return _Model()

    stub_torch = types.ModuleType("torch")
    stub_torch.hub = types.SimpleNamespace(load=hub_load)     # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "torch", stub_torch)
    monkeypatch.setattr(roto, "_MODEL", None)
    monkeypatch.setattr(roto, "autocast_dtype", lambda dev: None)
    monkeypatch.setattr(roto, "_pick_device", lambda force=None: "cpu")
    threads = [threading.Thread(target=roto._load) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert len(reads) == 1, "веса RVM прочитаны %d раз вместо одного" % len(reads)


# -- повтор куска после нехватки видеопамяти (хвост SV2) ------------------------------------

_OOM = "OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB"


def _oom_first_call(calls: dict[float, int], oom_starts: frozenset[float] | None = None) -> Any:
    """Подмена сервисного вызова маски: на ПЕРВЫЙ заход куска отвечает нехваткой памяти.

    `oom_starts` — куски, которые падают с OOM всегда (вторая нехватка); по умолчанию падают
    только первые заходы. Ответ — тот же, что у клиентской обёртки `rvm_mask` при отказе сервиса.
    """
    def fake(video: str, out: str, *, start: float, **_kwargs: Any) -> tuple[str, float]:
        calls[start] = calls.get(start, 0) + 1
        always = oom_starts is not None and start in oom_starts
        if always or calls[start] == 1:
            raise RuntimeError(_OOM)
        Path(out).write_bytes(b"mask")
        return out, 1.0

    return fake


def test_кусок_после_oom_повторяется_и_считается(rvm: dict[str, Any],
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервис ответил нехваткой памяти на первый заход куска — второй заход посчитал его: failures пуст.

    Мутация: убрать ветку повтора в `fan_out_service` — кусок уйдёт в `failures`, тест упадёт.
    """
    calls: dict[float, int] = {}
    monkeypatch.setattr(model_service, "rvm_mask", _oom_first_call(calls))
    failures: list[dict[str, Any]] = []
    res = roto.alpha_for_ranges(rvm["video"], [(0.0, 1.0), (2.0, 3.0)],
                                str(rvm["tmp"] / "out"), cache_dir=str(rvm["tmp"] / "cache"),
                                failures=failures, emit=lambda *a, **k: None)
    assert calls == {0.0: 2, 2.0: 2}, calls          # каждый кусок — два захода, не больше
    assert failures == [], failures
    assert [r["start"] for r in res] == [0.0, 2.0], res


def test_вторая_нехватка_уходит_в_failures(rvm: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Повтор один раз: кусок, упавший с OOM и на повторе, — в `failures`, остальные посчитаны."""
    calls: dict[float, int] = {}
    monkeypatch.setattr(model_service, "rvm_mask", _oom_first_call(calls, oom_starts=frozenset({0.0})))
    failures: list[dict[str, Any]] = []
    res = roto.alpha_for_ranges(rvm["video"], [(0.0, 1.0), (2.0, 3.0)],
                                str(rvm["tmp"] / "out"), cache_dir=str(rvm["tmp"] / "cache"),
                                failures=failures, emit=lambda *a, **k: None)
    assert calls[0.0] == 2, "повтор должен быть один: заходов %d" % calls[0.0]
    assert [f["start"] for f in failures] == [0.0], failures
    # Пользователь видит тот же текст, что был у локального счёта: нехватка VRAM после повтора.
    assert failures[0]["error"] == "не хватает видеопамяти", failures
    assert [r["start"] for r in res] == [2.0], res


def test_трек_головы_повторяет_участок_после_oom(rvm: dict[str, Any],
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """Трек головы: участок, упавший с OOM, посчитан повтором; склейка `pts` — полная, без потерь."""
    calls: dict[float, int] = {}

    def fake_head(video: str, ranges: Any, fps: int, device: Any, job: str,
                  heads: bool = False) -> dict[str, Any]:
        a = float(ranges[0][0])
        calls[a] = calls.get(a, 0) + 1
        if calls[a] == 1 and a == 2.0:
            raise RuntimeError(_OOM)
        return {"v": 1, "fps": fps, "w": 64, "h": 36, "pts": [[a, a]]}

    monkeypatch.setattr(model_service, "rvm_head", fake_head)
    data = headtrack.load_or_track(str(rvm["tmp"] / "cam.xml"), rvm["video"],
                                   [(0.0, 1.0), (2.0, 3.0)], emit=lambda *a, **k: None, fps=10, cam=1)
    assert calls == {0.0: 1, 2.0: 2}, calls
    assert [p[0] for p in data["pts"]] == [0.0, 2.0], data["pts"]
