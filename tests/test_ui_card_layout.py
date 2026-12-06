# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
r"""Вид окон и карточек на НАСТОЯЩЕМ Chrome: прокрутка по карточке, узкая карточка вставки,
тексты шага 1, порядок наложения окон, корзина во вкладке «Инструменты».

Страница — та же, что отдаёт сервер (static/app/*.js, templates/index.html, static/app.css),
открытая из file:// с заглушкой /api (tests/_chrome_stand.py). Колесо мыши — настоящее событие
браузера (op "wheel" в tests/_chrome_driver.js).

Группа xdist_group("chrome"): стенд идёт в одном воркере (-n auto --dist loadgroup).

Мутации (проверены при написании):
- снять scroll-snap-stop у карточек -> test_wheel_moves_one_card_not_several;
- убрать z-index из openModal (все окна на одном CSS-z) -> test_last_opened_modal_is_on_top;
- вернуть корзину в поток строки (`.inscard .insdel` -> position:static) ->
  test_card_height_at_narrow_host_matches_wide_and_trash_is_in_corner.
"""
import pytest

from _chrome_stand import chrome_stand, run_steps

pytestmark = [pytest.mark.xdist_group("chrome"), chrome_stand]

# Карточки вставок — тот же рендер, что в приложении (renderInsHost), на синтетических данных.
SETUP_CARDS = """(()=>{
  LANG='ru';
  const ins=[];
  for(let k=0;k<__N__;k++) ins.push({type:'photo',media:(k%2?'':'D:/lib/kofe_very_long_file_name_example_'+k+'.jpg'),libAuto:(k===0),query:'coffee cup '+k,
    start_sec:10+k*3,duration_sec:2,x:0,y:0,sc:100,mw:100,mh:100,nobg:false,plate:false,mosaic:false,prompt:''});
  CURSTYLE={insert_fx:'card'};   // как в приложении по умолчанию: у фото есть поля маски W/H
  AICFG={active_image:'m',active_video:'__off__'};   // кнопки генерации 1/2 — как у пользователя с ИИ-картинками
  CLIPS=[{xml:'D:/p/A.xml',name:'A',status:{},job:defJob(),inserts:ins}];
  curIns=0; openModal('mbInserts'); renderInsHost(); return true;})()"""


def _cards(n):
    return SETUP_CARDS.replace("__N__", str(n))


# ============== 1. КОЛЕСО — ОДНА КАРТОЧКА ==============
def test_wheel_moves_one_card_not_several(tmp_path):
    """Список вставок прокручивается по карточке: одно колесо (100 px, одна «насечка») от верха
    ставит верх второй карточки к верху списка; программный выбор карточки оставляет её видимой.
    Снап задан на самих элементах: контейнер — mandatory, карточки — start и stop:always.

    Мутация: снять scroll-snap-stop у карточек — проверяется вычисленным стилем (в этом стенде
    колесо на 300 px снапится к ближайшей карточке и без stop, поэтому по прокрутке мутация не видна).
    """
    res = run_steps(tmp_path, [
        {"op": "eval", "js": _cards(4)},
        {"op": "eval", "js": "(()=>{const h=$('insHost');h.style.maxHeight='300px';h.scrollTop=0;return true;})()"},
        {"op": "wait", "ms": 300},
        {"op": "wheel", "sel": "#insHost", "dy": 100},
        {"op": "wait", "ms": 900},
        {"op": "eval", "name": "wheel", "js": (
            "(()=>{const h=$('insHost');const c=h.querySelectorAll('.inscard')[1];"
            "const off=c.getBoundingClientRect().top-h.getBoundingClientRect().top+h.scrollTop;"
            "return {scrollTop:h.scrollTop,off:off,pad:parseFloat(getComputedStyle(h).scrollPaddingTop)||0};})()")},
        {"op": "eval", "name": "styles", "js": (
            "(()=>{const h=$('insHost');const c=h.querySelector('.inscard');const cs=getComputedStyle(c);"
            "return {host:getComputedStyle(h).scrollSnapType,align:cs.scrollSnapAlign,stop:cs.scrollSnapStop};})()")},
        # программная прокрутка к выбранной карточке (как у клика по блоку на таймлайне): видна целиком
        {"op": "eval", "js": (
            "(()=>{const h=$('insHost');h.querySelectorAll('.inscard')[3].scrollIntoView({block:'nearest'});return true;})()")},
        {"op": "wait", "ms": 900},
        {"op": "eval", "name": "prog", "js": (
            "(()=>{const h=$('insHost');const hr=h.getBoundingClientRect();const c=h.querySelectorAll('.inscard')[3];"
            "const r=c.getBoundingClientRect();return {top:r.top-hr.top,bottom:r.bottom-hr.top,vh:hr.height};})()")},
    ])
    w = res["wheel"]
    assert abs(w["scrollTop"] - (w["off"] - w["pad"])) <= 2, res
    assert w["scrollTop"] > 0, res
    assert res["styles"] == {"host": "y mandatory", "align": "start", "stop": "always"}, res
    p = res["prog"]
    assert p["top"] >= -1 and p["bottom"] <= p["vh"] + 1, res


