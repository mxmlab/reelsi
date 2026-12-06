# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Окно «Настройки» → «Подключения»: форма профиля по утверждённому макету.

Что было и почему переделано (скриншот владельца): большие круглые кнопки вперемешку
с квадратной, «Одновременных запросов» и «Доп. заголовки» на виду, колонка уходила
вниз за край модалки — до «Сохранить» приходилось долистывать всю форму, а список
профилей и форма стояли в одной колонке друг под другом.

Как стало:

- список профилей — колонкой слева, форма — справа;
- тело формы (`.conn-body`) прокручивается ВНУТРИ, подвал (`.conn-foot`) закреплён
  внизу колонки и виден всегда: панель вкладки не прокручивается целиком
  (`#aistab_models{display:flex;flex-direction:column;overflow:hidden}`), а высоты
  идут цепочкой с `min-height:0` — иначе flex-элемент не сжимается меньше
  содержимого и подвал уезжает вниз;
- подписи — узкой колонкой слева (`.conn-row` — сетка `92px minmax(0,1fr)`), поля
  сжимаются, а не распирают форму за правый край окна;
- кнопки одной формы и прямоугольные (`var(--r)`, без «пилюль»), главная одна —
  «Сохранить»; значки — с `data-t` и `aria-label`;
- «Проверить» пишет результат РЯДОМ с кнопкой (`#connTestRes`), а не тостом, и
  гаснет, как только тронули поля;
- редкие ручки (заголовки, одновременные запросы) убраны в свёрнутое «Дополнительно»;
- адрес спрашивается только у провайдера «свой URL» — у остальных он известен.

Подключения и профили разведены по двум формам: сверху провайдер, адрес и ключ
(`save_connection`), ниже подключение из списка и модель (`save_profile`). Поля
провайдера и ключа сохранили прежние id — их находит и стережёт соседний код.

Числа раскладки берутся ИЗ CSS и разметки, а не из головы: ширина колонки профилей,
подписей, отступы и потолок модалки вычитаются из окна 1366×768 и 1920×1080 —
«ни одного элемента правее окна» проверяется арифметикой, а не глазом.

Поведение формы проверяется на БОЕВОМ `static/app/10-settings.js` под node (мини-DOM
из `tests/test_style_panel_js.py`): выбор профиля, признак несохранённых правок,
«Отмена», «Проверить» с результатом у кнопки и тело запроса при сохранении.

Мутация: убрать `flex:none` из правила `.conn-foot` — падает
`test_body_scrolls_and_the_footer_stays_pinned` (подвал начинает сжиматься и уезжает
вместе с прокруткой).

Запуск: py -3.10 -m pytest tests/test_conn_window.py -q
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from test_style_panel_js import DOM_STUB  # noqa: E402

HTML = os.path.join(ROOT, "templates", "index.html")
CSS = os.path.join(ROOT, "static", "app.css")
SETTINGS_JS = os.path.join(ROOT, "static", "app", "10-settings.js")
CORE_JS = os.path.join(ROOT, "static", "app", "00-core.js")

node = pytest.mark.skipif(not shutil.which("node"), reason="требуется node в PATH")


def _read(path: str) -> str:
    return io.open(path, encoding="utf-8").read()


def _rule(css: str, selector: str) -> str:
    """Тело правила по селектору без пробелов (как в соседних CSS-тестах)."""
    m = re.search(re.escape(selector) + r"\{([^}]+)\}", css)
    assert m, "в app.css нет правила %s" % selector
    return m.group(1)


def _px(css: str, selector: str, prop: str) -> int:
    """Число пикселей из свойства правила: отступы, промежутки, ширина подписи."""
    rule = _rule(css, selector)
    m = re.search(re.escape(prop) + r":\s*(\d+)px", rule)
    assert m, "в правиле %s не нашлось %s: %s" % (selector, prop, rule)
    return int(m.group(1))


def _basis(css: str, selector: str) -> int:
    """Ширина колонки из `flex:0 0 Npx` — так заданы колонка вкладок и список профилей."""
    rule = _rule(css, selector)
    m = re.search(r"flex:0 0 (\d+)px", rule)
    assert m, "колонка %s больше не фиксированной ширины: %s" % (selector, rule)
    return int(m.group(1))


def _fn(src: str, marker: str) -> str:
    """Тело функции от `marker` до парной закрывающей скобки."""
    assert marker in src, "не нашёл в исходнике: %s" % marker
    start = src.index(marker)
    i = src.index("{", start)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start:j + 1]
    raise AssertionError("не закрылась скобка у %s" % marker)


def _models_tab(html: str) -> str:
    """Кусок разметки вкладки «Подключения» — от её id до закрывающего комментария."""
    start = html.index('id="aistab_models"')
    end = html.index("/aistab_models", start)
    return html[start:end]


