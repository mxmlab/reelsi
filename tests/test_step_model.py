# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Модель шага выбирается из списка подключения: профиль заводится сам.

Раньше шаг указывал на готовый профиль, а профиль надо было завести отдельно. Теперь
в настройках шага пара «подключение + модель из списка провайдера»; действие
`set_step_model` находит профиль с той же парой или создаёт его и привязывает шаг.

Что стережём:
- `set_step_model`: переиспользование существующего профиля, новое имя по модели,
  коллизия имён « (<подключение>)» и « 2», чужой профиль не меняется, отказы;
- `/api/ai_config` отдаёт `step_models` для всех шагов (старый формат — `connection: null`);
- `/api/ai_models` с `connection` отдаёт `audio_in` и `reasoning` в `caps`;
- `.gitignore`: оба имени бэкапа (`ai_config.json.bak-connections` и тестового
  `ai_config.test.json.bak-connections`) игнорируются;
- статический UI: у каждого шага есть `data-conn` и `data-model`, `data-prof` не осталось.

Сеть не трогаем: urllib подменён, каталог моделей подставлен, конфиг — во временном
каталоге (AI_CONFIG_PATH). Запуск: py -3.10 -m pytest tests/test_step_model.py -q
"""
import io
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("REELSI_NO_BROWSER", "1")

import api  # noqa: E402
from core import aicut  # noqa: E402
from core.aicut import config as C  # noqa: E402
from core.aicut import config_actions as A  # noqa: E402
from core.umsg import ReelsiError  # noqa: E402

H = {"Host": "127.0.0.1:5001"}
OR_URL = "https://openrouter.ai/api/v1"
KEY_A = "xxxxxxxxxxxxxxxx1111"
STEPS = ("cut", "cut_audio", "yellow", "inserts", "intro", "podcast")


@pytest.fixture
def cfg_path(tmp_path, monkeypatch):
    """Конфиг во временном каталоге: боевой ai_config.json не читаем и не пишем."""
    p = tmp_path / "ai_config.json"
    monkeypatch.setattr(C, "AI_CONFIG_PATH", str(p))
    return p


def _write(path, cfg):
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


def _base():
    """Два подключения; один профиль OpenRouter с моделью m1, активный."""
    return {
        "active": "P",
        "connections": {
            "OR": {"provider": "openrouter", "base_url": OR_URL, "api_key": KEY_A},
            "LM": {"provider": "lmstudio", "base_url": "http://localhost:1234/v1", "api_key": ""},
        },
        "profiles": {"P": {"connection": "OR", "model": "m1"}},
        "step_profiles": {},
    }


def _step(cfg, step, connection, model):
    A.set_step_model(cfg, {"step": step, "connection": connection, "model": model})


@pytest.fixture
def client(cfg_path):
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(api.bp)
    app.config["TESTING"] = True
    return app.test_client()


# ---- set_step_model -----------------------------------------------------------

def test_existing_profile_with_same_connection_and_model_is_reused():
    cfg = _base()
    before = len(cfg["profiles"])
    _step(cfg, "cut", "OR", "m1")
    assert cfg["step_profiles"]["cut"] == "P"
    assert len(cfg["profiles"]) == before, "новый профиль завели вместо переиспользования"


def test_new_model_creates_profile_named_after_model_id():
    cfg = _base()
    _step(cfg, "cut", "OR", "google/gemini-3.8-flash")
    name = cfg["step_profiles"]["cut"]
    assert name == "gemini-3.8-flash", name
    assert cfg["profiles"][name] == {"connection": "OR", "model": "google/gemini-3.8-flash"}


def test_name_collision_adds_connection_then_number():
    cfg = _base()
    cfg["profiles"]["gemini-3.8-flash"] = {"connection": "LM", "model": "other"}
    _step(cfg, "cut", "OR", "google/gemini-3.8-flash")
    assert cfg["step_profiles"]["cut"] == "gemini-3.8-flash (OR)"
    # следующий такой же выбор того же подключения — уже существующий профиль, а не «2»
    _step(cfg, "yellow", "OR", "google/gemini-3.8-flash")
    assert cfg["step_profiles"]["yellow"] == "gemini-3.8-flash (OR)"
    # занято и «(OR)» — тогда « 2» к нему
    cfg["profiles"]["gemini-3.8-flash (OR)"]["model"] = "changed"
    _step(cfg, "intro", "OR", "google/gemini-3.8-flash")
    assert cfg["step_profiles"]["intro"] == "gemini-3.8-flash (OR) 2"


def test_other_profile_used_by_another_step_is_not_changed():
    cfg = _base()
    cfg["profiles"]["Shared"] = {"connection": "LM", "model": "qwen"}
    cfg["step_profiles"] = {"yellow": "Shared"}
    snap = json.dumps(cfg["profiles"]["Shared"], sort_keys=True)
    _step(cfg, "cut", "OR", "m9")
    assert cfg["step_profiles"]["yellow"] == "Shared", "чужой шаг переехал"
    assert json.dumps(cfg["profiles"]["Shared"], sort_keys=True) == snap, "чужой профиль изменён"


def test_profile_for_same_model_but_other_connection_is_not_reused():
    cfg = _base()
    cfg["profiles"]["Local"] = {"connection": "LM", "model": "m1"}
    _step(cfg, "cut", "OR", "m1")
    assert cfg["step_profiles"]["cut"] == "P", "взяли профиль чужого подключения"
    assert cfg["profiles"]["Local"] == {"connection": "LM", "model": "m1"}


@pytest.mark.parametrize("kwargs,code", [
    ({"step": "nope", "connection": "OR", "model": "m1"}, "unknown_step"),
    ({"step": "cut", "connection": "нет", "model": "m1"}, "no_connection"),
    ({"step": "cut", "connection": "", "model": "m1"}, "no_connection"),
    ({"step": "cut", "connection": "OR", "model": "   "}, "empty_model"),
])
def test_refusals(kwargs, code):
    cfg = _base()
    before = json.dumps(cfg, sort_keys=True)
    with pytest.raises(ReelsiError) as ei:
        A.set_step_model(cfg, kwargs)
    assert ei.value.umsg is not None and ei.value.umsg.code == code, ei.value
    assert json.dumps(cfg, sort_keys=True) == before, "при отказе конфиг тронут"


# ---- /api/ai_config ------------------------------------------------------------

def test_ai_config_returns_step_models_for_every_step(client, cfg_path):
    _write(cfg_path, _base())
    d = client.get("/api/ai_config", headers=H).get_json()
    sm = d["step_models"]
    assert set(sm) == set(STEPS), sm
    assert sm["cut"] == {"connection": "OR", "model": "m1"}


def test_action_answer_carries_step_models(client, cfg_path):
    _write(cfg_path, _base())
    d = client.post("/api/ai_config", headers=H, json={
        "action": "set_step_model", "step": "intro", "connection": "OR",
        "model": "google/gemini-3.8-flash"}).get_json()
    assert d.get("ok") is True, d
    assert d["step_models"]["intro"] == {"connection": "OR", "model": "google/gemini-3.8-flash"}
    assert d["step_profiles"]["intro"] == "gemini-3.8-flash"


def test_step_model_without_profile_gives_null_connection(monkeypatch):
    """Старый формат: профиль без подключения — connection = null, модель как есть."""
    cfg = _base()
    cfg["profiles"]["Old"] = {"provider": "openrouter", "base_url": OR_URL,
                              "api_key": KEY_A, "model": "legacy-model"}
    monkeypatch.setattr(aicut, "step_profile", lambda step: "Old" if step == "yellow" else None)
    sm = api.ai._step_models(cfg)
    assert sm["yellow"] == {"connection": None, "model": "legacy-model"}
    assert sm["cut"] == {"connection": None, "model": ""}


# ---- /api/ai_models: caps -----------------------------------------------------

def _patch_catalog(monkeypatch, caps_by_model):
    from core.aicut import catalog

    def fake_caps(provider, model, emit=None):
        return dict(caps_by_model.get(model, {}))
    monkeypatch.setattr(catalog, "ensure_catalog", lambda emit=None, force=False: {})
    monkeypatch.setattr(catalog, "caps", fake_caps)


def _capture_urlopen(monkeypatch, ids):
    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/models") and "/images/" not in url and "/videos/" not in url:
            return Resp(json.dumps({"data": [{"id": i} for i in ids]}).encode("utf-8"))
        raise urllib.error.HTTPError(url, 404, "no catalog", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", fake)


def test_ai_models_with_connection_returns_audio_in_and_reasoning(client, cfg_path, monkeypatch):
    _write(cfg_path, _base())
    _capture_urlopen(monkeypatch, ["m1", "listen"])
    _patch_catalog(monkeypatch, {
        "listen": {"audio_in": True, "reasoning": True, "ctx_limit": 1000,
                   "out_limit": 100, "cost": {"input": 1.0, "output": 2.0}, "default": None},
        "m1": {"audio_in": False, "reasoning": False},
    })
    d = client.post("/api/ai_models", headers=H, json={"connection": "OR"}).get_json()
    assert d.get("ok") is True, d
    assert d["caps"]["listen"]["audio_in"] is True
    assert d["caps"]["listen"]["reasoning"] is True
    assert d["caps"]["m1"]["audio_in"] is False
    assert d["caps"]["m1"]["reasoning"] is False
    # формат остальных полей не менялся
    assert {"ctx_limit", "out_limit", "cost", "default"} <= set(d["caps"]["listen"])


# ---- .gitignore ---------------------------------------------------------------

def test_gitignore_hides_both_backup_names():
    names = ["ai_config.json.bak-connections", "ai_config.test.json.bak-connections"]
    r = subprocess.run(["git", "check-ignore"] + names, cwd=ROOT,
                       capture_output=True, text=True)
    if r.returncode == 128:
        pytest.skip("не git-репозиторий")
    ignored = {x.strip() for x in r.stdout.splitlines() if x.strip()}
    assert set(names) <= ignored, "бэкап с ключами не игнорируется: %r" % (set(names) - ignored,)


# ---- статический UI ------------------------------------------------------------

def test_every_step_has_connection_and_model_controls_and_no_data_prof():
    html = (pathlib.Path(ROOT) / "templates" / "index.html").read_text(encoding="utf-8")
    for step in STEPS:
        assert html.count(f'data-conn="{step}"') == 1, step
        assert html.count(f'data-model="{step}"') == 1, step
        assert f'id="dl_model_{step}"' in html, step
    assert "data-prof=" not in html, "остался старый селект профиля шага"


def test_old_step_profile_js_is_gone():
    js = (pathlib.Path(ROOT) / "static" / "app" / "10-settings.js").read_text(encoding="utf-8")
    assert "setStepProfile" not in js and "fillStepProfiles" not in js
    assert js.count("function stepModelRow(") == 1


# ---- quick: шаговый выбор модели не ждёт каталог и картинки/видео ----------------

def _record_urlopen(monkeypatch):
    """Перехват urllib: запоминаем все URL, /models отдаёт одну модель, остальное 404."""
    seen = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        seen.append(url)
        if url.endswith("/models") and "/images/" not in url and "/videos/" not in url:
            return Resp(json.dumps({"data": [{"id": "m1"}]}).encode("utf-8"))
        raise urllib.error.HTTPError(url, 404, "no catalog", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return seen


def _record_ensure(monkeypatch):
    """Подмена ensure_catalog: запоминаем значение force при каждом вызове."""
    from core.aicut import catalog
    calls = []

    def fake_ensure(emit=None, force=False):
        calls.append(force)
        return {}
    monkeypatch.setattr(catalog, "ensure_catalog", fake_ensure)
    monkeypatch.setattr(catalog, "caps", lambda p, m, emit=None: {})
    return calls


def test_quick_skips_forced_refresh_and_image_video_catalogs(client, cfg_path, monkeypatch):
    _write(cfg_path, _base())
    seen = _record_urlopen(monkeypatch)
    calls = _record_ensure(monkeypatch)
    d = client.post("/api/ai_models", headers=H,
                    json={"connection": "OR", "quick": True}).get_json()
    assert d.get("ok") is True, d
    assert d["models"] == ["m1"]
    assert calls == [False], "quick обновил каталог принудительно: force=%r" % (calls,)
    assert not [u for u in seen if "/images/models" in u or "/videos/models" in u], seen


def test_without_quick_still_forces_refresh_and_asks_image_video(client, cfg_path, monkeypatch):
    """Контроль: без quick — как раньше (кнопка «Обновить список»)."""
    _write(cfg_path, _base())
    seen = _record_urlopen(monkeypatch)
    calls = _record_ensure(monkeypatch)
    d = client.post("/api/ai_models", headers=H, json={"connection": "OR"}).get_json()
    assert d.get("ok") is True, d
    assert calls == [True]
    assert any("/images/models" in u for u in seen), seen
    assert any("/videos/models" in u for u in seen), seen
