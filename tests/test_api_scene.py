# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""/api/scene: план сцены по тем же полям, что фоновая сборка, только
без .jsx и рото-масок — быстрый вызов для фронта/предпросмотра."""
import io
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("REELSI_NO_BROWSER", "1")

import api  # noqa: E402


@pytest.fixture
def client():
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(api.bp)
    app.config["TESTING"] = True
    return app.test_client()


def test_api_scene_returns_plan(client):
    """План приходит целиком: метрики, камеры, субтитры, служебного _ae нет."""
    xml = os.path.join(HERE, "fixtures", "timeline_nosubs.xml")
    r = client.post("/api/scene", json={"xml": xml}, headers={"Host": "127.0.0.1:5001"})
    assert r.status_code == 200
    body = r.get_json()
    assert body.get("ok") is True
    plan = body["plan"]
    assert plan["fps"] == 60 and plan["w"] == 1080 and plan["h"] == 1920
    assert len(plan["cams"]) == 2 and all("clips" in c for c in plan["cams"])
    assert "_ae" not in plan and isinstance(plan["inserts"], list)


def test_api_scene_missing_file(client):
    """Пути нет — ошибка в формате остальных роутов (а не 500-HTML)."""
    r = client.post("/api/scene", json={"xml": "C:/нет-такого.xml"},
                    headers={"Host": "127.0.0.1:5001"})
    assert r.status_code == 200
    body = r.get_json()
    assert body.get("error") and body.get("err") == "file_not_found"


# --- Превью с флагом не ждёт фон, черновик (без флага) ждёт (OQ, правка после приёмки) ---

_H = {"Host": "127.0.0.1:5001"}
_XML = os.path.join(HERE, "fixtures", "timeline_nosubs.xml")


def _png_bytes():
    """PNG с непрозрачным квадратом и пустыми полями — как после rembg (обрезка не пустая)."""
    im = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    for x in range(2, 6):
        for y in range(2, 6):
            im.putpixel((x, y), (255, 0, 0, 255))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def bg(tmp_path, monkeypatch):
    """Сервис моделей подменён: ответ блокируется на событии gate (сервис «стоит в очереди»).
    AI-конфиг во временной папке; очередь фона — свежая на тест."""
    from core import insertlib, model_service
    from core.aicut import config as aicut_config
    cfg = tmp_path / "ai_config.json"
    cfg.write_text(json.dumps({"active": "Тест", "profiles": {
        "Тест": {"provider": "lmstudio", "base_url": "http://localhost:1/v1",
                 "api_key": "", "model": "m"}}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(aicut_config, "AI_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(aicut_config, "_seed_ai_config", lambda: None)
    gate = threading.Event()

    def service(img, model):
        gate.wait(10)
        return {"png": _png_bytes(), "gpu": False, "note": ""}

    monkeypatch.setattr(model_service, "remove_bg", service)
    monkeypatch.setattr(insertlib, "_NOBG_BUSY", {})
    monkeypatch.setattr(insertlib, "_NOBG_FAILED", {})
    yield SimpleNamespace(gate=gate, tmp=tmp_path)
    gate.set()
    t0 = time.time()
    while insertlib._NOBG_BUSY and time.time() - t0 < 10:
        time.sleep(0.01)


def _scene_body(pic, **extra):
    """Тело /api/scene с одной фото-вставкой «без фона»; extra (напр. preview) — как пришло."""
    body = {"xml": _XML, "inserts": [{"type": "photo", "style": "cam2", "media": pic,
                                      "start_s": 2.0, "dur_s": 2.0, "nobg": True}]}
    body.update(extra)
    return body


def _photo(path):
    path.write_bytes(_png_bytes())
    return str(path)


def test_scene_preview_flag_returns_at_once_with_source_and_pending(client, bg):
    """Тело с preview=true: ответ приходит, пока фон снимается; вставка — исходник, nobg_pending."""
    pic = _photo(bg.tmp / "pv_flag.png")
    out = {}
    th = threading.Thread(target=lambda: out.setdefault(
        "r", client.post("/api/scene", json=_scene_body(pic, preview=True), headers=_H)))
    th.start()
    th.join(20)
    assert not th.is_alive(), "превью с флагом preview=true ждал снятия фона"
    ins = out["r"].get_json()["plan"]["inserts"][0]
    assert ins["media"] == pic
    assert ins.get("nobg_pending") is True
    assert "nobg" not in ins
    bg.gate.set()


def test_scene_without_preview_flag_waits_for_background(client, bg):
    """Тело без preview (черновик, сборка): ждёт кэш; после отпускания — путь кэша, без пометки."""
    pic = _photo(bg.tmp / "pv_wait.png")
    out = {}
    th = threading.Thread(target=lambda: out.setdefault(
        "r", client.post("/api/scene", json=_scene_body(pic), headers=_H)))
    th.start()
    th.join(1.0)
    assert th.is_alive(), "план без флага preview не дождался снятия фона (вернулся сразу)"
    bg.gate.set()
    th.join(20)
    assert not th.is_alive()
    ins = out["r"].get_json()["plan"]["inserts"][0]
    assert ins["media"] == pic + ".nobg.png"
    assert ins.get("nobg") is True
    assert "nobg_pending" not in ins