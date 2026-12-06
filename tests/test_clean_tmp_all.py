# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Очистка `_tmp` во всех папках результата: паспорт прокси, сироты и честные мегабайты.

Баг: кнопка чистила только папку выбранного спикера, окно показывало прокси как «0 МБ»,
а прокси копились вечно (имя — хеш, по нему не понять, чей исходник). Теперь у каждого
готового прокси есть паспорт `<прокси>.src.json`; `classify_tmp` делит `_tmp` на живые
прокси, сирот и прочий мусор, `clean_tmp` сносит сирот и мусор, а живые — только по явной
уборке (proxies=True). Роуты берут папки из профилей спикеров, а не из тела запроса.

Запуск:  py -3.10 -m pytest tests/test_clean_tmp_all.py -q -p no:cacheprovider
"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("REELSI_NO_BROWSER", "1")

import api  # noqa: E402
from core import draftrender  # noqa: E402
from core.paths import real  # noqa: E402

H = {"Host": "127.0.0.1:5001"}


@pytest.fixture
def client():
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(api.bp)
    app.config["TESTING"] = True
    return app.test_client()


def _src(tmp_path, name="cam.mp4", size=1024):
    p = tmp_path / name
    p.write_bytes(b"\0" * size)
    return str(p)


def _proxy(tdir, name, src, size=100):
    """Прокси в _tmp; паспорт — ровно тот, что пишет сборщик (`_write_passport`)."""
    p = tdir / name
    p.write_bytes(b"\0" * size)
    draftrender._write_passport(str(p), src)
    return p


def _passport_bytes(tdir):
    return sum(os.path.getsize(os.path.join(tdir, f)) for f in os.listdir(tdir)
               if f.endswith(".src.json"))


def _targets(monkeypatch, tmp_path, outdirs):
    """Профили спикеров (по одной папке на профиль) и папка вывода приложения — пустая,
    вне тестовых папок. Реальный speakers/ и реальная папка вывода не трогаются."""
    profiles = {f"s{i}": {"outdir": str(d)} for i, d in enumerate(outdirs)}
    fake_app_out = str(tmp_path / "app_out_absent")
    monkeypatch.setattr("api.jobs.all_speakers", lambda: profiles)
    monkeypatch.setattr("api.jobs.app_out_dir", lambda base: fake_app_out)
    monkeypatch.setattr("api._core.app_out_dir", lambda base: fake_app_out)


# --------------------------------------------------------------------------- #
# 1. Классификация: живой / сирота / мусор
# --------------------------------------------------------------------------- #
def test_classify_разводит_живых_сирот_и_мусор(tmp_path):
    root = tmp_path / "out"
    tdir = root / "_tmp"
    tdir.mkdir(parents=True)
    src = _src(root)

    _proxy(tdir, "pv_live.mp4", src)                             # верный паспорт
    (tdir / "pv_nopp.mp4").write_bytes(b"\0" * 100)              # без паспорта
    gone_src = _src(root, "gone.mp4")
    _proxy(tdir, "pv_gone.mp4", gone_src)                        # исходник удалим ниже
    os.remove(gone_src)
    mod_src = _src(root, "mod.mp4")
    _proxy(tdir, "pv_mod.mp4", mod_src)                          # исходник изменим ниже
    os.utime(mod_src, (1_000_000_500, 1_000_000_500))            # mtime сменился
    _proxy(tdir, "pv_old.mp4", src)                              # паспорт, но формат старый
    pp = json.loads((tdir / "pv_old.mp4.src.json").read_text(encoding="utf-8"))
    pp["fmt"] = "f0"
    (tdir / "pv_old.mp4.src.json").write_text(json.dumps(pp), encoding="utf-8")
    (tdir / "pv_bad.mp4").write_bytes(b"\0" * 100)               # битый паспорт
    (tdir / "pv_bad.mp4.src.json").write_text("не json", encoding="utf-8")
    (tdir / "pv_orph.mp4.src.json").write_text("{}", encoding="utf-8")   # паспорт без прокси
    (tdir / "01.draft.ass").write_bytes(b"\0" * 50)              # прочий мусор
    (tdir / "sub").mkdir()
    (tdir / "sub" / "junk.bin").write_bytes(b"\0" * 10)          # мусор во вложенной папке
    (tdir / "x.part.mp4").write_bytes(b"\0" * 7)                 # в работе — не трогаем

    # живые прокси трёх видов: pv_r, proxy_, pa_ — их паспорта тоже живые
    _proxy(tdir, "pv_r" + "a" * 12 + ".mp4", src)
    _proxy(tdir, "proxy_" + "b" * 12 + ".mp4", src)
    _proxy(tdir, "pa_" + "c" * 12 + ".wav", src)

    cls = draftrender.classify_tmp(str(root))
    live_names = {os.path.basename(p) for p in cls["live"]["paths"]}
    orphan_names = {os.path.basename(p) for p in cls["orphan"]["paths"]}
    other_names = {os.path.basename(p) for p in cls["other"]["paths"]}

    assert {"pv_live.mp4", "pv_live.mp4.src.json"} <= live_names
    assert {"pv_r" + "a" * 12 + ".mp4", "proxy_" + "b" * 12 + ".mp4",
            "pa_" + "c" * 12 + ".wav"} <= live_names
    assert "pv_nopp.mp4" in orphan_names, "прокси без паспорта — сирота"
    assert "pv_gone.mp4" in orphan_names, "исходник удалён — сирота"
    assert "pv_mod.mp4" in orphan_names, "исходник изменён — сирота"
    assert {"pv_old.mp4", "pv_old.mp4.src.json"} <= orphan_names, \
        "старый формат — сирота, и его паспорт тоже"
    assert {"pv_bad.mp4", "pv_bad.mp4.src.json"} <= orphan_names, "битый паспорт — сирота"
    assert "pv_orph.mp4.src.json" in other_names, "паспорт без прокси — мусор"
    assert {"01.draft.ass", "junk.bin"} <= other_names
    assert not any("x.part" in n for n in live_names | orphan_names | other_names), \
        "файл в работе (.part) не должен попадать в группы"