def _run_node(tmp_path: Any, name: str, body: str) -> Any:
    """Стенд под node: мини-DOM + боевой 10-settings.js + сценарий."""
    path = str(tmp_path / name)
    src = (DOM_STUB + _browser_globals() + _form_dom() + _read(SETTINGS_JS) + "\n" + body)
    with io.open(path, "w", encoding="utf-8") as f:
        f.write(src)
    p = subprocess.run(["node", path], capture_output=True, text=True,
                       encoding="utf-8-sig", errors="replace", timeout=120)
    assert p.returncode == 0, (p.stderr or p.stdout).strip()[:900]
    lines = [x.strip() for x in p.stdout.strip().splitlines() if x.strip()]
    assert lines, "node ничего не вывел"
    return json.loads(lines[-1])


def _browser_globals() -> str:
    """Мелочи из 00-core.js: те же по смыслу, что в браузере.

    `t` подставляет `{n}` — подпись «✓ работает · {ms} мс» без подстановки не
    проверить: миллисекунды в ней и есть результат. `toast` копит вызовы: стенд
    доказывает, что результат проверки уходит в поле, а не во всплывашку.
    """
    return r"""
const TOASTS=[];
global.toast=(s)=>{TOASTS.push(String(s));};
global.t=(s,p)=>String(s).replace(/\{(\w+)\}/g,(m,k)=>(p&&p[k]!=null)?String(p[k]):m);
global.errText=(e)=>(e&&e.error)?String(e.error):String(e);
global.$=(id)=>document.getElementById(id);
global.val=(id)=>{const el=$(id);return el?el.value:'';};
__ESC__
""".replace("__ESC__", _fn(_read(CORE_JS), "function esc("))


def _form_dom() -> str:
    """Узлы формы — те же id, что находит боевой код в index.html.

    Мини-DOM отдаёт null на id, которого никто не создал (как браузер), поэтому
    список ведётся по коду: два списка (`connList`, `aisList`), форма подключения
    (`conn_*`, а провайдер/адрес/ключ/заголовки — прежние `ais_*`), форма профиля
    (`ais_conn`, `ais_model`, `ais_concurrency`) и подвалы `#connDirty`/`#aisStatus`/`#conn_status`.
    """
    return r"""
resetDom();
function mk(tag,id){
  const e=document.createElement(tag);
  if(id)e.id=id;
  let v='';
  Object.defineProperty(e,'value',{get:()=>v,set:(x)=>{v=(x==null?'':String(x));},configurable:true});
  document.body.appendChild(e);
  return e;
}
['connList','connSec','conn_name','conn_del','conn_check','conn_res','conn_dirty','conn_status',
 'conn_url_row','ais_provider','ais_url','ais_key','ais_headers','ais_key_warn',
 'aisList','ais_name','ais_conn','ais_model','ais_concurrency','aisDel','aisClone','aisActive',
 'aisStatus','ais_reas','connTestRes','connDirty','connBody'].forEach((id)=>mk('div',id));
mk('datalist','ais_models').options=[];
"""


