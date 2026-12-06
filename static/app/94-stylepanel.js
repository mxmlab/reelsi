// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 Maxim Si
// Панель настроек стиля по схеме (Effect Controls)
// Загружается до static/app/95-styles.js. Порядок вызовов согласован.

let STSCHEMA = null;
// Промис идущей загрузки схемы: два открытия панели подряд не тянут /api/style_schema дважды.
let STSCHEMA_LOADING = null;
let SFX_PREFIX = {};
let SFX_ISVIDEO = {};

function initSfxMaps() {
  // V8: id кнопок — «st_» + ключ поля схемы. Здесь остались имена старой разметки
  // (st_transsfx, st_riserfile, st_trans) — по ним openSfxEdit не находил ни один
  // звук и брал префикс из самого id ('transsfx' вместо 'transition_sfx').
  SFX_PREFIX = {
    st_pop: 'pop',
    st_glitch: 'glitch'
  };
  SFX_ISVIDEO = {
    st_transition: true
  };
  if (!STSCHEMA || !STSCHEMA.layers) return;
  function walk(items) {
    for (const it of items) {
      // Только поля СО ЗВУКОМ (it.sfx): сюда попадало любое ctl:"file", и выбор файла
      // подложки (insert_plate_file) открывал «Настройку звука».
      if (it.type === 'field' && it.ctl === 'file' && it.sfx) {
        SFX_PREFIX['st_' + it.key] = it.sfx;
        if (it.video) SFX_ISVIDEO['st_' + it.key] = true;
      }
      if (it.items) walk(it.items);
    }
  }
  walk(STSCHEMA.layers);
}

async function loadStyleSchema() {
  // V11: одна неудачная загрузка раньше выключала панель до перезагрузки страницы —
  // renderStylePanel выходил по пустой схеме, и повторить попытку было некому.
  // Повтор — по следующему открытию панели (см. renderStylePanel), не циклом.
  if (STSCHEMA_LOADING) return STSCHEMA_LOADING;
  STSCHEMA_LOADING = (async () => {
    try {
      const res = await fetch('/api/style_schema');
      if (!res.ok) throw new Error('HTTP ' + res.status);
      STSCHEMA = await res.json();
      initSfxMaps();
    } catch (e) {
      if (typeof uiLog === 'function') uiLog('loadStyleSchema: ' + e);
      if (typeof toast === 'function') toast(t('Не удалось загрузить схему стиля'));
      STSCHEMA = null;
    } finally {
      STSCHEMA_LOADING = null;
    }
  })();
  return STSCHEMA_LOADING;
}

// Таблица пересчётов conv
const stConv = {
  // Положение от ВЕРХА кадра, % (+ = вниз, как у всех ручек положения). Хранится доля от верха
  // (sub_y, дефолт 0.5964 ≈ 59.6 %); в поле — проценты с одним знаком.
  top_pct: {
    toView: (v) => Math.round((v != null ? v : 0.5964) * 1000) / 10,
    toStore: (x) => {
      const n = parseFloat(x);
      if (isNaN(n)) return 0.5964;
      // 59.6 % — это дефолт 0.5964: без особого случая круг «поле ↔ стиль» съезжал бы на 0.596
      if (Math.round(n * 10) === 596) return 0.5964;
      return Math.min(0.98, Math.max(0.02, n / 100));
    }
  },
  pct_h: {
    toView: (v, H) => {
      const h = H || (typeof IPV !== 'undefined' && IPV.plan && IPV.plan.h) || (typeof styleFrameDim === 'function' ? styleFrameDim().h : 1920);
      const pct = Math.round(((v != null ? v : 0) / h) * 100);
      return Math.max(-50, Math.min(100, pct));
    },
    toStore: (x, H) => {
      const h = H || (typeof IPV !== 'undefined' && IPV.plan && IPV.plan.h) || (typeof styleFrameDim === 'function' ? styleFrameDim().h : 1920);
      const n = parseFloat(x);
      return isNaN(n) ? 0 : Math.round((n / 100) * h);
    }
  },
  pct_fx: {
    toView: (v, W) => {
      const w = W || (typeof styleFrameDim === 'function' ? styleFrameDim().w : ((typeof IPV !== 'undefined' && IPV.plan && IPV.plan.w) || 1080));
      return +(((v || 0) / w) * 100).toFixed(1);
    },
    toStore: (x, W) => {
      const w = W || (typeof styleFrameDim === 'function' ? styleFrameDim().w : ((typeof IPV !== 'undefined' && IPV.plan && IPV.plan.w) || 1080));
      return Math.round(((parseFloat(x) || 0) / 100) * w);
    }
  },
  pct_fy: {
    toView: (v, H) => {
      const h = H || (typeof styleFrameDim === 'function' ? styleFrameDim().h : ((typeof IPV !== 'undefined' && IPV.plan && IPV.plan.h) || 1920));
      return +(((v || 0) / h) * 100).toFixed(1);
    },
    toStore: (x, H) => {
      const h = H || (typeof styleFrameDim === 'function' ? styleFrameDim().h : ((typeof IPV !== 'undefined' && IPV.plan && IPV.plan.h) || 1920));
      return Math.round(((parseFloat(x) || 0) / 100) * h);
    }
  },
  frac_pct: {
    toView: (v) => Math.round(((v != null ? v : 0)) * 1000) / 10,
    toStore: (x) => {
      const n = parseFloat(x);
      return isNaN(n) ? 0 : Math.round(n * 10) / 1000;
    }
  },
  frac_pct_int: {
    toView: (v) => Math.round(((v != null ? v : 0)) * 100),
    toStore: (x) => {
      const n = parseFloat(x);
      return isNaN(n) ? 0 : Math.round(n) / 100;
    }
  }
};

function stRgb2hex(a) {
  if (typeof rgb2hex === 'function') return rgb2hex(a);
  const c = x => ('0' + Math.round(Math.max(0, Math.min(1, x || 0)) * 255).toString(16)).slice(-2);
  a = a || [1, 0.9176, 0];
  return '#' + c(a[0]) + c(a[1]) + c(a[2]);
}

// Что панель ПОКАЗАЛА у парной ручки (fallback_key): у back_step_after без
// своего ключа в поле стоит значение back_step. Пока в поле ровно показанное — ключ не
// заводится (иначе одно открытие панели оживило бы ключ, которого в стиле не было, и
// «нет ключа → берётся значение пары» перестало бы работать); поменяли — значение другое,
// и оно уезжает в стиль. Иначе «показано по паре» и «задано» не различить.
let ST_FB_SHOWN = {};

function stView(field, stored) {
  if (!field) return stored != null ? stored : '';
  // Общее правило: undefined (ключа нет) и null у НЕ-nullable поля → BASE.
  // У nullable-поля null остаётся «пусто».
  const base = (STSCHEMA && STSCHEMA.base) || {};
  let baseDef = base[field.key];
  // Парная ручка: своего значения в стиле нет — показываем значение пары (back_step).
  // Если и пары в стиле нет, берём BASE пары: именно его сервер подставит при сборке
  // (plan_style._pair_sv). Иначе поле пусто, хотя сборка уже работает со значением пары.
  if (field.fallback_key && (stored === undefined || stored === null)) {
    const pairStyle = (typeof CURSTYLE !== 'undefined' && CURSTYLE) ? CURSTYLE[field.fallback_key] : null;
    const pair = pairStyle != null ? pairStyle : base[field.fallback_key];
    if (pair != null) {
      stored = pair;
      baseDef = pair;
    }
    // Запоминаем показ в единицах поля (у conv-ручек это проценты, а не доля).
    const shown = stored != null ? stored : baseDef;
    ST_FB_SHOWN[field.key] = (field.conv && stConv[field.conv])
      ? stConv[field.conv].toView(shown) : shown;
  }
  const missing = (stored === undefined || (stored === null && !field.nullable));

  if (field.conv && stConv[field.conv]) {
    return stConv[field.conv].toView(missing ? baseDef : stored);
  }
  const ctl = field.ctl;
  if (ctl === 'bool') {
    return Boolean(missing ? baseDef : stored);
  }
  if (ctl === 'color') {
    const v = missing ? baseDef : stored;
    if (Array.isArray(v)) return stRgb2hex(v).toUpperCase();
    if (typeof v === 'string') return v.toUpperCase();
    return '#FFFFFF';
  }
  if (ctl === 'color_opt') {
    if (!stored || !Array.isArray(stored)) return '';
    return stRgb2hex(stored).toUpperCase();
  }
  if (ctl === 'num' || ctl === 'int' || ctl === 'angle' || ctl === 'range') {
    if (stored == null) {
      // Пусто у nullable-поля — это «авто» (как пустой input с placeholder в старой
      // разметке): stStore('') вернёт null, и ключ не заведётся сам собой.
      if (field.nullable) return '';
      const defVal = baseDef != null ? baseDef : 0;
      return field.plus ? ('+' + defVal) : defVal;
    }
    return field.plus ? ('+' + stored) : stored;
  }
  if (ctl === 'point') {
    const v = missing ? (baseDef != null ? baseDef : 0.5) : (stored != null ? stored : 0.5);
    return stConv.frac_pct.toView(v);
  }
  if (ctl === 'layer_order') {
    if (Array.isArray(stored)) return [...stored];
    const def = base.layer_order || ['subs', 'video', 'roto', 'photo', 'intro'];
    return [...def];
  }
  if (ctl === 'select' || ctl === 'font') {
    if (missing && baseDef != null) return baseDef;
  }
  if (field.key === 'disclaimer') {
    return stored != null ? stored : '';
  }
  return stored != null ? stored : '';
}