# ============== 2. УЗКАЯ КАРТОЧКА ВСТАВКИ ==============
# Замер шрифтов: строки меряем после document.fonts.ready и в обоих языках — ширины подписей
# в английском интерфейсе другие (scale, Duration), и прежний замер на русском их не ловил.
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_card_height_at_narrow_host_matches_wide_and_trash_is_in_corner(tmp_path, lang):
    """#insHost 576 и 760 px: и карточка, и её верхняя строка (.top) — той же высоты, что на
    широком окне (±2 px), в обоих языках. Корзина — внутри карточки, в правом верхнем углу,
    не перекрывает поля верхней строки.

    Порог (680 px содержимого карточки) — по замеру, см. комментарий в app.css. В узком режиме
    метка типа — значок, время — без длительности (она в подсказке времени), зазор 6 px.
    Замер ширин (окно 1000, host 576, en): .top в узком режиме — 500 px при доступных 514.
    Мутация: вернуть длительность в узкий режим (`.insTime .inslbl{display:inline}`) — верхняя
    строка переносится и durHidden ложно, тест падает.
    """
    res = run_steps(tmp_path, [
        {"op": "eval", "js": _cards(2)},
        {"op": "eval", "name": "fonts", "js": (
            "document.fonts.ready.then(()=>{window.rowLines=c=>Math.round(c.querySelector('.insrow').offsetHeight);return true;})")},
        {"op": "eval", "js": "(async()=>{await document.fonts.ready;setLang('%s',false);renderInsHost();return true;})()" % lang},
        {"op": "wait", "ms": 300},
        {"op": "eval", "name": "wide", "js": (
            "(()=>{$('insHost').style.width='900px';const c=$('insHost').querySelector('.inscard');"
            "return {card:c.offsetHeight,top:c.querySelector('.top').offsetHeight,row:rowLines(c)};})()")},
        {"op": "eval", "name": "n576", "js": (
            "(()=>{$('insHost').style.width='576px';const c=$('insHost').querySelector('.inscard');"
            "return {card:c.offsetHeight,top:c.querySelector('.top').offsetHeight,row:rowLines(c)};})()")},
        {"op": "eval", "name": "t576", "js": (
            "(()=>{const c=$('insHost').querySelector('.inscard');const cr=c.getBoundingClientRect();"
            "const d=c.querySelector('.insdel').getBoundingClientRect();"
            "const kids=[...c.querySelectorAll('.top>*:not(.insdel)')].map(e=>e.getBoundingClientRect());"
            "return {inside:d.left>=cr.left&&d.right<=cr.right&&d.top>=cr.top&&d.bottom<=cr.bottom,"
            "corner:(cr.right-d.right)<=12&&(d.top-cr.top)<=12,"
            "overlap:kids.some(r=>r.left<d.right&&r.right>d.left&&r.top<d.bottom&&r.bottom>d.top),"
            "durHidden:getComputedStyle(c.querySelector('.insTime .inslbl')).display==='none',"
            "durTip:c.querySelector('.insTime').dataset.t,"
            "typeHidden:getComputedStyle(c.querySelector('.badge .inslbl')).display==='none'};})()")},
        {"op": "eval", "name": "n760", "js": (
            "(()=>{$('insHost').style.width='760px';const c=$('insHost').querySelector('.inscard');"
            "return {card:c.offsetHeight,top:c.querySelector('.top').offsetHeight,row:rowLines(c)};})()")},
        {"op": "eval", "name": "t760", "js": (
            "(()=>{const c=$('insHost').querySelector('.inscard');const cr=c.getBoundingClientRect();"
            "const d=c.querySelector('.insdel').getBoundingClientRect();"
            "return {inside:d.left>=cr.left&&d.right<=cr.right&&d.top>=cr.top&&d.bottom<=cr.bottom,"
            "corner:(cr.right-d.right)<=12&&(d.top-cr.top)<=12};})()")},
    ])
    w = res["wide"]
    assert w["row"] <= 34, (lang, "широкая строка кнопок не в одну линию", res)   # одна линия = 32 px
    for k in ("n576", "n760"):
        assert abs(res[k]["card"] - w["card"]) <= 2, (lang, k, res)
        assert abs(res[k]["top"] - w["top"]) <= 2, (lang, k, res)   # верхняя строка — одна линия
        assert abs(res[k]["row"] - w["row"]) <= 2, (lang, k, "ряд кнопок переносится (карточка с меткой «авто»)", res)
    assert res["t576"]["inside"] and res["t576"]["corner"] and not res["t576"]["overlap"], res
    assert res["t760"]["inside"] and res["t760"]["corner"], res
    # в узком режиме длительность и название типа — не на строке, а в подсказке и aria-label
    assert res["t576"]["durHidden"] and res["t576"]["typeHidden"], res
    assert "2" in res["t576"]["durTip"], res


