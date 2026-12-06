# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Панель стиля: галка-заголовок с числами под ней, условия показа, Tab между значениями.

Схема (`core/style_schema.py`) и отрисовка (`static/app/94-stylepanel.js`) переложены так:
эффект — группа с `toggle` (галка в заголовке, числа прячутся, пока галка снята); поле и
группа могут иметь `show_if` (`any` / `all`, вложенные); Tab в открытом значении переносит
ввод на следующее видимое. Ключи стиля НЕ менялись — тест держит их множество побайтно.

Здесь:

- множество ключей схемы (поля + галки групп) равно эталону с main ДО правок;
- галки и ключи условий — из `styles.BASE`; группы Камеры 2 прячутся по своим галкам, Камеры 1 — нет;
- золотая сборка с дефолтным стилем не изменилась;
- node: условия показа (any / all / вложенные / `ne`) и дефолт из базы для ключа, которого нет в стиле;
- Chrome (настоящий ввод): поле прячется без галок, галка открывает, Tab / Shift+Tab переходят
  только на видимые значения.

Запуск: python -m pytest tests -q
"""
import gzip
import os
import shutil

import pytest

from _chrome_stand import chrome_stand, run_steps
from test_style_panel_js import DOM_STUB, _run_node
from test_ui_chrome_behavior import _style_steps
from core import style_schema, styles

HERE = os.path.dirname(os.path.abspath(__file__))

node = pytest.mark.skipif(not shutil.which("node"), reason="контракт панели требует node в PATH")

# Эталон: поля схемы и галки групп, снятые с main ДО правок (261 ключ). Схема теперь
# держит их в другом виде — галка группы вместо поля, — но ни один ключ не потерян и не
# добавлен.
REFERENCE_KEYS = (
    "accent_case", "accent_font", "audio_fades", "back_case", "back_font", "back_scale",
    "back_shadow_op", "back_shadow_soft", "back_step", "back_step_after", "cam1_drift_hi",
    "cam1_drift_lo", "cam1_fit", "cam1_head_follow", "cam1_head_min", "cam1_head_smooth",
    "cam1_head_x", "cam1_pan_x", "cam1_pan_y", "cam1_rot", "cam1_take_after_cut", "cam1_take_gap",
    "cam1_take_hi", "cam1_take_hold", "cam1_take_lo", "cam1_take_min", "cam1_take_out",
    "cam1_take_zoom", "cam1_yellow_zoom", "cam1_yellow_zoom_strong", "cam1_zoom", "cam1_zoom_big",
    "cam1_zoom_cx", "cam1_zoom_cy", "cam1_zoom_hi", "cam1_zoom_lo", "cam1_zoom_start",
    "cam2_drift_hi", "cam2_drift_lo", "cam2_fit", "cam2_head_follow", "cam2_head_min",
    "cam2_head_smooth", "cam2_head_x", "cam2_hl_zoom_max_per_piece", "cam2_hl_zoom_min_pct",
    "cam2_hl_zoom_second_min_s", "cam2_pan_x", "cam2_pan_y", "cam2_rot", "cam2_take_after_cut",
    "cam2_take_gap", "cam2_take_hi", "cam2_take_hold", "cam2_take_lo", "cam2_take_min",
    "cam2_take_out", "cam2_take_zoom", "cam2_yellow_zoom", "cam2_yellow_zoom_strong", "cam2_zoom",
    "cam2_zoom_big", "cam2_zoom_cx", "cam2_zoom_cy", "cam2_zoom_hi", "cam2_zoom_lo",
    "cam2_zoom_start", "caption_bg", "caption_bg_fill", "caption_bg_op", "caption_bg_round",
    "caption_case", "caption_fill", "caption_font", "caption_kx", "caption_ky", "caption_size",
    "caption_x", "caption_y", "censor", "disc_dx", "disc_gap", "disc_scale", "disc_y", "disclaimer",
    "disclaimer_end", "font", "glitch", "glitch_db", "hl_blur", "hl_blur_amt", "hl_bold", "hl_fill",
    "hl_fill3", "hl_font", "hl_row_anim", "hl_row_stack", "hl_size_k", "hl_step_pct",
    "hl_zoom_max_per_piece", "hl_zoom_min_pct", "hl_zoom_second_min_s", "hl_zoom_strength",
    "insert_anim", "insert_c1_x", "insert_c1_y", "insert_c1on2_x", "insert_c1on2_y", "insert_c2_x",
    "insert_c2_y", "insert_c2on1_x", "insert_c2on1_y", "insert_fx", "insert_plate_file",
    "insert_plate_scale", "insert_snap_cut", "insert_style", "insert_sub_swap", "intro_accent_glow",
    "intro_anchor", "intro_anchor2", "intro_back_shadow", "intro_big_gap", "intro_big_over",
    "intro_big_step", "intro_cam", "intro_cam2", "intro_comp_glow", "intro_comp_shadow2_fill",
    "intro_comp_shadow2_opacity", "intro_comp_shadow_dir", "intro_comp_shadow_dist",
    "intro_comp_shadow_fill", "intro_comp_shadow_opacity", "intro_comp_shadow_soft",
    "intro_dg_with_glow", "intro_fade", "intro_fill", "intro_fit_max", "intro_fit_max2",
    "intro_font", "intro_fx_glow", "intro_fx_hold_add", "intro_glitch_glow", "intro_glitch_shadow",
    "intro_glow", "intro_hl_fill", "intro_hl_font", "intro_hl_glow", "intro_last_hold",
    "intro_line_step", "intro_margin", "intro_margin2", "intro_riser", "intro_riser_file",
    "intro_roto_by_pos", "intro_roto_by_pos2", "intro_row_max", "intro_scale", "intro_scale_anchor",
    "intro_scale_anchor2", "intro_shade", "intro_shade_op", "intro_shadow", "intro_shadow_dir",
    "intro_shadow_dist", "intro_shadow_op", "intro_shadow_soft", "intro_sub_cut", "intro_sub_fade",
    "intro_word_glow_int", "intro_word_glow_rad", "intro_word_glow_thr", "intro_x", "intro_y",
    "intro_y2", "layer_order", "lm2_blacks", "lm2_contrast", "lm2_exposure", "lm2_highlights",
    "lm2_on", "lm2_sat", "lm2_shadows", "lm2_temp", "lm2_tint", "lm2_whites", "lm_blacks",
    "lm_contrast", "lm_exposure", "lm_highlights", "lm_on", "lm_sat", "lm_shadows", "lm_temp",
    "lm_tint", "lm_whites", "music_db", "music_dir", "music_mode", "music_src", "pop", "pop_db",
    "pop_lead", "roto_bottom", "roto_cam1_only", "roto_device", "start_blur", "start_blur_dur",
    "sub_anim", "sub_anim_amt", "sub_anim_dur", "sub_anim_font", "sub_bg", "sub_bg_anim",
    "sub_bg_dy", "sub_bg_fill", "sub_bg_h", "sub_bg_op", "sub_bg_pad", "sub_bg_padmin",
    "sub_bg_round", "sub_case", "sub_fill", "sub_fill_mode", "sub_glow_amt", "sub_glow_fill",
    "sub_glow_on", "sub_glow_rad", "sub_glow_yellow", "sub_grad_angle", "sub_grad_from",
    "sub_grad_to", "sub_rows_max", "sub_scale", "sub_shadow", "sub_shadow_dir", "sub_shadow_dist",
    "sub_shadow_op", "sub_shadow_soft", "sub_wbg_dy", "sub_wbg_fill", "sub_wbg_h", "sub_wbg_kind",
    "sub_wbg_on", "sub_wbg_op", "sub_wbg_pad", "sub_wbg_round", "sub_wbg_sweep",
    "sub_words_per_row", "sub_y", "top_line_from", "top_line_th", "top_line_to",
    "top_line_track_fill", "top_line_track_op", "top_line_w", "top_line_y", "transition",
    "transition_sfx", "voice_db",
)


def _walk(items, out):
    """Все узлы дерева схемы в порядке обхода: (узел, путь групп от корня)."""
    for it in items:
        out.append(it)
        if it.get("items"):
            _walk(it["items"], out)
    return out


def _all_nodes():
    nodes = []
    for layer in style_schema.LAYERS:
        nodes.append(layer)
        _walk(layer.get("items", []), nodes)
    return nodes


def _show_if_keys(cond):
    """Все ключи условия показа, включая вложенные any / all."""
    if "any" in cond or "all" in cond:
        for sub in cond.get("any", []) + cond.get("all", []):
            yield from _show_if_keys(sub)
    elif "key" in cond:
        yield cond["key"]


def _by_id(gid):
    for n in _all_nodes():
        if n.get("id") == gid:
            return n
    raise AssertionError("группа %r не найдена в схеме" % gid)


def _by_key(key):
    for n in _all_nodes():
        if n.get("type") == "field" and n.get("key") == key:
            return n
    raise AssertionError("поле %r не найдено в схеме" % key)


# ---------------- схема: ключи, галки, условия ----------------

def test_schema_keys_are_the_reference_set():
    """Поля и галки групп вместе — тот же набор ключей, что на main; дублей нет."""
    nodes = _all_nodes()
    fields = [k for n in nodes if n.get("type") == "field" for k in (n.get("key"), n.get("key2")) if k]
    toggles = [n["toggle"] for n in nodes if n.get("type") == "group" and n.get("toggle")]
    assert len(fields) == len(set(fields)), "дубли полей схемы"
    assert len(toggles) == len(set(toggles)), "дубли галок групп"
    union = sorted(set(fields) | set(toggles))
    assert union == sorted(REFERENCE_KEYS), (
        "ключи панели разъехались с эталоном: потеряно %s, лишнее %s"
        % (sorted(set(REFERENCE_KEYS) - set(union)), sorted(set(union) - set(REFERENCE_KEYS))))


def test_every_toggle_and_show_if_key_is_in_base():
    """Галка группы и каждый ключ условия показа (рекурсивно) — ключ из styles.BASE."""
    for n in _all_nodes():
        t = n.get("toggle")
        if n.get("type") == "group" and t and t != "disclaimer":
            assert t in styles.BASE, f"галка группы {n.get('id')}: {t!r} не в BASE"
        if "show_if" in n:
            for k in _show_if_keys(n["show_if"]):
                assert k in styles.BASE, f"show_if {n.get('id') or n.get('key')}: {k!r} не в BASE"


def test_intro_glow_and_shadow_flags_are_group_toggles_not_fields():
    """В «Свечении» и «Тени слов» галки — заголовки групп. Поле остаётся лишь одно: intro_fx_glow
    (внутри группы «Accent-строки»), как в задании."""
    toggled = ("intro_glitch_glow", "intro_accent_glow", "intro_hl_glow", "intro_comp_glow",
               "intro_shadow", "intro_glitch_shadow", "intro_back_shadow")
    for k in toggled:
        groups = [n for n in _all_nodes() if n.get("type") == "group" and n.get("toggle") == k]
        assert len(groups) == 1, f"{k}: нужна одна группа-галка, есть {len(groups)}"
        assert not [n for n in _all_nodes() if n.get("type") == "field" and n.get("key") == k
                    and n.get("ctl") == "bool"], f"{k} осталась полем-галкой"
    bool_in_glow = [n["key"] for n in _walk(_by_id("intro.glow").get("items", []), [])
                    if n.get("type") == "field" and n.get("ctl") == "bool"]
    bool_in_shadow = [n["key"] for n in _walk(_by_id("intro.shadow").get("items", []), [])
                      if n.get("type") == "field" and n.get("ctl") == "bool"]
    assert bool_in_glow == ["intro_fx_glow", "intro_dg_with_glow"], bool_in_glow
    assert bool_in_shadow == [], bool_in_shadow


def test_intro_glow_group_order_and_word_glow_condition():
    """Порядок «Свечения»: четыре галки-группы, три ручки слов с условием, «Свечение блока», в конце dg."""
    items = _by_id("intro.glow")["items"]
    order = [it.get("toggle") or it.get("key") for it in items]
    assert order == ["intro_glitch_glow", "intro_accent_glow", "intro_hl_glow",
                     "intro_word_glow_thr", "intro_word_glow_rad", "intro_word_glow_int",
                     "intro_comp_glow", "intro_dg_with_glow"], order
    cond = _by_key("intro_word_glow_thr")["show_if"]
    assert set(_show_if_keys(cond)) == {"intro_glitch_glow", "intro_accent_glow", "intro_fx_glow",
                                        "intro_hl_glow"}
    assert "any" in cond and len(cond["any"]) == 3


def test_shadow_back_fields_moved_and_empty_group_gone():
    """«Тень заднего плана» удалена; её два поля — в «Тени слов» с условием any[тень, строки]."""
    assert not [n for n in _all_nodes() if n.get("id") == "intro.back.shadow"]
    for k in ("back_shadow_op", "back_shadow_soft"):
        f = _by_key(k)
        assert set(_show_if_keys(f["show_if"])) == {"intro_shadow", "intro_back_shadow"}
    parent = _by_id("intro.shadow")
    keys = [it.get("key") or it.get("toggle") for it in parent["items"]]
    assert "back_shadow_op" in keys and "back_shadow_soft" in keys


def test_camera2_zoom_groups_hide_with_their_flags_camera1_keeps_them():
    """2c: Камера 2 — «Наезд и отъезд» и «Сила жёлтых» прячутся по своим галкам. Камера 1 — нет:
    её cam1_take_after_cut / cam1_take_gap и hl_zoom_* Камера 2 берёт запасными без галок Камеры 1."""
    cyc2 = _by_id("cam2.zoom_cycle")
    assert set(_show_if_keys(cyc2["show_if"])) == {"cam2_take_zoom", "cam2_yellow_zoom"}
    assert "show_if" not in _by_id("cam1.zoom_cycle")
    assert _by_id("cam2.zoom_strength")["show_if"] == {"key": "cam2_yellow_zoom", "eq": True}
    assert "show_if" not in _by_id("cam1.zoom_strength")


def test_start_blur_dur_shown_only_with_blur():
    """2d: «Уходит в ноль за» видно только при ненулевой силе размытия."""
    assert _by_key("start_blur_dur")["show_if"] == {"key": "start_blur", "ne": 0}


# ---------------- золотая сборка ----------------

@pytest.fixture()
def xml_subs(tmp_path):
    dst = str(tmp_path / "timeline.xml")
    with gzip.open(os.path.join(HERE, "fixtures", "timeline_subs.xml.gz"), "rb") as g, \
            open(dst, "wb") as f:
        shutil.copyfileobj(g, f)
    return dst


def test_default_style_build_matches_golden(xml_subs, tmp_path):
    """Сборка со стилем по умолчанию побайтно равна golden_geometry.jsx: схема не меняет .jsx."""
    from tests.test_geometry_python import _build as _golden_build, _mask_assets
    golden_path = os.path.join(HERE, "fixtures", "golden_geometry.jsx")
    golden = _mask_assets(open(golden_path, "r", encoding="utf-8-sig").read())
    base_jsx = _mask_assets(_golden_build(xml_subs, tmp_path, {}))
    assert base_jsx == golden, "сборка с дефолтным стилем разошлась с golden_geometry.jsx"


# ---------------- node: условия показа и галки ----------------

_CONDITIONS = r"""
const out = {};
CURSTYLE = {};
out.defaultTrue = stShowIfOk({key: 'intro_glitch_shadow', eq: true});      // нет в стиле -> base True
out.defaultNe0 = stShowIfOk({key: 'start_blur', ne: 0});                   // нет в стиле -> base 0 -> скрыто
out.stValBase = stVal('intro_shadow');                                      // base False
CURSTYLE = {start_blur: null};
out.nullIsBase = stShowIfOk({key: 'start_blur', ne: 0});                   // null -> base 0 -> скрыто
CURSTYLE = {start_blur: 5};
out.neSet = stShowIfOk({key: 'start_blur', ne: 0});                        // 5 != 0 -> видно
CURSTYLE = {intro_glitch_shadow: false, intro_shadow: false, intro_back_shadow: false};
const anyCond = {any: [{key: 'intro_shadow', eq: true}, {key: 'intro_glitch_shadow', eq: true},
                       {key: 'intro_back_shadow', eq: true}]};