function stStore(field, view, opt) {
  if (!field) return view;
  // Парная ручка (fallback_key): ключа в стиле нет и в поле стоит ровно то, что
  // панель показала (значение пары) — значит пользователь его не трогал, и ключ не заводим.
  if (field.fallback_key && (opt == null || opt.orig == null)) {
    const shown = ST_FB_SHOWN[field.key];
    if (shown != null && parseFloat(shown) === parseFloat(view)) return null;
  }
  if (field.conv && stConv[field.conv]) {
    return stConv[field.conv].toStore(view);
  }
  const ctl = field.ctl;
  const baseDef = (STSCHEMA && STSCHEMA.base && STSCHEMA.base[field.key]);

  if (ctl === 'bool') {
    return Boolean(view);
  }
  if (ctl === 'color') {
    if (Array.isArray(view)) return view;
    let hex = (view || '').trim();
    if (!hex) return baseDef || [1, 1, 1];
    if (hex[0] !== '#') hex = '#' + hex;
    if (baseDef && Array.isArray(baseDef) && stRgb2hex(baseDef).toLowerCase() === hex.toLowerCase()) {
      return baseDef;
    }
    if (opt && opt.orig && Array.isArray(opt.orig) && stRgb2hex(opt.orig).toLowerCase() === hex.toLowerCase()) {
      return opt.orig;
    }
    const r = parseInt(hex.slice(1, 3), 16) || 0;
    const g = parseInt(hex.slice(3, 5), 16) || 0;
    const b = parseInt(hex.slice(5, 7), 16) || 0;
    return [
      Math.round((r / 255) * 10000) / 10000,
      Math.round((g / 255) * 10000) / 10000,
      Math.round((b / 255) * 10000) / 10000
    ];
  }
  if (ctl === 'color_opt') {
    if (!view || (typeof view === 'string' && !view.trim())) return null;
    let hex = view.trim();
    if (hex[0] !== '#') hex = '#' + hex;
    if (!/^#[0-9a-fA-F]{6}$/.test(hex)) return null;
    if (baseDef && Array.isArray(baseDef) && stRgb2hex(baseDef).toLowerCase() === hex.toLowerCase()) {
      return baseDef;
    }
    if (opt && opt.orig && Array.isArray(opt.orig) && stRgb2hex(opt.orig).toLowerCase() === hex.toLowerCase()) {
      return opt.orig;
    }
    const r = parseInt(hex.slice(1, 3), 16) || 0;
    const g = parseInt(hex.slice(3, 5), 16) || 0;
    const b = parseInt(hex.slice(5, 7), 16) || 0;
    return [
      Math.round((r / 255) * 10000) / 10000,
      Math.round((g / 255) * 10000) / 10000,
      Math.round((b / 255) * 10000) / 10000
    ];
  }
  if (ctl === 'num' || ctl === 'angle' || ctl === 'range') {
    const raw = (typeof view === 'string') ? view.replace(/^\+/, '') : view;
    const num = parseFloat(raw);
    if (isNaN(num)) {
      if (field.nullable) return null;
      return baseDef != null ? baseDef : 0;
    }
    if (field.positive && num <= 0) {
      return baseDef != null ? baseDef : 0;
    }
    return num;
  }
  if (ctl === 'point') {
    const num = parseFloat(view);
    if (isNaN(num)) {
      return baseDef != null ? baseDef : 0.5;
    }
    return stConv.frac_pct.toStore(num);
  }
  if (ctl === 'int') {
    const num = parseInt(view, 10);
    if (isNaN(num)) {
      if (field.nullable) return null;
      return baseDef != null ? baseDef : 0;
    }
    if (field.positive && num <= 0) {
      return baseDef != null ? baseDef : 1;
    }
    return num;
  }
  if (field.key === 'hl_font') {
    if (opt && opt.hl_bold === false) return null;
    if (!view || !String(view).trim()) return null;
    return String(view).trim();
  }
  if (field.key === 'disclaimer') {
    if (opt && opt.disclaimer_show === false) return '';
    // Пустая строка '' = «дисклеймер скрыт» (так пишет stEdit при выключенном тумблере).
    // null = «показать текст по умолчанию». Не путать!
    if (view === '') return '';
    if (typeof view === 'string') return view.trim() || null;
    return view || null;
  }
  if (ctl === 'layer_order') {
    if (Array.isArray(view)) return [...view];
    return baseDef || ['subs', 'video', 'roto', 'photo', 'intro'];
  }
  // select / font НЕ-nullable: пустое → BASE
  if ((ctl === 'select' || ctl === 'font') && !field.nullable) {
    if (!view || !String(view).trim()) {
      return baseDef != null ? baseDef : '';
    }
  }
  if (field.nullable && (!view || !String(view).trim())) return null;
  return view != null ? String(view) : '';
}

function findFieldByKey(key) {
  if (!STSCHEMA || !STSCHEMA.layers) return null;
  function walk(items) {
    for (const it of items) {
      if (it.type === 'field' && (it.key === key || it.key2 === key)) return it;
      if (it.items) {
        const res = walk(it.items);
        if (res) return res;
      }
    }
    return null;
  }
  return walk(STSCHEMA.layers);
}

// Показанное (view) значение поля из DOM панели — общая дверь для внешних подсказок
// (маска рото, rotoSync): id полей строятся из схемы, отдельных «своих» id у них нет.
// null — поля нет в панели (или значение не число), и вызывающий решает, что делать.
function stReadView(key) {
  const field = findFieldByKey(key);
  if (!field) {
    // key бывает не полем, а ТУМБЛЕРОМ слоя или группы (roto, sub_bg, caption…):
    // у него та же галка st_<key>, но в списке полей схемы его нет.
    const chk = document.getElementById('st_' + key);
    return (chk && typeof chk.checked === 'boolean') ? !!chk.checked : null;
  }
  if (field.ctl === 'bool') {
    const el = document.getElementById('st_' + key);
    return el ? !!el.checked : null;
  }
  if (field.ctl === 'num' || field.ctl === 'int' || field.ctl === 'angle' || field.ctl === 'point') {
    const span = document.getElementById('st_' + key + '_val');
    const inp = document.getElementById('st_' + key + '_input');
    const raw = (span && span.style.display !== 'none') ? span.textContent : (inp ? inp.value : '');
    const n = parseFloat(raw);
    return isNaN(n) ? null : n;
  }
  if (field.ctl === 'color' || field.ctl === 'color_opt') {
    const hex = document.getElementById('st_' + key + '_hex');
    return hex ? hex.value : null;
  }
  if (field.ctl === 'layer_order') {
    const s = CURSTYLE || {};
    return Array.isArray(s[key]) ? [...s[key]] : null;
  }
  if (field.ctl === 'textarea') {
    // У дисклеймера свой id (st_disc_text) — так же читают его fillStyleFields,
    // stEdit и stRefresh. Без этой ветки stReadView отдавал value ЧЕКБОКСА слоя
    // st_disclaimer: у textarea-поля двери показывали и читали разные элементы.
    const ta = document.getElementById(field.key === 'disclaimer' ? 'st_disc_text' : ('st_' + key));
    return ta ? ta.value : null;
  }
  const el = document.getElementById('st_' + key);
  return el ? el.value : null;
}

function isExpanded(id) {
  try {
    const v = localStorage.getItem('reelsi_sttw_' + id);
    if (v !== null) return v === '1';
  } catch (e) {}
  return id === 'subs' || id === 'subs.text';
}

function toggleExpanded(id) {
  const next = !isExpanded(id);
  try {
    localStorage.setItem('reelsi_sttw_' + id, next ? '1' : '0');
  } catch (e) {}
  return next;
}

// Панель в окне превью (#aewstyle): там она прокручивается сама, и только тут действуют
// аккордеон слоёв и докрутка к раскрытому. На главной странице панель не трогаем — там
// прокручивается страница.
function stInAew() {
  const host = document.getElementById('stpanel');
  return !!(host && typeof host.closest === 'function' && host.closest('#aewstyle'));
}

// Аккордеон в превью: открыли слой — остальные слои сворачиваются. Раскрытость групп ВНУТРИ
// слоёв не трогаем: она помнится как раньше.
function stCollapseOtherLayers(keepId) {
  for (const l of ((STSCHEMA && STSCHEMA.layers) || [])) {
    if (l.id === keepId || !isExpanded(l.id)) continue;
    toggleExpanded(l.id);
    stSyncLayer(l);
  }
}

// Привести строку слоя и его тело к сохранённому состоянию раскрытия.
function stSyncLayer(layer) {
  const open = isExpanded(layer.id);
  const row = document.querySelector('.stlayer[data-tw="' + layer.id + '"]');
  const tw = row ? row.querySelector('.sttw') : null;
  if (tw) {
    tw.classList.toggle('open', open);
    tw.setAttribute('aria-expanded', open ? 'true' : 'false');
  }
  const body = document.getElementById('stbody_' + layer.id);
  if (body) body.style.display = (open && isNodeOn(layer)) ? '' : 'none';
}

// Докрутка в превью: раскрыли группу или слой, а её содержимое ушло ниже видимой части —
// панель плавно докручивает так, чтобы строка заголовка встала у верха. Контейнер — сама
// панель (не окно страницы), поэтому scrollIntoView тут не годится.
function stRevealRow(row) {
  const host = document.getElementById('stpanel');
  if (!row || !host || !stInAew()) return;
  const hr = host.getBoundingClientRect();
  const br = row.parentNode.getBoundingClientRect();
  const rr = row.getBoundingClientRect();
  if (br.bottom <= hr.bottom && rr.top >= hr.top) return;
  host.scrollTo({ top: host.scrollTop + (rr.top - hr.top), behavior: 'smooth' });
}

// ---- указка на группу панели ----
// Строка слоя или группы по id схемы: строки панели помечены data-tw (renderStylePanel).
// Две двери, а не один селектор с запятой: заглушка DOM в node-стендах разбирает
// селекторы по одному.
function stRowById(id) {
  return document.querySelector('.stgroup[data-tw="' + id + '"]') ||
    document.querySelector('.stlayer[data-tw="' + id + '"]');
}

// Раскрыть строку панели — тем же кликом по ней, что у человека: состояние раскрытия
// живёт в localStorage (toggleExpanded), и второй двери для него быть не должно.
function stRowOpen(row) {
  const tw = row.querySelector('.sttw');
  if (tw && tw.getAttribute('aria-expanded') === 'true') return;
  if (typeof row.onclick === 'function') {
    row.onclick({ target: row, stopPropagation: () => {}, preventDefault: () => {} });
  }
}

// Показать группу панели: раскрыть путь до неё (слой и внешние группы), прокрутить и
// подсветить на пару секунд. Панель могла ещё не построиться — схема приезжает запросом,
// тогда указку доводит renderStylePanel (ST_FOCUS_WANT).
let ST_FOCUS_WANT = '';
let ST_FOCUS_T = 0;
function stFocusGroup(id, hold_ms) {
  if (!id) return false;
  ST_FOCUS_WANT = id;
  const row = stRowById(id);
  if (!row) return false;
  ST_FOCUS_WANT = '';
  const path = [];
  for (let el = row.parentNode; el && el !== document.body; el = el.parentNode) {
    if (el.dataset && (el.dataset.group || el.dataset.layer)) path.unshift(el);
  }
  for (const box of path) {
    const r = stRowById(box.dataset.group || box.dataset.layer);
    if (r) stRowOpen(r);
  }
  stRowOpen(row);
  row.classList.add('st-focus');
  clearTimeout(ST_FOCUS_T);
  ST_FOCUS_T = setTimeout(() => row.classList.remove('st-focus'), hold_ms || 2000);
  // Прокрутка — браузерная дверь: заглушка DOM её не знает, и это не повод падать.
  if (typeof row.scrollIntoView === 'function') {
    row.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }
  return true;
}

function getStyleParent() {
  let orig = (typeof STYLE_EDIT_ORIG !== 'undefined' && STYLE_EDIT_ORIG) ? STYLE_EDIT_ORIG : null;
  if (!orig) {
    const k = (typeof STYLE_EDITING !== 'undefined' && STYLE_EDITING) || (typeof val === 'function' && val('style'));
    orig = (k && k !== '__custom__' && k !== '__edit__' && typeof STYLES !== 'undefined' && STYLES[k])
      ? STYLES[k]
      : ((typeof STYLES !== 'undefined' && STYLES.base) || (STSCHEMA && STSCHEMA.base) || {});
  }
  return orig;
}

// Значение ключа стиля для панели: что в стиле, а если там ключа нет (undefined/null) —
// дефолт из базы (STSCHEMA.base = styles.BASE). Одна дверь и для галок (isNodeOn), и для
// условий показа (stShowIfOk): иначе поле с галкой, включённой по умолчанию, пряталось бы
// у стиля, в котором этого ключа нет.
function stVal(key) {
  const s = CURSTYLE || {};
  if (s[key] !== undefined && s[key] !== null) return s[key];
  return (STSCHEMA && STSCHEMA.base) ? STSCHEMA.base[key] : undefined;
}

// Условие показа поля или группы (`show_if` схемы). Вид `{key, eq|ne|in}` сравнивает
// значение ключа (stVal); `{any: [...]}` — хотя бы одно из вложенных, `{all: [...]}` — все.
// Вложенные — тем же видом. Одна функция и для отрисовки, и для updateStyleVisibility.
function stShowIfOk(c) {
  if (!c) return true;
  if (Array.isArray(c.any)) return c.any.some((x) => stShowIfOk(x));
  if (Array.isArray(c.all)) return c.all.every((x) => stShowIfOk(x));
  if (!c.key) return true;
  const val = stVal(c.key);
  if (c.eq !== undefined) return val === c.eq;
  if (c.ne !== undefined) return val !== c.ne;
  if (c.in !== undefined) return Array.isArray(c.in) && c.in.includes(val);
  return true;
}

function isNodeOn(item) {
  if (!item || !item.toggle) return true;
  const s = CURSTYLE || {};
  if (item.toggle === 'disclaimer') {
    return s.disclaimer !== '';
  }
  // Галка Камеры 2 при замкнутой цепи повторяет галку Камеры 1: своего значения в
  // старом стиле нет вовсе, и группа не должна выглядеть выключенной, пока цвет
  // Камеры 1 включён (показ серых полей живёт под этой же галкой).
  if (item.toggle === 'lm2_on' && s.lm2_link !== false) {
    return Boolean(stVal('lm_on'));
  }
  return Boolean(stVal(item.toggle));
}

// Строка блока «Трек ролика» — ТЕМ ЖЕ составом, что строка ручки панели (.strow
// stfield): ячейка controls, колонка точки 8px, имя (.stfield-name + .stfield-lbl) и
// колонка значения (.stfield-right). Иначе подпись попадала в колонку controls шириной
// 12px, и «Куда менять» / «Трек ролика» вставали не на отступ подписей ручек музыки, а
// выпадашка с кнопками — не в колонку значений. Собирается здесь, а не через renderItems:
// у блока нет ни ключа схемы, ни точки «изменено» (это состояние клипа, а не стиль).
function musicRowNode(labelText, labelFor) {
  const row = document.createElement('div');
  row.className = 'strow stfield';

  // колонка 1: спейсер — у ручки тут треугольник, у блока состояния его нет
  const ctl1 = document.createElement('span');
  ctl1.className = 'strow-ctl';
  const spc = document.createElement('span');
  spc.className = 'sttw-spacer';
  ctl1.appendChild(spc);
  row.appendChild(ctl1);

  // колонка 2: точка «изменено» — пустая: своего ключа у строки нет
  const dot = document.createElement('span');
  dot.className = 'stdot';
  row.appendChild(dot);

  const nameWrap = document.createElement('div');
  nameWrap.className = 'stfield-name';
  const lbl = document.createElement('label');
  lbl.className = 'stfield-lbl';
  if (labelFor) lbl.htmlFor = labelFor;
  lbl.textContent = t(labelText);
  nameWrap.appendChild(lbl);
  row.appendChild(nameWrap);
  row.appendChild(nameWrap);

  const right = document.createElement('div');
  right.className = 'stfield-right';
  row.appendChild(right);
  return { row: row, right: right };
}

// Блок «Трек ролика» в группе «Музыка»: область правки, текущий трек открытого клипа и
// действия над ним. Ручками схемы он быть не может — это не значение стиля, а состояние
// клипа, поэтому строится здесь и оживляется дверями из 95-styles.js (typeof — стенды
// панели грузят её не всегда).
function musicTrackNode(level) {
  const box = document.createElement('div');
  box.className = 'stmusictrack';
  box.id = 'st_music_track_box';

  // Строка области правки: подпись — на отступе подписей ручек, выпадашка — в колонке
  // значений, ровно как «Источник музыки» рядом. id строки остался: по нему 95-styles.js
  // (musicClipUI) прячет её, когда клип не открыт.
  const scopeParts = musicRowNode('Куда менять', 'st_music_scope');
  const scopeRow = scopeParts.row;
  scopeRow.id = 'st_music_scope_row';
  scopeRow.style.setProperty('--lvl', level);
  const scope = document.createElement('select');
  scope.id = 'st_music_scope';
  scope.className = 'stselect';
  [['clip', 'только этот ролик'], ['style', 'всем роликам со стилем']].forEach(pair => {
    const opt = document.createElement('option');
    opt.value = pair[0];
    opt.textContent = t(pair[1]);
    scope.appendChild(opt);
  });
  scope.onchange = () => {
    if (typeof musicScopeChanged === 'function') musicScopeChanged(scope.value);
  };
  scopeParts.right.appendChild(scope);
  box.appendChild(scopeRow);

  // Строка трека: имя и кнопки — в колонке значений, как у остальных ручек. Класс
  // stfield-wide — тот же, что у ручек «папка»/«файл»: в колонке не одно поле, а имя и
  // две кнопки, и в жёстких 180px имя схлопывалось бы в ноль, а кнопки уезжали за панель.
  const trackParts = musicRowNode('Трек ролика');
  const trackRow = trackParts.row;
  trackRow.classList.add('stfield-wide');
  trackRow.style.setProperty('--lvl', level);
  const trackRight = trackParts.right;
  const trackName = document.createElement('span');
  trackName.className = 'mono stmusictrack-name';
  trackName.id = 'st_music_track';
  trackRight.appendChild(trackName);
  // Кнопки — одним хвостом справа: имя сжимается первым (stmusictrack-name), кнопки не
  // сжимаются и не переносятся по буквам.
  const actions = document.createElement('span');
  actions.className = 'stmusictrack-actions';
  const btnReroll = document.createElement('button');
  btnReroll.type = 'button';
  btnReroll.className = 'sm';
  btnReroll.id = 'st_music_reroll';
  btnReroll.textContent = t('Другой трек');
  btnReroll.setAttribute('aria-label', t('Другой трек'));
  btnReroll.dataset.t = t('Выбрать другой трек из папки музыки: прежний исключается, поэтому трек гарантированно сменится.');
  btnReroll.onclick = () => {
    if (typeof musicReroll === 'function') musicReroll();
  };
  actions.appendChild(btnReroll);
  const btnRevert = document.createElement('button');
  btnRevert.type = 'button';
  btnRevert.className = 'sm';
  btnRevert.id = 'st_music_revert';
  btnRevert.textContent = t('Вернуть как в стиле');
  btnRevert.setAttribute('aria-label', t('Вернуть как в стиле'));
  btnRevert.dataset.t = t('Снять своё переопределение трека: у этого ролика снова играет музыка стиля.');
  btnRevert.onclick = () => {
    if (typeof musicRevert === 'function') musicRevert();
  };
  actions.appendChild(btnRevert);
  trackRight.appendChild(actions);
  box.appendChild(trackRow);

  if (typeof musicClipUI === 'function') musicClipUI();
  return box;
}

function renderStylePanel() {
  const host = document.getElementById('stpanel');
  if (!host) return;
  if (!STSCHEMA || !STSCHEMA.layers) {
    // V11: схема не загрузилась в прошлый раз. Пробуем ещё раз — по действию человека
    // (открыл панель), а не циклом: не выйдет — следующее открытие попробует снова.
    loadStyleSchema().then(() => { if (STSCHEMA && STSCHEMA.layers) renderStylePanel(); });
    return;
  }
  host.innerHTML = '';

  // V5: алиас tr убран — вызываем t напрямую, чтобы сторож перевода видел строки

  function renderItems(items, level) {
    const frag = document.createDocumentFragment();
    for (const item of items) {
      if (item.type === 'group') {
        const gBox = document.createElement('div');
        gBox.className = 'stgroup-box';
        gBox.dataset.group = item.id;

        const open = isExpanded(item.id);
        const gRow = document.createElement('div');
        gRow.className = 'strow stgroup';
        gRow.tabIndex = 0;
        gRow.setAttribute('role', 'treeitem');
        gRow.setAttribute('aria-label', t(item.label || item.id));
        gRow.dataset.tw = item.id;
        gRow.style.setProperty('--lvl', level);

        // col 1: обёртка — треугольник + fx-бэйдж + галка
        const ctl1 = document.createElement('span');
        ctl1.className = 'strow-ctl';
        ctl1.style.display = 'inline-flex';
        ctl1.style.alignItems = 'center';
        ctl1.style.gap = '4px';

        // Группа без полей (только галка, например «Слова с глитчем») раскрывать нечего:
        // треугольника нет, колонка остаётся на месте — спейсер, как у полей без числа.
        const hasBody = Boolean(item.items && item.items.length);
        const tw = document.createElement('span');
        if (hasBody) {
          tw.className = 'sttw' + (open ? ' open' : '');
          tw.setAttribute('aria-expanded', open ? 'true' : 'false');
          tw.textContent = '';
        } else {
          tw.className = 'sttw-spacer';
        }
        ctl1.appendChild(tw);

        if (item.fx) {
          const fx = document.createElement('span');
          fx.className = 'stfx';
          fx.textContent = 'fx';
          ctl1.appendChild(fx);
        }

        if (item.toggle) {
          const tch = document.createElement('input');
          tch.type = 'checkbox';
          tch.id = 'st_' + item.toggle;
          tch.className = 'stchk';
          tch.setAttribute('aria-label', t(item.label || item.id));
          tch.onchange = (e) => {
            e.stopPropagation();
            stToggleGroup(item.id, item.toggle, tch.checked);
          };
          ctl1.appendChild(tch);
        }
        gRow.appendChild(ctl1);

        // col 2: точка изменения (фиксированная колонка 8px СЛЕВА от имени)
        const dot = document.createElement('span');
        dot.className = 'stdot';
        dot.title = t('Изменено');
        dot.dataset.dotGroup = item.id;
        gRow.appendChild(dot);

        // col 3: имя группы
        const lbl = document.createElement('span');
        lbl.className = 'stlabel';
        lbl.textContent = t(item.label || item.id);
        if (item.link) {
          const btnLink = document.createElement('button');
          btnLink.type = 'button';
          btnLink.id = 'st_' + item.link;
          btnLink.className = 'stlink-btn icon';
          const linkTip = t('Связано: камера 2 берёт цвет камеры 1. Разомкни, чтобы задать свой');
          btnLink.title = linkTip;
          btnLink.setAttribute('aria-label', linkTip);
          btnLink.dataset.t = linkTip;
          btnLink.onclick = (e) => {
            e.stopPropagation();
            stToggleCam2Link();
          };
          lbl.style.display = 'inline-flex';
          lbl.style.alignItems = 'center';
          lbl.style.gap = '6px';
          lbl.appendChild(btnLink);
        }
        // «!» справа от подписи — той же разметкой, что у полей (span.i + data-t, tipArm
        // армит его вместе с панелью). Клик по «!» не раскрывает группу: за справкой идут
        // наведением, а не для того, чтобы открыть группу.
        if (item.tip) {
          const gTip = document.createElement('span');
          gTip.className = 'i';
          gTip.dataset.t = t(item.tip);
          gTip.textContent = '!';
          gTip.onclick = (e) => { e.stopPropagation(); };
          lbl.appendChild(gTip);
        }
        gRow.appendChild(lbl);

        // col 4: кнопка сброса в колонке значений (180px)
        const rst = document.createElement('button');
        rst.type = 'button';
        rst.className = 'streset';
        rst.textContent = t('Сброс');
        rst.setAttribute('aria-label', t('Сброс'));
        rst.onclick = (e) => {
          e.stopPropagation();
          stReset(item.id);
        };
        gRow.appendChild(rst);

        const safeId = item.id.replace(/\./g, '_');
        const gBody = document.createElement('div');
        gBody.className = 'stbody stbody-lvl' + (level + 1);
        gBody.id = 'stbody_' + safeId;
        gBody.style.display = (open && isNodeOn(item)) ? '' : 'none';

        if (item.items) {
          gBody.appendChild(renderItems(item.items, level + 1));
          // Блок «Трек ролика» — рядом с ручками музыки. Схемой он не описывается: это не
          // настройка стиля, а состояние и действия над треком ОТКРЫТОГО клипа (текущий
          // трек, «Другой трек», «Вернуть как в стиле», область правки), своих ключей у
          // него нет, и ручкой схемы ему быть нечем.
          if (item.id === 'audio.music') gBody.appendChild(musicTrackNode(level + 1));
        }

        const toggleGroup = () => {
          if (!hasBody) return;
          const n = toggleExpanded(item.id);
          tw.classList.toggle('open', n);
          tw.setAttribute('aria-expanded', n ? 'true' : 'false');
          gBody.style.display = (n && isNodeOn(item)) ? '' : 'none';
          if (n) stRevealRow(gRow);
        };

        gRow.onclick = (e) => {
          if (e.target.closest('.stchk') || e.target.closest('.chk') || e.target.closest('button')) return;
          toggleGroup();
        };
        gRow.onkeydown = (e) => {
          if (e.key === 'ArrowRight') {
            if (!isExpanded(item.id)) toggleGroup();
          } else if (e.key === 'ArrowLeft') {
            if (isExpanded(item.id)) toggleGroup();
          } else if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            toggleGroup();
          }
        };

        gBox.appendChild(gRow);
        gBox.appendChild(gBody);
        frag.appendChild(gBox);
      } else if (item.type === 'field') {
        const fRow = document.createElement('div');
        fRow.className = 'strow stfield';
        fRow.id = 'strow_' + item.key;
        fRow.style.setProperty('--lvl', level);
        // Ручки «папка»/«файл»: в колонке значения поле и кнопки («Выбрать…», «Файл…»,
        // «Скачать», карандаш звука) — ей нужна ширина по содержимому, иначе кнопки уезжают
        // за правый край панели и обрезаются (см. .stfield-wide в app.css).
        if (item.ctl === 'file' || item.ctl === 'dir') fRow.classList.add('stfield-wide');

        // col 1: controls (треугольник числа или спейсер)
        const ctl1 = document.createElement('span');
        ctl1.className = 'strow-ctl';
        ctl1.style.display = 'inline-flex';
        ctl1.style.alignItems = 'center';
        ctl1.style.gap = '4px';

        const isNumCtl = (item.ctl === 'num' || item.ctl === 'int' || item.ctl === 'angle');
        let twField = null;
        if (isNumCtl) {
          const fOpen = isExpanded('field_' + item.key);
          twField = document.createElement('span');
          twField.className = 'sttw sttw-field' + (fOpen ? ' open' : '');
          twField.setAttribute('role', 'button');
          twField.tabIndex = 0;
          twField.setAttribute('aria-label', fOpen ? t('Свернуть') : t('Развернуть'));
          twField.setAttribute('aria-expanded', fOpen ? 'true' : 'false');
          twField.dataset.tw = 'field_' + item.key;
          twField.textContent = '';
          ctl1.appendChild(twField);
        } else {
          const spc = document.createElement('span');
          spc.className = 'sttw-spacer';
          ctl1.appendChild(spc);
        }
        fRow.appendChild(ctl1);

        // col 2: точка изменения (фиксированная колонка 8px СЛЕВА от имени)
        const dot = document.createElement('span');
        dot.className = 'stdot';
        dot.title = t('Сброс');
        dot.setAttribute('role', 'button');
        dot.tabIndex = 0;
        dot.setAttribute('aria-label', t('Сброс'));
        dot.dataset.dotKey = item.key;
        dot.onclick = (e) => {
          if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
          stResetKey(item.key);
        };
        dot.onkeydown = (e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            if (e.preventDefault) e.preventDefault();
            if (e.stopPropagation) e.stopPropagation();
            stResetKey(item.key);
          }
        };
        fRow.appendChild(dot);

        // col 3: имя поля (1fr, ellipsis + тултип !)
        const nameWrap = document.createElement('div');
        nameWrap.className = 'stfield-name';

        const fTitle = t(item.label || item.key);
        const fLbl = document.createElement('label');
        fLbl.className = 'stfield-lbl';
        if (isNumCtl) {
          fLbl.htmlFor = 'st_' + item.key + '_val';
        } else if (item.ctl === 'color' || item.ctl === 'color_opt') {
          fLbl.htmlFor = 'st_' + item.key + '_hex';
        } else if (item.ctl === 'point') {
          fLbl.htmlFor = item.key === 'cam2_zoom_cx' ? 'st_pickzoom2' : 'st_pickzoom';
        } else if (item.ctl === 'range') {
          fLbl.htmlFor = 'st_' + item.key + '_val';
        } else if (item.key === 'layer_order') {
          fLbl.id = 'st_lbl_layer_order';
        } else if (item.ctl === 'textarea') {
          fLbl.htmlFor = item.key === 'disclaimer' ? 'st_disc_text' : ('st_' + item.key);
        } else {
          fLbl.htmlFor = 'st_' + item.key;
        }
        fLbl.textContent = fTitle;
        nameWrap.appendChild(fLbl);

        if (item.tip) {
          const tip = document.createElement('span');
          tip.className = 'i';
          tip.dataset.t = t(item.tip);
          tip.textContent = '!';
          nameWrap.appendChild(tip);
        }
        fRow.appendChild(nameWrap);

        const right = document.createElement('div');
        right.className = 'stfield-right';

        if (isNumCtl) {
          const span = document.createElement('span');
          span.className = 'stnum-val';
          span.id = 'st_' + item.key + '_val';
          span.dataset.key = item.key;
          span.tabIndex = 0;
          span.setAttribute('role', 'spinbutton');
          span.setAttribute('aria-label', fTitle);
          const limMin = item.lim_min != null ? item.lim_min : (item.min != null ? item.min : null);
          const limMax = item.lim_max != null ? item.lim_max : (item.max != null ? item.max : null);
          if (limMin != null) span.setAttribute('aria-valuemin', limMin);
          if (limMax != null) span.setAttribute('aria-valuemax', limMax);
          span.setAttribute('aria-valuenow', '0');
          span.textContent = '0';

          const edit = document.createElement('input');
          edit.type = 'text';
          edit.className = 'stnum-edit';
          edit.id = 'st_' + item.key + '_input';
          edit.dataset.key = item.key;
          edit.style.display = 'none';
          edit.setAttribute('aria-label', fTitle);

          right.appendChild(span);
          right.appendChild(edit);
          initNumDrag(span, edit, item);
        } else if (item.ctl === 'bool') {
          const chk = document.createElement('input');
          chk.type = 'checkbox';
          chk.id = 'st_' + item.key;
          chk.className = 'stchk';
          // Ручки выбора трека (music_mode/music_dir/music_src) — своя дверь: у открытого
          // клипа по умолчанию это ПЕРЕОПРЕДЕЛЕНИЕ клипа, а не правка стиля (musicFieldEdit,
          // 95-styles.js). Через stEdit() правка пометила бы стиль изменённым и уехала в него.
          chk.onchange = () => (item.track && typeof musicFieldEdit === 'function')
            ? musicFieldEdit() : stEdit();
          right.appendChild(chk);
        } else if (item.ctl === 'color' || item.ctl === 'color_opt') {
          const cWrap = document.createElement('div');
          cWrap.className = 'stcolor-wrap';

          const swatch = document.createElement('input');
          swatch.type = 'color';
          swatch.id = 'st_' + item.key + '_color';
          swatch.className = 'stcolor-swatch';
          swatch.setAttribute('aria-label', fTitle);
          swatch.onchange = () => stColorSwatchChange(item.key, swatch.value);

          const hex = document.createElement('input');
          hex.type = 'text';
          hex.id = 'st_' + item.key + '_hex';
          hex.className = 'sthex';
          hex.maxLength = 7;
          hex.placeholder = item.ctl === 'color_opt' ? '' : '#FFFFFF';
          hex.onchange = () => stHexChange(item.key, hex.value);
          hex.oninput = () => stHexInput(item.key, hex.value);

          cWrap.appendChild(swatch);
          cWrap.appendChild(hex);
          right.appendChild(cWrap);
        } else if (item.ctl === 'select') {
          const sel = document.createElement('select');
          sel.id = 'st_' + item.key;
          sel.className = 'stselect';
          sel.onchange = () => (item.track && typeof musicFieldEdit === 'function')
            ? musicFieldEdit() : stEdit();
          if (item.options) {
            for (const opt of item.options) {
              const o = document.createElement('option');
              o.value = opt[0];
              o.textContent = t(opt[1]);
              sel.appendChild(o);
            }
          }
          right.appendChild(sel);
        } else if (item.ctl === 'font') {
          const inp = document.createElement('input');
          inp.type = 'text';
          inp.id = 'st_' + item.key;
          inp.className = 'stfont';
          inp.setAttribute('list', item.list || 'fontlist');
          if (item.placeholder) inp.placeholder = t(item.placeholder);
          inp.onchange = () => stEdit();
          inp.oninput = () => stEdit();
          right.appendChild(inp);
        } else if (item.ctl === 'file') {
          const fWrap = document.createElement('div');
          fWrap.className = 'stfile-wrap';

          const inp = document.createElement('input');
          inp.type = 'text';
          inp.id = 'st_' + item.key;
          inp.className = 'stfile';
          if (item.placeholder) inp.placeholder = t(item.placeholder);
          inp.onchange = () => (item.track && typeof musicFieldEdit === 'function')
            ? musicFieldEdit() : stEdit();

          const btnPick = document.createElement('button');
          btnPick.type = 'button';
          btnPick.className = 'sm';
          btnPick.textContent = t('Файл…');
          btnPick.setAttribute('aria-label', fTitle + ' — ' + t('Файл…'));
          btnPick.onclick = () => {
            // Файл трека выбирается звуковым диалогом: у остальных file-полей —
            // общий выбор файла (pickInto), у музыки — звук (pickAudioInto).
            if (item.track && typeof pickAudioInto === 'function') pickAudioInto('st_' + item.key);
            else if (typeof pickInto === 'function') pickInto('st_' + item.key);
          };

          const btnEdit = document.createElement('button');
          btnEdit.type = 'button';
          btnEdit.className = 'icon';
          btnEdit.setAttribute('aria-label', t('Настройка звука'));
          btnEdit.innerHTML = '<span data-ic="pencil"></span>';
          btnEdit.onclick = () => {
            if (typeof openSfxEdit === 'function') openSfxEdit('st_' + item.key);
          };

          fWrap.appendChild(inp);
          fWrap.appendChild(btnPick);
          // Карандаш звукового редактора — только у ЗВУКОВЫХ полей (sfx в схеме). У подложки
          // фото-вставок звука нет: кнопка открывала бы редактор пустого префикса.
          if (item.sfx) fWrap.appendChild(btnEdit);
          // «Скачать» — у поля музыки: до этой кнопки ссылка скачивалась только на сборке,
          // и проверить, что по ней есть что качать, было нечем (musicDownload).
          if (item.download && typeof musicDownload === 'function') {
            const btnDl = document.createElement('button');
            btnDl.type = 'button';
            btnDl.className = 'sm';
            btnDl.id = 'st_' + item.key + '_dl';
            btnDl.textContent = t('Скачать');
            btnDl.setAttribute('aria-label', fTitle + ' — ' + t('Скачать'));
            btnDl.onclick = () => musicDownload();
            fWrap.appendChild(btnDl);
          }
          right.appendChild(fWrap);
        } else if (item.ctl === 'dir') {
          // Папка (не файл): тот же нативный выбор папки, что у прочих полей-папок
          // (pickdir), но значение доводит своя дверь поля — musicDirPicked.
          const dWrap = document.createElement('div');
          dWrap.className = 'stfile-wrap';

          const dInp = document.createElement('input');
          dInp.type = 'text';
          dInp.id = 'st_' + item.key;
          dInp.className = 'stfile';
          if (item.placeholder) dInp.placeholder = t(item.placeholder);
          dInp.onchange = () => (item.track && typeof musicFieldEdit === 'function')
            ? musicFieldEdit() : stEdit();

          const dBtn = document.createElement('button');
          dBtn.type = 'button';
          dBtn.className = 'sm';
          dBtn.textContent = t('Выбрать…');
          dBtn.setAttribute('aria-label', fTitle + ' — ' + t('Выбрать…'));
          dBtn.onclick = () => {
            if (typeof pickdir === 'function') pickdir('st_' + item.key);
          };

          dWrap.appendChild(dInp);
          dWrap.appendChild(dBtn);
          right.appendChild(dWrap);
        } else if (item.ctl === 'point') {
          const ptWrap = document.createElement('div');
          ptWrap.className = 'stpoint-wrap';

          const lblX = document.createElement('span');
          lblX.className = 'stpoint-lbl';
          lblX.textContent = t('X');

          const spanX = document.createElement('span');
          spanX.className = 'stnum-val';
          spanX.id = 'st_' + item.key + '_val';
          spanX.tabIndex = 0;
          spanX.role = 'spinbutton';
          spanX.setAttribute('aria-label', fTitle + ' X');
          spanX.textContent = '50';

          const editX = document.createElement('input');
          editX.type = 'text';
          editX.className = 'stnum-edit';
          editX.id = 'st_' + item.key + '_input';
          editX.dataset.key = item.key;
          editX.style.display = 'none';
          editX.setAttribute('aria-label', fTitle + ' X');

          const fieldX = {
            key: item.key,
            ctl: 'num',
            min: 0,
            max: 100,
            lim_min: 0,
            lim_max: 100,
            step: 0.1
          };
          initNumDrag(spanX, editX, fieldX);

          const lblY = document.createElement('span');
          lblY.className = 'stpoint-lbl';
          lblY.textContent = t('Y');

          const keyY = item.key2 || (item.key + '_y');
          const spanY = document.createElement('span');
          spanY.className = 'stnum-val';
          spanY.id = 'st_' + keyY + '_val';
          spanY.tabIndex = 0;
          spanY.role = 'spinbutton';
          spanY.setAttribute('aria-label', fTitle + ' Y');
          spanY.textContent = '50';

          const editY = document.createElement('input');
          editY.type = 'text';
          editY.className = 'stnum-edit';
          editY.id = 'st_' + keyY + '_input';
          editY.dataset.key = keyY;
          editY.style.display = 'none';
          editY.setAttribute('aria-label', fTitle + ' Y');

          const fieldY = {
            key: keyY,
            ctl: 'num',
            min: 0,
            max: 100,
            lim_min: 0,
            lim_max: 100,
            step: 0.1
          };
          initNumDrag(spanY, editY, fieldY);

          const btnPick = document.createElement('button');
          btnPick.type = 'button';
          btnPick.className = 'sm';
          // у поля камеры 2 свой id (два одинаковых id на странице нельзя) и явная цель
          btnPick.id = item.key === 'cam2_zoom_cx' ? 'st_pickzoom2' : 'st_pickzoom';
          btnPick.textContent = t('Прицел');
          btnPick.setAttribute('aria-label', fTitle);
          btnPick.onclick = () => {
            if (typeof pickZoomPoint === 'function') pickZoomPoint(item.key === 'cam2_zoom_cx' ? 'cam2' : undefined);
          };

          ptWrap.appendChild(lblX);
          ptWrap.appendChild(spanX);
          ptWrap.appendChild(editX);
          ptWrap.appendChild(lblY);
          ptWrap.appendChild(spanY);
          ptWrap.appendChild(editY);
          ptWrap.appendChild(btnPick);
          right.appendChild(ptWrap);
        } else if (item.ctl === 'range') {
          const rngWrap = document.createElement('div');
          rngWrap.className = 'stpoint-wrap';

          const lbl1 = document.createElement('span');
          lbl1.className = 'stpoint-lbl';
          lbl1.textContent = t('от');

          const span1 = document.createElement('span');
          span1.className = 'stnum-val';
          span1.id = 'st_' + item.key + '_val';
          span1.tabIndex = 0;
          span1.setAttribute('role', 'spinbutton');
          span1.setAttribute('aria-label', fTitle + ' ' + t('от'));
          span1.textContent = item.plus ? '+0' : '0';

          const edit1 = document.createElement('input');
          edit1.type = 'text';
          edit1.className = 'stnum-edit';
          edit1.id = 'st_' + item.key + '_input';
          edit1.dataset.key = item.key;
          edit1.style.display = 'none';
          edit1.setAttribute('aria-label', fTitle + ' ' + t('от'));

          const field1 = {
            key: item.key,
            ctl: 'num',
            min: item.min,
            max: item.max,
            lim_min: item.lim_min,
            lim_max: item.lim_max,
            step: item.step || 1,
            plus: item.plus
          };
          initNumDrag(span1, edit1, field1);

          const lbl2 = document.createElement('span');
          lbl2.className = 'stpoint-lbl';
          lbl2.textContent = t('до');

          const key2 = item.key2;
          const span2 = document.createElement('span');
          span2.className = 'stnum-val';
          span2.id = 'st_' + key2 + '_val';
          span2.tabIndex = 0;
          span2.setAttribute('role', 'spinbutton');
          span2.setAttribute('aria-label', fTitle + ' ' + t('до'));
          span2.textContent = item.plus ? '+0' : '0';

          const edit2 = document.createElement('input');
          edit2.type = 'text';
          edit2.className = 'stnum-edit';
          edit2.id = 'st_' + key2 + '_input';
          edit2.dataset.key = key2;
          edit2.style.display = 'none';
          edit2.setAttribute('aria-label', fTitle + ' ' + t('до'));

          const field2 = {
            key: key2,
            ctl: 'num',
            min: item.min,
            max: item.max,
            lim_min: item.lim_min,
            lim_max: item.lim_max,
            step: item.step || 1,
            plus: item.plus
          };
          initNumDrag(span2, edit2, field2);

          rngWrap.appendChild(lbl1);
          rngWrap.appendChild(span1);
          rngWrap.appendChild(edit1);
          rngWrap.appendChild(lbl2);
          rngWrap.appendChild(span2);
          rngWrap.appendChild(edit2);
          right.appendChild(rngWrap);
        } else if (item.ctl === 'textarea') {
          const ta = document.createElement('textarea');
          ta.id = item.key === 'disclaimer' ? 'st_disc_text' : ('st_' + item.key);
          ta.className = 'sttextarea';
          ta.rows = 3;
          if (item.placeholder) ta.placeholder = t(item.placeholder);
          ta.onchange = () => stEdit();
          ta.oninput = () => stEdit();
          right.appendChild(ta);
        }

        fRow.appendChild(right);
        frag.appendChild(fRow);

        // V7: у layer_order раньше была голая коробка списка — без метки, точки
        // «изменено» и сброса. Виджет порядка остаётся как есть (renderLayerOrderUI
        // ищет #st_layer_order_list), но идёт отдельной строкой: в колонку значений
        // (180px) он не влезает — так же, как ползунок у числового поля.
        if (item.ctl === 'layer_order') {
          const loBox = document.createElement('div');
          loBox.id = 'st_layer_order_list';
          loBox.className = 'layer-order-list';
          loBox.setAttribute('role', 'list');
          loBox.setAttribute('aria-labelledby', 'st_lbl_layer_order');
          loBox.style.setProperty('--lvl', level);
          frag.appendChild(loBox);
          continue;   // виджет порядка — вся обвязка поля, дальше ручек у него нет
        }

        if (isNumCtl) {
          const fOpen = isExpanded('field_' + item.key);
          const sldRow = document.createElement('div');
          sldRow.className = 'strow stslider-row';
          sldRow.id = 'stslider_row_' + item.key;
          sldRow.style.setProperty('--lvl', level);
          sldRow.style.display = fOpen ? '' : 'none';

          const sldWrap = document.createElement('div');
          sldWrap.className = 'stslider-inner';

          const range = document.createElement('input');
          range.type = 'range';
          range.id = 'st_' + item.key + '_slider';
          range.className = 'stslider';
          range.setAttribute('aria-label', fTitle);
          range.min = item.min != null ? item.min : 0;
          range.max = item.max != null ? item.max : 100;
          range.step = item.step != null ? item.step : (item.ctl === 'int' ? 1 : 0.1);
          range.oninput = () => stSliderInput(item.key, range.value);

          if (item.hint === 'rotomask') {
            range.onfocus = () => { if (typeof rotoMaskSync === 'function') rotoMaskSync(); };
            range.onblur = () => { if (typeof rotoMaskHide === 'function') rotoMaskHide(); };
          }

          sldWrap.appendChild(range);

          if (item.ctl === 'angle') {
            const dial = createAngleDial(item.key, item);
            sldWrap.appendChild(dial);
          }

          sldRow.appendChild(sldWrap);
          frag.appendChild(sldRow);

          if (twField) {
            const toggleTw = (e) => {
              if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
              if (e && typeof e.preventDefault === 'function') e.preventDefault();
              const n = toggleExpanded('field_' + item.key);
              twField.classList.toggle('open', n);
              twField.setAttribute('aria-expanded', n ? 'true' : 'false');
              twField.setAttribute('aria-label', n ? t('Свернуть') : t('Развернуть'));
              sldRow.style.display = n ? '' : 'none';
            };
            twField.onclick = toggleTw;
            twField.onkeydown = (e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                toggleTw(e);
              }
            };
          }
        }
      }
    }
    return frag;
  }

  for (const layer of STSCHEMA.layers) {
    const lBox = document.createElement('div');
    lBox.className = 'stlayer-box';
    lBox.dataset.layer = layer.id;

    const open = isExpanded(layer.id);
    const lRow = document.createElement('div');
    lRow.className = 'strow stlayer';
    lRow.tabIndex = 0;
    lRow.setAttribute('role', 'treeitem');
    lRow.setAttribute('aria-label', t(layer.label || layer.id));
    lRow.dataset.tw = layer.id;

    // col 1: обёртка — треугольник + галка (или спейсер)
    const ctl1 = document.createElement('span');
    ctl1.className = 'strow-ctl';
    ctl1.style.display = 'inline-flex';
    ctl1.style.alignItems = 'center';
    ctl1.style.gap = '4px';

    const tw = document.createElement('span');
    tw.className = 'sttw' + (open ? ' open' : '');
    tw.setAttribute('aria-expanded', open ? 'true' : 'false');
    tw.textContent = '';
    ctl1.appendChild(tw);

    if (layer.toggle) {
      const tch = document.createElement('input');
      tch.type = 'checkbox';
      tch.id = 'st_' + layer.toggle;
      tch.className = 'stchk';
      tch.setAttribute('aria-label', t(layer.label || layer.id));
      tch.onchange = (e) => {
        e.stopPropagation();
        stToggleLayer(layer.id, layer.toggle, tch.checked);
      };
      ctl1.appendChild(tch);
    } else {
      const chkSpc = document.createElement('span');
      chkSpc.className = 'stchk-spacer';
      ctl1.appendChild(chkSpc);
    }
    lRow.appendChild(ctl1);

    // col 2: точка изменения (фиксированная колонка 8px СЛЕВА от имени)
    const dot = document.createElement('span');
    dot.className = 'stdot';
    dot.title = t('Изменено');
    dot.dataset.dotLayer = layer.id;
    lRow.appendChild(dot);

    // col 3: имя слоя
    const lbl = document.createElement('span');
    lbl.className = 'stlabel';
    lbl.textContent = t(layer.label || layer.id);
    lRow.appendChild(lbl);

    // col 4: пустая ячейка для колонки значений
    const valSpc = document.createElement('span');
    valSpc.className = 'stval-spacer';
    lRow.appendChild(valSpc);

    const lBody = document.createElement('div');
    lBody.className = 'stbody stbody-lvl1';
    lBody.id = 'stbody_' + layer.id;
    lBody.style.display = (open && isNodeOn(layer)) ? '' : 'none';

    if (layer.items) {
      lBody.appendChild(renderItems(layer.items, 1));
    }

    const toggleLayer = () => {
      const n = toggleExpanded(layer.id);
      if (n && stInAew()) stCollapseOtherLayers(layer.id);
      tw.classList.toggle('open', n);
      tw.setAttribute('aria-expanded', n ? 'true' : 'false');
      lBody.style.display = (n && isNodeOn(layer)) ? '' : 'none';
      if (n) stRevealRow(lRow);
    };

    lRow.onclick = (e) => {
      if (e.target.closest('.stchk') || e.target.closest('.chk') || e.target.closest('button')) return;
      toggleLayer();
    };
    lRow.onkeydown = (e) => {
      if (e.key === 'ArrowRight') {
        if (!isExpanded(layer.id)) toggleLayer();
      } else if (e.key === 'ArrowLeft') {
        if (isExpanded(layer.id)) toggleLayer();
      } else if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        toggleLayer();
      }
    };

    lBox.appendChild(lRow);
    lBox.appendChild(lBody);
    host.appendChild(lBox);
  }

  if (typeof renderLayerOrderUI === 'function') {
    renderLayerOrderUI();
  }

  fillStyleFields();
  // Группу просили показать раньше, чем панель построилась (схема приезжает запросом):
  // доводим указку здесь, иначе фокус уходил бы в пустоту.
  if (ST_FOCUS_WANT) stFocusGroup(ST_FOCUS_WANT);
}

