# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Высокое фото во вставке: прекомп высотой с фото, маска до его края, а не до кадра.

Вертикальное фото (выше 16:9) тянется под ширину кадра и в прекомпе получается выше H.
Раньше прекомп был ровно с кадр, край кадра резал фото сверху и снизу, и маска «В»
упиралась в 1920 px: выше ~178 % ничего не открывала, хотя у фото есть продолжение
(жалоба владельца 2026-10-24, вертикальные баночки). Теперь прекомп фото высотой
max(H, высота фото) там, где на нём маска, а маска ограничена только краем фото.

Стерегутся пять вещей:
а) план (``layout._ins_card``): потолок высоты маски — край фото, а не кадр;
б) план: широкие фото (ниже 16:9) не изменились — их край и так внутри кадра;
в) .jsx: прекомп создаётся высотой PH, маска (``roundMask``) считается по PH, а не по H;
г) .jsx: подложка и вид ``none`` — прекомп остаётся с кадр (PH == H);
д) превью (``insPreviewBox``, node) растёт до края фото так же, как план и .jsx.

Запуск: py -3.10 -m pytest tests/test_ins_tall_photo.py -q
"""
import gzip
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from PIL import Image  # noqa: E402
from core import xml2ae  # noqa: E402
from core.xml2ae import layout  # noqa: E402

node = pytest.mark.skipif(not shutil.which("node"),
                          reason="контракт фронта требует node в PATH")
JS = os.path.join(ROOT, "static", "app", "85-inserts-view.js")
PHOTO_T0, INS_DUR = 12.92, 2.5
STYLE = {"insert_anim": "zoom", "insert_fx": "card", "insert_style": "cam2"}


@pytest.fixture()
def xml_subs(tmp_path):
    dst = str(tmp_path / "timeline.xml")
    with gzip.open(os.path.join(HERE, "fixtures", "timeline_subs.xml.gz"), "rb") as g, \
            open(dst, "wb") as f:
        shutil.copyfileobj(g, f)
    return dst


@pytest.fixture(autouse=True)
def _isolate_censor(monkeypatch):
    """Детерминизм сборки: цензура читает поставочные списки, а не личные словари."""
    from core import censor
    monkeypatch.setattr(censor, "USER_PATHS", {"bad": "", "ok": ""})
    monkeypatch.setattr(censor, "_cache", {"bad": (None, None, censor.DEFAULT_BAD),
                                           "ok": (None, None, censor.DEFAULT_OK)})


@pytest.fixture(autouse=True)
def _no_rembg(monkeypatch):
    """rembg не зовём: поднятие onnx-модели к высоте прекомпа отношения не имеет."""
    from core import insertlib
    monkeypatch.setattr(insertlib, "remove_bg", lambda data, trim=True, emit=None: data)


@pytest.fixture()
def tall(tmp_path):
    """Вертикальное фото 512×1300: при ширине кадра 1080 px в прекомпе оно 2742 px высотой."""
    p = str(tmp_path / "tall.png")
    Image.new("RGB", (512, 1300), (60, 120, 200)).save(p)
    return p


@pytest.fixture()
def wide(tmp_path):
    """Широкое фото 1408×768: в прекомпе 589 px высотой, внутри кадра."""
    p = str(tmp_path / "wide.png")
    Image.new("RGB", (1408, 768), (200, 60, 60)).save(p)
    return p


@pytest.fixture()
def plate(tmp_path):
    """Файл подложки: вставка с галкой идёт своим путём — плашка и БЕЗ маски."""
    p = str(tmp_path / "plate.png")
    Image.new("RGBA", (600, 600), (0, 0, 0, 0)).save(p)
    return p


def _inserts(photo, plate=False):
    ins = {"type": "photo", "style": "cam2", "media": photo,
           "start_s": PHOTO_T0, "dur_s": INS_DUR}
    if plate:
        ins["plate"] = True
    return [ins]


def _jsx(xml, photo, tmp_path, style=None, plate_file=None, plate=False, name="out.jsx"):
    st = dict(STYLE)
    if plate_file:
        st["insert_plate_file"] = plate_file
    st.update(style or {})
    path, _, _ = xml2ae.to_ae_full(
        xml, jsx_path=str(tmp_path / name), inserts=_inserts(photo, plate=plate),
        style=st, disclaimer="", intro_riser=False, include_xml_inserts=False,
        emit=lambda *a, **k: None)
    return open(path, encoding="utf-8-sig").read()


def _run_node(code, tmp_path, name):
    f = tmp_path / name
    f.write_text(code, encoding="utf-8")
    res = subprocess.run(["node", str(f)], capture_output=True, text=True,
                         encoding="utf-8-sig", errors="replace", timeout=60)
    assert res.returncode == 0, f"node упал: {(res.stderr or '')[-2000:]}"
    return res.stdout


def _ph_and_mask(jsx):
    """Строка высоты прекомпа и блок маски — как есть в собранном .jsx, без правок."""
    ph = re.search(r"var PH=H; try\{ PH=.*?; \}catch\(e\)\{\}", jsx, re.S)
    assert ph, "в .jsx нет строки высоты прекомпа `var PH=H; try{ PH=...; }`"
    mask = re.search(r'if \(INS_FX!="white"\)\{.*?INS_MASK_R\); \}', jsx, re.S)
    return ph.group(0), (mask.group(0) if mask else "")


def _run_mask(jsx, tmp_path, name, fx="card", pit=(512, 1300), ins=None, plate_path=""):
    """Строка PH и блок маски из .jsx — в node, с заглушками W/H/roundMask/pit/ins.

    Возвращает PH и четыре координаты окна маски (got = [x0, y0, x1, y1]), которые
    шаблон передал бы в roundMask.
    """
    ph_line, mask = _ph_and_mask(jsx)
    head = ("var W=1080,H=1920,INS_MASK_SQUARE_AR=2.2,INS_MASK_R=60,L={},got=null;\n"
            "function roundMask(L,x0,y0,x1,y1,r){got=[x0,y0,x1,y1];}\n"
            "var INS_FX=%s, INS_PLATE=%s;\n"
            "var pit={width:%d,height:%d}, ins=%s;\n") % (
        json.dumps(fx), json.dumps(plate_path), pit[0], pit[1], json.dumps(ins or {}))
    code = head + ph_line + "\n" + mask + "\nconsole.log(JSON.stringify({PH:PH,got:got}));"
    return json.loads(_run_node(code, tmp_path, name))


def _func(src, name):
    m = re.search(r"(?:async\s+)?function\s+%s\s*\(" % re.escape(name), src)
    assert m, f"в исходнике не нашлась функция {name}"
    i = src.index("{", m.end() - 1)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():j + 1]
    raise AssertionError(f"не сошлись скобки у {name}")


def _js(*names):
    src = open(JS, encoding="utf-8").read()
    return "\n".join(_func(src, n) for n in names)


# --------------------------------------------------------------------------- #
# а) План: потолок высоты маски — край фото
# --------------------------------------------------------------------------- #
def test_plan_mask_reaches_the_photo_edge_not_the_frame(tall):
    """512×1300 при ширине 1080 px: фото 2742 px высотой. Маска «В» растёт до его края.

    На main потолок — кадр (1920 px), все три случая давали 880: маска не выходила за кадр.
    При mh=200 упирается уже в 200 % от квадрата (1080 × 2), а не в край фото.
    """
    c = layout._ins_card(tall, "cam2", 100, 254, 100)
    assert c["h"] == 1256.84 and c["h"] == c["ph"], c
    assert layout._ins_card(tall, "cam2", 100, 1000, 100)["h"] == 1256.84
    assert layout._ins_card(tall, "cam2", 100, 200, 100)["h"] == 990.0


# --------------------------------------------------------------------------- #
# б) План: широкие фото не изменились
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("mw, mh, want", [
    (100, 100, {"w": 495, "h": 495, "pw": 907.5, "ph": 495}),
    (150, 100, {"w": 742.5, "h": 495, "pw": 907.5, "ph": 495}),
    (1000, 1000, {"w": 907.5, "h": 495, "pw": 907.5, "ph": 495}),
])
def test_plan_wide_photo_is_unchanged(wide, mw, mh, want):
    """Широкое фото (1408×768) ниже кадра: край фото и так внутри кадра — цифры прежние."""
    assert layout._ins_card(wide, "cam2", mw, mh, 100) == want


# --------------------------------------------------------------------------- #
# в) .jsx: прекомп высотой с фото, маска по PH
# --------------------------------------------------------------------------- #
@node
def test_jsx_precomp_is_as_tall_as_the_photo_and_mask_follows_it(xml_subs, tall, tmp_path):
    """Прекомп высокого фото — высотой с фото (PH=2743); маска (roundMask) считается по PH.

    Строка PH и блок маски берутся регэкспом из собранного .jsx — копии формулы в тесте нет.
    """
    jsx = _jsx(xml_subs, tall, tmp_path)
    assert 'addComp("INS "+fname, W, PH,' in jsx, "прекомп фото создаётся с кадровой высотой H"
    assert ".setValue([W/2, PH/2]);" in jsx, \
        "фото в прекомпе центрировано по кадру, а не по своей высоте"
    r = _run_mask(jsx, tmp_path, "tall254.js", ins={"mh": 254})
    assert r["PH"] == 2743, r
    assert abs((r["got"][3] - r["got"][1]) - 2742.19) < 0.01, r
    assert r["got"][1] >= 0, r
    r = _run_mask(jsx, tmp_path, "tall100.js", ins={"mh": 100})
    assert abs((r["got"][1] + r["got"][3]) / 2 - r["PH"] / 2) < 0.01, r
    # старый вид white: маски нет, прекомп с кадр — даже у высокого фото
    jsx_white = _jsx(xml_subs, tall, tmp_path, style={"insert_fx": "white"}, name="white.jsx")
    assert _run_mask(jsx_white, tmp_path, "white.js", fx="white")["PH"] == 1920


@node
def test_jsx_wide_photo_precomp_stays_frame_sized(xml_subs, wide, tmp_path):
    """Широкое фото: высота прекомпа 589 px ниже кадра — PH остаётся H (1920)."""
    jsx = _jsx(xml_subs, wide, tmp_path, name="wide.jsx")
    assert _run_mask(jsx, tmp_path, "wide.js", pit=(1408, 768), ins={"mh": 254})["PH"] == 1920


# --------------------------------------------------------------------------- #
# г) .jsx: подложка и none — прекомп с кадр
# --------------------------------------------------------------------------- #
@node
def test_plate_and_none_keep_the_frame_sized_precomp(xml_subs, tall, plate, tmp_path):
    """Подложка и вид none — прекомп с кадр: плашка стоит в [W/2,H/2], маски нет.

    На подложке высота переписывается в H по ins.plate && INS_PLATE; у none строка PH
    не меняется вовсе (H).
    """
    jsx_none = _jsx(xml_subs, tall, tmp_path, style={"insert_fx": "none"}, name="none.jsx")
    assert _run_mask(jsx_none, tmp_path, "none.js", fx="none")["PH"] == 1920
    jsx_plate = _jsx(xml_subs, tall, tmp_path, plate_file=plate, plate=True, name="plate.jsx")
    assert _run_mask(jsx_plate, tmp_path, "plate_on.js", plate_path="p.png",
                     ins={"plate": True})["PH"] == 1920
    assert _run_mask(jsx_plate, tmp_path, "plate_off.js", plate_path="p.png",
                     ins={})["PH"] == 2743


# --------------------------------------------------------------------------- #
# д) Превью: маска растёт до края фото
# --------------------------------------------------------------------------- #
@node
def test_preview_box_grows_to_the_photo_edge_not_the_frame(tmp_path):
    """insPreviewBox — боевая функция из 85-inserts-view.js (через _func, без копии).

    На main предпросмотр режет высоту маски кадром (H), и окно короче фото; теперь
    h == ph при mh=254 (маска до края фото) и h == w при mh=100 (квадрат).
    """
    src = _js("insPreviewBox")
    b = json.loads(_run_node(
        src + "\nconsole.log(JSON.stringify(insPreviewBox(512,1300,100,254,100,1080,1920)));",
        tmp_path, "pv254.js"))
    assert abs(b["h"] - b["ph"]) < 0.01, b
    b = json.loads(_run_node(
        src + "\nconsole.log(JSON.stringify(insPreviewBox(512,1300,100,100,100,1080,1920)));",
        tmp_path, "pv100.js"))
    assert abs(b["h"] - b["w"]) < 0.01, b
