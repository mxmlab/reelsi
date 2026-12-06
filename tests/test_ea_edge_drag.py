# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Тяга края блока в редакторе шага 1: звук не пересобирается на каждом движении мыши.

Жалоба владельца (30.10): клип подлагивает, пока тянешь край куска. Лагает ЗВУК, а не
картинка. `eaSig()` включает границы всех блоков, и `eaSync()` на каждом кадре сверяет её:
тяга края меняет блоки на каждый `mousemove`, очередь `AudioBufferSourceNode` гасится и
собирается заново до 60 раз в секунду.

Правило (стенд гоняет БОЕВЫЕ `eaSync`/`eaSig`/`eaStart` из `static/app/60-preview.js`):

1. пока зажат край блока (`ED.drag.i != null`), очередь не пересобирается вовсе;
2. после отпускания — одна пересборка, и только если изменилось то, что ЕЩЁ БУДЕТ звучать;
   правка края позади плейхеда очередь не трогает;
3. обычные правки (✂, удаление, Ctrl+Z) пересобирают сразу, как и раньше.

Часы и буферы — заглушки: настоящий `eaStart` работает без AUDIO (ветка «часы страницы»),
плейхед задаётся `ED.cs`. Считаем вызовы `eaStart` — это и есть пересборки очереди.

Запуск:  py -3.10 -m pytest tests/test_ea_edge_drag.py -q
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PREVIEW_JS = ROOT / "static" / "app" / "60-preview.js"

node = pytest.mark.skipif(not shutil.which("node"), reason="стенд требует node в PATH")

FUNCS = ("eaEdgeDrag", "eaFutureSame", "eaSync", "eaSig", "eaPlan", "eaPlanMon",
         "eaStop", "eaStart", "eaOwner", "eaIsMon", "eaPos", "eaBuf")

PRELUDE = r"""
let AUDIO=null,IPV,CPV,MEDIA_VOL=1;
const EA_LEAD=0.03;
let EA={xml:'',raw:null,rawUrl:'',rid:0,proc:null,procUrl:'',pid:0,P:null,nodes:[],
  segs:null,len:0,t0:0,clk:'',sig:'',gain:null,cams:{}};
let ED={dur:100,cs:10,raw:null,drag:null,blocks:[]};
let STARTS=0;
// Заглушки звука: очередь Web Audio здесь не нужна — важно, КОГДА её пересобирают.
function audioGraph(){}
function eaGain(){}
// Часы: позиция плейхеда — ED.cs (настоящие часы берут время звука).
function eaClock(){return {cs:ED.cs,end:false};}
"""

# Сценарии. `STARTS` считает пересборки очереди (обёртка над настоящим eaStart).
BODY = r"""
const out={};
const realStart=eaStart;
eaStart=function(cs,P){STARTS++;return realStart(cs,P);};
function fresh(){
  ED.drag=null;ED.cs=10;
  ED.blocks=[{s0:0,s1:20},{s0:30,s1:60},{s0:70,s1:100}];
  EA.segs=null;EA.edgeHold=false;}
// 1. Тяга края ПОСЛЕ плейхеда: сто движений мыши, потом отпускаем.
fresh();eaSync();STARTS=0;
ED.drag={i:1,edge:1};
for(let k=0;k<100;k++){ED.blocks[1].s1=60+0.01*(k+1);eaSync();}
out.during=STARTS;
ED.drag=null;eaSync();
out.afterMouseup=STARTS;
// 2. Тяга края ДО плейхеда: плейхед уже в 50 с, правка блока 0 будущее не меняет.
fresh();eaSync();STARTS=0;
ED.cs=50;
ED.drag={i:0,edge:1};
ED.blocks[0].s1=15;eaSync();
ED.drag=null;eaSync();
out.beforePlayhead=STARTS;
// 3. Контроль: обычная правка без тяги (✂, удаление, Ctrl+Z) пересобирает сразу.
fresh();eaSync();STARTS=0;
ED.blocks[1].s1=55;eaSync();
out.control=STARTS;
console.log(JSON.stringify(out));
"""


def _func_src(src: str, name: str) -> str:
    """Текст функции `name` от объявления до сбалансированной закрывающей скобки."""
    m = re.search(r"(?<![\w$])(?:async\s+)?function\s+%s\s*\(" % re.escape(name), src)
    assert m is not None, f"не нашлась функция {name} в 60-preview.js"
    depth = 0
    for i in range(m.start(), len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():i + 1]
    raise AssertionError(f"не нашлась закрывающая скобка функции {name}")


def _run(tmp_path: Path, body: str) -> Any:
    src = PREVIEW_JS.read_text(encoding="utf-8")
    script = (PRELUDE + "\n" + "\n".join(_func_src(src, n) for n in FUNCS)
              + "\n" + body)
    path = tmp_path / "ea_edge_drag.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(["node", str(path)], capture_output=True, text=True,
                          encoding="utf-8-sig", errors="replace", timeout=60, cwd=str(ROOT))
    assert proc.returncode == 0, f"node упал: {proc.stderr or proc.stdout}"
    lines = [line.strip() for line in proc.stdout.strip().splitlines() if line.strip()]
    assert lines, "стенд ничего не напечатал"
    return json.loads(lines[-1])


@node
def test_dragging_an_edge_does_not_rebuild_the_queue(tmp_path: Path) -> None:
    """Сто движений края за тягу — ни одной пересборки очереди; после отпускания — одна.

    Пока тянем край ПОСЛЕ плейхеда, звучит прежняя очередь: часы идут, а блоки в данных
    меняются сразу. Отпустили — будущее изменилось, и очередь ставится один раз.
    """
    res = _run(tmp_path, BODY)

    assert res["during"] == 0, \
        "тяга края пересобирала очередь звука %d раз (мышь → eaStart): %s" % (res["during"], res)
    assert res["afterMouseup"] == 1, \
        "после отпускания края, меняющего будущее, очередь не пересобрали ровно раз: %s" % res


@node
def test_edge_behind_the_playhead_keeps_the_queue(tmp_path: Path) -> None:
    """Край ДО плейхеда (будущее то же) — после отпускания очередь НЕ пересобирается."""
    res = _run(tmp_path, BODY)

    assert res["beforePlayhead"] == 0, \
        "правка края позади плейхеда прервала звук (пересборка): %s" % res


@node
def test_ordinary_edit_still_rebuilds_at_once(tmp_path: Path) -> None:
    """Обычная правка (не тяга) пересобирает очередь сразу — прежнее поведение ✂/Ctrl+Z."""
    res = _run(tmp_path, BODY)

    assert res["control"] == 1, "обычная правка блоков не пересобрала очередь: %s" % res