const ST_DRAG_PX = 4;   // пикселей мыши на один шаг поля: 1 px = 1 шаг было не попасть в значение
function initNumDrag(span, input, field) {
  const step = field.step || (field.ctl === 'int' ? 1 : 0.1);
  const limMin = field.lim_min != null ? field.lim_min : (field.min != null ? field.min : -Infinity);
  const limMax = field.lim_max != null ? field.lim_max : (field.max != null ? field.max : Infinity);

  // Ввод открыт: подтверждение однократное. Без флага blur, который приходит следом за
  // Enter или Tab (фокус уходит с input), подтверждал бы значение второй раз.
  let editing = false;
  const openEdit = () => {
    editing = true;
    span.style.display = 'none';
    input.style.display = '';
    input.value = span.textContent;
    input.focus();
    input.select();
  };

  const cancelEdit = () => {
    // Esc отменяет ввод: флаг снимаем ДО возврата фокуса, иначе blur подтвердил бы
    // откаченное значение (и поднял бы «стиль изменён»).
    editing = false;
    input.value = span.textContent;
    input.style.display = 'none';
    span.style.display = '';
    span.focus();
  };

  const commitInput = () => {
    if (!editing) return;
    editing = false;
    input.style.display = 'none';
    span.style.display = '';
    const raw = String(input.value).replace(/^\+/, '');
    const v = parseFloat(raw);
    if (!isNaN(v)) {
      const fin = (field.ctl === 'int') ? Math.round(v) : v;
      span.textContent = field.plus ? ('+' + fin) : fin;
      span.setAttribute('aria-valuenow', fin);
      const slider = document.getElementById('st_' + field.key + '_slider');
      if (slider) slider.value = Math.max(field.min != null ? field.min : -Infinity, Math.min(field.max != null ? field.max : Infinity, fin));
      if (field.ctl === 'angle') updateAngleDial(field.key, fin);
      stFieldEdit(field);
    }
  };

  span.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === 'F2') {
      if (e.preventDefault) e.preventDefault();
      openEdit();
    } else if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
      if (e.preventDefault) e.preventDefault();
      const mult = e.shiftKey ? 10 : 1;
      const delta = (e.key === 'ArrowUp' ? 1 : -1) * step * mult;
      const rawNow = String(span.textContent).replace(/^\+/, '');
      const viewVal = parseFloat(rawNow) || 0;
      let v = viewVal + delta;
      if (field.ctl === 'int') {
        v = Math.round(v);
      } else {
        const dec = (step.toString().split('.')[1] || '').length;
        v = parseFloat(v.toFixed(Math.max(dec, 1)));
      }
      const minB = Math.min(viewVal, limMin);
      const maxB = Math.max(viewVal, limMax);
      v = Math.max(minB, Math.min(maxB, v));
      span.textContent = field.plus ? ('+' + v) : v;
      span.setAttribute('aria-valuenow', v);
      input.value = field.plus ? ('+' + v) : v;
      const slider = document.getElementById('st_' + field.key + '_slider');
      if (slider) slider.value = Math.max(field.min != null ? field.min : -Infinity, Math.min(field.max != null ? field.max : Infinity, v));
      if (field.ctl === 'angle') updateAngleDial(field.key, v);
      stFieldEdit(field);
      if (field.hint === 'rotomask' && typeof rotoMaskSync === 'function') rotoMaskSync();
    }
  });

  span.addEventListener('mousedown', (e) => {
    if (e.button !== 0) return;
    if (e.preventDefault) e.preventDefault();
    const startX = e.clientX;
    const rawNow = String(span.textContent).replace(/^\+/, '');
    const viewVal = parseFloat(rawNow) || 0;
    const minB = Math.min(viewVal, limMin);
    const maxB = Math.max(viewVal, limMax);
    let moved = false;

    if (field.hint === 'rotomask' && typeof rotoMaskSync === 'function') {
      rotoMaskSync();
    }

    const onMove = (ev) => {
      const dx = ev.clientX - startX;
      if (!moved && Math.abs(dx) > 3) moved = true;
      if (moved) {
        // Тяга: один шаг на ST_DRAG_PX пикселей. Ctrl (или ⌘) — точно: шаг делится на 10.
        // Целому полю тоньше единицы не бывает, поэтому там Ctrl шаг не меняет.
        // Shift — крупно, ×10.
        const fine = (ev.ctrlKey || ev.metaKey) && field.ctl !== 'int';
        const base = fine ? step / 10 : step;
        const unit = base * (ev.shiftKey ? 10 : 1);
        let v = viewVal + Math.round(dx / ST_DRAG_PX) * unit;
        if (field.ctl === 'int') v = Math.round(v);
        else {
          const dec = (base.toString().split('.')[1] || '').length;
          v = parseFloat(v.toFixed(Math.max(dec, 1)));
        }
        v = Math.max(minB, Math.min(maxB, v));
        span.textContent = field.plus ? ('+' + v) : v;
        span.setAttribute('aria-valuenow', v);
        input.value = field.plus ? ('+' + v) : v;
        const slider = document.getElementById('st_' + field.key + '_slider');
        if (slider) slider.value = Math.max(field.min != null ? field.min : -Infinity, Math.min(field.max != null ? field.max : Infinity, v));
        if (field.ctl === 'angle') updateAngleDial(field.key, v);
        stFieldEdit(field);
        if (field.hint === 'rotomask' && typeof rotoMaskSync === 'function') rotoMaskSync();
      }
    };

    const onUp = () => {
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
      if (field.hint === 'rotomask' && typeof rotoMaskHide === 'function') rotoMaskHide();
      if (!moved) {
        openEdit();
      }
    };

    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
  });

  // Tab подтверждает ввод и сразу открывает СЛЕДУЮЩЕЕ видимое значение панели (Shift+Tab —
  // предыдущее): набрал число и едешь дальше, не трогая мышь. preventDefault — иначе фокус
  // уйдёт по DOM, а не на следующее число.
  span._stOpenEdit = openEdit;
  input.addEventListener('keydown', (e) => {
    // Enter, Esc и Tab обслуживает само поле. stopPropagation нужен: обработчик Escape окна
    // (50-chrome.js, MODAL_STACK) слушает документ в фазе всплытия и закрыл бы превью
    // вместе с отменой ввода.
    if (e.key === 'Enter' || e.key === 'Escape' || e.key === 'Tab') {
      if (e.stopPropagation) e.stopPropagation();
    }
    if (e.key === 'Enter') {
      if (e.preventDefault) e.preventDefault();
      commitInput();
      span.focus();
    } else if (e.key === 'Escape') {
      if (e.preventDefault) e.preventDefault();
      cancelEdit();
    } else if (e.key === 'Tab') {
      if (e.preventDefault) e.preventDefault();
      commitInput();
      stNumStep(span, e.shiftKey ? -1 : 1);
    }
  });

  input.addEventListener('blur', () => {
    commitInput();
  });
}

