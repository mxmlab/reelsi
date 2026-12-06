# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Перезапрос плана, пока фон вставок снимается в фоне.

Функции вырезаются из `static/app/85-inserts-view.js` и исполняются node'ом на моках
(таймеры, Date.now, fetch): проверяется сам отгружаемый код, а не копия логики.
Правило: план с `nobg_pending` перезапрашивается через 1.5 с, не дольше 60 с подряд;
потом перестаём и пишем одну строку в лог интерфейса.

Запуск: python -m pytest tests/test_ins_nobg_pending.py -q
"""
import json
import os
import re
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "static", "app", "85-inserts-view.js")

node = pytest.mark.skipif(not shutil.which("node"), reason="стенд требует node в PATH")


def _fn(src, name):
    """Текст функции `name` целиком (как в test_ins_video_preview.py)."""
    m = re.search(r"(?:async\s+)?function\s+%s\s*\(" % re.escape(name), src)
    if not m:
        raise AssertionError(f"в исходнике не нашлась функция {name}")
    i = src.index("{", m.end() - 1)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():j + 1]
    raise AssertionError(f"не закрыта функция {name}")


def _let(src, name):
    """Одна строка `let NAME=...;` — состояние верхнего уровня."""
    m = re.search(r"^let %s=.*?;$" % re.escape(name), src, re.M)
    if not m:
        raise AssertionError(f"в исходнике нет let {name}")
    return m.group(0)


def _run(js, tmp_path):
    p = tmp_path / "nobg_stand.js"
    p.write_text(js, encoding="utf-8")
    # Вывод node — UTF-8 (строки лога по-русски); без явной кодировки Windows читает cp1252.
    r = subprocess.run(["node", str(p)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"node упал (rc={r.returncode}):\n{r.stderr}")
    return json.loads(r.stdout.strip().splitlines()[-1])


# Шаблон стенда: обычный JS. Вставки из исходника — по маркерам (str.replace), а тело
# сценария — тоже по маркеру, чтобы фигурные скобки JS не ломали подстановку.
_HARNESS = """
const TIMERS = [];           // задержки setTimeout, которые поставил код
let NOW = 1000000;           // «часы» для Date.now
Date.now = () => NOW;
globalThis.setTimeout = (fn, ms) => { TIMERS.push(ms); return TIMERS.length; };
globalThis.clearTimeout = () => {};
const LOG = [];
const uiLog = (m) => LOG.push(m);
const t = (s) => s;
const IPV = { xml: 'clip.xml', vids: [], dur: 10, contentDur: 0, plan: null, insShift: null,
               cur: -1, introCur: -1, intro: [] };