# Сценарий: два подключения (ключ вводится один раз) и профили, которые на них ссылаются.
# Один профиль старого формата — проверяем, что он открывается с подписью и без подключения.
STAND = r"""
const CONNS={
  'OpenRouter':{provider:'openrouter',base_url:'https://openrouter.ai/api/v1',api_key:'••••3333'},
  'CommandCode':{provider:'openai',base_url:'https://api.commandcode.ai/provider/v1',
    api_key:'••••••••',headers:{'X-Test':'1'}}};
const PROFILES={
  'CommandCode':{connection:'CommandCode',model:'meta/muse-spark-1.3-contributor',concurrency:2},
  'Flux 2 Pro':{connection:'OpenRouter',model:'google/gemini-3.1-flash'}};
const ACTIVE='CommandCode';
AICFG={active:ACTIVE,profiles:PROFILES,connections:CONNS,active_omni:'__local__',active_image:'__off__',
  image_rembg:true,glitch_glow:'builtin',
  presets:{openai:{base_url:'',models:[],label:'OpenAI-совместимый (свой URL)'},
    openrouter:{base_url:'https://openrouter.ai/api/v1',models:[],label:'OpenRouter'},
    lmstudio:{base_url:'http://localhost:1234/v1',models:[],label:'LM Studio (локально)'}},
  reasoning_models:[],reasoning_examples:[]};
// Списки шагов и видео — не предмет этого стенда (у них свои сторожа), а тянут
// половину интерфейса: подменяем, чтобы сценарий говорил только о двух формах.
fillAIProfileSelects=function(){};

const NET=[];
let TEST_ERROR=false;
let CHECK_ERROR=false;
global.askConfirm=async()=>true;
function answer(){return {active:ACTIVE,profiles:PROFILES,connections:CONNS,active_omni:'__local__',
  active_image:'__off__',image_rembg:true,glitch_glow:'builtin'};}
global.fetch=async(url,opts)=>{
  const body=JSON.parse((opts&&opts.body)||'{}');
  NET.push({url:String(url),body:(opts&&opts.body)||''});
  const ok=(o)=>({ok:true,json:async()=>o});
  if(url==='/api/ai_test'){
    if(TEST_ERROR)return ok({error:'нет ключа API'});
    return ok({ok:true,ms:123});}
  if(url==='/api/ai_models'){
    if(CHECK_ERROR)return ok({error:'нет ключа API'});
    return ok({ok:true,models:['a/one','b/two'],reasoning_models:[],efforts:{},default_enabled:{},
      caps:{},base_url:'https://openrouter.ai/api/v1'});}
  if(url==='/api/ai_config'&&body.action==='save_profile'){
    PROFILES[body.name]={connection:body.profile.connection,model:body.profile.model,
      concurrency:body.profile.concurrency===''?undefined:Number(body.profile.concurrency)};
    return ok(answer());}
  if(url==='/api/ai_config'&&body.action==='save_connection'){
    const c=body.connection;
    CONNS[body.name]={provider:c.provider,base_url:c.base_url,api_key:c.api_key};
    if(c.headers_text)CONNS[body.name].headers={'X-Test':'1'};
    return ok(answer());}
  if(url==='/api/ai_config'&&body.action==='delete_connection'){
    if(body.name==='CommandCode')return ok({error:'Подключение «CommandCode» используют профили: CommandCode — сначала переведи их на другое'});
    delete CONNS[body.name];
    return ok(answer());}
  throw new Error('нежданный запрос: '+url+' '+(body.action||''));};

const out={};
const typing=(id,v,box)=>{$(id).value=v;$(box||'connBody').dispatch('input',{type:'input',bubbles:true});};

// ---- 1. профиль открылся: подключение и модель из профиля, правок нет ----
aiSetPick('CommandCode');
out.picked={name:val('ais_name'),conn:val('ais_conn'),model:val('ais_model'),
  conc:val('ais_concurrency'),dirty:$('connDirty').textContent,
  active_btn:$('aisActive').style.display,status:$('aisStatus').textContent,
  clist:$('connList').innerHTML,list:$('aisList').innerHTML};

// ---- 2. у другого профиля — своё подключение ----
aiSetPick('Flux 2 Pro');
out.other={conn:val('ais_conn'),model:val('ais_model'),dirty:$('connDirty').textContent,
  active_btn:$('aisActive').style.display};

// ---- 3. правка поля профиля — признак несохранённых правок ----
aiSetPick('CommandCode');
typing('ais_model','meta/other-model');
out.dirty_after=$('connDirty').textContent;

// ---- 4. «Проверить» профиля: результат у кнопки, тело — с подключением ----
NET.length=0;
await aiSetTest();
out.test={res:$('connTestRes').textContent,cls:$('connTestRes').className,
  status:$('aisStatus').textContent,toasts:TOASTS.slice(),net:NET.map((x)=>x.url),
  body:NET[0]?JSON.parse(NET[0].body):null};
typing('ais_model','meta/muse-spark-1.3-contributor');
out.test_cleared={res:$('connTestRes').textContent,cls:$('connTestRes').className};

// ---- 5. ошибка проверки — тем же полем ----
TEST_ERROR=true;
await aiSetTest();
out.test_err={res:$('connTestRes').textContent,cls:$('connTestRes').className,
  status:$('aisStatus').textContent};
TEST_ERROR=false;

// ---- 6. «Отмена» возвращает поля профиля к сохранённому ----
typing('ais_model','meta/третья');
typing('ais_concurrency','9');
aiSetCancel();
out.cancel={model:val('ais_model'),conc:val('ais_concurrency'),
  dirty:$('connDirty').textContent,status:$('aisStatus').textContent};

// ---- 6b. новый профиль: подключение по умолчанию — первое, сохранять пока нечего ----
aiSetNew();
typing('ais_name','Новый');
out.new_profile={conn:val('ais_conn'),dirty:$('connDirty').textContent,del:$('aisDel').style.display,
  clone:$('aisClone').style.display,active:$('aisActive').style.display};
aiSetCancel();
out.new_cancel={name:val('ais_name'),model:val('ais_model'),dirty:$('connDirty').textContent};

// ---- 7. профиль старого формата: без подключения, с подписью и пустым выбором ----
PROFILES.Legacy={provider:'lmstudio',base_url:'http://localhost:1234/v1',api_key:'',model:'q'};
aiSetPick('Legacy');
out.legacy={conn:val('ais_conn'),status:$('aisStatus').textContent,cls:$('aisStatus').className};
delete PROFILES.Legacy;

// ---- 8. форма подключения: провайдер, адрес и ключ — из сохранённого ----
connPick('OpenRouter');
out.conn_pick={name:val('conn_name'),prov:val('ais_provider'),url:val('ais_url'),
  key:val('ais_key'),del:$('conn_del').style.display,url_row:$('conn_url_row').style.display};
connPick('CommandCode');
out.conn_pick2={prov:val('ais_provider'),url:val('ais_url'),key:val('ais_key'),
  headers:val('ais_headers'),url_row:$('conn_url_row').style.display};
typing('ais_key','sk-new-key-0000','connSec');
out.conn_dirty=$('conn_dirty').textContent;

// ---- 9. «Проверить» подключения: несохранённое не проверяем ----
NET.length=0;
await connCheck();
out.conn_check_dirty={res:$('conn_res').textContent,net:NET.map((x)=>x.url)};
connCancel();
out.conn_cancel={key:val('ais_key'),dirty:$('conn_dirty').textContent,status:$('conn_status').textContent};
NET.length=0;
await connCheck();
out.conn_check={res:$('conn_res').textContent,cls:$('conn_res').className,net:NET.map((x)=>x.url),
  body:NET[0]?JSON.parse(NET[0].body):null};

// ---- 10. смена провайдера подключения: адрес по провайдеру, ключ-маска гаснет ----
connPick('CommandCode');
$('ais_provider').value='openrouter';aiSetProv();
out.prov_other={url:val('ais_url'),key:val('ais_key'),model:val('ais_model'),
  warn:$('ais_key_warn').style.display,url_row:$('conn_url_row').style.display};
$('ais_provider').value='openai';aiSetProv();
out.prov_openai={url_row:$('conn_url_row').style.display};

// ---- 11. сохранение профиля: тело с подключением и моделью, без ключа ----
aiSetPick('CommandCode');
typing('ais_model','meta/muse-spark-1.3-contributor');
NET.length=0;
await aiSetSave();
out.save={body:NET[0]?JSON.parse(NET[0].body):null,status:$('aisStatus').textContent,
  dirty:$('connDirty').textContent,profile:PROFILES.CommandCode};

// ---- 12. профиль без подключения не уходит на сервер ----
aiSetPick('Flux 2 Pro');
$('ais_conn').value='';
NET.length=0;
await aiSetSave();
out.save_noconn={status:$('aisStatus').textContent,net:NET.length};

// ---- 13. сохранение подключения: тело save_connection, маска ключа как есть ----
connPick('CommandCode');
NET.length=0;
await connSave();
out.conn_save={body:NET[0]?JSON.parse(NET[0].body):null,status:$('conn_status').textContent,
  conn:CONNS.CommandCode};

// ---- 14. занятое подключение не удаляется: текст отказа — в подвале формы ----
connPick('CommandCode');
await connDelete();
out.conn_del_used={status:$('conn_status').textContent,names:Object.keys(CONNS)};

// ---- 15. свободное подключение удаляется ----
CONNS.Spare={provider:'groq',base_url:'',api_key:''};
connPick('Spare');
await connDelete();
out.conn_del_free={status:$('conn_status').textContent,names:Object.keys(CONNS)};
console.log(JSON.stringify(out));
"""