// Tab по панели: следующее (dir = 1) или предыдущее (dir = -1) значение в порядке DOM всей
// панели. Видимое — offsetParent не null: скрытые show_if, выключенные и свёрнутые группы
// Tab пропускает и сам не раскрывает. Дошли до края — фокус остаётся на текущем значении.
function stNumStep(fromSpan, dir) {
  const host = document.getElementById('stpanel');
  if (!host) return;
  const all = Array.from(host.querySelectorAll('span.stnum-val'));
  const i = all.indexOf(fromSpan);
  if (i < 0) return;
  for (let k = i + dir; k >= 0 && k < all.length; k += dir) {
    if (all[k].offsetParent !== null && typeof all[k]._stOpenEdit === 'function') {
      all[k]._stOpenEdit();
      return;
    }
  }
  fromSpan.focus();
}

function createAngleDial(key, field) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', 'stangle-dial');
  svg.setAttribute('id', 'st_dial_' + key);
  svg.setAttribute('width', '32');
  svg.setAttribute('height', '32');
  svg.setAttribute('viewBox', '0 0 32 32');

  const circle = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
  circle.setAttribute('cx', '16');
  circle.setAttribute('cy', '16');
  circle.setAttribute('r', '14');
  circle.setAttribute('fill', 'none');
  circle.setAttribute('stroke', 'var(--iron)');
  circle.setAttribute('stroke-width', '1.5');
  svg.appendChild(circle);

  const needle = document.createElementNS('http://www.w3.org/2000/svg', 'line');
  needle.setAttribute('class', 'stangle-needle');
  needle.setAttribute('x1', '16');
  needle.setAttribute('y1', '16');
  needle.setAttribute('x2', '28');
  needle.setAttribute('y2', '16');
  needle.setAttribute('stroke', 'var(--tx)');
  needle.setAttribute('stroke-width', '1.5');
  svg.appendChild(needle);

  const centerDot = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
  centerDot.setAttribute('cx', '16');
  centerDot.setAttribute('cy', '16');
  centerDot.setAttribute('r', '2');
  centerDot.setAttribute('fill', 'var(--tx)');
  svg.appendChild(centerDot);

  svg.addEventListener('mousedown', (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const update = (ev) => {
      const r = svg.getBoundingClientRect();
      const cx = r.left + r.width / 2;
      const cy = r.top + r.height / 2;
      let d = Math.round(Math.atan2(ev.clientY - cy, ev.clientX - cx) * 180 / Math.PI);
      if (d < 0) d += 360;
      const span = document.getElementById('st_' + key + '_val');
      const input = document.getElementById('st_' + key + '_input');
      const slider = document.getElementById('st_' + key + '_slider');
      if (span) span.textContent = d;
      if (input) input.value = d;
      if (slider) slider.value = d;
      updateAngleDial(key, d);
      stEdit();
    };
    const onUp = () => {
      window.removeEventListener('mousemove', update);
      window.removeEventListener('mouseup', onUp);
    };
    window.addEventListener('mousemove', update);
    window.addEventListener('mouseup', onUp);
    update(e);
  });

  return svg;
}