def test_classify_без_папки_tmp_пусто(tmp_path):
    cls = draftrender.classify_tmp(str(tmp_path))
    assert all(cls[g]["bytes"] == 0 and cls[g]["paths"] == [] for g in ("live", "orphan", "other"))


# --------------------------------------------------------------------------- #
# 2. clean_tmp: сироты и мусор уходят, живые — только при proxies=True
# --------------------------------------------------------------------------- #
def test_clean_tmp_без_прокси_оставляет_живых_и_их_паспорт(tmp_path):
    tdir = tmp_path / "_tmp"
    tdir.mkdir()
    src = _src(tmp_path)
    _proxy(tdir, "pv_live.mp4", src, size=1000)
    (tdir / "pv_sirota.mp4").write_bytes(b"\0" * 300)            # сирота
    (tdir / "junk.ass").write_bytes(b"\0" * 70)                  # мусор
    pp_live = os.path.getsize(tdir / "pv_live.mp4.src.json")

    before = draftrender.classify_tmp(str(tmp_path))
    expected = before["orphan"]["bytes"] + before["other"]["bytes"]
    freed = draftrender.clean_tmp(str(tmp_path), emit=lambda *a, **k: None, proxies=False)

    assert freed == expected == 370
    assert (tdir / "pv_live.mp4").is_file()
    assert (tdir / "pv_live.mp4.src.json").is_file(), "паспорт живого прокси снесён"
    assert not (tdir / "pv_sirota.mp4").exists()
    assert not (tdir / "junk.ass").exists()
    assert os.path.getsize(tdir / "pv_live.mp4") == 1000 and pp_live > 0


def test_clean_tmp_с_прокси_сносит_всё(tmp_path):
    tdir = tmp_path / "_tmp"
    tdir.mkdir()
    src = _src(tmp_path)
    _proxy(tdir, "pv_live.mp4", src, size=1000)
    (tdir / "junk.ass").write_bytes(b"\0" * 70)
    total = sum(os.path.getsize(os.path.join(r, f)) for r, _d, fs in os.walk(tdir) for f in fs)

    freed = draftrender.clean_tmp(str(tmp_path), emit=lambda *a, **k: None, proxies=True)

    assert freed == total
    assert not tdir.exists(), "_tmp должен уйти целиком"


def test_clean_tmp_без_папки_tmp_ноль(tmp_path):
    assert draftrender.clean_tmp(str(tmp_path), emit=lambda *a, **k: None) == 0


# --------------------------------------------------------------------------- #
# 3. Роуты: все папки профилей, чужая папка — нет; суммы сходятся
# --------------------------------------------------------------------------- #
def _own_folder(tmp_path, name):
    """Папка результата с `*.project.json` — проходит is_reelsi_target."""
    out = tmp_path / name
    out.mkdir()
    (out / "01_clip.project.json").write_text("{}", encoding="utf-8")
    return out