# ---- 1. подвал закреплён, тело прокручивается --------------------------------

def test_body_scrolls_and_the_footer_stays_pinned() -> None:
    """Подвал не сжимается и не уезжает: прокручивается тело формы, а не панель.

    Цепочка высот идёт от панели вкладки: `#aistab_models` — flex-колонка с
    `overflow:hidden` (панель не прокручивается целиком), `.conn-body` забирает
    высоту и прокручивается сам, `.conn-foot` — `flex:none` внизу. Пропадёт
    `flex:none` — подвал начнёт сжиматься вместе с телом, и «Сохранить» уедет
    под нижний край (мутация сторожа).
    """
    css = _read(CSS)

    tab = _rule(css, "#mbAISettings #aistab_models")
    assert "display:flex" in tab and "flex-direction:column" in tab, \
        "панель «Подключений» не flex-колонка: подвал некуда закрепить: %s" % tab
    assert "overflow:hidden" in tab, \
        "панель вкладки снова прокручивается целиком — подвал уедет вместе с ней: %s" % tab

    conn = _rule(css, ".conn")
    assert "flex:1" in conn and "min-height:0" in conn and "min-width:0" in conn, \
        "колонки окна не тянутся по высоте или не сжимаются: %s" % conn

    body = _rule(css, ".conn-body")
    for frag in ("flex:1", "min-height:0", "overflow-y:auto", "overflow-x:hidden"):
        assert frag in body, "тело формы не прокручивается внутри: нет %s: %s" % (frag, body)

    foot = _rule(css, ".conn-foot")
    assert "flex:none" in foot, \
        "подвал снова сжимается вместе с телом — «Сохранить» уезжает за край: %s" % foot

    # В разметке подвал стоит ПОСЛЕ тела и содержит кнопки действий
    tab_html = _models_tab(_read(HTML))
    # Подвал профиля — последний в разметке, он стоит ПОСЛЕ тела формы профиля. Подвал
    # подключения (сверху) свой: он не прокручивается и тела профиля не касается.
    assert tab_html.index('id="connBody"') < tab_html.rindex('class="conn-foot"'), \
        "подвал профиля стоит выше тела формы — при прокрутке он окажется не внизу"
    # max-height/overflow в инлайне подвала — попытка «пришпилить» его руками, мимо цепочки
    assert "max-height" not in foot and "position:fixed" not in foot, foot