function updateAngleDial(key, deg) {
  const dial = document.getElementById('st_dial_' + key);
  if (!dial) return;
  const needle = dial.querySelector('.stangle-needle');
  if (!needle) return;
  const rad = (parseFloat(deg) || 0) * Math.PI / 180;
  const x2 = 16 + 12 * Math.cos(rad);
  const y2 = 16 + 12 * Math.sin(rad);
  needle.setAttribute('x2', x2.toFixed(1));
  needle.setAttribute('y2', y2.toFixed(1));
}

// Правка числового поля. Громкость голоса спикера (флаг `speaker_db` в схеме) — своя дверь
// setVoiceDb: в стиль не пишется и «стиль изменён» не загорается. Остальные поля — как были.
function stFieldEdit(field) {
  if (field && field.speaker_db && typeof voiceDbBySpeaker === 'function' && voiceDbBySpeaker()) {
    const sp = document.getElementById('st_' + field.key + '_val');
    const v = parseFloat(String(sp ? sp.textContent : '').replace(/−/g, '-').replace(/^\+/, ''));
    if (!isNaN(v) && typeof setVoiceDb === 'function') setVoiceDb(v);
    return;
  }
  stEdit();
}

// Поля громкости голоса спикера — обновить показ (после правки ползунками шагов 1–3).
function stRefreshSpeakerFields() {
  if (!STSCHEMA || !STSCHEMA.layers) return;
  (function walk(items) {
    for (const it of items) {
      if (it.type === 'field' && it.speaker_db) stRefresh(it.key);
      if (it.items) walk(it.items);
    }
  })(STSCHEMA.layers);
}