def test_routes_чистят_обе_свои_папки_и_не_трогают_чужую(client, tmp_path, monkeypatch):
    a = _own_folder(tmp_path, "A_out")
    b = _own_folder(tmp_path, "B_out")
    foreign = tmp_path / "foreign"
    (foreign / "_tmp").mkdir(parents=True)
    (foreign / "_tmp" / "keep.bin").write_bytes(b"\0" * 1_000_000)
    _targets(monkeypatch, tmp_path, [a, b])

    for out in (a, b):
        tdir = out / "_tmp"
        tdir.mkdir()
        src = _src(out, "cam.mp4", size=10)
        (tdir / "junk.ass").write_bytes(b"\0" * 1_000_000)        # мусор: 1.0 МБ
        (tdir / "pv_sirota.mp4").write_bytes(b"\0" * 2_000_000)   # сирота: 2.0 МБ
        _proxy(tdir, "pv_live.mp4", src, size=3_000_000)          # живой: 3.0 МБ (+ паспорт)

    r = client.get("/api/tmp_info", headers=H)
    d = r.get_json()
    assert d["ok"] is True, d
    assert {f["dir"] for f in d["folders"]} == {real(str(a)), real(str(b))}, \
        "в список попала чужая или лишняя папка"
    assert d["other_mb"] == 2.0 and d["orphan_mb"] == 4.0
    assert d["live_mb"] == 6.0
    assert d["other_mb"] == round(sum(f["other_mb"] for f in d["folders"]), 1)
    assert d["orphan_mb"] == round(sum(f["orphan_mb"] for f in d["folders"]), 1)
    assert d["live_mb"] == round(sum(f["live_mb"] for f in d["folders"]), 1)

    # outdir, присланный в теле и в параметре, не используется
    r = client.post("/api/clean_tmp", json={"proxies": False, "outdir": str(foreign),
                                           "roto": True, "drafts": True}, headers=H)
    c = r.get_json()
    assert c["ok"] is True, c
    assert c["freed_mb"] == d["other_mb"] + d["orphan_mb"], \
        "окно и тост расходятся: freed != other+orphan"
    assert sorted(f["dir"] for f in c["folders"]) == sorted(real(str(p)) for p in (a, b))
    assert (foreign / "_tmp" / "keep.bin").exists(), "чужая папка очищена по телу запроса"
    assert (a / "_tmp" / "pv_live.mp4").is_file() and (b / "_tmp" / "pv_live.mp4").is_file()
    assert not (a / "_tmp" / "junk.ass").exists()

    # tmp_info после очистки: мусора и сирот нет, живые на месте
    d2 = client.get("/api/tmp_info", headers=H).get_json()
    assert d2["other_mb"] == 0 and d2["orphan_mb"] == 0 and d2["live_mb"] == 6.0

    # с proxies=true живые уходят, и итог равен всему, что было
    c2 = client.post("/api/clean_tmp", json={"proxies": True}, headers=H).get_json()
    assert c2["freed_mb"] == 6.0
    assert not (a / "_tmp").exists() and not (b / "_tmp").exists()


def test_tmp_info_без_профилей_пусто_и_outdir_игнорируется(client, tmp_path, monkeypatch):
    _targets(monkeypatch, tmp_path, [])
    for q in ({}, {"outdir": str(tmp_path)}, {"outdir": "C:/нет-такой-папки"}):
        d = client.get("/api/tmp_info", query_string=q, headers=H).get_json()
        assert d == {"ok": True, "folders": [], "other_mb": 0.0, "orphan_mb": 0.0,
                     "live_mb": 0.0}, (q, d)


def test_clean_tmp_без_папок_ok_и_пусто(client, tmp_path, monkeypatch):
    _targets(monkeypatch, tmp_path, [])
    c = client.post("/api/clean_tmp", json={"proxies": True}, headers=H).get_json()
    assert c == {"ok": True, "freed_mb": 0.0, "folders": []}


def test_дубль_папки_в_двух_профилях_чистится_один_раз(client, tmp_path, monkeypatch):
    a = _own_folder(tmp_path, "A_out")
    (a / "_tmp").mkdir()
    (a / "_tmp" / "junk.ass").write_bytes(b"\0" * 1_000_000)
    _targets(monkeypatch, tmp_path, [a, a])
    d = client.get("/api/tmp_info", headers=H).get_json()
    assert len(d["folders"]) == 1 and d["other_mb"] == 1.0


# --------------------------------------------------------------------------- #
# 4. Имена прокси не изменились: ключи считаны на `main` ДО правки
# --------------------------------------------------------------------------- #
def test_ключи_имён_прокси_как_на_main(monkeypatch):
    """Имена существующих прокси — хеш от строки ключа. Ожидаемые значения посчитаны
    до смены контракта; таблица PROXY_FMT не должна их сдвинуть. Версия исходника и
    поворот подменены, чтобы имя не зависело от пути и времени на диске."""
    monkeypatch.setattr(draftrender, "src_file_version",
                        lambda s: "C:/fix/cam.mp4|1700000000|123456")
    monkeypatch.setattr(draftrender, "_rot_key", lambda s: "")
    t = "C:/fix/_tmp"
    assert os.path.basename(draftrender.preview_path("C:/fix/cam.mp4", 720, t)) == \
        "pv_3c7a6ffb8504.mp4"
    assert os.path.basename(draftrender.render_proxy_path("C:/fix/cam.mp4", 720, t)) == \
        "pv_rf2dd32d22144.mp4"
    assert os.path.basename(draftrender.preview_audio_path("C:/fix/cam.mp4", t)) == \
        "pa_39a351977cc9.wav"


def test_таблица_форматов_совпадает_с_ключами():
    assert draftrender.PROXY_FMT == {"pv_": "g", "pv_r": draftrender.RENDER_PROXY_VERSION,
                                     "proxy_": "1", "pa_": "pa48"}
    assert draftrender._proxy_kind("pv_rabc.mp4") == "pv_r"
    assert draftrender._proxy_kind("pv_abc.mp4") == "pv_"
    assert draftrender._proxy_kind("proxy_abc.mp4") == "proxy_"
    assert draftrender._proxy_kind("pa_abc.wav") == "pa_"
    assert draftrender._proxy_kind("01.draft.ass") is None