def test_rows_are_a_grid_with_a_narrow_label_column() -> None:
    """Подписи — узкой колонкой слева, поля сжимаются (иначе форма шире окна).

    Колонка значений `minmax(0,1fr)`: без нуля минимум равен ширине содержимого,
    и длинный `id` модели распирает форму за правый край модалки — ровно то, от
    чего окно и переделывали.
    """
    css = _read(CSS)

    row = _rule(css, ".conn-row")
    assert "grid-template-columns:92px minmax(0,1fr)" in row, \
        "строка настройки снова не сетка «узкая подпись — сжимаемое поле»: %s" % row
    assert "min-width:0" in row, row
    label = _rule(css, ".conn-row>label")
    assert "min-width:0" in label and "margin:0" in label, \
        "подпись поля распирает колонку: %s" % label

    prov = _rule(css, ".conn-row>select")
    # По ширине своего текста, а не жёсткие 240px: живой прогон 27.09 — «OpenAI-compatible
    # (custom URL)» обрезался до «(custom U». И не на всю строку: justify-self:start.
    assert "width:auto" in prov and "justify-self:start" in prov, \
        "провайдер — не по ширине текста: %s" % prov

    ctl = _rule(css, ".conn-ctl")
    assert "flex-wrap:wrap" in ctl and "min-width:0" in ctl, \
        "поле с кнопкой не переносится или не сжимается: %s" % ctl
    ctl_input = _rule(css, ".conn-ctl>input,.conn-ctl>select")
    assert "flex:1" in ctl_input and "min-width:130px" in ctl_input, \
        "поле в строке «Модель»/«Ключ» не сжимается: %s" % ctl_input

    name = _rule(css, ".conn-name>input")
    assert "flex:1" in name and "min-width:0" in name, \
        "поле имени профиля распирает строку со значками: %s" % name


def test_buttons_are_plain_rectangles_and_only_save_is_primary() -> None:
    """Кнопки одного вида и прямоугольные, главная одна — «Сохранить».

    Ряд с главным действием (`.actbar`) даёт «пилюли» — в этой форме их быть не
    должно, поэтому подвал размечен своим классом; иконки обязаны нести `data-t`
    (всплывающая справка) и `aria-label` (скринридер).
    """
    css = _read(CSS)
    foot_btn = _rule(css, ".conn-foot button")
    assert "border-radius:var(--r)" in foot_btn, \
        "кнопки подвала снова «пилюли»: %s" % foot_btn
    assert "min-height:var(--h-sm)" in foot_btn, foot_btn

    tab = _models_tab(_read(HTML))
    assert 'class="actbar"' not in tab, \
        "ряд кнопок профиля снова .actbar — его правило делает из кнопок пилюли"
    assert tab.count('class="primary') == 2, \
        "главных кнопок не по одной на форму: %r" % re.findall(r'class="primary[^"]*"', tab)
    assert 'id="connSave"' in tab and 'id="connCancel"' in tab, \
        "в подвале профиля нет пары «Отмена»/«Сохранить»"
    assert 'id="conn_save"' in tab and 'id="conn_cancel"' in tab, \
        "в подвале подключения нет пары «Отмена»/«Сохранить»"

    icons = re.findall(r"<button[^>]*>\s*<span data-ic=", tab)
    assert len(icons) >= 4, "значков в форме меньше четырёх: %r" % icons
    for btn in re.findall(r"<button[^>]*>\s*<span data-ic=[^>]*></span></button>", tab):
        assert "aria-label=" in btn, "у значка нет aria-label: %r" % btn
        assert "data-t=" in btn, "у значка нет всплывающей подсказки data-t: %r" % btn