function stSliderInput(key, val) {
  const field = findFieldByKey(key);
  if (!field) return;
  const span = document.getElementById('st_' + key + '_val');
  const input = document.getElementById('st_' + key + '_input');
  let v = parseFloat(val);
  if (field.ctl === 'int') v = Math.round(v);
  if (span) {
    span.textContent = v;
    span.setAttribute('aria-valuenow', v);
  }
  if (input) input.value = v;
  if (field.ctl === 'angle') updateAngleDial(key, v);
  stFieldEdit(field);
  if (field.hint === 'rotomask' && typeof rotoMaskSync === 'function') rotoMaskSync();
}

function stToggleLayer(layerId, toggleKey, checked) {
  if (!CURSTYLE) CURSTYLE = JSON.parse(JSON.stringify((STSCHEMA && STSCHEMA.base) || {}));
  if (toggleKey === 'disclaimer') {
    if (!checked) CURSTYLE.disclaimer = '';
    else if (CURSTYLE.disclaimer === '') CURSTYLE.disclaimer = null;
  } else {
    CURSTYLE[toggleKey] = checked;
  }
  stEdit();
}

function stToggleGroup(groupId, toggleKey, checked) {
  if (!CURSTYLE) CURSTYLE = JSON.parse(JSON.stringify((STSCHEMA && STSCHEMA.base) || {}));
  if (toggleKey === 'disclaimer') {
    if (!checked) CURSTYLE.disclaimer = '';
    else if (CURSTYLE.disclaimer === '') CURSTYLE.disclaimer = null;
  } else {
    CURSTYLE[toggleKey] = checked;
  }
  stEdit();
}

function stHexChange(key, v) {
  v = (v || '').trim();
  if (v && v[0] !== '#') v = '#' + v;
  if (/^#[0-9a-fA-F]{6}$/.test(v)) {
    v = v.toUpperCase();
    const hex = document.getElementById('st_' + key + '_hex');
    const col = document.getElementById('st_' + key + '_color');
    if (hex) hex.value = v;
    if (col) col.value = v;
    stEdit();
  } else {
    const field = findFieldByKey(key);
    if (field && field.ctl === 'color_opt' && !v) {
      const hex = document.getElementById('st_' + key + '_hex');
      if (hex) hex.value = '';
      stEdit();
    }
  }
}

function stHexInput(key, v) {
  v = (v || '').trim();
  if (v && v[0] !== '#') v = '#' + v;
  if (/^#[0-9a-fA-F]{6}$/.test(v)) {
    v = v.toUpperCase();
    const col = document.getElementById('st_' + key + '_color');
    if (col) col.value = v;
  }
}

function stColorSwatchChange(key, v) {
  const hex = document.getElementById('st_' + key + '_hex');
  if (hex) hex.value = v.toUpperCase();
  stEdit();
}

function fillStyleFields() {
  const s = CURSTYLE || {};
  if (typeof stMigrateCamZoom === 'function') stMigrateCamZoom(s);
  if (!STSCHEMA || !STSCHEMA.layers) return;

  const isLm2Linked = (s.lm2_link !== false);
  const btnLink = document.getElementById('st_lm2_link');
  if (btnLink) {
    // ico живёт в 20-widgets.js; node-стенды панели его не грузят — там иконки просто нет
    // (эмодзи в хроме интерфейса запрещены, запасной картинкой им не место).
    btnLink.innerHTML = typeof ico === 'function' ? ico(isLm2Linked ? 'link' : 'unlink', 'ic-sm') : '';
    btnLink.classList.toggle('st-linked', isLm2Linked);
    btnLink.classList.toggle('st-unlinked', !isLm2Linked);
  }

  function walk(items) {
    for (const item of items) {
      if (item.type === 'field') {
        // Ручки выбора трека показывают ЭФФЕКТИВНОЕ значение клипа (переопределение или
        // стиль) — своя дверь, а не значение CURSTYLE: у клипа со своим треком поля
        // обязаны показывать именно его, иначе «стоит файл А, а играет Б».
        // Громкость голоса спикера показывает дверь спикера (voiceDbOf), а не стиль клипа.
        let val = (item.track && typeof musicFieldValue === 'function')
          ? musicFieldValue(item.key)
          : (item.speaker_db && typeof voiceDbOf === 'function') ? voiceDbOf() : s[item.key];
        const isCam2Field = item.key && item.key.startsWith('lm2_');
        if (isLm2Linked && isCam2Field) {
          const k1 = 'lm_' + item.key.slice(4);
          val = s[k1];
        }
        const view = stView(item, val);
        if (isCam2Field) {
          const fRow = document.getElementById('strow_' + item.key);
          if (fRow) fRow.classList.toggle('stdisabled', isLm2Linked);
          const inp = document.getElementById('st_' + item.key + '_input');
          if (inp) inp.disabled = isLm2Linked;
          const slider = document.getElementById('st_' + item.key + '_slider');
          if (slider) slider.disabled = isLm2Linked;
        }

        if (item.ctl === 'bool') {
          const chk = document.getElementById('st_' + item.key);
          if (chk) chk.checked = !!view;
        } else if (item.ctl === 'color') {
          const col = document.getElementById('st_' + item.key + '_color');
          const hex = document.getElementById('st_' + item.key + '_hex');
          if (col) col.value = view;
          if (hex) hex.value = view.toUpperCase();
        } else if (item.ctl === 'color_opt') {
          const col = document.getElementById('st_' + item.key + '_color');
          const hex = document.getElementById('st_' + item.key + '_hex');
          if (col) col.value = view ? view : '#FFFFFF';
          if (hex) hex.value = view ? view.toUpperCase() : '';
        } else if (item.ctl === 'num' || item.ctl === 'int' || item.ctl === 'angle') {
          const span = document.getElementById('st_' + item.key + '_val');
          const inp = document.getElementById('st_' + item.key + '_input');
          const slider = document.getElementById('st_' + item.key + '_slider');
          if (span) {
            span.textContent = view;
            span.setAttribute('aria-valuenow', view);
          }
          if (inp) inp.value = view;
          if (slider) slider.value = Math.max(item.min != null ? item.min : -Infinity, Math.min(item.max != null ? item.max : Infinity, view));
          if (item.ctl === 'angle') updateAngleDial(item.key, view);
        } else if (item.ctl === 'point') {
          const baseDefX = (STSCHEMA && STSCHEMA.base && STSCHEMA.base[item.key]) != null ? STSCHEMA.base[item.key] : 0.5;
          const baseDefY = (item.key2 && STSCHEMA && STSCHEMA.base && STSCHEMA.base[item.key2]) != null ? STSCHEMA.base[item.key2] : 0.5;
          const vx = stConv.frac_pct.toView(s[item.key] != null ? s[item.key] : baseDefX);
          const vy = item.key2 ? stConv.frac_pct.toView(s[item.key2] != null ? s[item.key2] : baseDefY) : null;

          const spanX = document.getElementById('st_' + item.key + '_val');
          const inpX = document.getElementById('st_' + item.key + '_input');
          if (spanX) {
            spanX.textContent = vx;
            spanX.setAttribute('aria-valuenow', vx);
          }
          if (inpX) inpX.value = vx;

          if (item.key2) {
            const spanY = document.getElementById('st_' + item.key2 + '_val');
            const inpY = document.getElementById('st_' + item.key2 + '_input');
            if (spanY) {
              spanY.textContent = vy;
              spanY.setAttribute('aria-valuenow', vy);
            }
            if (inpY) inpY.value = vy;
          }
        } else if (item.ctl === 'range') {
          const baseDef1 = (STSCHEMA && STSCHEMA.base && STSCHEMA.base[item.key]) != null ? STSCHEMA.base[item.key] : 0;
          const baseDef2 = (item.key2 && STSCHEMA && STSCHEMA.base && STSCHEMA.base[item.key2]) != null ? STSCHEMA.base[item.key2] : 0;
          let v1 = s[item.key] != null ? s[item.key] : baseDef1;
          let v2 = (item.key2 && s[item.key2] != null) ? s[item.key2] : baseDef2;
          if (item.key2 && v1 > v2) {
            const tmp = v1; v1 = v2; v2 = tmp;
            s[item.key] = v1;
            s[item.key2] = v2;
          }
          const disp1 = item.plus ? ('+' + v1) : String(v1);
          const disp2 = item.plus ? ('+' + v2) : String(v2);

          const span1 = document.getElementById('st_' + item.key + '_val');
          const inp1 = document.getElementById('st_' + item.key + '_input');
          if (span1) {
            span1.textContent = disp1;
            span1.setAttribute('aria-valuenow', v1);
          }
          if (inp1) inp1.value = disp1;

          if (item.key2) {
            const span2 = document.getElementById('st_' + item.key2 + '_val');
            const inp2 = document.getElementById('st_' + item.key2 + '_input');
            if (span2) {
              span2.textContent = disp2;
              span2.setAttribute('aria-valuenow', v2);
            }
            if (inp2) inp2.value = disp2;
          }
        } else if (item.ctl === 'textarea') {
          const ta = document.getElementById(item.key === 'disclaimer' ? 'st_disc_text' : ('st_' + item.key));
          if (ta) ta.value = view != null ? view : '';
        } else {
          const el = document.getElementById('st_' + item.key);
          if (el) el.value = view != null ? view : '';
        }
      } else if (item.type === 'group' || item.id) {
        if (item.toggle) {
          const chk = document.getElementById('st_' + item.toggle);
          if (chk) {
            if (item.toggle === 'lm2_on') {
              chk.disabled = isLm2Linked;
              if (isLm2Linked) {
                const baseDef = (STSCHEMA && STSCHEMA.base) ? STSCHEMA.base.lm_on : false;
                const val1 = (s.lm_on !== undefined && s.lm_on !== null) ? s.lm_on : baseDef;
                chk.checked = Boolean(val1);
              } else {
                const baseDef = (STSCHEMA && STSCHEMA.base) ? STSCHEMA.base.lm2_on : false;
                const val2 = (s.lm2_on !== undefined && s.lm2_on !== null) ? s.lm2_on : baseDef;
                chk.checked = Boolean(val2);
              }
            } else if (item.toggle === 'disclaimer') {
              chk.checked = (s.disclaimer !== '');
            } else {
              const baseDef = (STSCHEMA && STSCHEMA.base) ? STSCHEMA.base[item.toggle] : false;
              const val = (s[item.toggle] !== undefined && s[item.toggle] !== null) ? s[item.toggle] : baseDef;
              chk.checked = Boolean(val);
            }
          }
        }
        if (item.items) walk(item.items);
      }
    }
  }

  walk(STSCHEMA.layers);
  updateStyleVisibility();

  if (typeof updateHlFontList === 'function') updateHlFontList();
  if (typeof reflectStyle === 'function') reflectStyle();
  if (typeof syncSldnums === 'function') syncSldnums();
  if (typeof syncSubTabUI === 'function') syncSubTabUI();
  if (typeof applyStyleHlColor === 'function') applyStyleHlColor();
  if (typeof styleSubPos === 'function') styleSubPos();
  // Панель заполнена стилем клипа (выбор стиля, кастом, правка шаблона, смена клипа): прежний
  // ответ сервера про кнопку рото уже не про него. captureAE этих путей не всех касается.
  if (typeof ipvCalcStyleChanged === 'function') ipvCalcStyleChanged();
  if (typeof aewUpdateCaptionUI === 'function') aewUpdateCaptionUI();
  if (typeof updateStyleDiffDots === 'function') updateStyleDiffDots();
  if (typeof renderLayerOrderUI === 'function') renderLayerOrderUI();
  if (typeof musicClipUI === 'function') musicClipUI();
}