let PLAN = {};
globalThis.fetch = async () => ({ json: async () => ({ ok: true, plan: PLAN }) });
const ipvSubsInvalidate = () => {};
const ipvIntroGroups = () => [];
const sfxEnsure = () => {};
// Состояние, от которого читает тело плана (ipvPlanBody): пустой клип, без вставок и рото.
let curAE = -1, curIns = -1, IPVMODE = 'clips', HLXML = '', CURSTYLE = null;
const CLIPS = [], INS = [], HL = [], BRK = [], CNT = [], JNS = [];
const introResolve = () => ({ lines: [], remove: [], splits: [] });
const val = () => '';
const clipNcams = () => 2;
__LET_PLAN__
__LET_NOBG__
__RENDER_PAGE__
__PLAN_BODY__
__PLAN_SOON__
__NOBG_POLL__
__PLAN_FETCH__
(async () => {
  const out = {};
__BODY__
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def _stand(body, tmp_path):
    src = open(SRC, encoding="utf-8").read()
    js = (_HARNESS
          .replace("__LET_PLAN__", _let(src, "IPVPLAN_T"))
          .replace("__LET_NOBG__", _let(src, "IPVNOBG"))
          .replace("__RENDER_PAGE__", _fn(src, "ipvRenderPage"))
          .replace("__PLAN_BODY__", _fn(src, "ipvPlanBody"))
          .replace("__PLAN_SOON__", _fn(src, "ipvPlanSoon"))
          .replace("__NOBG_POLL__", _fn(src, "ipvNobgPoll"))
          .replace("__PLAN_FETCH__", _fn(src, "ipvPlanFetch"))
          .replace("__BODY__", body))
    return _run(js, tmp_path)


@node
def test_fetch_with_pending_insert_schedules_refetch_in_1_5_s(tmp_path):
    """Пришёл план с вставкой `nobg_pending` — перезапрос через 1500 мс, а не через 300."""
    out = _stand("""
  PLAN = { inserts: [{ media: 'a.png', nobg_pending: true }] };
  await ipvPlanFetch();
  out.timers = TIMERS.slice();
  out.logs = LOG.slice();
""", tmp_path)
    assert 1500 in out["timers"], out
    assert out["logs"] == []


@node
def test_fetch_without_pending_schedules_nothing(tmp_path):
    """Фон уже снят (или его не было): план обычный, перезапрос не нужен."""
    out = _stand("""
  PLAN = { inserts: [{ media: 'a.png', nobg: true }] };
  await ipvPlanFetch();
  out.timers = TIMERS.slice();
""", tmp_path)
    assert out["timers"] == [], out


@node
def test_pending_stops_after_60_s_with_one_log_line(tmp_path):
    """Фон не снимается минуту: перезапросы прекращаются, строка в лог — одна."""
    out = _stand("""
  PLAN = { inserts: [{ media: 'a.png', nobg_pending: true }] };
  await ipvPlanFetch();                 // старт отсчёта
  out.firstTimers = TIMERS.slice();
  NOW += 61000;                         // 61 с спустя тот же план
  TIMERS.length = 0;
  await ipvPlanFetch();
  await ipvPlanFetch();
  out.afterTimers = TIMERS.slice();
  out.logs = LOG.slice();
""", tmp_path)
    assert out["firstTimers"] == [1500], out
    assert out["afterTimers"] == [], out
    assert len(out["logs"]) == 1, out


@node
def test_pending_clears_when_plan_comes_back_clean(tmp_path):
    """Кэш готов: план без `nobg_pending` сбрасывает отсчёт — следующая пометка снова даст 60 с."""
    out = _stand("""
  PLAN = { inserts: [{ media: 'a.png', nobg_pending: true }] };
  await ipvPlanFetch();
  NOW += 61000;
  PLAN = { inserts: [{ media: 'a.png', nobg: true }] };
  await ipvPlanFetch();                 // чистый план — отсчёт сбрасывается
  TIMERS.length = 0;
  PLAN = { inserts: [{ media: 'b.png', nobg_pending: true }] };
  await ipvPlanFetch();                 // новая пометка — снова перезапрос
  out.timers = TIMERS.slice();
""", tmp_path)
    assert out["timers"] == [1500], out


@node
def test_plan_body_live_preview_asks_preview_true(tmp_path):
    """Живое превью (IPV_BODY нет): тело плана несёт preview:true — фон не ждём."""
    out = _stand("""
  delete globalThis.IPV_BODY;
  out.body = ipvPlanBody();
""", tmp_path)
    assert out["body"]["preview"] is True, out
    assert out["body"]["xml"] == "clip.xml", out


@node
def test_plan_body_render_page_asks_preview_false(tmp_path):
    """Страница черновика (IPV_BODY задан render.html): preview:false — черновик ждёт фон,
    тело остаётся тем же (xml и поля из IPV_BODY)."""
    out = _stand("""
  globalThis.IPV_BODY = { xml: 'render.xml', inserts: [] };
  out.body = ipvPlanBody();
  out.isRender = ipvRenderPage();
""", tmp_path)
    assert out["isRender"] is True, out
    assert out["body"]["preview"] is False, out
    assert out["body"]["xml"] == "render.xml", out


@node
def test_nobg_poll_is_silent_on_render_page(tmp_path):
    """На странице черновика опрос не запускается, даже если план пришёл с пометкой."""
    out = _stand("""
  globalThis.IPV_BODY = { xml: 'render.xml' };
  ipvNobgPoll({ inserts: [{ media: 'a.png', nobg_pending: true }] }, 'render.xml');
  out.timers = TIMERS.slice();
""", tmp_path)
    assert out["timers"] == [], out