def test_layout_fits_the_window_at_1366_and_1920() -> None:
    """Ни один элемент формы не выходит за окно на 1366×768 и 1920×1080.

    Считаем по числам из CSS и разметки: потолок модалки, отступы подложки,
    колонка вкладок, отступы тела, колонка профилей, колонка подписей и минимум
    поля с кнопкой. Расширить любую колонку «на глазок» — тест краснеет с суммой.
    """
    css = _read(CSS)
    html = _read(HTML)

    modal = re.search(r'id="mbAISettings".*?<div class="modal" style="max-width:(\d+)px"', html, re.S)
    assert modal, "у окна настроек пропал потолок ширины"
    modal_max = int(modal.group(1))
    bd = re.search(r"padding:(\d+)px (\d+)px", _rule(css, ".backdrop"))
    assert bd, "у подложки модалки не разобрать отступы: %s" % _rule(css, ".backdrop")
    backdrop_pad = int(bd.group(2))          # вертикальный отступ в бюджет ширины не входит
    tabs_w = _basis(css, ".tabs")
    mbody_pad = _px(css, ".mbody", "padding")
    gap = _px(css, ".conn", "gap")
    list_w = _basis(css, ".conn-list")
    label_w = int(re.search(r"grid-template-columns:(\d+)px", _rule(css, ".conn-row")).group(1))
    row_gap = _px(css, ".conn-row", "gap")
    input_min = int(re.search(r"min-width:(\d+)px",
                              _rule(css, ".conn-ctl>input,.conn-ctl>select")).group(1))
    # «Проверить» — текстовая кнопка рядом с полем; её минимум: кегль 12.5px и отступы
    # .sm. Берём с запасом: поле и кнопка обязаны ужиться в одной строке.
    btn_min = 96

    report = []
    for viewport in (1366, 1920):
        avail = viewport - 2 * backdrop_pad
        width = min(modal_max, avail)
        assert width + 2 * backdrop_pad <= viewport, (
            "модалка шире окна %d: %d + отступы %d" % (viewport, width, backdrop_pad))
        pane = width - tabs_w
        form = pane - 2 * mbody_pad - list_w - gap
        control = form - label_w - row_gap
        need = input_min + row_gap + btn_min
        report.append("окно %d: модалка %d, панель %d, форма %d, поле с кнопкой %d"
                      % (viewport, width, pane, form, control))
        assert control >= need, (
            "на %d×768 полю с кнопкой остаётся %d px, а нужно %d (%s)"
            % (viewport, control, need, "; ".join(report)))

    # Запасной ноль: инлайновых min-width в форме нет — ширины задаёт CSS, и ширина
    # колонки профилей не перебивается стилем на элементе (так список и распирал окно).
    tab = _models_tab(html)
    assert not re.search(r'style="[^"]*min-width:\s*\d+px', tab), \
        "в форме вернулся инлайновый min-width: %r" % re.findall(r'style="[^"]*min-width[^"]*"', tab)
    assert backdrop_pad == 20, \
        "отступы подложки изменились — пересчитай бюджет ширины: %d" % backdrop_pad


def test_advanced_block_is_collapsed_and_the_address_waits_for_its_provider() -> None:
    """«Дополнительно» свёрнуто, а адрес показывается только «своему URL».

    Заголовки и «Одновременных запросов» нужны редко (корпоративный шлюз), а на
    виду превращали форму в простыню. Адрес у остальных провайдеров известен —
    поле для него только сбивало с толку.
    """
    tab = _models_tab(_read(HTML))

    advs = re.findall(r"<details class=\"conn-adv\"([^>]*)>", tab)
    assert len(advs) == 2, "блоков «Дополнительно» должно быть два — у подключения и у профиля: %r" % advs
    assert all("open" not in a for a in advs), "«Дополнительно» раскрыто по умолчанию: %r" % advs
    blocks = tab.split('class="conn-adv"')[1:]
    head = blocks[0][:blocks[0].index("</details>")]
    tail = blocks[1][:blocks[1].index("</details>")]
    assert 'id="ais_headers"' in head, "заголовки не убраны в «Дополнительно» подключения"
    assert 'id="ais_concurrency"' in tail, "одновременные запросы не убраны в «Дополнительно» профиля"
    assert "Дополнительно — заголовки" in head, "у блока заголовков нет подписи из макета"
    assert "Дополнительно — одновременные запросы" in tail, "у блока параллельности нет подписи"

    url_row = re.search(r'<div class="conn-row" id="conn_url_row"[^>]*>', tab)
    assert url_row, "в форме нет строки адреса"
    assert "display:none" in url_row.group(0), \
        "строка адреса показана сразу — у большинства провайдеров адрес известен"
    assert 'id="connTestRes"' in tab, "у «Проверить» нет места для результата"
    test_btn = re.search(r"<button[^>]*onclick=\"aiSetTest\(\)\"[^>]*>", tab)
    assert test_btn, "кнопка «Проверить» пропала"
    assert 'id="connTestRes"' in tab[tab.index(test_btn.group(0)):], \
        "результат проверки стоит не рядом с кнопкой"