function stEdit() {
  CURSTYLE = CURSTYLE || {};
  if (typeof styleTouched === 'function') styleTouched();
  else if (typeof STYLE_TOUCHED !== 'undefined') STYLE_TOUCHED = true;
  if (!STSCHEMA || !STSCHEMA.layers) return;

  // hl_font пишется как null при снятой галке «Выделять жирным» (как в старом stEdit).
  // Галку читаем по её полю из схемы: id старой разметки (st_hlbold) в панели не существует,
  // из-за чего галка не читалась вовсе и hl_font не обнулялся.
  const hlBoldVal = stReadView('hl_bold');

  function walk(items) {
    for (const item of items) {
      if (item.type === 'field') {
        // Громкость голоса спикера пишет свою дверь (setVoiceDb), а не стиль: при спикере
        // поле стиля не читаем и не пишем — иначе правка громкости пометила бы стиль.
        if (item.speaker_db && typeof voiceDbBySpeaker === 'function' && voiceDbBySpeaker()) continue;
        // Ручки выбора трека стиль НЕ пишут, когда правят ПЕРЕОПРЕДЕЛЕНИЕ клипа: их
        // правку доводит своя дверь musicFieldEdit, и запись их значения в CURSTYLE
        // означала бы «сменил трек у ролика — изменил стиль всем». В области «всем
        // роликам», без открытого клипа и в стендах панели без 95-styles.js поля идут
        // общим путём — там запись в CURSTYLE и есть правильное поведение.
        if (item.track && typeof musicScope === 'function' && musicScope() === 'clip') continue;
        if (CURSTYLE.lm2_link !== false && item.key && item.key.startsWith('lm2_')) {
          // Цепочка замкнута: своё значение камеры 2 не действует, в стиль не пишется.
          // Своё, оставшееся от разомкнутой цепи, не стираем («можно их не стирать»),
          // а незаведённого ключа панель не оставляет: туда уезжает значение камеры 1 —
          // ровно то, что показывало серое поле.
          if (CURSTYLE[item.key] === undefined || CURSTYLE[item.key] === null) {
            const k1 = 'lm_' + item.key.slice(4);
            const b = (STSCHEMA && STSCHEMA.base) || {};
            CURSTYLE[item.key] = (CURSTYLE[k1] !== undefined && CURSTYLE[k1] !== null)
              ? CURSTYLE[k1] : b[k1];
          }
          continue;
        }
        let view = null;
        if (item.ctl === 'bool') {
          const chk = document.getElementById('st_' + item.key);
          view = chk ? chk.checked : false;
        } else if (item.ctl === 'color') {
          const hex = document.getElementById('st_' + item.key + '_hex');
          const col = document.getElementById('st_' + item.key + '_color');
          view = hex && hex.value ? hex.value : (col ? col.value : '');
        } else if (item.ctl === 'color_opt') {
          const hex = document.getElementById('st_' + item.key + '_hex');
          view = hex ? hex.value.trim() : '';
        } else if (item.ctl === 'num' || item.ctl === 'int' || item.ctl === 'angle') {
          const span = document.getElementById('st_' + item.key + '_val');
          const inp = document.getElementById('st_' + item.key + '_input');
          view = span && span.style.display !== 'none' ? span.textContent : (inp ? inp.value : '');
        } else if (item.ctl === 'point') {
          const spanX = document.getElementById('st_' + item.key + '_val');
          const inpX = document.getElementById('st_' + item.key + '_input');
          const rawX = (spanX && spanX.style.display !== 'none') ? spanX.textContent : (inpX ? inpX.value : '');
          const spanY = item.key2 ? document.getElementById('st_' + item.key2 + '_val') : null;
          const inpY = item.key2 ? document.getElementById('st_' + item.key2 + '_input') : null;
          const rawY = (spanY && spanY.style.display !== 'none') ? spanY.textContent : (inpY ? inpY.value : '');

          if (rawX !== '' && !isNaN(parseFloat(rawX))) {
            CURSTYLE[item.key] = stConv.frac_pct.toStore(rawX);
          } else if (CURSTYLE[item.key] === undefined) {
            const baseDefX = (STSCHEMA && STSCHEMA.base && STSCHEMA.base[item.key]);
            CURSTYLE[item.key] = baseDefX != null ? baseDefX : 0.5;
          }
          if (item.key2) {
            if (rawY !== '' && !isNaN(parseFloat(rawY))) {
              CURSTYLE[item.key2] = stConv.frac_pct.toStore(rawY);
            } else if (CURSTYLE[item.key2] === undefined) {
              const baseDefY = (STSCHEMA && STSCHEMA.base && STSCHEMA.base[item.key2]);
              CURSTYLE[item.key2] = baseDefY != null ? baseDefY : 0.5;
            }
          }
          if (typeof zoomPickMark === 'function') zoomPickMark();
          continue;
        } else if (item.ctl === 'range') {
          const span1 = document.getElementById('st_' + item.key + '_val');
          const inp1 = document.getElementById('st_' + item.key + '_input');
          const raw1 = (span1 && span1.style.display !== 'none') ? span1.textContent : (inp1 ? inp1.value : '');
          const span2 = item.key2 ? document.getElementById('st_' + item.key2 + '_val') : null;
          const inp2 = item.key2 ? document.getElementById('st_' + item.key2 + '_input') : null;
          const raw2 = (span2 && span2.style.display !== 'none') ? span2.textContent : (inp2 ? inp2.value : '');

          let v1 = raw1 !== '' ? parseFloat(String(raw1).replace(/^\+/, '')) : NaN;
          let v2 = raw2 !== '' ? parseFloat(String(raw2).replace(/^\+/, '')) : NaN;

          const baseDef1 = (STSCHEMA && STSCHEMA.base && STSCHEMA.base[item.key]);
          const baseDef2 = (item.key2 && STSCHEMA && STSCHEMA.base && STSCHEMA.base[item.key2]);

          if (isNaN(v1)) v1 = CURSTYLE[item.key] != null ? CURSTYLE[item.key] : (baseDef1 != null ? baseDef1 : 0);
          if (isNaN(v2)) v2 = (item.key2 && CURSTYLE[item.key2] != null) ? CURSTYLE[item.key2] : (baseDef2 != null ? baseDef2 : 0);

          if (item.key2 && !isNaN(v1) && !isNaN(v2) && v1 > v2) {
            const tmp = v1;
            v1 = v2;
            v2 = tmp;
            const disp1 = item.plus ? ('+' + v1) : String(v1);
            const disp2 = item.plus ? ('+' + v2) : String(v2);
            if (span1) {
              span1.textContent = disp1;
              span1.setAttribute('aria-valuenow', v1);
            }
            if (inp1) inp1.value = disp1;
            if (span2) {
              span2.textContent = disp2;
              span2.setAttribute('aria-valuenow', v2);
            }
            if (inp2) inp2.value = disp2;
          }

          CURSTYLE[item.key] = v1;
          if (item.key2) CURSTYLE[item.key2] = v2;
          continue;
        } else if (item.ctl === 'textarea') {
          if (item.key === 'disclaimer') {
            const chk = document.getElementById('st_disclaimer');
            const show = chk ? chk.checked : (CURSTYLE.disclaimer !== '');
            const ta = document.getElementById('st_disc_text');
            const txt = ta ? ta.value.trim() : '';
            CURSTYLE.disclaimer = show ? (txt || null) : '';
            continue;
          }
          const ta = document.getElementById('st_' + item.key);
          view = ta ? ta.value : '';
        } else if (item.ctl === 'layer_order') {
          CURSTYLE.layer_order = stStore(item, CURSTYLE.layer_order);
          continue;
        } else {
          const el = document.getElementById('st_' + item.key);
          view = el ? el.value : '';
        }

        const opt = { hl_bold: hlBoldVal, orig: CURSTYLE[item.key] };
        CURSTYLE[item.key] = stStore(item, view, opt);
        // Парная ручка без своего ключа: показ берётся у пары, и после правки
        // САМОЙ пары в поле осталось бы старое число. Обновляем показ сразу — иначе
        // следующий stEdit прочитает из DOM устаревшее число и запишет его как заданное.
        if (item.fallback_key && CURSTYLE[item.key] == null) stRefresh(item.key);
      } else if (item.type === 'group' || item.id) {
        if (item.toggle) {
          if (CURSTYLE.lm2_link !== false && item.toggle === 'lm2_on') {
            // При замкнутой цепи галка lm2_on повторяет lm_on: своё оставшееся значение
            // не трогаем, а незаведённое заводим как у камеры 1 — панель не оставляет
            // ключей без значения (см. ту же дверь у полей выше).
            if (CURSTYLE.lm2_on === undefined || CURSTYLE.lm2_on === null) {
              const b = (STSCHEMA && STSCHEMA.base) || {};
              const v1 = (CURSTYLE.lm_on !== undefined && CURSTYLE.lm_on !== null)
                ? CURSTYLE.lm_on : b.lm_on;
              CURSTYLE.lm2_on = Boolean(v1);
            }
          } else {
            const chk = document.getElementById('st_' + item.toggle);
            if (chk) {
              if (item.toggle === 'disclaimer') {
                if (!chk.checked) CURSTYLE.disclaimer = '';
                else if (CURSTYLE.disclaimer === '') CURSTYLE.disclaimer = null;
              } else {
                CURSTYLE[item.toggle] = chk.checked;
              }
            } else {
              if (item.toggle === 'disclaimer') {
                if (CURSTYLE.disclaimer === undefined) CURSTYLE.disclaimer = null;
              } else if (CURSTYLE[item.toggle] === undefined || CURSTYLE[item.toggle] === null) {
                const baseDef = (STSCHEMA && STSCHEMA.base) ? STSCHEMA.base[item.toggle] : false;
                CURSTYLE[item.toggle] = Boolean(baseDef);
              }
            }
          }
        }
        if (item.items) walk(item.items);
      }
    }
  }

  walk(STSCHEMA.layers);

  if (CURSTYLE.lm2_link !== false) {
    const chk2 = document.getElementById('st_lm2_on');
    if (chk2) chk2.checked = Boolean(CURSTYLE.lm_on);
    for (const p of ST_LM_PARAMS) {
      const k2 = 'lm2_' + p;
      const f2 = findFieldByKey(k2);
      if (!f2) continue;
      const v = CURSTYLE['lm_' + p];
      const view = stView(f2, v);
      const span = document.getElementById('st_' + k2 + '_val');
      const inp = document.getElementById('st_' + k2 + '_input');
      const slider = document.getElementById('st_' + k2 + '_slider');
      if (span) {
        span.textContent = view;
        span.setAttribute('aria-valuenow', view);
      }
      if (inp) inp.value = view;
      if (slider) slider.value = Math.max(f2.min != null ? f2.min : -Infinity, Math.min(f2.max != null ? f2.max : Infinity, view));
    }
  }

  const imEl = document.getElementById('intromode');
  if (imEl && imEl.value) CURSTYLE.intro_mode = imEl.value;
  // V10: в ДАННЫЕ пишем исходное «кастом», а не перевод: в английском интерфейсе
  // t('кастом') клал в стиль 'custom', и метка уезжала в состояние/сборку другой строкой.
  // Переводится только показ — селектор стилей и подсказки зовут t(label) сами.
  CURSTYLE.label = CURSTYLE.label || 'кастом';

  updateStyleVisibility();

  if (typeof reflectStyle === 'function') reflectStyle();
  if (typeof updateHlFontList === 'function') updateHlFontList();
  if (typeof syncSldnums === 'function') syncSldnums();
  if (typeof syncSubTabUI === 'function') syncSubTabUI();
  if (typeof applyStyleHlColor === 'function') applyStyleHlColor();
  if (typeof styleSubPos === 'function') styleSubPos();
  if (typeof syncDbSliders === 'function') syncDbSliders();
  if (typeof applyDbGains === 'function') applyDbGains();
  if (typeof aewUpdateCaptionUI === 'function') aewUpdateCaptionUI();
  if (typeof updateStyleDiffDots === 'function') updateStyleDiffDots();
  if (typeof captureAE === 'function') captureAE();
  if (typeof ipvPlanSoon === 'function') ipvPlanSoon();
  if (typeof updateStyleSaveUI === 'function') updateStyleSaveUI();
}

function updateStyleVisibility() {
  if (!STSCHEMA || !STSCHEMA.layers) return;
  function walk(items) {
    for (const item of items) {
      if (item.type === 'field') {
        const vis = stShowIfOk(item.show_if);
        const row = document.getElementById('strow_' + item.key);
        const sldRow = document.getElementById('stslider_row_' + item.key);
        if (row) row.style.display = vis ? '' : 'none';
        if (sldRow) {
          if (!vis) sldRow.style.display = 'none';
          // V2: при возврате видимости — восстановить состояние слайдера по раскрытости
          // треугольника, иначе он останется скрытым навсегда
          else sldRow.style.display = isExpanded('field_' + item.key) ? '' : 'none';
        }
      } else if (item.type === 'group' || item.id) {
        // show_if группы прячет весь её блок (stgroup-box) — и галку, и тело.
        if (item.type === 'group' && item.show_if) {
          const gb = document.querySelector('.stgroup-box[data-group="' + item.id + '"]');
          if (gb) gb.style.display = stShowIfOk(item.show_if) ? '' : 'none';
        }
        if (item.toggle) {
          const on = isNodeOn(item);
          const safeId = item.type === 'group' ? item.id.replace(/\./g, '_') : item.id;
          const bodyEl = document.getElementById('stbody_' + safeId);
          if (bodyEl) {
            const exp = isExpanded(item.id);
            bodyEl.style.display = (on && exp) ? '' : 'none';
          }
          const chk = document.getElementById('st_' + item.toggle);
          if (chk) chk.checked = on;
          const rowEl = (item.type === 'group') ? document.querySelector(`.stgroup[data-tw="${item.id}"]`) : document.querySelector(`.stlayer[data-tw="${item.id}"]`);
          if (rowEl) {
            rowEl.classList.toggle('st-off', !on);
          }
        }
        if (item.items) walk(item.items);
      }
    }
  }

  walk(STSCHEMA.layers);
}

