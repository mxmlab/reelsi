# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Превью рисует эффекты как AE: числа из плана, перевод — одна дверь на каждую формулу.

Формулы превью расходились с AE: тень шла от «0° = вправо», тень слов была литералом
`0 2px 10px`, свечение прекомпа ставилось всем группам, блюры переводились мимо сигмы
CSS. Проверяется:
1. четыре угла направления тени (0° = вверх, по часовой) — стенд node;
2. тень слов: plan.intro_word_fx.shadow/back_shadow — числа INTRO_SHADOW_* / BACK_SHADOW_*
   из исполненного .jsx;
3. в 85-inserts-view.js нет литерала `0 2px 10px`, а `sp.style.filter=` внутри ipvIntro
   встречается только в ipvSpanFilter;
4. comp_glow по группам совпадает с наличием Glo2 на слое прекомпа в исполненном .jsx
   (проба _probe_intro) и с его числами;
5. блюры — сигмы CSS: start_blur_css, reveal.blur_css = css_blur_px(...), Box Blur
   box_blur_css_px(10, 3) ≈ 10.49; ключи вставок и затемнения переведены копией плана;
6. golden: сборка со стилем по умолчанию побайтово равна fixtures/golden_geometry.jsx.
Мутации 7а–7г (cos/sin, литерал, условие жёлтой группы, /4.2) проверены вручную, см. отчёт.
"""
import gzip
import os
import re
import shutil
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from core import xml2ae  # noqa: E402
from core.xml2ae.layout import box_blur_css_px, css_blur_px  # noqa: E402
from core.xml2ae.plan_scene import _ins_blur_css  # noqa: E402
from tests.test_geometry_python import _build as _golden_build  # noqa: E402
from tests.test_geometry_python import _mask_assets  # noqa: E402
from tests.test_intro_hl_glow import _probe_intro  # noqa: E402
from tests.test_shadow_css import JS85, _func, _jsx, _plan, _read, _run_node  # noqa: E402

GOLDEN = os.path.join(HERE, "fixtures", "golden_geometry.jsx")
node = pytest.mark.skipif(not shutil.which("node"), reason="требуется node в PATH")

# Четыре группы для свечения прекомпа: глитч, жёлтая, обычная, со свечением (accent-строка
# получает fx=glow по галке intro_accent_glow). SPLITS — границы групп: по одной строке.
T0 = 1.0
INTRO_FX = [
    dict(words=["ГЛИТЧ"], color="white", anim="glitch", times=[T0]),
    dict(words=["ЖЁЛТАЯ"], color="yellow", times=[T0 + 0.3]),
    dict(words=["ОБЫЧНАЯ"], color="white", times=[T0 + 0.6]),
    dict(words=["СВЕЧЕНИЕ"], color="accent", times=[T0 + 0.9]),
]
SPLITS_FX = [1, 2, 3]


@pytest.fixture()
def xml_subs(tmp_path):
    dst = str(tmp_path / "timeline.xml")
    with gzip.open(os.path.join(HERE, "fixtures", "timeline_subs.xml.gz"), "rb") as g, \
            open(dst, "wb") as f:
        shutil.copyfileobj(g, f)
    return dst


# ---- 1. Направление тени: четыре угла ----------------------------------------------------

_CORNERS = r"""
const re=/^drop-shadow\((-?[\d.]+)px (-?[\d.]+)px /;
// AE: 0° = вверх, по часовой стрелке. Dist 10, k 1.
const four=[[0,0,-10],[90,10,0],[135,7.071,7.071],[180,0,10]];
for (const [d,ex,ey] of four){
  const m=re.exec(aeShadowCss({op255:255,dir:d,dist:10,soft:0,color:[0,0,0]},1));
  assert(m,'тень не разобралась при '+d);
  assert(Math.abs(+m[1]-ex)<=0.06,'dx при '+d+': '+m[1]+' вместо '+ex);
  assert(Math.abs(+m[2]-ey)<=0.06,'dy при '+d+': '+m[2]+' вместо '+ey);
}
console.log('OK: четыре угла тени');
"""


@node
def test_угол_тени_четыре_угла(xml_subs, tmp_path):
    res = _run_node(tmp_path, "corners.js", _plan(xml_subs), _CORNERS)
    assert res.returncode == 0, (res.stderr or "") + (res.stdout or "")
    assert "OK" in res.stdout, res.stdout


# ---- 2. Тень слов: числа плана = подстановки .jsx ----------------------------------------

def test_тень_слов_числа_плана_равны_подстановкам_jsx(xml_subs, tmp_path):
    style = {"intro_shadow": True, "intro_shadow_op": 150.0, "intro_shadow_dir": 200.0,
             "intro_shadow_dist": 9.5, "intro_shadow_soft": 41.0,
             "back_shadow_op": 77.0, "back_shadow_soft": 23.0}
    plan = _plan(xml_subs, style)
    jsx = _jsx(xml_subs, tmp_path, "shadow_words.jsx", style)

    m = re.search(r"var INTRO_SHADOW_OP=([\d.]+), INTRO_SHADOW_DIR=([\d.]+), "
                  r"INTRO_SHADOW_DIST=([\d.]+), INTRO_SHADOW_SOFT=([\d.]+);", jsx)
    assert m, "в .jsx нет подстановки тени слов INTRO_SHADOW_*"
    op, dr, di, so = (float(v) for v in m.groups())
    mb = re.search(r"var BACK_SHADOW_OP=([\d.]+), BACK_SHADOW_SOFT=([\d.]+);", jsx)
    assert mb, "в .jsx нет подстановки тени заднего плана BACK_SHADOW_*"
    bop, bso = (float(v) for v in mb.groups())

    fx = plan["intro_word_fx"]
    assert fx["shadow"] == {"op255": op, "dir": dr, "dist": di, "soft": so,
                            "color": [0.0, 0.0, 0.0]}
    # направление и дистанция общие у обеих строк (в AE — одна переменная на обе)
    assert fx["back_shadow"] == {"op255": bop, "dir": dr, "dist": di, "soft": bso,
                                 "color": [0.0, 0.0, 0.0]}


# ---- 3. Превью: нет литерала тени, запись filter — одна дверь ----------------------------

def test_тень_слов_не_литералом_и_одна_дверь_записи_filter():
    js = _read(JS85)
    assert "0 2px 10px" not in js, "в превью остался литерал тени слов"
    intro = _func(js, "ipvIntro")
    assert "sp.style.filter=" not in intro, "ipvIntro пишет sp.style.filter мимо ipvSpanFilter"
    assert "sp.style.filter=" in _func(js, "ipvSpanFilter")
    assert "ipvSpanFilter(sp," in intro
    assert "aeShadowCss(shObj" in intro, "тень слова не идёт через aeShadowCss"


# ---- 4. comp_glow по группам = Glo2 на прекомпе в исполненном .jsx ---------------------

def test_свечение_прекомпа_по_группам_совпадает_с_jsx(xml_subs, tmp_path):
    path, _n, _s = xml2ae.to_ae_full(xml_subs, jsx_path=str(tmp_path / "comp_glow.jsx"),
                                     intro=INTRO_FX, intro_splits=SPLITS_FX, style={},
                                     disclaimer="", emit=lambda *a: None)
    jsx = open(path, encoding="utf-8-sig").read()
    plan = xml2ae.scene_plan(xml_subs, intro=INTRO_FX, intro_splits=SPLITS_FX, style={},
                             disclaimer="", emit=lambda *a: None)
    groups = plan["intro"]
    assert len(groups) == len(INTRO_FX), "группы плана не совпали с фикстурой"
    # глитч -> 211/93/0.42; жёлтая и «со свечением» — без Glo2; обычная — 42 (INTRO_GLOW)
    assert [g["comp_glow"] is not None for g in groups] == [True, False, True, False]
    assert groups[0]["comp_glow"]["rad"] == 93.0
    assert groups[2]["comp_glow"]["rad"] == 42.0

    data = _probe_intro(jsx, tmp_path)
    for gi, g in enumerate(groups):
        cg = g["comp_glow"]
        glo = [e for e in data["precomps"][gi]["effects"] if e["matchName"] == "ADBE Glo2"]
        assert bool(glo) == (cg is not None), "прекомп группы %d: Glo2 в .jsx и в плане разошлись" % gi
        if cg is None:
            continue
        props = glo[0]["props"]
        if cg["rad"] == 93.0:
            assert props == {"ADBE Glo2-0002": cg["thr"], "ADBE Glo2-0003": 93,
                             "ADBE Glo2-0004": cg["int"]}, props
        else:
            assert props["Glow Radius"] == cg["rad"], props
            assert props["Glow Intensity"] == cg["int"], props


def test_свечение_прекомпа_выключено_галкой_у_всех_групп(xml_subs):
    plan = xml2ae.scene_plan(xml_subs, intro=INTRO_FX, intro_splits=SPLITS_FX,
                             style={"intro_comp_glow": False}, disclaimer="",
                             emit=lambda *a: None)
    assert all(g["comp_glow"] is None for g in plan["intro"])


# ---- 5. Блюры: сигма CSS, а не «Blurriness» ----------------------------------------------

def test_блюры_переведены_сигмой_css(xml_subs):
    plan = _plan(xml_subs, {"start_blur": 26.0})
    assert plan["start_blur_css"] == css_blur_px(26.0)
    assert plan["start_blur_css"] == round(26.0 / 4.2, 2)
    assert plan["intro_anims"]["reveal"]["blur_css"] == css_blur_px(
        plan["intro_anims"]["reveal"]["blur"])


def test_box_blur_сигма_по_формуле():
    # σ = sqrt(3·10·11/3) = sqrt(110) = 10.488 -> 10.49 (Box Blur, 3 итерации AE)
    assert box_blur_css_px(10, 3) == pytest.approx(10.49, abs=0.005)
    assert box_blur_css_px(0, 3) == 0.0
    assert box_blur_css_px(None, 3) == 0.0


def test_ключи_вставки_переведены_копией_плана():
    src = {"t": "photo", "anim": {"blur": [[1.0, 41.0], [2.0, 0.0]]}}
    out = _ins_blur_css(src)
    assert out["anim"]["blur_css"] == [[1.0, box_blur_css_px(41.0)], [2.0, 0.0]]
    # исходный словарь не тронут: его сериализует INSERTS .jsx до плана
    assert "blur_css" not in src["anim"]
    assert _ins_blur_css({"t": "cam1"}) == {"t": "cam1"}


# ---- 6. Golden: по умолчанию .jsx байт в байт ------------------------------------------

def test_golden_сборка_по_умолчанию_не_изменилась(xml_subs, tmp_path):
    jsx = _mask_assets(_golden_build(xml_subs, tmp_path))
    golden = _mask_assets(open(GOLDEN, encoding="utf-8-sig").read())
    assert jsx == golden, "сборка со стилем по умолчанию разошлась с эталоном"