# ============== 3. ПОСЛЕДНЕЕ ОТКРЫТОЕ ОКНО — ВСЕГДА СВЕРХУ ==============
def test_last_opened_modal_is_on_top(tmp_path):
    """Настройки ИИ открыты; окно подтверждения, открытое поверх, попадает в центр окна именно
    своим содержимым (elementFromPoint), а не настройками. z-index окна подтверждения больше.

    Мутация: убрать z-index из openModal (все окна на одном CSS-z) — подтверждение уходит под
    настройки, и центр окна отдаёт элемент настроек.
    """
    res = run_steps(tmp_path, [
        {"op": "eval", "js": "(()=>{openModal('mbAISettings');return true;})()"},
        {"op": "wait", "ms": 250},
        {"op": "eval", "js": "(()=>{askConfirm('проверка наложения');return true;})()"},
        {"op": "wait", "ms": 250},
        {"op": "eval", "name": "top", "js": (
            "(()=>{const m=document.querySelector('#mbConfirm .modal');const r=m.getBoundingClientRect();"
            "const e=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);"
            "return {inside:m.contains(e),z:parseInt($('mbConfirm').style.zIndex,10),"
            "zAi:parseInt($('mbAISettings').style.zIndex,10)};})()")},
        {"op": "eval", "js": "(()=>{closeModal('mbConfirm');return true;})()"},
        {"op": "wait", "ms": 150},
        {"op": "eval", "name": "after", "js": "$('mbConfirm').style.zIndex"},
    ])
    top = res["top"]
    assert top["inside"] is True, res
    assert top["z"] > top["zAi"], res
    assert res["after"] == "", res   # закрытое окно снимает свой z-index