function updateStyleDiffDots() {
  if (!STSCHEMA || !STSCHEMA.layers) return;
  const s = CURSTYLE || {};
  const orig = getStyleParent();
  const baseDef = STSCHEMA.base || {};

  function getNormVal(obj, key, nullable) {
    let v = obj ? obj[key] : undefined;
    if (v === undefined || (!nullable && v === null)) {
      v = baseDef[key];
    }
    return v;
  }

  function isFieldChanged(field) {
    // Громкость голоса спикера — не поле стиля: точка «стиль изменён» на ней не горит.
    if (field.speaker_db && typeof voiceDbBySpeaker === 'function' && voiceDbBySpeaker()) return false;
    const curVal = getNormVal(s, field.key, field.nullable);
    const defVal = getNormVal(orig, field.key, field.nullable);

    if (field.ctl === 'color') {
      const c1 = stRgb2hex(curVal || [1, 1, 1]).toLowerCase();
      const c2 = stRgb2hex(defVal || [1, 1, 1]).toLowerCase();
      return c1 !== c2;
    }
    if (field.ctl === 'color_opt') {
      const empty1 = !curVal || !Array.isArray(curVal);
      const empty2 = !defVal || !Array.isArray(defVal);
      if (empty1 && empty2) return false;
      if (empty1 !== empty2) return true;
      return stRgb2hex(curVal).toLowerCase() !== stRgb2hex(defVal).toLowerCase();
    }
    if (field.ctl === 'point') {
      const x1 = curVal != null ? curVal : 0.5;
      const x2 = defVal != null ? defVal : 0.5;
      const curY = getNormVal(s, field.key2, false);
      const defY = getNormVal(orig, field.key2, false);
      const y1 = curY != null ? curY : 0.5;
      const y2 = defY != null ? defY : 0.5;
      return Math.abs(Number(x1) - Number(x2)) > 1e-4 || Math.abs(Number(y1) - Number(y2)) > 1e-4;
    }
    if (field.ctl === 'range') {
      const base1 = (STSCHEMA && STSCHEMA.base && STSCHEMA.base[field.key]) != null ? STSCHEMA.base[field.key] : 0;
      const base2 = (field.key2 && STSCHEMA && STSCHEMA.base && STSCHEMA.base[field.key2]) != null ? STSCHEMA.base[field.key2] : 0;
      const x1 = curVal != null ? curVal : base1;
      const x2 = defVal != null ? defVal : base1;
      const curY = getNormVal(s, field.key2, false);
      const defY = getNormVal(orig, field.key2, false);
      const y1 = curY != null ? curY : base2;
      const y2 = defY != null ? defY : base2;
      return Math.abs(Number(x1) - Number(x2)) > 1e-4 || Math.abs(Number(y1) - Number(y2)) > 1e-4;
    }
    if (field.ctl === 'layer_order') {
      const arr1 = Array.isArray(curVal) ? curVal : [];
      const arr2 = Array.isArray(defVal) ? defVal : [];
      return JSON.stringify(arr1) !== JSON.stringify(arr2);
    }
    if (field.ctl === 'num' || field.ctl === 'int' || field.ctl === 'angle') {
      if (field.nullable) {
        const e1 = (curVal === '' || curVal == null);
        const e2 = (defVal === '' || defVal == null);
        if (e1 && e2) return false;
        if (e1 !== e2) return true;
      }
      const n1 = curVal != null ? curVal : 0;
      const n2 = defVal != null ? defVal : 0;
      return Math.abs(Number(n1) - Number(n2)) > 1e-4;
    }
    if (field.ctl === 'bool') {
      return Boolean(curVal) !== Boolean(defVal);
    }
    if (field.ctl === 'font' || field.ctl === 'textarea' || field.ctl === 'file' || field.ctl === 'select') {
      if (field.key === 'disclaimer') {
        const v1 = (curVal === undefined || curVal === null) ? null : curVal;
        const v2 = (defVal === undefined || defVal === null) ? null : defVal;
        return v1 !== v2;
      }
      const e1 = (curVal === '' || curVal == null);
      const e2 = (defVal === '' || defVal == null);
      if (e1 && e2) return false;
      if (e1 !== e2) return true;
      return curVal !== defVal;
    }
    return curVal !== defVal;
  }

  function checkNode(item) {
    let changed = false;
    if (item.toggle) {
      if (item.toggle === 'disclaimer') {
        const curD = getNormVal(s, 'disclaimer', true);
        const defD = getNormVal(orig, 'disclaimer', true);
        const on1 = (curD !== '' && curD !== false);
        const on2 = (defD !== '' && defD !== false);
        if (on1 !== on2) changed = true;
      } else {
        const curT = getNormVal(s, item.toggle, false);
        const defT = getNormVal(orig, item.toggle, false);
        if (Boolean(curT) !== Boolean(defT)) changed = true;
      }
    }
    if (item.type === 'field') {
      const fCh = isFieldChanged(item);
      const dot = document.querySelector(`[data-dot-key="${item.key}"]`);
      if (dot) dot.classList.toggle('st-changed', fCh);
      if (fCh) changed = true;
    }
    if (item.items) {
      for (const ch of item.items) {
        if (checkNode(ch)) changed = true;
      }
    }
    if (item.type === 'group') {
      const dot = document.querySelector(`[data-dot-group="${item.id}"]`);
      if (dot) dot.classList.toggle('st-changed', changed);
    } else if (item.id && !item.type) {
      const dot = document.querySelector(`[data-dot-layer="${item.id}"]`);
      if (dot) dot.classList.toggle('st-changed', changed);
    }
    return changed;
  }

  for (const layer of STSCHEMA.layers) {
    checkNode(layer);
  }

  if (typeof updateStyleSaveUI === 'function') updateStyleSaveUI();
}

function stResetKey(key) {
  if (!CURSTYLE) return;
  const orig = getStyleParent();
  const field = findFieldByKey(key);
  if (!field) return;
  const baseDef = (STSCHEMA && STSCHEMA.base) || {};
  if (field.ctl === 'point') {
    const k1 = field.key;
    const k2 = field.key2;
    const v1 = (orig[k1] !== undefined && orig[k1] !== null) ? orig[k1] : baseDef[k1];
    const v2 = (k2 && orig[k2] !== undefined && orig[k2] !== null) ? orig[k2] : (k2 ? baseDef[k2] : null);
    CURSTYLE[k1] = v1 != null ? v1 : 0.5;
    if (k2) CURSTYLE[k2] = v2 != null ? v2 : 0.5;
  } else if (field.ctl === 'range') {
    const k1 = field.key;
    const k2 = field.key2;
    const v1 = (orig[k1] !== undefined && orig[k1] !== null) ? orig[k1] : baseDef[k1];
    const v2 = (k2 && orig[k2] !== undefined && orig[k2] !== null) ? orig[k2] : (k2 ? baseDef[k2] : null);
    CURSTYLE[k1] = v1 != null ? v1 : 0;
    if (k2) CURSTYLE[k2] = v2 != null ? v2 : 0;
  } else {
    const defVal = (orig[key] !== undefined && (field.nullable || orig[key] !== null)) ? orig[key] : baseDef[key];
    CURSTYLE[key] = Array.isArray(defVal) ? [...defVal] : defVal;
  }
  fillStyleFields();
  stEdit();
}

const ST_LM_PARAMS = ['exposure', 'contrast', 'highlights', 'shadows', 'whites', 'blacks', 'temp', 'tint', 'sat'];

function stToggleCam2Link() {
  const s = CURSTYLE || {};
  const isLinked = (s.lm2_link !== false);
  if (isLinked) {
    s.lm2_link = false;
    const base = (STSCHEMA && STSCHEMA.base) || {};
    s.lm2_on = (s.lm_on !== undefined && s.lm_on !== null) ? Boolean(s.lm_on) : Boolean(base.lm_on);
    for (const p of ST_LM_PARAMS) {
      const k1 = 'lm_' + p;
      const k2 = 'lm2_' + p;
      s[k2] = (s[k1] !== undefined && s[k1] !== null) ? s[k1] : base[k1];
    }
  } else {
    s.lm2_link = true;
  }
  fillStyleFields();
  stEdit();
}

function stReset(groupId) {
  if (!CURSTYLE || !STSCHEMA || !STSCHEMA.layers) return;
  if (groupId === 'cam2.lm') {
    CURSTYLE.lm2_link = true;
    fillStyleFields();
    stEdit();
    return;
  }
  const orig = getStyleParent();
  const baseDef = (STSCHEMA && STSCHEMA.base) || {};

  function findGroup(items) {
    for (const it of items) {
      if (it.id === groupId) return it;
      if (it.items) {
        const f = findGroup(it.items);
        if (f) return f;
      }
    }
    return null;
  }

  const group = findGroup(STSCHEMA.layers);
  if (!group) return;

  function collectKeys(it, out) {
    if (it.toggle) out.push(it.toggle);
    if (it.key) out.push(it.key);
    if (it.key2) out.push(it.key2);
    if (it.items) {
      for (const ch of it.items) collectKeys(ch, out);
    }
  }

  const keys = [];
  collectKeys(group, keys);
  for (const k of keys) {
    const f = findFieldByKey(k);
    const nullable = f ? f.nullable : false;
    const defVal = (orig[k] !== undefined && (nullable || orig[k] !== null)) ? orig[k] : baseDef[k];
    CURSTYLE[k] = Array.isArray(defVal) ? [...defVal] : defVal;
  }
  fillStyleFields();
  stEdit();
}

function stRefresh(key) {
  if (!STSCHEMA || !STSCHEMA.layers) return;
  const field = findFieldByKey(key);
  if (!field) return;
  const s = CURSTYLE || {};
  const val = (field.track && typeof musicFieldValue === 'function')
    ? musicFieldValue(key)
    : (field.speaker_db && typeof voiceDbOf === 'function') ? voiceDbOf() : s[key];
  const view = stView(field, val);

  if (field.ctl === 'bool') {
    const el = document.getElementById('st_' + key);
    if (el) el.checked = !!view;
  } else if (field.ctl === 'color') {
    const col = document.getElementById('st_' + key + '_color');
    const hex = document.getElementById('st_' + key + '_hex');
    if (col) col.value = view;
    if (hex) hex.value = view.toUpperCase();
  } else if (field.ctl === 'color_opt') {
    const col = document.getElementById('st_' + key + '_color');
    const hex = document.getElementById('st_' + key + '_hex');
    if (col) col.value = view ? view : '#FFFFFF';
    if (hex) hex.value = view ? view.toUpperCase() : '';
  } else if (field.ctl === 'num' || field.ctl === 'int' || field.ctl === 'angle') {
    const span = document.getElementById('st_' + key + '_val');
    const inp = document.getElementById('st_' + key + '_input');
    const slider = document.getElementById('st_' + key + '_slider');
    if (span) {
      span.textContent = view;
      span.setAttribute('aria-valuenow', view);
    }
    if (inp) inp.value = view;
    if (slider) slider.value = Math.max(field.min != null ? field.min : -Infinity, Math.min(field.max != null ? field.max : Infinity, view));
    if (field.ctl === 'angle') updateAngleDial(key, view);
  } else if (field.ctl === 'point') {
    const baseDefX = (STSCHEMA && STSCHEMA.base && STSCHEMA.base[field.key]) != null ? STSCHEMA.base[field.key] : 0.5;
    const baseDefY = (field.key2 && STSCHEMA && STSCHEMA.base && STSCHEMA.base[field.key2]) != null ? STSCHEMA.base[field.key2] : 0.5;
    const vx = stConv.frac_pct.toView(s[field.key] != null ? s[field.key] : baseDefX);
    const vy = field.key2 ? stConv.frac_pct.toView(s[field.key2] != null ? s[field.key2] : baseDefY) : null;

    const spanX = document.getElementById('st_' + field.key + '_val');
    const inpX = document.getElementById('st_' + field.key + '_input');
    if (spanX) {
      spanX.textContent = vx;
      spanX.setAttribute('aria-valuenow', vx);
    }
    if (inpX) inpX.value = vx;

    if (field.key2) {
      const spanY = document.getElementById('st_' + field.key2 + '_val');
      const inpY = document.getElementById('st_' + field.key2 + '_input');
      if (spanY) {
        spanY.textContent = vy;
        spanY.setAttribute('aria-valuenow', vy);
      }
      if (inpY) inpY.value = vy;
    }
    if (typeof zoomPickMark === 'function') zoomPickMark();
  } else if (field.ctl === 'range') {
    const baseDef1 = (STSCHEMA && STSCHEMA.base && STSCHEMA.base[field.key]) != null ? STSCHEMA.base[field.key] : 0;
    const baseDef2 = (field.key2 && STSCHEMA && STSCHEMA.base && STSCHEMA.base[field.key2]) != null ? STSCHEMA.base[field.key2] : 0;
    let v1 = s[field.key] != null ? s[field.key] : baseDef1;
    let v2 = (field.key2 && s[field.key2] != null) ? s[field.key2] : baseDef2;
    if (field.key2 && v1 > v2) {
      const tmp = v1; v1 = v2; v2 = tmp;
    }
    const disp1 = field.plus ? ('+' + v1) : String(v1);
    const disp2 = field.plus ? ('+' + v2) : String(v2);

    const span1 = document.getElementById('st_' + field.key + '_val');
    const inp1 = document.getElementById('st_' + field.key + '_input');
    if (span1) {
      span1.textContent = disp1;
      span1.setAttribute('aria-valuenow', v1);
    }
    if (inp1) inp1.value = disp1;

    if (field.key2) {
      const span2 = document.getElementById('st_' + field.key2 + '_val');
      const inp2 = document.getElementById('st_' + field.key2 + '_input');
      if (span2) {
        span2.textContent = disp2;
        span2.setAttribute('aria-valuenow', v2);
      }
      if (inp2) inp2.value = disp2;
    }
  } else if (field.ctl === 'textarea') {
    const ta = document.getElementById(key === 'disclaimer' ? 'st_disc_text' : ('st_' + key));
    if (ta) ta.value = view != null ? view : '';
  } else {
    const el = document.getElementById('st_' + key);
    if (el) el.value = view != null ? view : '';
  }

  updateStyleVisibility();
  updateStyleDiffDots();
}

function applyZoomPoint(cx, cy, target) {
  if (!CURSTYLE) {
    CURSTYLE = JSON.parse(JSON.stringify(
      (typeof STYLES !== 'undefined' && STYLES.base) ||
      (typeof STSCHEMA !== 'undefined' && STSCHEMA.base) || {}
    ));
  }
  // Ключи цели — из одной функции (95-styles.js); без неё — камера 1, как было.
  const zk = (typeof zoomPickKeys === 'function') ? zoomPickKeys(target) : ['cam1_zoom_cx', 'cam1_zoom_cy'];
  CURSTYLE[zk[0]] = cx;
  CURSTYLE[zk[1]] = cy;
  if (typeof zoomPickMark === 'function') zoomPickMark();
  if (typeof stRefresh === 'function') stRefresh(zk[0]);
  else if (typeof updateStyleDiffDots === 'function') updateStyleDiffDots();
  if (typeof styleTouched === 'function') styleTouched();
  if (typeof captureAE === 'function') captureAE();
  if (typeof ipvPlanSoon === 'function') ipvPlanSoon();
  if (typeof updateStyleSaveUI === 'function') updateStyleSaveUI();
}

// Экспорт в глобальную область видимости браузера
if (typeof window !== 'undefined') {
  // V9: STSCHEMA/SFX_PREFIX присваивались здесь СНИМКОМ на момент загрузки скрипта,
  // то есть null и {}. Схема приезжает позже (loadStyleSchema), поэтому наружу отдаём
  // геттеры — внешний код видит текущее значение, а не пустышку.
  Object.defineProperty(window, 'STSCHEMA', { get: () => STSCHEMA, configurable: true });
  window.loadStyleSchema = loadStyleSchema;
  window.stConv = stConv;
  window.stView = stView;
  window.stStore = stStore;
  window.renderStylePanel = renderStylePanel;
  window.fillStyleFields = fillStyleFields;
  window.stEdit = stEdit;
  window.updateStyleDiffDots = updateStyleDiffDots;
  window.updateStyleVisibility = updateStyleVisibility;
  window.stReset = stReset;
  window.stResetKey = stResetKey;
  window.stRefresh = stRefresh;
  window.stReadView = stReadView;
  window.stFocusGroup = stFocusGroup;
  window.applyZoomPoint = applyZoomPoint;
  Object.defineProperty(window, 'SFX_PREFIX', { get: () => SFX_PREFIX, configurable: true });
  Object.defineProperty(window, 'SFX_ISVIDEO', { get: () => SFX_ISVIDEO, configurable: true });
}
