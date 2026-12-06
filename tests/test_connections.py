# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Подключения: ключ провайдера вводится один раз, профиль ссылается на подключение.

Раньше профиль = провайдер + адрес + ключ + модель, и у каждой модели OpenRouter была
своя копия одного ключа. Теперь:

    ai_config.connections["<имя>"] = {provider, base_url, api_key, headers?}
    ai_config.profiles["<имя>"]    = {connection, model, concurrency?, reasoning?}

Что стережём здесь:
- миграция старого конфига: группы по (провайдер, адрес, ключ, заголовки), бэкап один раз,
  повторный прогон — ничего не меняет;
- `_profile_dict`: ключ, адрес и заголовки — от подключения, модель — от профиля; висячая
  ссылка — отказ `no_connection`, а не тихо чужой адрес;
- действия `save_connection` / `delete_connection` / `save_profile` с подключением;
- маска: ключа нет ни в одном ответе, `/api/ai_models` и `/api/ai_test` с `connection`
  берут ключ и адрес из СОХРАНЁННОГО подключения, а не из тела запроса.

Сеть не трогаем: urllib подменён, конфиг — во временном каталоге (AI_CONFIG_PATH).

Запуск: py -3.10 -m pytest tests/test_connections.py -q
"""
import io
import json
import pathlib
import os
import sys
import urllib.error
import urllib.request

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("REELSI_NO_BROWSER", "1")

import api  # noqa: E402
from core.aicut import config as C  # noqa: E402
from core.aicut import config_actions as A  # noqa: E402
from core.umsg import ReelsiError  # noqa: E402

H = {"Host": "127.0.0.1:5001"}
OR_URL = "https://openrouter.ai/api/v1"
# Ключи — подставные, ровный ряд символов: в эталоны и отчёты не попадают.
KEY_A = "xxxxxxxxxxxxxxxx1111"
KEY_B = "xxxxxxxxxxxxxxxx2222"
MASK_A = "•••1111"


@pytest.fixture
def cfg_path(tmp_path, monkeypatch):
    """Конфиг во временном каталоге: боевой ai_config.json не читаем и не пишем."""
    p = tmp_path / "ai_config.json"
    monkeypatch.setattr(C, "AI_CONFIG_PATH", str(p))
    return p


def _write(path, cfg):
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _legacy():
    """Старый конфиг: три профиля OpenRouter (два ключа) и LM Studio без ключа."""
    return {"active": "A", "profiles": {
        "A": {"provider": "openrouter", "base_url": OR_URL, "api_key": KEY_A, "model": "m1"},
        "B": {"provider": "openrouter", "base_url": OR_URL + "/", "api_key": KEY_A, "model": "m2"},
        "C": {"provider": "openrouter", "base_url": OR_URL, "api_key": KEY_A, "model": "m3"},
        "D": {"provider": "openrouter", "base_url": OR_URL, "api_key": KEY_B, "model": "m4"},
        "L": {"provider": "lmstudio", "base_url": "http://localhost:1234/v1", "api_key": "",
              "model": "qwen"},
    }}


def _new_format():
    return {"active": "P", "connections": {
        "OR": {"provider": "openrouter", "base_url": OR_URL, "api_key": KEY_A,
               "headers": {"X-Test": "h"}},
        "LM": {"provider": "lmstudio", "base_url": "http://localhost:1234/v1", "api_key": ""},
    }, "profiles": {
        "P": {"connection": "OR", "model": "m1", "concurrency": 3, "reasoning": "low"},
        "Q": {"connection": "LM", "model": "qwen"},
    }}


# ---- миграция -----------------------------------------------------------------

def test_migrate_groups_profiles_by_provider_address_and_key():
    cfg = _legacy()
    assert C.migrate_connections(cfg) is True
    conns, profs = cfg["connections"], cfg["profiles"]
    assert len(conns) == 3, conns                       # OpenRouter×2 ключа + LM Studio
    assert profs["A"]["connection"] == profs["B"]["connection"] == profs["C"]["connection"]
    assert profs["D"]["connection"] != profs["A"]["connection"]
    assert conns[profs["A"]["connection"]]["api_key"] == KEY_A
    assert conns[profs["D"]["connection"]]["api_key"] == KEY_B
    assert "LM Studio" in conns, conns                  # название из PROVIDER_PRESETS без скобок
    for name in ("A", "B", "C", "D", "L"):
        assert not ({"provider", "base_url", "api_key", "headers"} & set(profs[name])), profs[name]
    assert profs["B"]["model"] == "m2"                  # модель осталась в профиле


def test_migrate_is_idempotent():
    cfg = _legacy()
    C.migrate_connections(cfg)
    snap = json.dumps(cfg, sort_keys=True, ensure_ascii=False)
    assert C.migrate_connections(cfg) is False
    assert json.dumps(cfg, sort_keys=True, ensure_ascii=False) == snap


def test_load_migrates_on_disk_and_backs_up_exactly_once(cfg_path):
    legacy = _legacy()
    _write(cfg_path, legacy)
    C.load_ai_config()
    bak = str(cfg_path) + ".bak-connections"
    assert os.path.exists(bak), "копия перед переносом не снята"
    assert _read(pathlib.Path(bak)) == legacy, "копия — не старый файл"
    on_disk = _read(cfg_path)
    assert "connections" in on_disk
    assert all("api_key" not in p for p in on_disk["profiles"].values())
    # второй раз: бэкап не перезаписывается, даже если старый формат вернулся
    other = _legacy()
    other["profiles"]["A"]["api_key"] = "xxxxxxxxxxxxxxxx9999"
    _write(cfg_path, other)
    C.load_ai_config()
    assert _read(pathlib.Path(bak)) == legacy, "копия перезаписана повторным переносом"


def test_migration_skipped_when_backup_fails(cfg_path, monkeypatch):
    """Копию не сняли — файл с ключами не трогаем: перенос только в памяти."""
    legacy = _legacy()
    _write(cfg_path, legacy)
    import shutil

    def boom(*a, **k):
        raise OSError("диск недоступен")
    monkeypatch.setattr(shutil, "copyfile", boom)
    cfg = C.load_ai_config()
    assert "connections" in cfg                         # в памяти перенесено
    assert _read(cfg_path) == legacy                    # на диске — старый файл, ключи на месте


# ---- _profile_dict и подключение ---------------------------------------------

def test_profile_dict_takes_key_address_headers_from_connection():
    cfg = _new_format()
    p = C._profile_dict("P", cfg["profiles"]["P"], cfg)
    assert p["provider"] == "openrouter"
    assert p["base_url"] == OR_URL
    assert p["api_key"] == KEY_A
    assert p["headers"] == {"X-Test": "h"}
    assert p["model"] == "m1"                           # модель — от профиля
    assert p["reasoning"] == "low" and p["concurrency"] == 3
    assert p["connection"] == "OR"


def test_profile_dict_old_format_unchanged():
    prof = {"provider": "openrouter", "base_url": OR_URL, "api_key": KEY_A, "model": "m9"}
    p = C._profile_dict("Old", prof, {})
    assert p == {"provider": "openrouter", "base_url": OR_URL, "api_key": KEY_A, "model": "m9",
                 "reasoning": "off", "name": "Old"}


def test_profile_dict_dangling_connection_is_refused():
    with pytest.raises(ReelsiError) as ei:
        C._profile_dict("P", {"connection": "нет-такого", "model": "m"}, {"connections": {}})
    assert ei.value.code == "no_connection"
    assert "нет-такого" in str(ei.value)


def test_resolve_profile_uses_connection(cfg_path):
    _write(cfg_path, _new_format())
    p = C.resolve_profile()
    assert p["api_key"] == KEY_A and p["base_url"] == OR_URL and p["model"] == "m1"


def test_masked_profile_carries_no_secrets(cfg_path):
    cfg = _new_format()
    masked = C.masked_profiles(cfg)["P"]
    assert masked == {"connection": "OR", "model": "m1", "concurrency": 3, "reasoning": "low",
                      "provider": "openrouter"}
    assert KEY_A not in json.dumps(C.masked_connections(cfg), ensure_ascii=False)


def test_step_locality_follows_connection(cfg_path):
    cfg = _new_format()
    cfg["step_profiles"] = {"cut": "Q"}                 # LM Studio через подключение — локально
    _write(cfg_path, cfg)
    assert C.step_is_local("cut") is True
    cfg["step_profiles"] = {"cut": "P"}                 # OpenRouter — в облако
    _write(cfg_path, cfg)
    assert C.step_is_local("cut") is False


# ---- действия -----------------------------------------------------------------

def test_save_connection_mask_keeps_saved_key():
    cfg = _new_format()
    # Форма шлёт заголовки всегда (headers_text), значение — маской: сохранённое вернётся
    A.save_connection(cfg, {"name": "OR", "old_name": "OR", "connection": {
        "provider": "openrouter", "base_url": OR_URL, "api_key": MASK_A,
        "headers_text": "X-Test: •••h"}})
    assert cfg["connections"]["OR"]["api_key"] == KEY_A
    assert cfg["connections"]["OR"]["headers"] == {"X-Test": "h"}   # заголовки не потеряны


def test_save_connection_mask_with_other_address_is_refused():
    cfg = _new_format()
    with pytest.raises(ReelsiError) as ei:
        A.save_connection(cfg, {"name": "OR", "old_name": "OR", "connection": {
            "provider": "openrouter", "base_url": "https://evil.example/v1", "api_key": MASK_A}})
    assert ei.value.code == "key_mask_address_changed"
    assert cfg["connections"]["OR"]["api_key"] == KEY_A


def test_save_connection_rename_moves_profiles():
    cfg = _new_format()
    A.save_connection(cfg, {"name": "OpenRouter main", "old_name": "OR", "connection": {
        "provider": "openrouter", "base_url": OR_URL, "api_key": MASK_A}})
    assert "OR" not in cfg["connections"] and "OpenRouter main" in cfg["connections"]
    assert cfg["profiles"]["P"]["connection"] == "OpenRouter main"
    assert cfg["profiles"]["Q"]["connection"] == "LM"
    assert cfg["connections"]["OpenRouter main"]["api_key"] == KEY_A


def test_save_connection_rename_onto_existing_is_refused():
    cfg = _new_format()
    with pytest.raises(ReelsiError) as ei:
        A.save_connection(cfg, {"name": "LM", "old_name": "OR", "connection": {
            "provider": "openrouter", "base_url": OR_URL, "api_key": KEY_B}})
    assert ei.value.code == "connection_exists"


def test_delete_connection_in_use_is_refused_with_list():
    cfg = _new_format()
    with pytest.raises(ReelsiError) as ei:
        A.delete_connection(cfg, {"name": "OR"})
    assert ei.value.code == "connection_in_use"
    assert "P" in str(ei.value)
    assert "OR" in cfg["connections"]


def test_delete_connection_free_is_removed():
    cfg = _new_format()
    cfg["profiles"]["Q"]["connection"] = "OR"           # LM никуда не ведёт
    A.delete_connection(cfg, {"name": "LM"})
    assert "LM" not in cfg["connections"]


def test_save_profile_with_connection_writes_new_format():
    cfg = _new_format()
    A.save_profile(cfg, {"name": "Новый", "profile": {
        "connection": "OR", "model": "google/gemini-2.5-flash", "concurrency": "2"}})
    p = cfg["profiles"]["Новый"]
    assert p == {"connection": "OR", "model": "google/gemini-2.5-flash", "concurrency": 2}


def test_save_profile_with_missing_connection_is_refused():
    cfg = _new_format()
    with pytest.raises(ReelsiError) as ei:
        A.save_profile(cfg, {"name": "Новый", "profile": {"connection": "нет", "model": "m"}})
    assert ei.value.code == "no_connection"
    assert "Новый" not in cfg["profiles"]


def test_save_profile_legacy_body_still_works():
    """Старые клиенты шлют provider/base_url/api_key без connection — как раньше."""
    cfg = _new_format()
    A.save_profile(cfg, {"name": "Старый", "profile": {
        "provider": "openrouter", "base_url": OR_URL, "api_key": "sk-plain-1234", "model": "m"}})
    assert cfg["profiles"]["Старый"]["api_key"] == "sk-plain-1234"
    assert "connection" not in cfg["profiles"]["Старый"]


# ---- API ----------------------------------------------------------------------

@pytest.fixture
def client():
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(api.bp)
    app.config["TESTING"] = True
    return app.test_client()


def test_get_ai_config_never_returns_full_key(client, cfg_path):
    _write(cfg_path, _new_format())
    r = client.get("/api/ai_config", headers=H)
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert KEY_A not in text and KEY_B not in text
    d = r.get_json()
    assert d["connections"]["OR"]["api_key"] == MASK_A
    assert d["connections"]["OR"]["headers"] == {"X-Test": "•••h"}, "заголовок подключения открыт"
    assert d["profiles"]["P"]["connection"] == "OR"


def _capture_urlopen(monkeypatch):
    seen = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        seen.append((url, req.headers if hasattr(req, "headers") else {}))
        if url.endswith("/models") and "/images/" not in url and "/videos/" not in url:
            return Resp(json.dumps({"data": [{"id": "m1"}]}).encode("utf-8"))
        raise urllib.error.HTTPError(url, 404, "no catalog", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    from core.aicut import catalog
    monkeypatch.setattr(catalog, "ensure_catalog", lambda emit=None, force=False: {})
    monkeypatch.setattr(catalog, "caps", lambda p, m, emit=None: {})
    return seen


def test_ai_models_with_connection_uses_saved_key_and_address(client, cfg_path, monkeypatch):
    _write(cfg_path, _new_format())
    seen = _capture_urlopen(monkeypatch)
    # тело пытается подменить адрес и ключ — они должны проигнорироваться
    r = client.post("/api/ai_models", headers=H, json={
        "connection": "OR", "profile": {"provider": "openrouter",
                                        "base_url": "https://evil.example/v1",
                                        "api_key": "sk-from-body-0000"}})
    d = r.get_json()
    assert d.get("ok") is True, d
    assert d["base_url"] == OR_URL
    url, headers = seen[0]
    assert url.startswith(OR_URL + "/models"), url
    auth = headers.get("Authorization") or headers.get("authorization")
    assert auth == "Bearer " + KEY_A, "ключ не из подключения"


def test_ai_models_unknown_connection_is_an_error(client, cfg_path, monkeypatch):
    _write(cfg_path, _new_format())
    _capture_urlopen(monkeypatch)
    d = client.post("/api/ai_models", headers=H, json={"connection": "нет"}).get_json()
    assert d.get("err") == "no_connection", d


def test_ai_test_with_connection_uses_saved_key(client, cfg_path, monkeypatch):
    _write(cfg_path, _new_format())
    captured = {}

    def fake_ask(prof, *a, **k):
        captured.update(prof)
        return {"ok": True}
    from core import aicut
    monkeypatch.setattr(aicut, "_ask_openai", fake_ask)
    d = client.post("/api/ai_test", headers=H, json={
        "name": "P", "connection": "OR", "model": "google/gemini-2.5-flash",
        "profile": {"model": "google/gemini-2.5-flash", "base_url": "https://evil.example/v1",
                    "api_key": "sk-from-body-0000"}}).get_json()
    assert d.get("ok") is True, d
    assert captured["api_key"] == KEY_A
    assert captured["base_url"] == OR_URL
    assert captured["model"] == "google/gemini-2.5-flash"


def test_settings_page_has_connection_block_and_profile_select():
    html = io.open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8").read()
    js = io.open(os.path.join(ROOT, "static", "app", "10-settings.js"), encoding="utf-8").read()
    assert 'id="connSec"' in html and 'id="connList"' in html
    assert 'id="ais_conn"' in html, "в форме профиля нет выбора подключения"
    assert "{action:'save_connection'" in js and "{action:'delete_connection'" in js