out.anyAllOff = stShowIfOk(anyCond);                                        // все выключены -> скрыто
CURSTYLE.intro_back_shadow = true;
out.anyOneOn = stShowIfOk(anyCond);                                         // одна включена -> видно
CURSTYLE = {intro_glitch_glow: false, intro_hl_glow: false, intro_accent_glow: true, intro_fx_glow: true};
const hl = {any: [{key: 'intro_glitch_glow', eq: true},
                  {all: [{key: 'intro_accent_glow', eq: true}, {key: 'intro_fx_glow', eq: true}]},
                  {key: 'intro_hl_glow', eq: true}]};
out.nestedAllOn = stShowIfOk(hl);                                           // any: вложенный all истинен
CURSTYLE.intro_fx_glow = false;
out.nestedAllOff = stShowIfOk(hl);                                          // вложенный all ложен -> скрыто
out.allEmpty = stShowIfOk({all: []});
out.anyEmpty = stShowIfOk({any: []});
CURSTYLE = {intro_glitch_glow: false};
out.isNodeOff = isNodeOn({toggle: 'intro_glitch_glow'});
CURSTYLE = {};
out.isNodeDefault = isNodeOn({toggle: 'intro_glitch_glow'});                // нет в стиле -> base True
console.log(JSON.stringify(out));
"""


@node
def test_show_if_conditions_and_base_default(tmp_path):
    """stShowIfOk: any / all / вложенные / ne; ключ без значения в стиле берётся из base."""
    res = _run_node(tmp_path, "fold_conditions.js", DOM_STUB + _CONDITIONS)
    assert res["defaultTrue"] is True, "ключ без значения должен браться из base (галка по умолчанию on)"
    assert res["defaultNe0"] is False, "start_blur нет в стиле: base 0, ne 0 — скрыто"
    assert res["stValBase"] is False
    assert res["nullIsBase"] is False, "null трактуется как отсутствие: берётся base"
    assert res["neSet"] is True
    assert res["anyAllOff"] is False and res["anyOneOn"] is True
    assert res["nestedAllOn"] is True and res["nestedAllOff"] is False
    assert res["allEmpty"] is True and res["anyEmpty"] is False
    assert res["isNodeOff"] is False and res["isNodeDefault"] is True


# ---------------- Chrome: видимость и Tab ----------------

def _set_shadow_flags(glitch, shadow, back):
    return {"op": "eval", "js": (
        "(()=>{CURSTYLE=Object.assign({},STSCHEMA.base,{intro_glitch_shadow:%s,intro_shadow:%s,"
        "intro_back_shadow:%s});fillStyleFields();stFocusGroup('intro.shadow');return true;})()"
        % ("true" if glitch else "false", "true" if shadow else "false", "true" if back else "false"))}


@pytest.mark.xdist_group("chrome")
@chrome_stand
def test_chrome_shadow_dir_hides_without_flags_and_shows_with_group_toggle(tmp_path):
    """Все три галки тени сняты — «направление» невидимо; галка «У слов с глитчем» — видно."""
    res = run_steps(tmp_path, _style_steps() + [
        _set_shadow_flags(False, False, False),
        {"op": "eval", "name": "hidden", "js":
            "document.getElementById('strow_intro_shadow_dir').style.display"},
        {"op": "eval", "js": "document.getElementById('st_intro_glitch_shadow').click();true"},
        {"op": "eval", "name": "shown", "js":
            "[document.getElementById('strow_intro_shadow_dir').style.display,"
            " document.getElementById('st_intro_shadow_dir_val').offsetParent!==null]"},
    ])
    assert res["hidden"] == "none", res
    assert res["shown"][0] == "" and res["shown"][1] is True, res


@pytest.mark.xdist_group("chrome")
@chrome_stand
def test_chrome_tab_moves_to_next_visible_value_and_shift_tab_back(tmp_path):
    """Tab из открытого «направления» открывает ввод следующего видимого значения (выделен текст);
    Shift+Tab возвращает назад; поля скрытой тени Tab не заходит."""
    res = run_steps(tmp_path, _style_steps() + [
        _set_shadow_flags(True, False, False),
        {"op": "eval", "js": "document.getElementById('st_intro_shadow_dir_val')._stOpenEdit();true"},
        {"op": "key", "key": "Tab", "vk": 9},
        {"op": "eval", "name": "afterTab", "js":
            "(()=>{const a=document.activeElement;return [a.id,a.selectionStart,a.selectionEnd,a.value.length]})()"},
        {"op": "key", "key": "Tab", "vk": 9, "mod": 8},
        {"op": "eval", "name": "afterShiftTab", "js": "document.activeElement.id"},
        # Дошли до «мягкости» тени: back_shadow_* скрыты (тень на всех и строки выключены) —
        # Tab обязан перескочить их, а не встать в скрытое поле
        {"op": "eval", "js": "document.getElementById('st_intro_shadow_soft_val')._stOpenEdit();true"},
        {"op": "key", "key": "Tab", "vk": 9},
        {"op": "eval", "name": "skipHidden", "js":
            "(()=>{const a=document.activeElement;return [a.id,a.tagName,a.offsetParent!==null,"
            " a.id.indexOf('back_shadow')]})()"},
    ])
    tab_id, sel_start, sel_end, vlen = res["afterTab"]
    assert tab_id == "st_intro_shadow_dist_input", res
    assert sel_start == 0 and sel_end == vlen, "текст следующего значения должен быть выделен"
    assert res["afterShiftTab"] == "st_intro_shadow_dir_input", res
    # Фокус: либо следующее видимое поле ввода, либо остался на значении (края списка нет среди
    # видимых после «мягкости»). Главное — не на скрытом поле и не потерян (body).
    sk_id, tag, visible, back_idx = res["skipHidden"]
    assert tag != "BODY" and visible and back_idx == -1, res


@pytest.mark.xdist_group("chrome")
@chrome_stand
def test_chrome_escape_keeps_old_value_and_does_not_confirm(tmp_path):
    """Esc после ввода другого числа: значение в CURSTYLE прежнее, stFieldEdit не вызван.
    Флаг editing снимается в cancelEdit до возврата фокуса — blur не подтверждает откат."""
    res = run_steps(tmp_path, _style_steps() + [
        _set_shadow_flags(True, False, False),
        {"op": "eval", "name": "before", "js": "CURSTYLE.intro_shadow_dist"},
        {"op": "eval", "js": (
            "(()=>{window.__fe=0;window.__origFE=stFieldEdit;"
            "stFieldEdit=function(f){window.__fe++;return window.__origFE.apply(this,arguments)};return true})()")},
        {"op": "eval", "js": "document.getElementById('st_intro_shadow_dist_val')._stOpenEdit();true"},
        {"op": "text", "text": "42"},
        {"op": "key", "key": "Escape", "vk": 27},
        {"op": "eval", "name": "after", "js": (
            "[CURSTYLE.intro_shadow_dist, window.__fe,"
            " document.getElementById('st_intro_shadow_dist_val').textContent]")},
    ])
    assert res["after"][0] == res["before"], res
    assert res["after"][1] == 0, "Esc не должен подтверждать ввод: stFieldEdit вызван %s раз" % res["after"][1]
    assert res["after"][2] == str(res["before"]), res


@pytest.mark.xdist_group("chrome")
@chrome_stand
def test_chrome_layer_accordion_opening_one_collapses_the_others(tmp_path):
    """В превью раскрыт один слой: «Интро» раскрыли — «Субтитры» (был открыт по умолчанию) свернулись."""
    res = run_steps(tmp_path, _style_steps() + [
        {"op": "eval", "name": "inAew", "js": "stInAew()"},
        {"op": "eval", "js": "document.querySelector('.stlayer[data-tw=\"intro\"]').click();true"},
        {"op": "eval", "name": "after", "js": (
            "[isExpanded('intro'), isExpanded('subs'),"
            " document.getElementById('stbody_intro').style.display,"
            " document.getElementById('stbody_subs').style.display,"
            " document.querySelector('.stlayer[data-tw=\"subs\"] .sttw').getAttribute('aria-expanded')]")},
    ])
    assert res["inAew"] is True, "панель должна стоять в окне превью"
    intro_on, subs_on, intro_disp, subs_disp, subs_aria = res["after"]
    assert intro_on is True and subs_on is False, res
    assert intro_disp == "" and subs_disp == "none" and subs_aria == "false", res


@pytest.mark.xdist_group("chrome")
@chrome_stand
def test_chrome_aew_panel_scroll_gutter_overscroll_and_sticky_layer_row(tmp_path):
    """В превью: полоса прокрутки с местом (gutter stable), overscroll contain, строка раскрытого
    слоя прилипает к верху панели после прокрутки на 300px."""
    res = run_steps(tmp_path, _style_steps() + [
        {"op": "eval", "name": "css", "js": (
            "(()=>{const cs=getComputedStyle(document.getElementById('stpanel'));"
            "return [cs.scrollbarGutter, cs.overscrollBehaviorY]})()")},
        {"op": "eval", "js": "document.querySelector('.stlayer[data-tw=\"intro\"]').click();true"},
        # раскрываем группы слоя: одна строка слоя дала бы мало содержимого для прокрутки
        {"op": "eval", "js": (
            "(()=>{document.querySelectorAll('#stbody_intro .stgroup').forEach((r)=>{"
            "const tw=r.querySelector('.sttw');"
            "if(tw&&tw.getAttribute('aria-expanded')!=='true')r.click();});return true})()")},
        {"op": "wait", "ms": 900},   # докрутка к раскрытому идёт плавно
        {"op": "eval", "js": "(()=>{const h=document.getElementById('stpanel');h.scrollTop=300;return true})()"},
        {"op": "wait", "ms": 200},
        {"op": "eval", "name": "scroll", "js": (
            "(()=>{const h=document.getElementById('stpanel');"
            "return [h.scrollHeight-h.clientHeight, h.scrollTop]})()")},
        {"op": "eval", "name": "sticky", "js": (
            "(()=>{const h=document.getElementById('stpanel');"
            "const r=document.querySelector('.stlayer[data-tw=\"intro\"]');"
            "return r.getBoundingClientRect().top-h.getBoundingClientRect().top})()")},
    ])
    assert res["css"] == ["stable", "contain"], res
    room, top = res["scroll"]
    assert room > 300 and top == 300, "панель должна прокручиваться дальше 300px: %s" % res["scroll"]
    assert abs(res["sticky"]) <= 1, "строка слоя должна стоять у верха панели: %s" % res["sticky"]


@pytest.mark.xdist_group("chrome")
@chrome_stand
def test_chrome_escape_in_number_input_keeps_the_preview_window_open(tmp_path):
    """Esc в открытом вводе числа отменяет ввод, но окно превью (#mbInserts) остаётся открытым:
    обработчик Esc окна не должен получать событие из поля."""
    res = run_steps(tmp_path, _style_steps() + [
        _set_shadow_flags(True, False, False),
        {"op": "eval", "name": "openBefore", "js": "document.getElementById('mbInserts').classList.contains('on')"},
        {"op": "eval", "name": "before", "js": "CURSTYLE.intro_shadow_dist"},
        {"op": "eval", "js": "document.getElementById('st_intro_shadow_dist_val')._stOpenEdit();true"},
        {"op": "text", "text": "42"},
        {"op": "key", "key": "Escape", "vk": 27},
        {"op": "eval", "name": "after", "js": (
            "[document.getElementById('mbInserts').classList.contains('on'),"
            " CURSTYLE.intro_shadow_dist,"
            " document.getElementById('st_intro_shadow_dist_input').style.display]")},
    ])
    assert res["openBefore"] is True, "окно превью должно быть открыто до Esc"
    win_on, value, input_disp = res["after"]
    assert win_on is True, "Esc в поле закрыл окно превью"
    assert value == res["before"], res
    assert input_disp == "none", "ввод не закрылся"
