# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Снятие фона в фоне: превью плана сцены не ждёт сервис моделей.

Сервис моделей подменяется: его ответ блокируется на событии (gate), так что «сервис стоит»
воспроизводится точно. Конфиг — во временном каталоге, личный ai_config.json не трогаем.

Запуск: python -m pytest tests/test_insertlib_nobg_bg.py -q
"""
import io
import json
import os
import sys
import threading
import time

import pytest
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from core import insertlib, model_service  # noqa: E402
from core.aicut import config as aicut_config  # noqa: E402
from core.xml2ae import build as xml_build  # noqa: E402

_COLOR = (255, 0, 0)


def _rgba_png(rgb=_COLOR, size=8):
    """PNG с непрозрачным квадратом в центре и пустыми полями — как после rembg."""
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    for x in range(2, 6):
        for y in range(2, 6):
            im.putpixel((x, y), tuple(rgb) + (255,))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _photo(path, rgb=(200, 200, 200)):
    path.write_bytes(_rgba_png(rgb))
    return str(path)


def _wait_idle(timeout=10.0):
    """Фоновая очередь опустела (нет ни поставленных, ни работающих задач)."""
    t0 = time.time()
    while insertlib._NOBG_BUSY:
        if time.time() - t0 > timeout:
            raise AssertionError("фоновое снятие фона не закончилось за %s с" % timeout)
        time.sleep(0.01)


class _Service:
    """Подмена сервиса моделей: считает вызовы, блокируется на gate, может упасть."""

    def __init__(self):
        self.gate = threading.Event()        # не выставлен — сервис «стоит в очереди»
        self.calls = 0
        self.fail_first = 0                  # сколько первых вызовов ответить отказом

    def __call__(self, img, model):
        self.calls += 1
        self.gate.wait(10)
        if self.calls <= self.fail_first:
            raise model_service.ServiceUnavailable("тест: сервис моделей не ответил")
        return {"png": _rgba_png(_COLOR), "gpu": False, "note": ""}


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "ai_config.json"
    cfg.write_text(json.dumps({"active": "Тест", "profiles": {
        "Тест": {"provider": "lmstudio", "base_url": "http://localhost:1/v1",
                 "api_key": "", "model": "m"}}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(aicut_config, "AI_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(aicut_config, "_seed_ai_config", lambda: None)
    svc = _Service()
    monkeypatch.setattr(model_service, "remove_bg", svc)
    # Состояние очереди — свежее на каждый тест; фоновый поток (один на процесс) общий.
    monkeypatch.setattr(insertlib, "_NOBG_BUSY", {})
    monkeypatch.setattr(insertlib, "_NOBG_FAILED", {})
    yield svc
    svc.gate.set()          # освободить фон, если тест оставил его на gate
    _wait_idle()


def test_wait_false_without_cache_returns_source_at_once(env, tmp_path):
    """Превью: кэша нет — исходный путь сразу, даже когда сервис стоит (gate не выставлен)."""
    pic = _photo(tmp_path / "pic.png")
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("r", insertlib.nobg_request(pic, wait=False)))
    th.start()
    th.join(5)
    assert not th.is_alive(), "nobg_request(wait=False) ждал сервис"
    assert out["r"] == (pic, True)

    env.gate.set()
    _wait_idle()
    dst = pic + ".nobg.png"
    assert insertlib.nobg_request(pic, wait=False) == (dst, False)
    assert os.path.isfile(dst)


def test_two_calls_enqueue_one_task(env, tmp_path):
    """Тот же путь, пока он в очереди или в работе, — вторую задачу не ставим."""
    pic = _photo(tmp_path / "twice.png")
    assert insertlib.nobg_request(pic, wait=False) == (pic, True)
    assert insertlib.nobg_request(pic, wait=False) == (pic, True)
    env.gate.set()
    _wait_idle()
    assert env.calls == 1


def test_fresh_cache_is_returned_without_service(env, tmp_path):
    """Кэш есть и новее исходника — отдаём его, сервис не спрашиваем."""
    pic = _photo(tmp_path / "ready.png")
    env.gate.set()
    insertlib.nobg_request(pic)                           # синхронно: кэш записан
    assert env.calls == 1
    assert insertlib.nobg_request(pic, wait=False) == (pic + ".nobg.png", False)
    assert env.calls == 1


def test_failure_is_not_requeued_until_source_changes(env, tmp_path):
    """Сбой запоминается по пути и mtime исходника: повторно — только после правки файла."""
    env.fail_first = 1
    env.gate.set()
    pic = _photo(tmp_path / "bad.png")
    mt = os.path.getmtime(pic)
    assert insertlib.nobg_request(pic, wait=False) == (pic, True)
    _wait_idle()
    assert env.calls == 1
    assert not os.path.isfile(pic + ".nobg.png")

    # Тот же исходник — не ставим снова (иначе превью опрашивало бы его вечно).
    assert insertlib.nobg_request(pic, wait=False) == (pic, False)
    _wait_idle()
    assert env.calls == 1

    # Исходник изменился — снова в очередь, и сервис теперь отвечает.
    os.utime(pic, (mt + 10, mt + 10))
    assert insertlib.nobg_request(pic, wait=False) == (pic, True)
    _wait_idle()
    assert env.calls == 2
    assert os.path.isfile(pic + ".nobg.png")


def test_failure_does_not_stop_the_worker(env, tmp_path):
    """Сбой одного файла не роняет фоновый поток: следующий файл снимается как обычно."""
    env.fail_first = 1
    env.gate.set()
    bad = _photo(tmp_path / "first.png")
    good = _photo(tmp_path / "second.png", rgb=(10, 10, 10))
    insertlib.nobg_request(bad, wait=False)
    _wait_idle()
    assert insertlib.nobg_request(good, wait=False) == (good, True)
    _wait_idle()
    assert os.path.isfile(good + ".nobg.png")
    assert insertlib._NOBG_THREAD is not None and insertlib._NOBG_THREAD.is_alive()


def test_wait_true_joins_the_background_job(env, tmp_path):
    """Сборка (wait=True) при задаче в фоне ждёт её, а вторую копию у сервиса не заказывает."""
    pic = _photo(tmp_path / "shared.png")
    assert insertlib.nobg_request(pic, wait=False) == (pic, True)
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("r", insertlib.nobg_request(pic)))
    th.start()
    th.join(0.3)
    assert th.is_alive(), "сборка не дождалась фоновой задачи"
    env.gate.set()
    th.join(10)
    assert out["r"] == (pic + ".nobg.png", False)
    assert env.calls == 1


def test_wait_true_builds_synchronously_when_idle(env, tmp_path):
    """Без фоновой задачи сборка снимает фон здесь же, как и раньше."""
    env.gate.set()
    pic = _photo(tmp_path / "sync.png")
    assert insertlib.nobg_request(pic) == (pic + ".nobg.png", False)
    assert env.calls == 1


def test_non_photo_is_not_queued(env, tmp_path):
    """Видео и уже вырезанные файлы фон не снимают — путь как был, в очередь не идём."""
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"0" * 16)
    assert insertlib.nobg_request(str(vid), wait=False) == (str(vid), False)
    cut = _photo(tmp_path / "x.png.nobg.png")
    assert insertlib.nobg_request(cut, wait=False) == (cut, False)
    assert env.calls == 0


# --- План сцены: preview=True не ждёт фон, preview=False ждёт как раньше --------------

_XML = os.path.join(HERE, "fixtures", "timeline_nosubs.xml")


def _plan(pic, preview):
    return xml_build.scene_plan(_XML, disclaimer="", intro_riser=False,
                                inserts=[{"type": "photo", "style": "cam2", "media": pic,
                                          "start_s": 2.0, "dur_s": 2.0, "nobg": True}],
                                emit=lambda *a, **k: None, preview=preview)


def test_plan_preview_does_not_wait_for_background(env, tmp_path):
    """preview=True: план приходит, пока фон снимается; вставка идёт с исходником и помечена."""
    pic = _photo(tmp_path / "plan_pv.png")
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("p", _plan(pic, True)))
    th.start()
    th.join(20)
    assert not th.is_alive(), "план превью ждал снятия фона"
    ins = out["p"]["inserts"][0]
    assert ins["media"] == pic
    assert ins.get("nobg_pending") is True
    assert "nobg" not in ins
    env.gate.set()
    _wait_idle()


def test_plan_build_waits_for_background(env, tmp_path):
    """preview=False (сборка): план ждёт кэш и отдаёт путь кэша без пометки."""
    pic = _photo(tmp_path / "plan_build.png")
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("p", _plan(pic, False)))
    th.start()
    th.join(1.0)
    assert th.is_alive(), "сборка не дождалась фона"
    env.gate.set()
    th.join(20)
    ins = out["p"]["inserts"][0]
    assert ins["media"] == pic + ".nobg.png"
    assert ins.get("nobg") is True
    assert "nobg_pending" not in ins