# ============== 4. КОРЗИНА — ВО ВКЛАДКЕ «ИНСТРУМЕНТЫ» ==============
def test_trash_is_in_tools_tab_and_its_count_refreshes_there(tmp_path):
    """«Очистить корзину» лежит внутри вкладки «Инструменты», а сводка корзины пересчитывается
    при заходе на эту вкладку (раньше — на «Нарезке»)."""
    res = run_steps(tmp_path, [
        {"op": "eval", "js": (
            "(()=>{window.__api['/api/trash_empty']=()=>({ok:true,entries:3,bytes:1073741824});"
            "openModal('mbAISettings');$('ai_outdir').value='D:/out';return true;})()")},
        {"op": "eval", "js": "(()=>{aiSetTab('cut');return true;})()"},
        {"op": "wait", "ms": 200},
        {"op": "eval", "name": "cut", "js": "$('trashSum').textContent"},
        {"op": "eval", "js": "(()=>{aiSetTab('tools');return true;})()"},
        {"op": "wait", "ms": 400},
        {"op": "eval", "name": "tools", "js": (
            "({inTools:$('aistab_tools').contains($('trashEmptyBtn')),"
            "inCut:$('aistab_cut').contains($('trashEmptyBtn')),sum:$('trashSum').textContent})")},
    ])
    assert res["tools"]["inTools"] is True and res["tools"]["inCut"] is False, res
    assert "3" in res["tools"]["sum"], res          # сводка пересчитана при заходе на «Инструменты»
    assert res["cut"] == "—", res                    # на «Нарезке» сухой прогон уже не идёт


# ============== 5. ШАГ 1 — ТОЛЬКО КРИТИЧНЫЕ ПОДПИСИ ==============
LIT_QUEUE = "Пары камер для нарезки добавляются в очередь кнопками «В очередь», «Авто-пары по имени» или «Подбор по звуку»."


def test_step1_info_lines_moved_to_tooltips(tmp_path):
    """Папки камер, очередь и сводка ИИ не видны строками: «Папки» и сводка — в подсказках
    кнопок «Пересканировать папки» и «ИИ-нарезка»; пустая очередь — без блока, объяснение — в «!»
    секции «Проект». Подписи сравниваются с t() страницы: язык стенда не важен."""
    res = run_steps(tmp_path, [
        {"op": "eval", "js": (
            "(()=>{window.__api['/api/cams']=()=>({dirs:[{name:'камера1',path:'D:/p/камера1',files:['a.mp4','b.mp4']}],"
            "outdir:'D:/out',base:'D:/p'});return true;})()")},
        {"op": "eval", "js": "(async()=>{await loadCams();return true;})()"},
        {"op": "eval", "js": (
            "(()=>{AICFG={active:'m1',cut_path:'text',reasoning_effective:{},reasoning_steps:{},step_profiles:{}};"
            "cutSummary();QUEUE=[];renderQueue();return true;})()")},
        {"op": "eval", "name": "st", "js": (
            "(()=>{const tip=[...document.querySelectorAll('h2 .i')].find(e=>e.dataset.t===t(%s));"
            "return {caminfoText:$('caminfo').textContent,caminfoShown:getComputedStyle($('caminfo')).display!=='none',"
            "rescan:$('rescanbtn').dataset.t,runai:$('runai').dataset.t,ii:t('ИИ: '),folders:t('Папки: '),"
            "cutsum:!!document.getElementById('cutsum'),qtempty:!!document.getElementById('qtempty'),"
            "qtShown:getComputedStyle($('qt')).display!=='none',projTip:tip?tip.dataset.t:''};})()" % _js_str(LIT_QUEUE))},
    ])["st"]
    assert res["caminfoText"] == "" and res["caminfoShown"] is False, res
    assert res["rescan"].startswith(res["folders"]) and "камера1 (2)" in res["rescan"], res
    assert res["runai"].startswith(res["ii"]), res
    assert res["cutsum"] is False and res["qtempty"] is False, res
    assert res["qtShown"] is False, res
    assert res["projTip"] != "", "объяснение пустой очереди не попало в «!» секции «Проект»: %r" % res


def _js_str(s):
    import json
    return json.dumps(s, ensure_ascii=False)