# ---- 2. поведение формы на боевом коде ---------------------------------------

@node
def test_form_behavior_on_the_real_settings_script(tmp_path: Any) -> None:
    """Боевой `10-settings.js`: две формы — подключение сверху, профиль снизу.

    Проверяется то, что видно человеку: профиль открывается с подключением и моделью,
    старый формат помечен подписью, признак несохранённых правок у каждой формы свой,
    «Проверить» профиля и подключения пишут результат у своей кнопки, проверка
    подключения не идёт по несохранённым правкам, а тела запросов — нового формата:
    профиль несёт подключение и модель, подключение — провайдера, адрес и ключ.
    """
    res = _run_node(tmp_path, "conn_form.js", STAND)

    # 1. Профиль открылся: подключение и модель из профиля, правок нет
    picked = res["picked"]
    assert picked["name"] == "CommandCode", picked
    assert picked["conn"] == "CommandCode", "подключение профиля не выбрано: %r" % picked
    assert picked["model"] == "meta/muse-spark-1.3-contributor", picked
    assert picked["conc"] == "2", "одновременные запросы не подставились: %r" % picked
    assert picked["dirty"] == "", "свежеоткрытый профиль помечен как изменённый"
    assert picked["active_btn"] == "none", "у активного профиля осталась кнопка «сделать активным»"
    assert "CommandCode" in picked["clist"] and "OpenRouter" in picked["clist"], \
        "в списке подключений нет сохранённых: %r" % picked["clist"]
    assert "＋ Новое подключение" in picked["clist"], "пункт «Новое подключение» пропал"
    assert "••••••••" in picked["clist"] or "•••" in picked["clist"], \
        "в списке подключений ключ не маской: %r" % picked["clist"]

    # 2. У другого профиля — своё подключение, правок нет
    other = res["other"]
    assert other["conn"] == "OpenRouter", other
    assert other["dirty"] == "", "переключение профиля пометило форму изменённой"
    assert other["active_btn"] == "", "у неактивного профиля нет кнопки «сделать активным»"

    # 3. Правка поля профиля — признак несохранённых правок
    assert res["dirty_after"] == "есть несохранённые правки", res["dirty_after"]

    # 4. «Проверить» профиля: результат у кнопки, тело — с подключением и моделью
    test = res["test"]
    assert test["res"] == "✓ работает · 123 мс", "результат проверки: %r" % test["res"]
    assert test["cls"] == "ok", "результат проверки без статуса .ok: %r" % test["cls"]
    assert test["status"] == "", "результат проверки ушёл в подвал вместо кнопки"
    assert test["toasts"] == [], "результат проверки показан тостом: %r" % test["toasts"]
    assert test["net"] == ["/api/ai_test"], test["net"]
    assert test["body"]["connection"] == "CommandCode", test["body"]
    assert "api_key" not in test["body"] and "base_url" not in test["body"], \
        "проверка профиля шлёт адрес и ключ из формы, а не из подключения: %r" % test["body"]
    assert res["test_cleared"]["res"] == "" and res["test_cleared"]["cls"] == "muted", \
        "результат проверки не гаснет после правки полей: %r" % res["test_cleared"]

    # 5. Ошибка проверки — тем же полем
    err = res["test_err"]
    assert err["res"].startswith("✗ нет ключа API"), "текст ошибки проверки: %r" % err["res"]
    assert err["cls"] == "err", err
    assert err["status"] == "", "ошибка проверки ушла в подвал: %r" % err["status"]

    # 6. «Отмена» возвращает поля профиля к сохранённому
    cancel = res["cancel"]
    assert cancel["model"] == "meta/muse-spark-1.3-contributor", cancel
    assert cancel["conc"] == "2", cancel
    assert cancel["dirty"] == "", "после «Отмены» форма всё ещё «изменена»"
    assert cancel["status"] == "правки отменены", cancel["status"]

    # 6b. Новый профиль: подключение по умолчанию — первое, значков дубля/удаления нет
    newp = res["new_profile"]
    # по умолчанию — первое подключение из списка (порядок — порядок в конфиге)
    assert newp["conn"] == "OpenRouter", newp
    assert newp["dirty"] == "есть несохранённые правки", newp
    assert newp["del"] == "none" and newp["clone"] == "none" and newp["active"] == "none", \
        "у нового профиля остались значки дубля/удаления/активности: %r" % newp
    assert res["new_cancel"]["name"] == "" and res["new_cancel"]["model"] == "", res["new_cancel"]
    assert res["new_cancel"]["dirty"] == "", "пустая форма нового профиля помечена изменённой"

    # 7. Старый формат: без подключения, подпись и пустой выбор
    legacy = res["legacy"]
    assert legacy["conn"] == "", legacy
    assert legacy["status"] == "старый формат — выбери подключение", legacy
    assert legacy["cls"] == "muted", legacy

    # 8. Форма подключения: поля из сохранённого; у «своего URL» адрес на виду
    pick = res["conn_pick"]
    assert pick["name"] == "OpenRouter" and pick["prov"] == "openrouter", pick
    assert pick["url"] == "https://openrouter.ai/api/v1", pick
    assert pick["key"] == "••••3333", "ключ подключения пришёл не маской: %r" % pick["key"]
    assert pick["del"] == "", "у сохранённого подключения нет кнопки «Удалить»"
    assert pick["url_row"] == "none", "адрес у провайдера с известным адресом на виду"
    pick2 = res["conn_pick2"]
    assert pick2["headers"] == "X-Test: 1", "заголовки подключения не развернулись: %r" % pick2
    assert res["conn_dirty"] == "есть несохранённые правки", res["conn_dirty"]

    # 9. «Проверить» подключения: несохранённое не проверяется; после «Отмены» — проверяется
    assert res["conn_check_dirty"]["res"] == "сначала сохрани подключение", res["conn_check_dirty"]
    assert res["conn_check_dirty"]["net"] == [], "несохранённые правки ушли на проверку"
    assert res["conn_cancel"]["key"] == "••••••••" and res["conn_cancel"]["dirty"] == "", res["conn_cancel"]
    assert res["conn_check"]["res"] == "ок, моделей 2", res["conn_check"]
    assert res["conn_check"]["cls"] == "ok", res["conn_check"]
    assert res["conn_check"]["net"] == ["/api/ai_models"], res["conn_check"]
    assert res["conn_check"]["body"] == {"connection": "CommandCode"}, \
        "проверка подключения шлёт не имя подключения: %r" % res["conn_check"]["body"]

    # 10. Смена провайдера подключения: адрес по провайдеру, ключ-маска гаснет
    po = res["prov_other"]
    assert po["url"] == "https://openrouter.ai/api/v1", po
    assert po["key"] == "", "ключ-маска переехала на другой адрес: %r" % po
    assert po["warn"] != "none", "человеку не сказали, почему ключ надо ввести заново"
    assert po["url_row"] == "none", po
    assert res["prov_openai"]["url_row"] == "", "у «своего URL» адрес не показался"

    # 11. Сохранение профиля: тело — подключение и модель, без ключа и адреса
    save = res["save"]
    body = save["body"]
    assert body is not None, "сохранение не сходило на сервер"
    assert body["action"] == "save_profile" and body["name"] == "CommandCode", body
    assert set(body["profile"]) == {"connection", "model", "concurrency"}, \
        "формат профиля разъехался: %r" % sorted(body["profile"])
    assert body["profile"]["connection"] == "CommandCode", body["profile"]
    assert save["status"] == "сохранено", save["status"]
    assert save["dirty"] == "", "после сохранения форма помечена изменённой"
    assert save["profile"]["model"] == "meta/muse-spark-1.3-contributor", save["profile"]

    # 12. Профиль без подключения не уходит на сервер
    assert res["save_noconn"]["net"] == 0, res["save_noconn"]
    assert res["save_noconn"]["status"] == "⚠ выбери подключение", res["save_noconn"]

    # 13. Сохранение подключения: тело save_connection; маска ключа уходит как есть
    csave = res["conn_save"]
    assert csave["body"]["action"] == "save_connection", csave
    assert csave["body"]["name"] == "CommandCode" and csave["body"]["old_name"] == "CommandCode", csave
    assert csave["body"]["connection"]["api_key"] == "••••••••", \
        "нетронутый ключ подключения ушёл не маской: %r" % csave["body"]
    assert set(csave["body"]["connection"]) == {"provider", "base_url", "api_key", "headers_text"}, \
        csave["body"]
    assert csave["status"] == "сохранено", csave

    # 14. Занятое подключение не удаляется: отказ виден в подвале формы подключения
    used = res["conn_del_used"]
    assert "используют профили" in used["status"], used
    assert "CommandCode" in used["names"], used

    # 15. Свободное подключение удаляется и пропадает из списка
    free = res["conn_del_free"]
    assert "Spare" not in free["names"], free
    assert free["status"] == "подключение удалено", free
