// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 Maxim Si
// профили ИИ-провайдеров, словарь терминов, списки цензуры
//
// Часть интерфейса Reelsi. Файлы static/app/ грузятся ПО ПОРЯДКУ ИМЁН обычными
// <script>-тегами (не модулями): один общий скоуп, как было в едином app.js.
// Порядок важен — объявления функций поднимаются в пределах своего файла.

// ================= ИИ-профили (LM Studio / Anthropic / OpenRouter / OpenAI-совм.) =================
// Активный профиль живёт на СЕРВЕРЕ (reelsi/ai_config.json) — эндпоинты /api/ai_*
// резолвят его сами, поле model в запросы больше не кладём.
let AICFG=null;      // {active, profiles:{name:{provider,base_url,api_key(маска),model,reasoning}}, presets, reasoning_models}
let AIEDIT=null;     // имя профиля в форме настроек (null = создаём новый)
let AISNAMES=[];     // порядок имён для onclick по индексу (имена бывают с кавычками)
let REASONING_IDS=new Set();  // точные id моделей с reasoning (из /api/ai_models, OpenRouter supported_parameters)
// Уровни усилий reasoning, которые поддерживает КАЖДАЯ модель: {id:["low","high",...]}
// из /api/ai_models (OpenRouter reasoning.supported_efforts). По ним селект «Ум»
// показывает только то, что модель реально умеет: у deepseek-v4-flash 0423 нет
// low/medium, и выбранный low молча мапился в максимум, сжигая сотни тысяч токенов.
let MODEL_EFFORTS={};  // {model_id_lower: [efforts]}
// Возможности модели из каталога models.dev: помимо уровней ещё
// контекст, потолок вывода и цена — их показываем рядом с моделью.
let MODEL_CAPS={};     // {model_id_lower: {efforts, ctx_limit, out_limit, cost, default, ...}}
// Модели, думающие ПО УМОЛЧАНИЮ (из каталога: toggle в reasoning_options). Для них
// «off» — это активное действие, и селект «Ум» обязан это показать.
let MODEL_DEFAULTS={};  // {model_id_lower: true|false}
// Уровни, которые понимает наша система (REASONING_LEVELS на сервере).
const ALL_LEVELS=['off','minimal','low','medium','high','xhigh','max'];
// Уровни «Ум» для модели: off + уровни из каталога (efforts).
// 1. Для моделей с известными efforts — ТОЛЬКО поддерживаемые ею уровни (DeepSeek: low/high/max, Gemini: minimal..high и т.д.).
// 2. Для известных моделей без reasoning — только ['off'].
// 3. Для неизвестных кастомных моделей (свой сервер, кастомный URL) — ALL_LEVELS.
function modelReasoningLevels(m){
  m=(m||'').toLowerCase(); if(!m)return null;
  const e=MODEL_EFFORTS[m];
  if(e&&e.length){
    const lv=['off'].concat(e.filter(l=>l!=='off'&&l!=='none'));
    return lv.length?lv:['off'];
  }
  const cap=MODEL_CAPS[m];
  if(cap&&cap.reasoning===false){
    return ['off'];
  }
  if(REASONING_IDS.size>0&&!modelSupportsReasoning(m)){
    return ['off'];
  }
  return ALL_LEVELS;}
// модель поддерживает reasoning? точное совпадение по списку провайдера ИЛИ
// подстрока из AICFG.reasoning_models (фолбэк, когда список не подтянут).
function modelSupportsReasoning(m){
  m=(m||'').toLowerCase(); if(!m)return false;
  if(REASONING_IDS.has(m))return true;
  return (AICFG&&AICFG.reasoning_models||[]).some(s=>m.indexOf(s.toLowerCase())>=0);
}
// Уровень «ума» больше НЕ живёт в профиле: он задаётся на каждый шаг отдельно
// (см. setStepReasoning). Здесь под полем «Модель» — что выбранная модель реально
// умеет (из каталога models.dev): уровни reasoning, контекст, потолок вывода и цена.
function aiSetModelInput(){
  const el=$('ais_model'); if(!el)return;
  const m=(el.value||'').trim();
  const hint=$('ais_reas'); if(!hint)return;
  const e=modelReasoningLevels(m);
  if(!m){hint.textContent='';return;}
  const cap=MODEL_CAPS[m.toLowerCase()]||{};
  // Цена и лимиты — рядом с моделью: каталог знает, что у модели
  // внутри, показывать не догадку, а его.
  const ctxt=cap.ctx_limit?fmtN(cap.ctx_limit):null;
  const cout=cap.out_limit?fmtN(cap.out_limit):null;
  const cost=(cap.cost&&cap.cost.input!=null)?('$'+cap.cost.input+'/'+(cap.cost.output!=null?cap.cost.output:'?')+'M'):null;
  const lim=(ctxt||cout)?' · '+t('контекст')+' '+(ctxt||'?')+(cout?', '+t('вывод')+' '+cout:'')+(cost?' · '+cost:''):'';
  if(!e||(e.length===1&&e[0]==='off')){
    const knownNoReas=(cap&&cap.reasoning===false)||(REASONING_IDS.size>0&&!modelSupportsReasoning(m));
    hint.textContent=knownNoReas
      ?t('модель без reasoning — доступен только Off')
      :t('уровни ума: настраиваются свободно (off · minimal · low · medium · high · xhigh · max)');
    hint.textContent+=lim;
    return;}
  hint.textContent=t('уровни ума: ')+e.join(' · ')+lim;
  if(e.length===1&&e[0]==='off')hint.textContent+=t(' (модель без reasoning)');}
function fmtN(n){n=Number(n);if(!isFinite(n))return '?';
  return n>=1000000?(n/1000000)+'M':n>=1000?(n/1000)+'k':String(n);}

async function loadAIProfiles(){
  try{AICFG=await (await fetch('/api/ai_config')).json();}catch(e){return;}
  MODEL_DEFAULTS=(AICFG&&AICFG.reasoning_defaults)||{};
  // Каталог уже на сервере (aicut.catalog) — уровни и лимиты доступны сразу,
  // «Обновить список» нужен только для списка моделей провайдера.
  MODEL_CAPS=(AICFG&&AICFG.model_caps)||{};
  MODEL_EFFORTS={};
  for(const [mid,c] of Object.entries(MODEL_CAPS)){ if(c&&c.efforts)MODEL_EFFORTS[mid]=c.efforts; }
  fillAIProfileSelects();}
// «Ум» шага: селекты <select data-reas="cut|yellow|inserts|intro"> на страницах.
// Уровень хранится на сервере в ai_config.reasoning_steps и применяется только к
// своему шагу — нарезке думать надо, жёлтым/вставкам/интро нет (см. aicut.py).
const REAS_TITLES={off:'Off — без раздумий',minimal:'Minimal — чуть подумать',
  low:'Low — коротко подумать',medium:'Medium — подумать',high:'High — думать долго',
  xhigh:'X-High — думать очень долго',max:'Max — думать максимально'};
function fillStepReasoning(){if(!AICFG)return;
  const steps=AICFG.reasoning_steps||{}, lv=AICFG.reasoning_levels||ALL_LEVELS;
  // effective — что РЕАЛЬНО уйдёт в API: сервер понизил невалидный для модели
  // уровень по каталогу (medium -> low у deepseek-v4-flash). Показываем его,
  // иначе селект и сводка снова врут (три разных ответа на один вопрос).
  const eff=AICFG.reasoning_effective||{};
  document.querySelectorAll('[data-reas]').forEach(sel=>{
    const step=sel.dataset.reas, cur=eff[step]||steps[step]||'off';
    // Модель шага — из привязки шага или активного профиля; если её уровни
    // известны из каталога, показываем только их: выбор невалидного уровня для
    // модели раньше молча мапился провайдером в максимум и жёг сотни тысяч токенов.
    const pn=(AICFG.step_profiles||{})[step]||AICFG.active;
    const pm=(AICFG.profiles||{})[pn]||{};
    const eff2=modelReasoningLevels(pm.model);
    // Уровни из каталога (efforts) НЕ режем нашим фиксированным списком: там могут
    // быть max/xhigh/minimal, которых в ALL_LEVELS нет, но которые модель умеет.
    const lvs=eff2||lv;
    // Модель думает сама по умолчанию (deepseek-v4-flash и пр.) — «off» у неё это
    // активное выключение, а не «ничего не делать». Подпись это доносит.
    const thinks=!!(MODEL_DEFAULTS&&MODEL_DEFAULTS[(pm.model||'').toLowerCase()]);
    const noReasoning=(lvs.length===1&&lvs[0]==='off');
    sel.innerHTML=lvs.map(l=>{
      let cap=REAS_TITLES[l]||l;
      if(l==='off'&&thinks)cap='Off — думает сама, выключаем явно';
      // уровень приезжает из каталога models.dev: в разметку — через esc(), как любое
      // значение не из кода
      return '<option value="'+esc(l)+'"'+(l===cur?' selected':'')+'>'
        +esc(t(cap))+'</option>';
    }).join('');
    // Если текущий уровень модель не поддерживает — не оставлять «невидимое
    // значение»: селект встанет на первый доступный (off). Эффективный уровень
    // по определению есть в списке модели, это чистая страховка.
    sel.value=(lvs.indexOf(cur)>=0)?cur:lvs[0];
    sel.disabled=noReasoning;
    // Хранимое и эффективное разошлись (модель не умеет выбранный уровень) —
    // честно говорим об этом под селектом, как styleinfo: «модель не умеет
    // medium — идёт low». Без этого юзер снова не узнал бы, чем реально режет.
    const hint=$('reas_hint_'+step);
    if(hint){
      const stored=steps[step];
      if(stored!=null&&stored!==cur){
        hint.textContent=t('{model} не умеет {stored} — идёт {effective}',
          {model:pm.model||pn,stored:stored,effective:cur});
        hint.style.display='';
      }else{hint.textContent='';hint.style.display='none';}
    }});}
async function setStepReasoning(sel){
  const step=sel.dataset.reas, level=sel.value;
  // Сервер недоступен (рестарт бэкенда) — молча терять настройку нельзя: селект
  // показывал новое, сервер хранил старое. Ловим, тостим и возвращаем контрол
  // к сохранённому состоянию (задание по UI-состояниям).
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_reasoning_step',step,level})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillStepReasoning();return;}
  if(d.error){toast('⚠ '+errText(d));fillStepReasoning();return;}
  AICFG.reasoning_steps=d.reasoning_steps||AICFG.reasoning_steps;
  AICFG.reasoning_effective=d.reasoning_effective||AICFG.reasoning_effective;
  fillStepReasoning();cutSummary();markupSummary();
  toast(t('ум · ')+(step==='cut'?t('нарезка'):step)+': '+level);}
// «Модель» шага: пара контролов <select data-conn="STEP"> (подключение) + <input
// data-model="STEP"> с <datalist> (модель из списка провайдера). Сервер отдаёт
// step_models — подключение и модель профиля шага; выбор пары заводит профиль сам
// (действие set_step_model), чужие профили он не трогает.
const STEP_MODEL_CACHE={};   // подключение -> [модели] после ответа провайдера (кэш на сессию)
const STEP_MODEL_PENDING={}; // подключение -> промис, пока список едет
function fillStepModels(){if(!AICFG)return;
  document.querySelectorAll('[data-conn]').forEach(sel=>stepModelRow(sel.dataset.conn));}
// Одна функция на все шаги: подключение, модель и подпись под строкой — из AICFG.
// Список моделей здесь НЕ грузим: он грузится при фокусе поля модели (stepModelFocus).
function stepModelRow(step){if(!AICFG)return;
  const sm=(AICFG.step_models||{})[step]||{connection:null,model:''};
  const cs=document.querySelector('[data-conn="'+step+'"]');
  const ms=document.querySelector('[data-model="'+step+'"]');
  if(cs){
    const names=Object.keys(connsOf()), cur=sm.connection||'';
    let html=cur?'':'<option value="">'+esc(t('— выбери подключение —'))+'</option>';
    // подключение профиля удалено/переименовано: показываем имя как есть, без тихой подмены
    if(cur&&names.indexOf(cur)<0)html+='<option value="'+esc(cur)+'">'+esc(cur)+'</option>';
    html+=names.map(n=>'<option value="'+esc(n)+'">'+esc(n)+'</option>').join('');
    cs.innerHTML=html;cs.value=cur;}
  // поле модели не перетираем, пока в него печатают
  if(ms&&document.activeElement!==ms)ms.value=sm.model||'';
  stepModelDatalist(step);
  stepModelHint(step);}
// Подсказки поля модели — из кэша подключения. Звук-шаг: только модели с аудиовходом
// (audio_in !== false: про неизвестное каталог молчит, его не скрываем).
function stepModelDatalist(step){
  const cs=document.querySelector('[data-conn="'+step+'"]'), dl=$('dl_model_'+step);
  if(!dl)return;
  const models=STEP_MODEL_CACHE[cs?cs.value:'']||[];
  dl.innerHTML=models.filter(m=>step!=='cut_audio'||((MODEL_CAPS[m.toLowerCase()]||{}).audio_in!==false))
    .map(m=>'<option value="'+esc(m)+'"></option>').join('');}
// Подпись под моделью: цена, звук, размышления — по каталогу. Нет данных — подписи нет.
function stepModelHint(step){
  const el=$('model_hint_'+step), ms=document.querySelector('[data-model="'+step+'"]');
  if(!el||!ms)return;
  const m=(ms.value||'').trim(), cap=MODEL_CAPS[m.toLowerCase()]||{}, parts=[];
  if(m&&cap.cost&&cap.cost.input!=null)
    parts.push(t('вход {i} / выход {o} за 1M',{i:'$'+cap.cost.input,o:'$'+(cap.cost.output!=null?cap.cost.output:'?')}));
  if(m&&cap.audio_in===true)parts.push(t('слышит звук'));
  if(m&&cap.reasoning===true)parts.push(t('умеет думать'));
  if(m&&step==='cut_audio'&&cap.audio_in===false)parts.push(t('эта модель не слышит звук — для пути «звук» не подойдёт'));
  el.textContent=parts.join(' · ');el.style.display=parts.length?'':'none';}
// Список моделей подключения: один запрос на подключение за сессию страницы.
// step (необязательно) — поле модели этого шага: пока список едет, в нём placeholder
// «загрузка списка…», иначе выглядит как поломка (запрос занимает секунды).
// quick: каталог из кэша, без обхода картинок и видео — шаговый выбор не ждёт их.
async function stepModelLoad(conn,step){
  if(!conn)return [];
  if(STEP_MODEL_CACHE[conn])return STEP_MODEL_CACHE[conn];
  const ms=step?document.querySelector('[data-model="'+step+'"]'):null;
  if(ms)ms.placeholder=t('загрузка списка…');
  if(!STEP_MODEL_PENDING[conn])STEP_MODEL_PENDING[conn]=(async()=>{
    try{
      const d=await (await fetch('/api/ai_models',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({connection:conn,quick:true})})).json();
      if(d.error){toast('⚠ '+errText(d));return null;}
      MODEL_CAPS=Object.assign(MODEL_CAPS||{},d.caps||{});
      MODEL_EFFORTS=Object.assign(MODEL_EFFORTS||{},d.efforts||{});
      MODEL_DEFAULTS=Object.assign(MODEL_DEFAULTS||{},d.default_enabled||{});
      STEP_MODEL_CACHE[conn]=(d.models||[]).slice();
      return STEP_MODEL_CACHE[conn];
    }catch(e){toast(t('Сервер не ответил: ')+e);return null;}
    finally{delete STEP_MODEL_PENDING[conn];}
  })();
  try{return (await STEP_MODEL_PENDING[conn])||[];}
  finally{if(ms)ms.placeholder='';}}
async function stepModelFocus(inp){
  const step=inp.dataset.model, cs=document.querySelector('[data-conn="'+step+'"]');
  const conn=cs?cs.value:'';
  if(conn&&!STEP_MODEL_CACHE[conn])await stepModelLoad(conn,step);
  stepModelDatalist(step);stepModelHint(step);}
// Смена подключения: список нового подключения; если модель уже выбрана — сохраняем пару.
// Без модели только показываем список: сохранится, когда выберут модель.
async function stepConnChange(sel){
  const step=sel.dataset.conn, conn=sel.value;
  const ms=document.querySelector('[data-model="'+step+'"]');
  const model=((ms&&ms.value)||'').trim();
  if(!conn){stepModelRow(step);return;}
  await stepModelLoad(conn,step);
  if(model)await stepModelSave(step,conn,model);
  else stepModelRow(step);}
// Выбор модели (из списка или Enter): пара подключение + модель уходит на сервер.
async function stepModelChange(inp){
  const step=inp.dataset.model, model=(inp.value||'').trim();
  const cs=document.querySelector('[data-conn="'+step+'"]'), conn=cs?cs.value:'';
  if(!conn){toast(t('Сначала выбери подключение'));stepModelRow(step);return;}
  if(!model){stepModelRow(step);return;}
  await stepModelSave(step,conn,model);}
async function stepModelSave(step,conn,model){
  // Сервер недоступен — молча терять выбор модели нельзя: тост и возврат к сохранённому.
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_step_model',step,connection:conn,model})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);stepModelRow(step);return;}
  if(d.error){toast('⚠ '+errText(d));stepModelRow(step);return;}
  applyAICfg(d);
  AICFG.step_profiles=d.step_profiles||AICFG.step_profiles;
  AICFG.step_models=d.step_models||AICFG.step_models;
  AICFG.reasoning_effective=d.reasoning_effective||AICFG.reasoning_effective;
  // Уровни «Ум» строятся по модели НОВОГО профиля шага (иначе селект показывал бы
  // уровни прежней модели до переоткрытия настроек).
  // Смена модели шага (особенно cut_audio) меняет эффективный путь нарезки: applyAICfg его
  // уже взял из ответа, строки пути перерисовываем.
  stepModelRow(step);fillCutPath();fillStepReasoning();cutSummary();markupSummary();
  toast(t('модель · ')+(step==='cut'?t('нарезка'):step)+': '+model);}
// «Роликов одновременно»: поля на вкладках «Нарезка» (conc_cut) и «Разметка»
// (conc_markup). В поле — ТОЛЬКО своё переопределение шага: пусто = «как в профиле
// модели» (умолчание), а placeholder — итоговое число из AICFG.step_concurrency,
// чтобы было видно, сколько роликов пойдёт сейчас (у разметки — шаг yellow).
function fillStepConcurrency(){if(!AICFG)return;
  const sc=AICFG.step_concurrency||{}, ov=AICFG.step_concurrency_override||{};
  const cut=$('conc_cut'), mk=$('conc_markup');
  if(cut){cut.value=ov.cut!=null?ov.cut:'';cut.placeholder=(sc.cut!=null?sc.cut:'…');}
  if(mk){mk.value=ov.yellow!=null?ov.yellow:'';mk.placeholder=(sc.yellow!=null?sc.yellow:'…');}}
// «Где считать модели»: на чём сервис моделей считает распознавание, вздохи и эмоции.
// Серые цифры под «Роликов одновременно» — это ПОТОЛОК СЛОТОВ этой машины, посчитанный
// СЕРВЕРОМ тем же кодом, что сервис (GET /api/model_cap): сам сервис для подписи не
// поднимается и видеопамять не занимает. Пусто под полем — вопроса не задавали (ответа
// ещё нет или вкладку не открывали): выдумывать число нельзя, его знает только сервер.
let MODELCAP=null;   // {device:'cuda'|'mps'|'cpu', slots:N, auto:bool, setting:'auto'} | null
function modelDeviceLabel(d){
  return d==='cuda'?t('видеокарта'):d==='mps'?t('ускорение Metal'):t('процессор');}
function fillModelDevice(){if(!AICFG)return;
  const sel=$('model_device');if(!sel)return;
  const cur=AICFG.model_device||'auto';
  sel.value=(cur==='cuda'||cur==='cpu')?cur:'auto';   // чужое/битое — показываем «авто»
  fillModelSlots();}
function fillModelSlots(){const el=$('modelslots');if(!el)return;
  el.textContent=(MODELCAP&&MODELCAP.slots)?t('на этой машине модели: ')+modelDeviceLabel(MODELCAP.device)
    +t(', слотов ')+MODELCAP.slots:'';
  // Замеры потребителей — в «!»-тултипе подписи, а не в видимом тексте (правило №2 DESIGN.md).
  const ti=$('modelslotsi');
  if(ti){ti.dataset.t=MODELCAP?modelCapTip():'';ti.style.display=MODELCAP?'':'none';}}
// Имена потребителей сервиса для строк замеров (ключи — как в `resources`/`model_service`).
// Прочие ключи (например, `vad`, `squim`) показываем как есть.
const MODEL_CONSUMER_NAMES={rvm:'рото (RVM)',rvm_head:'трек головы',emo:'эмоции',ced:'вздохи',
  sidon:'восстановление голоса',embed:'база вставок',falign:'выравнивание',ae_build:'сборка After Effects',
  ae_render:'рендер After Effects',roformer:'шумодав RoFormer',omni:'Omni',whisper_cpp:'whisper.cpp'};
const MODEL_CONSUMER_PREFIXES=[['asr:','распознавание (GigaAM)'],['rembg:','снятие фона'],['whisper:','Whisper'],
  ['ctc:','CTC'],['gigaam_subs:','субтитры GigaAM']];
function modelConsumerName(k){
  if(MODEL_CONSUMER_NAMES[k])return t(MODEL_CONSUMER_NAMES[k]);
  for(const [p,n] of MODEL_CONSUMER_PREFIXES)if(k.startsWith(p))return t(n);
  return k;}
// Строки «!»-тултипа: по строке на потребителя (поток, память и видеопамять — округлены до 10 МБ),
// без замера — «ещё не замерено»; последняя строка — откуда цифры и что они обновляются.
function modelCapTip(){
  const cons=(MODELCAP&&MODELCAP.consumers)||{};
  const mb=v=>Math.round((v||0)/10)*10;
  const lines=Object.keys(cons).map(k=>{
    const c=cons[k]||{}, name=modelConsumerName(k);
    if(!c.n)return name+': '+t('ещё не замерено');
    return name+': '+t('потоков ')+c.limit+t(', память ~')+mb(c.cost_ram)+t(' МБ, видеопамять ~')+mb(c.cost_vram)+t(' МБ');
  });
  lines.push(t('Замерено на этой машине; обновляется с каждым запуском'));
  return lines.join('\n');}
async function loadModelCap(){try{
    const d=await (await fetch('/api/model_cap')).json();
    MODELCAP=d&&d.ok?d:null;
  }catch(e){MODELCAP=null;}
  fillModelSlots();}
async function setModelDevice(value){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_model_device',value})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillModelDevice();return;}
  if(d.error){toast('⚠ '+errText(d));fillModelDevice();return;}
  AICFG.model_device=d.model_device||value;
  fillModelDevice();
  // Потолок слотов у другого устройства ДРУГОЙ: видеокарта считает по свободной
  // видеопамяти, процессор — по ядрам. Подпись без перезапроса показывала бы прежнее
  // число, то есть врала бы ровно в тот момент, когда на неё и смотрят.
  await loadModelCap();
  toast(t('модели: ')+modelDeviceLabel(value));}
// «Прогонов решения» (⚙ → «Нарезка»): сколько прогонов решения голосуют большинством.
// Машинная настройка, как «Где считать модели»: пишется в ai_config через set_cut_votes.
// Выбор «Кастома» (строка под «Ступенями нарезки») показывает то же число в пункте «как в настройках».
function fillCutVotes(){if(!AICFG)return;
  const v=(AICFG.cut_votes===2||AICFG.cut_votes===3)?AICFG.cut_votes:1;   // битое/чужое — один прогон
  const sel=$('cut_votes');if(sel)sel.value=String(v);
  const cus=$('cut_votes_custom');
  if(cus&&cus.options.length)cus.options[0].text=t('как в настройках')+' ('+v+')';}
async function setCutVotes(value){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_cut_votes',value})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillCutVotes();return;}
  if(d.error){toast('⚠ '+errText(d));fillCutVotes();return;}
  AICFG.cut_votes=(d.cut_votes!=null)?d.cut_votes:(Number(value)||1);
  fillCutVotes();
  toast(t('прогонов решения: ')+AICFG.cut_votes);}
// «Слушать звук при решении» (⚙ → «Нарезка»): метки звука к фразам для решения модели.
// Машинная настройка, как «Прогонов решения»: пишется в ai_config через set_cut_audio_tags.
function fillCutAudioTags(){if(!AICFG)return;
  const cb=$('cut_audio_tags');if(cb)cb.checked=(AICFG.cut_audio_tags!==false);}
async function setCutAudioTags(on){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_cut_audio_tags',value:!!on})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillCutAudioTags();return;}
  if(d.error){toast('⚠ '+errText(d));fillCutAudioTags();return;}
  AICFG.cut_audio_tags=(d.cut_audio_tags!=null)?d.cut_audio_tags:!!on;
  fillCutAudioTags();
  toast(AICFG.cut_audio_tags?t('звук при решении: вкл'):t('звук при решении: выкл'));}
// Путь решения нарезки («text» | «audio»). Пишется в ai_config через set_cut_path. Селект —
// НАСТРОЕННЫЙ путь (умолчание сервера — «звук»), строки текстового пути и метки звука — по
// ЭФФЕКТИВНОМУ: «звук» по умолчанию с неслышащей моделью идёт текстом, и тогда видны оба
// набора — где выбрать слышащую модель и чем нарезка идёт сейчас.
function fillCutPath(){if(!AICFG)return;
  const audio=(AICFG.cut_path!=='text');
  const eff=AICFG.cut_path_effective||(audio?'audio':'text');
  const sel=$('cut_path');if(sel)sel.value=audio?'audio':'text';
  const show=(id,on)=>{const el=$(id);if(el)el.style.display=on?'':'none';};
  const textEff=(eff==='text');
  show('cut_row_text_prof',textEff);show('cut_row_text_reas',textEff);show('cut_row_tags',textEff);
  show('cut_row_audio_prof',audio);show('cut_row_audio_reas',audio);}
async function setCutPath(val){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_cut_path',value:val})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillCutPath();return;}
  if(d.error){toast('⚠ '+errText(d));fillCutPath();return;}
  AICFG.cut_path=(d.cut_path!=null)?d.cut_path:val;
  // Эффективный путь — от сервера: явный выбор меняет и его (явный «звук» идёт звуком всегда).
  AICFG.cut_path_effective=(d.cut_path_effective!=null)?d.cut_path_effective:AICFG.cut_path;
  fillCutPath();fillStepReasoning();cutSummary();
  toast(AICFG.cut_path==='audio'?t('путь решения: звук'):t('путь решения: текст'));}
// Сколько роликов шаг гонит СРАЗУ (сохраняется в ai_config.step_concurrency_override).
// Разметка — это ТРИ шага (жёлтые, вставки и ИИ-интро): одно число пишем в каждый, иначе
// половина разметки шла бы по своему числу, а половина — по профилю. Пусто — снять своё число.
async function setStepConcurrency(inp){
  const steps=(inp.id==='conc_markup')?['yellow','inserts','intro']:['cut'];
  const value=(inp.value||'').trim();
  for(const step of steps){
    let d;
    try{d=await (await fetch('/api/ai_config',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'set_step_concurrency',step,value})})).json();}
    catch(e){toast(t('Сервер не ответил: ')+e);fillStepConcurrency();return;}
    if(d.error){toast('⚠ '+errText(d));fillStepConcurrency();return;}
    AICFG.step_concurrency=d.step_concurrency||AICFG.step_concurrency;
    AICFG.step_concurrency_override=d.step_concurrency_override||AICFG.step_concurrency_override;}
  fillStepConcurrency();cutSummary();markupSummary();
  toast(t('роликов одновременно · ')+(inp.id==='conc_markup'?t('разметка'):t('нарезка'))
    +': '+(value||t('как в профиле')));}
async function setCutAsr(name){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_active_cut_asr',name:name||'gigaam'})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillCutAsr();return;}
  if(d.error){toast('⚠ '+errText(d));fillCutAsr();return;}
  AICFG.active_cut_asr=d.active_cut_asr||name;
  fillCutAsr();cutSummary();
  toast(t('движок нарезки: ')+engLabel(AICFG.active_cut_asr));}
function fillCutAsr(){
  const sel=$('cut_asr');if(!sel)return;
  const list=(typeof ASR_ENGINES!=='undefined'?ASR_ENGINES:[]).filter(e=>e&&e.cut);
  const cur=(AICFG&&AICFG.active_cut_asr)||'gigaam';
  if(!list.length){
    sel.innerHTML='<option value="gigaam">'+t('GigaAM-v3 (RU, CTC)')+'</option>';
    sel.value='gigaam';
    return;
  }
  sel.innerHTML='';
  [...new Set(list.map(e=>e.lang))].forEach(l=>{
    const g=document.createElement('optgroup');g.label=LANGNAME[l]||l;
    list.filter(e=>e.lang===l).forEach(e=>{
      const o=document.createElement('option');o.value=e.id;o.textContent=t(e.label);g.appendChild(o);});
    sel.appendChild(g);});
  const exists=list.some(e=>e.id===cur);
  sel.value=exists?cur:(list[0]?list[0].id:'gigaam');
}
async function setCutTextAsr(name){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_active_cut_text_asr',name:name||''})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillCutTextAsr();return;}
  if(d.error){toast('⚠ '+errText(d));fillCutTextAsr();return;}
  AICFG.active_cut_text_asr=(d.active_cut_text_asr!==undefined)?d.active_cut_text_asr:(name||'');
  fillCutTextAsr();cutSummary();
  toast(t('текст нарезки: ')+(AICFG.active_cut_text_asr?engLabel(AICFG.active_cut_text_asr):t('выкл')));}
function fillCutTextAsr(){
  const sel=$('cut_text_asr');if(!sel)return;
  const list=(typeof ASR_ENGINES!=='undefined'?ASR_ENGINES:[]).filter(e=>e&&e.kind==='whisper');
  const cur=(AICFG&&AICFG.active_cut_text_asr)||'';
  sel.innerHTML='';
  const off=document.createElement('option');off.value='';off.textContent=t('Выкл');sel.appendChild(off);
  list.forEach(e=>{const o=document.createElement('option');o.value=e.id;o.textContent=t(e.label);sel.appendChild(o);});
  sel.value=list.some(e=>e.id===cur)?cur:'';
}
// Подкаст: движок расшифровки — ВСЕ движки каталога (не только cut): подкаст часто не русский,
// и годится Whisper, который тайминги для нарезки не даёт. Сервер проверяет имя по каталогу.
async function setPodcastAsr(name){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_active_podcast_asr',name:name||'whisper'})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillPodcastAsr();return;}
  if(d.error){toast('⚠ '+errText(d));fillPodcastAsr();return;}
  AICFG.active_podcast_asr=d.active_podcast_asr||name;
  fillPodcastAsr();
  toast(t('движок подкаста: ')+engLabel(AICFG.active_podcast_asr));}
function fillPodcastAsr(){
  const sel=$('podcast_asr');if(!sel)return;
  const list=(typeof ASR_ENGINES!=='undefined'?ASR_ENGINES:[]).filter(e=>e&&e.id);
  // голое «whisper» (дефолт сервера) — тот же алиас, что у движка нарезки: whisper:large-v3
  const cur=asrMigrate((AICFG&&AICFG.active_podcast_asr)||'whisper');
  if(!list.length){
    sel.innerHTML='<option value="whisper">'+t('Whisper')+'</option>';
    sel.value='whisper';
    return;
  }
  sel.innerHTML='';
  [...new Set(list.map(e=>e.lang))].forEach(l=>{
    const g=document.createElement('optgroup');g.label=LANGNAME[l]||l;
    list.filter(e=>e.lang===l).forEach(e=>{
      const o=document.createElement('option');o.value=e.id;o.textContent=t(e.label);g.appendChild(o);});
    sel.appendChild(g);});
  const exists=list.some(e=>e.id===cur);
  sel.value=exists?cur:(list.some(e=>e.id==='whisper:large-v3')?'whisper:large-v3':list[0].id);
}
// Язык подкаста: «auto» — движок определит сам; код языка — расшифровывать на нём.
async function setPodcastLang(lang){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_podcast_lang',lang:lang||'auto'})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillPodcastLang();return;}
  if(d.error){toast('⚠ '+errText(d));fillPodcastLang();return;}
  AICFG.podcast_lang=d.podcast_lang||lang||'auto';
  fillPodcastLang();
  toast(t('язык подкаста: ')+(AICFG.podcast_lang==='auto'?t('определить сам'):AICFG.podcast_lang));}
function fillPodcastLang(){
  const sel=$('podcast_lang');if(!sel)return;
  const cur=(AICFG&&AICFG.podcast_lang)||'auto';
  sel.value=[...sel.options].some(o=>o.value===cur)?cur:'auto';
}
// ================= Ступени нарезки =================
// Панель ступеней рисуется ПО ДАННЫМ С СЕРВЕРА (/api/cutstages).
// Своей копии списка ступеней в JS нет — единственный источник правды cutstages.py.
let CUT_STAGES_META=null;
let CUT_DEFAULTS={};
let CUT_STAGES={};
let ASR_HOLD_TIMER=null;

async function loadCutStages(){
  if(CUT_STAGES_META){renderCutStagesUI();return;}
  try{
    const d=await (await fetch('/api/cutstages')).json();
    if(d&&d.stages){
      CUT_STAGES_META=d.stages;
      CUT_DEFAULTS=d.defaults||{};
      if(!Object.keys(CUT_STAGES).length){
        CUT_STAGES=Object.assign({},CUT_DEFAULTS);
      }
      renderCutStagesUI();
      cutSummary();
    }
  }catch(e){
    uiLog(t('⚠ Не удалось загрузить ступени нарезки: ')+e);
  }
}

function renderCutStagesUI(){
  const listEl=$('cut_stages_list');
  if(!listEl||!CUT_STAGES_META)return;

  // Старое сохранённое «loud» (пауза по громкости, ветку убрали) показываем как «speech» —
  // тот же перевод, что в cutstages.normalize. Иначе ни один переключатель паузы не выбран.
  if(CUT_STAGES&&CUT_STAGES.pauses==='loud')CUT_STAGES.pauses='speech';
  const pausesVal=(CUT_STAGES&&CUT_STAGES.pauses)||(CUT_DEFAULTS&&CUT_DEFAULTS.pauses)||'speech';

  const needsAsr=CUT_STAGES_META.some(s=>s.key!=='asr'&&s.needs&&s.needs.includes('asr')&&CUT_STAGES[s.key]);
  const asrVal=(pausesVal==='speech')||needsAsr;

  if(!listEl.children.length){
    listEl.innerHTML='';
    CUT_STAGES_META.forEach(s=>{
      if(s.panel===false)return;
      const k=s.key;
      const row=document.createElement('div');
      row.className='setrow';
      row.id='stage_row_'+k;
      row.style.minHeight='var(--h-sm)';
      row.style.alignItems='center';
      row.style.justifyContent='space-between';

      if(k==='pauses'){
        row.innerHTML='<label>'+t(s.label)+' <span class="i" data-t="'+esc(t(s.hint))+'">!</span></label>'
          +'<div class="seg" id="stage_seg_pauses">'
          +'<label><input type="radio" name="stage_pauses" value="off" onchange="setStagePauses(this.value)"> '+t('не резать')+'</label>'
          +'<label><input type="radio" name="stage_pauses" value="speech" onchange="setStagePauses(this.value)"> '+t('по речи')+'</label>'
          +'</div>';
      }else if(k==='asr'){
        row.innerHTML='<div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap">'
          +'<label class="chk" id="stage_chklabel_'+k+'" style="margin:0"><input type="checkbox" id="stage_chk_'+k+'"> '+t(s.label)+'</label>'
          +'<span class="i" data-t="'+esc(t(s.hint))+'">!</span>'
          +'<span class="hint" id="asr_holders_hint" style="display:none;color:var(--mut);font-size:12px"></span>'
          +'</div>';
      }else{
        row.innerHTML='<div style="display:flex;align-items:center;gap:7px">'
          +'<label class="chk" id="stage_chklabel_'+k+'" style="margin:0"><input type="checkbox" id="stage_chk_'+k+'" onchange="setStageValue(\''+k+'\',this.checked)"> '+t(s.label)+'</label>'
          +'<span class="i" data-t="'+esc(t(s.hint))+'">!</span>'
          +'</div>';
      }
      listEl.appendChild(row);
    });
    tipArm(listEl);
  }

  CUT_STAGES_META.forEach(s=>{
    if(s.panel===false)return;
    const k=s.key;
    const row=$('stage_row_'+k);

    if(k==='pauses'){
      document.querySelectorAll('input[name="stage_pauses"]').forEach(r=>{
        r.checked=(r.value===pausesVal);
      });
      segUI();
    }else if(k==='asr'){
      const chk=$('stage_chk_asr');
      if(chk){
        chk.checked=asrVal;
        chk.onclick=onAsrClick;
      }
    }else{
      const chk=$('stage_chk_'+k);
      if(chk){
        const curVal=(CUT_STAGES[k]!==undefined)?CUT_STAGES[k]:s.default;
        // Заменённая ступень: галка снята и неактивна, «!» говорит, кем заменена. Сохранённое значение
        // не трогаем: выключил заменяющую — галка снова покажет прежнее.
        const by=replacedBy(k);
        chk.checked=by?false:!!curVal;
        chk.disabled=!!by;
        const info=row&&row.querySelector('.i');
        if(info)info.dataset.t=by?t('заменена ступенью «{name}»',{name:t(by.label)}):t(s.hint);
      }
    }
  });
}

// Ступень, которая заменяет `k` (поле replaces в данных /api/cutstages), если она включена. Правило —
// из данных сервера, своей копии в JS нет.
function replacedBy(k){
  if(!CUT_STAGES_META)return null;
  return CUT_STAGES_META.find(m=>m.replaces&&m.replaces.includes(k)&&
    ((CUT_STAGES[m.key]!==undefined)?CUT_STAGES[m.key]:m.default))||null;
}

function onAsrClick(e){
  const pausesVal=(CUT_STAGES&&CUT_STAGES.pauses)||(CUT_DEFAULTS&&CUT_DEFAULTS.pauses)||'speech';

  const holders=[];
  if(pausesVal==='speech'){
    holders.push({key:'pauses',label:t('паузы')});
  }
  if(CUT_STAGES_META){
    CUT_STAGES_META.forEach(s=>{
      if(s.key!=='asr'&&s.needs&&s.needs.includes('asr')&&CUT_STAGES[s.key]){
        holders.push({key:s.key,label:t(s.label).toLowerCase()});
      }
    });
  }

  const chk=$('stage_chk_asr');
  if(holders.length>0){
    if(chk)chk.checked=true;
    if(e)e.preventDefault();
    highlightHolders(holders);
    const hintEl=$('asr_holders_hint');
    if(hintEl){
      const names=holders.map(h=>h.label).join(', ');
      hintEl.textContent=t('держат: {names} — сними их, чтобы выключить',{names:names});
      hintEl.style.display='';
    }
    clearTimeout(ASR_HOLD_TIMER);
    ASR_HOLD_TIMER=setTimeout(()=>{
      clearHolderHighlights();
      const hEl=$('asr_holders_hint');
      if(hEl)hEl.style.display='none';
    },3500);
  }else{
    if(chk)chk.checked=false;
  }
}

function highlightHolders(holders){
  clearHolderHighlights();
  holders.forEach(h=>{
    const row=$('stage_row_'+h.key);
    if(row){
      row.classList.add('stage-holder-highlight');
      row.style.outline='1px solid var(--iron)';
      row.style.borderRadius='var(--r)';
    }
  });
}

function clearHolderHighlights(){
  document.querySelectorAll('.stage-holder-highlight').forEach(el=>{
    el.classList.remove('stage-holder-highlight');
    el.style.outline='';
    el.style.borderRadius='';
  });
}

function setStagePauses(val){
  CUT_STAGES.pauses=val;
  renderCutStagesUI();
  saveState();
  cutSummary();
}

function setStageValue(key,val){
  CUT_STAGES[key]=!!val;
  if(val&&CUT_STAGES_META){
    const meta=CUT_STAGES_META.find(s=>s.key===key);
    if(meta&&meta.needs){
      meta.needs.forEach(dep=>{if(dep!=='asr')CUT_STAGES[dep]=true;});
    }
  }
  renderCutStagesUI();
  saveState();
  cutSummary();
}

// ================= блоки страницы нарезки (⚙ → «Нарезка» → «Страница нарезки») =================
// Вид страницы, а не настройка машины: живёт в stateObj (ключ page), не в ai_config.
// Отсутствующее поле = блок показан: старое состояние не должно прятать гугл-диск и подкаст.
let PAGEBLOCKS={gdrive:true,podcast:true};
// Чистая функция (её берёт node-тест): что показать по состоянию. Прячет только явный false.
function pageBlocksFrom(state){
  const p=(state&&state.page)||{};
  return {gdrive:p.gdrive!==false, podcast:p.podcast!==false};
}
// Скрытый блок — display:none, а не удаление: джобы гугл-диска и подкаста продолжают
// писать статус в свои поля, те остаются в DOM, ошибок в консоли нет. Галки ⚙ — тут же.
function applyPageBlocks(){
  [['gdrive','gdrive_card','show_gdrive'],['podcast','podcast_card','show_podcast']].forEach(([k,cardId,chkId])=>{
    const card=$(cardId),chk=$(chkId);
    if(card)card.style.display=PAGEBLOCKS[k]?'':'none';
    if(chk)chk.checked=PAGEBLOCKS[k];});
}
function setPageBlock(key,on){
  PAGEBLOCKS[key]=!!on;
  applyPageBlocks();
  saveState();
}
function fillAIProfileSelects(){if(!AICFG)return;
  fillStepReasoning();fillStepModels();fillStepConcurrency();fillModelDevice();fillCutVotes();fillCutAudioTags();fillCutPath();fillCutAsr();fillCutTextAsr();
  fillPodcastAsr();fillPodcastLang();
  const om=$('omniprofile');
  if(om){const cur=AICFG.active_omni||'__local__';
    const LOCALS=['__local__','__gigaam__'];
    om.innerHTML='<option value="__local__">'+t('Локально: Qwen2.5-Omni')+'</option>'
      +'<option value="__gigaam__">'+t('Локально: GigaAM-v3 (RU)')+'</option>'
      +Object.keys(AICFG.profiles).map(n=>'<option value="'+esc(n)+'"'+(n===cur?' selected':'')+'>'+esc(n)+'</option>').join('');
    om.value=(LOCALS.includes(cur)||AICFG.profiles[cur])?cur:'__local__';}
  const im=$('ais_image');
  if(im){const cur=AICFG.active_image||'__off__';
    im.innerHTML='<option value="__off__">'+t('выключено')+'</option>'
      +Object.keys(AICFG.profiles).map(n=>'<option value="'+esc(n)+'"'+(n===cur?' selected':'')+'>'+esc(n)+'</option>').join('');
    im.value=(cur!=='__off__'&&AICFG.profiles[cur])?cur:'__off__';}
  const rb=$('ais_rembg');
  if(rb){rb.checked=(AICFG.image_rembg!==false);
    // снятие фона и «генерить при разметке» имеют смысл только при включённой генерации
    $('ais_rembgRow').style.display=imgGenOn()?'flex':'none';
    // модель вырезания — рядом с галкой, видна вместе с ней
    const rm=$('ais_rembg_model');
    if(rm)rm.value=AICFG.rembg_model||'u2net';
    $('ais_rembgModelRow').style.display=imgGenOn()?'flex':'none';
    // снятие фона на видеокарте — строка под выбором модели, видна вместе с ней
    $('ort_gpuRow').style.display=imgGenOn()?'flex':'none';
    if(imgGenOn())ortGpuFill();}
  const gg=$('glitchglow');
  if(gg)gg.value=AICFG.glitch_glow||'builtin';
  const bw=$('aebuildworkers');
  if(bw)bw.value=String(AICFG.ae_build_workers||'auto');
  fillStockKeys();
  fillVideoEncoder();
  const gr=$('illgenRow');if(gr)gr.style.display=imgGenOn()?'flex':'none';
  fillVideoControls();
  cutSummary();markupSummary();
}
// Общие настройки видео: профиль (провайдер+ключ) и модель живут в ⚙, но отдельная
// вкладка перестраивает свои ручные поля по тому же единственному выбору модели.
function fillVideoControls(){if(!AICFG)return;
  const vs=$('ais_video');
  if(vs){const cur=AICFG.active_video||'__off__';
    vs.innerHTML='<option value="__off__">'+t('выключено')+'</option>'
      +Object.keys(AICFG.profiles).map(n=>'<option value="'+esc(n)+'"'+(n===cur?' selected':'')+'>'+esc(n)+'</option>').join('');
    vs.value=(cur!=='__off__'&&AICFG.profiles[cur])?cur:'__off__';}
  const ms=$('vid_model'),list=AICFG.video_models||[];
  if(ms){const cur=AICFG.video_model||(list[0]||{}).id||'';
    const known=list.some(m=>m.id===cur);
    ms.innerHTML=list.map(m=>'<option value="'+esc(m.id)+'"'+(m.id===cur?' selected':'')+'>'
        +esc(t(m.label||m.id))+'</option>').join('')
      // модель из профиля/каталога может быть не из списка — не терять её молча
      +(known||!cur?'':'<option value="'+esc(cur)+'" selected>'+esc(cur)+t(' (из профиля)')+'</option>');
    ms.value=cur;}
  vidApplyModel();
  vidRestoreForm();      // после vidApplyModel: списки длин/разрешений наполняет он
  vidProfSummary();
}
// Возможности ВЫБРАННОЙ модели: встроенный каталог (приходит с /api/ai_config, есть
// сразу) поверх которого ложится ответ «Свериться с провайдером», если он про неё же.
function vidModelId(){const s=$('vid_model');return (s&&s.value)||(AICFG&&AICFG.video_model)||'';}
function vidCaps(){const id=vidModelId();
  if(VIDCAPS&&VIDCAPS.caps&&VIDCAPS.model===id)return VIDCAPS.caps;
  const m=((AICFG&&AICFG.video_models)||[]).find(x=>x.id===id);
  return m?m.caps:null;}
async function setVideoModel(id){
  const d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_video_model',model:id})})).json();
  if(d.error){toast('⚠ '+errText(d));return;}
  AICFG.video_model=d.video_model||id;
  // сервер атомарно сбросил устаревшее разрешение (несовместимое с новой моделью)
  AICFG.video_resolution=d.video_resolution||'';
  vidApplyModel();vidProfSummary();}
// Разрешение генерации видео — ОБЩАЯ настройка в ⚙. Список — только поддерживаемые
// моделью + «по умолчанию» (провайдер сам). Значение живёт на сервере
// (ai_config.video_resolution), резолвится против caps модели.
function vidResList(){
  const c=vidCaps();
  return (c&&c.resolutions&&c.resolutions.length)?c.resolutions
    :(AICFG&&AICFG.video_resolutions)||['480p','720p','1080p'];
}
function vidResValue(){return (AICFG&&AICFG.video_resolution)||'';}
function vidSupportsRes(res){
  if(!res)return false;
  const list=vidResList();
  return list.some(r=>String(r).toLowerCase()===String(res).toLowerCase());
}
function vidFillResolution(){
  const sel=$('vidres'),inp=$('vid_res'),cur=vidResValue();
  if(sel){
    const known=vidSupportsRes(cur);
    sel.innerHTML='<option value="">'+esc(t('по умолч.'))+'</option>'
      +vidResList().map(r=>'<option value="'+esc(r)+'"'
        +(String(r).toLowerCase()===String(cur).toLowerCase()?' selected':'')+'>'+esc(r)+'</option>').join('');
    sel.value=known?cur:'';   // устаревшее — показываем «по умолчанию», скрытого local state нет
  }
  if(inp)inp.value=cur||'';
}
async function setVideoResolution(res){
  const d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_video_resolution',resolution:res||''})})).json();
  if(d.error){toast('⚠ '+errText(d));vidFillResolution();return;}
  AICFG.video_resolution=d.video_resolution||'';
  vidFillResolution();vidProfSummary();}
// Перестроить поля под модель: в списках только то, что она принимает; чего не умеет
// (seed, звук) — выключаем, чтобы не отправлять заведомо лишнее.
function vidApplyModel(){
  const c=vidCaps();
  vidFillResolution();
  vidRefreshAutoShape();
  const sd=$('vid_seed');
  if(sd){const on=!c||c.seed!==false;sd.disabled=!on;sd.placeholder=on?t('авто'):t('не поддерживает');
    if(!on)sd.value='';}
  const au=$('vid_audio'),ab=$('vid_audiobox');
  if(au){const on=!c||c.audio!==false;au.disabled=!on;if(!on)au.checked=false;
    if(ab)ab.style.opacity=on?'':'0.5';}
  renderVidRefs();
}
function vidRefreshAutoShape(){
  const c=vidCaps()||{},durations=(c.durations||[]).map(Number).filter(Number.isFinite).sort((a,b)=>a-b);
  const refs=(typeof VREFS==='undefined'?[]:VREFS).filter(r=>(r.url||'').trim());
  const video=refs.find(r=>((r.kind||vidUrlKind(r.url))==='video'));
  const image=refs.find(r=>((r.kind||vidUrlKind(r.url))==='image'));
  const source=(video&&video.w&&video.h)?video:(image&&image.w&&image.h)?image:null;
  let target=video&&Number(video.duration)>0?Math.ceil(Number(video.duration)):null;
  let duration=durations.length?(target==null?durations[0]:(durations.find(x=>x>=target)||durations[durations.length-1])):4;
  const aspects=c.aspect_ratios||['9:16','16:9','1:1'];
  const parse=s=>{const p=String(s).split(':').map(Number);return p.length===2&&p[0]>0&&p[1]>0?p[0]/p[1]:0;};
  let aspect=aspects[0]||'';
  if(source){const ratio=Number(source.w)/Number(source.h),scores=aspects.map((a,i)=>({a,i,v:parse(a)})).filter(x=>x.v>0);
    if(ratio>0&&scores.length)aspect=scores.sort((a,b)=>Math.abs(Math.log(ratio/a.v))-Math.abs(Math.log(ratio/b.v))||a.i-b.i)[0].a;}
  const d=$('vid_dur'),a=$('vid_aspect');if(d)d.value=duration?String(duration):'';if(a)a.value=aspect;
  const hint=$('vidshape');if(hint)hint.textContent=source?(video&&source===video?t('по видео-референсу'):t('по фото-референсу')):t('fallback — добавь проверенный референс');
}
function vidGenOn(){return !!(AICFG&&AICFG.active_video&&AICFG.active_video!=='__off__');}
function vidProfSummary(){const el=$('vidprofsum');if(!el||!AICFG)return;
  const name=AICFG.active_video||'__off__';
  if(name==='__off__'){el.textContent=t('профиль не выбран');el.dataset.t=t('Выбери профиль видео в настройках');}
  else{const p=AICFG.profiles[name]||{};el.textContent=name+' · '+(p.provider||'')
      +' · '+(AICFG.video_model||'');
    el.dataset.t=name+' — '+(p.base_url||'')+t(' · модель ')+(AICFG.video_model||'');}
  const hint=$('vidhint');
  if(hint&&!vidGenOn())hint.textContent=t('Выбери профиль «Видео» (нужен OpenRouter-ключ).');
  else if(hint)hint.textContent='';}
async function setVideoProfile(name){
  const d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_active_video',name})})).json();
  if(d.error)toast('⚠ '+errText(d));
  else AICFG.active_video=d.active_video;
  fillVideoControls();renderInsHost();
  vidSyncCaps(true);}              // другой профиль — другой ключ и другой каталог
// Вкладки настроек сгруппированы по задачам: подключения, шаги, генерация и инструменты. Всё, что здесь
// выбрано, живёт на сервере (ai_config.json) или в состоянии UI — открыл ⚙, увидел то же.
function aiSetTab(tab){
  const allowed=['models','cut','podcast','markup','generation','words','tools'];
  if(tab==='common')tab='tools';
  if(!allowed.includes(tab))tab='models';
  document.querySelectorAll('#aisTabs .tab').forEach(b=>{const on=(b.dataset.tab===tab);
    b.classList.toggle('on',on);b.setAttribute('aria-selected',on?'true':'false');});
  allowed.forEach(k=>{const el=$('aistab_'+k);if(el){const on=k===tab;el.style.display=on?'':'none';el.setAttribute('aria-hidden',on?'false':'true');}});
  // Список живых видеокодеков (⚙ → Инструменты → «Видеокодек») — сюда, а не в общую
  // загрузку настроек: проба кодеков это микро-энкод, и платить за неё должен только
  // тот, кто открыл вкладку с этим выбором.
  if(tab==='tools')loadVideoEncoders();
  // Сводка корзины (⚙ → «Инструменты») — сухой прогон на каждом заходе, чтобы цифра не врала.
  // Корзина переехала из «Нарезки» сюда вместе с очисткой.
  if(tab==='tools')trashCountLoad();
}
// Короткая сводка «что сейчас выбрано» прямо на странице — настройки уехали в ⚙,
// и без неё было не видно, какой моделью считается нарезка/разметка.
function stepProf(step){return ((AICFG&&AICFG.step_profiles)||{})[step]||(AICFG&&AICFG.active)||'—';}
// Сводка уехала из строки под полями в подсказку кнопки «ИИ-нарезка» (data-t): строки на
// шаге 1 не видно, а «что выбрано» нужно при наведении на запуск.
function cutSummary(){const el=$('runai');if(!el||!AICFG)return;
  // Тот же эффективный уровень, что и в селекте «Ум»: сервер понижает невалидный
  // для модели (medium -> low у deepseek-v4-flash), и сводка обязана показывать
  // именно итог, а не хранимое — иначе снова «показываем одно, шлём другое».
  // Путь «звук» — сводка про модель и ум шага cut_audio (тот, что реально решает нарезку).
  // Путь — ЭФФЕКТИВНЫЙ: «звук» по умолчанию с неслышащей моделью идёт текстом (показываем то, что шлём).
  const audioPath=(AICFG.cut_path_effective==='audio');
  const cs=audioPath?'cut_audio':'cut';
  const lv=((AICFG.reasoning_effective||{})[cs])||((AICFG.reasoning_steps||{})[cs])||'off';
  const cutAsr=(AICFG&&AICFG.active_cut_asr)||'gigaam';
  const cutL=engLabel(cutAsr);
  const txt=(AICFG&&AICFG.active_cut_text_asr)||'';
  // общий выбор: новая нарезка/профиль, не клип — сводка рассказывает про нарезку шага 1.
  const sp=(typeof SPEAKERS!=='undefined')?SPEAKERS[val('speaker')]:null;
  const n=sp?Object.keys(sp.cut||{}).length:0;

  let offStr='';
  if(CUT_STAGES_META){
    const pausesVal=(CUT_STAGES&&CUT_STAGES.pauses)||(CUT_DEFAULTS&&CUT_DEFAULTS.pauses)||'speech';
    const offList=[];
    if(pausesVal==='off')offList.push(t('паузы'));
    CUT_STAGES_META.forEach(s=>{
      if(s.key!=='pauses'&&s.key!=='asr'&&s.key!=='draft'){
        const v=(CUT_STAGES[s.key]!==undefined)?CUT_STAGES[s.key]:s.default;
        if(!v)offList.push(t(s.label).toLowerCase());
      }
    });
    if(offList.length)offStr+=t(' · выкл: ')+offList.join(', ');
  }

  el.dataset.t=t('ИИ: ')+stepProf(cs)+t(' · ум: ')+lv+(audioPath?t(' · звук'):'')+t(' · движок: ')+cutL
    +(txt?t(' + текст: ')+engLabel(txt):'')
    +offStr
    +(sp?(t(' · спикер: ')+(sp.label||'')
        +(n?t(' ({n} порог. изменено)',{n:n}):t(' (пороги по умолчанию)'))
        +(sp.breath_p_cut?t(' + вздохи с {p}',{p:sp.breath_p_cut}):'')
        +((sp.hint||'').trim()?t(' + своя поправка ИИ'):'')
        // стиль AE зависит от спикера, но живёт на шаге 3 — на первом экране его иначе не видно
        +(sp.style?t(' · стиль AE: {s}',{s:t((stylesMap()[sp.style]||{}).label||sp.style)}):'')):'');}
// STYLES объявлен ниже по файлу — на момент разбора cutSummary его ещё нет
function stylesMap(){return (typeof STYLES!=='undefined'&&STYLES)||{};}
// В шапке разметки строка живёт рядом с кнопками — длинной она распирала ряд.
// Показываем коротко (модель жёлтых, обрезанную до 18 символов), всё — в тултипе.
function markupSummary(){const el=$('mkupsum');if(!el||!AICFG)return;
  const st=AICFG.reasoning_steps||{}, ef=AICFG.reasoning_effective||{};
  // Уровни — эффективные (как в селектах «Ум»): сервер понизил невалидный для
  // модели, и тултип обязан показывать итог, а не хранимое.
  const p=String(stepProf('yellow'));
  el.textContent=p.length>18?(p.slice(0,17)+'…'):p;
  el.dataset.t=t('Модель — жёлтые: {yellow}, вставки: {inserts}, интро: {intro}',
      {yellow:stepProf('yellow'),inserts:stepProf('inserts'),intro:stepProf('intro')})
    +'\n'+t('Субтитры: {s}',{s:engLabel(val('subengine')||'whisper')})
    +'\n'+t('Ум — жёлтые: {y}, вставки: {i}, интро: {n}',
      {y:ef.yellow||st.yellow||'off',i:ef.inserts||st.inserts||'off',n:ef.intro||st.intro||'off'})
    +'\n'+t('Генерация картинок: {v}',{v:imgGenOn()?t('включена'):t('выключена')});}
// ---- словарь терминов: список названий в ⚙ → «Слова», варианты копятся сами ----
// В textarea только НАЗВАНИЯ. Запомненные ослышки туда не выводим и при сохранении не
// теряем (сервер их сохраняет сам): их десятки, и редактировать их руками незачем.
let TERMS=null;
async function loadTerms(){const el=$('terms_list');if(!el)return;
  try{const d=await (await fetch('/api/terms')).json();
    if(d.error)return;
    TERMS=d.terms||[];
    if(document.activeElement!==el)el.value=TERMS.map(x=>x.term).join('\n');
    termsSummary();}catch(e){}}
function termsSummary(){const el=$('terms_res');if(!el)return;
  const n=(TERMS||[]).length,v=(TERMS||[]).reduce((a,x)=>a+((x.variants||[]).length),0);
  el.textContent=n?t('{n} назв.',{n:n})+(v?t(' · запомнено ослышек: {v}',{v:v}):'')
    :t('пусто — ASR ничего не правит');
  renderTermVariants();}
// Запомненные ослышки — ЧИПАМИ под названием: learn будет ошибаться и дальше, и без
// крестика чинить это пришлось бы в блокноте. Крестик шлёт тот же /api/terms полным
// списком: set_terms сохраняет переданные варианты, так что удаление доезжает.
function renderTermVariants(){const el=$('terms_var');if(!el)return;
  const items=(TERMS||[]).filter(it=>(it.variants||[]).length);
  el.style.display=items.length?'':'none';
  el.innerHTML=items.map((it,ti)=>'<div style="display:flex;gap:6px;align-items:flex-start;flex-wrap:wrap">'
    +'<span class="muted" style="font-size:12px;min-width:96px;line-height:20px;text-transform:uppercase">'+esc(it.term)+'</span>'
    +(it.variants||[]).map((v,vi)=>'<span class="tag" style="text-transform:none;letter-spacing:0">'+esc(v)
      +'<span class="tagx" tabindex="0" role="button" aria-label="'+t('Убрать вариант')+'" data-t="'+esc(t('Убрать запомненный вариант «{v}»',{v:v}))+'" onclick="event.stopPropagation();delTermVariant('+ti+','+vi+')">'+ico('x')+'</span></span>').join('')
    +'</div>').join('');}
async function delTermVariant(ti,vi){const it=(TERMS||[])[ti];if(!it||!(it.variants||[])[vi])return;
  const terms=TERMS.map(x=>({term:x.term,variants:(x.variants||[]).slice()}));
  terms[ti].variants.splice(vi,1);
  try{const d=await (await fetch('/api/terms',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({terms})})).json();
    if(d.error){toast('⚠ '+errText(d));return;}
    TERMS=d.terms||[];termsSummary();uiLog(t('вариант «{v}» убран',{v:it.variants[vi]}));
  }catch(e){toast(t('⚠ сервер не ответил: ')+e);}}
async function saveTerms(){const el=$('terms_list');if(!el)return;
  const list=(el.value||'').split('\n').map(s=>s.trim()).filter(Boolean);
  try{const d=await (await fetch('/api/terms',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({terms:list})})).json();
    if(d.error){toast('⚠ '+errText(d));return;}
    TERMS=d.terms||[];termsSummary();uiLog(t('словарь терминов: {n} названий',{n:TERMS.length}));
  }catch(e){toast(t('⚠ сервер не ответил: ')+e);}}
// ---- цензура (censor.py): стоп-слова и исключения правятся в ⚙ → «Слова» ----
// Списки в поставке ОБЩИЕ, правка ложится в свой файл (badwords.user.txt/okwords.user.txt).
// Поэтому у каждого списка есть «По умолчанию» — вернуть поставочный, а не очистить:
// пустой список это «не цензурить ничего», отдельный осмысленный выбор.
let CENSOR=null;
// Кнопка «По умолчанию» отбирает фокус у textarea, и её onchange успевает уйти на сервер
// перед сбросом. Держим запросы в очереди: иначе сброс мог прийти первым, а сохранение
// следом — и список «возвращался» к тому, что только что стёрли.
let CENSOR_Q=Promise.resolve();
function censorQ(fn){CENSOR_Q=CENSOR_Q.then(fn,fn);return CENSOR_Q;}
function censorFill(lists){if(!lists)return;CENSOR=lists;
  [['bad','bad_list','bad_res'],['ok','ok_list','ok_res']].forEach(([k,ta,res])=>{
    const el=$(ta),d=lists[k];if(!el||!d)return;
    if(document.activeElement!==el)el.value=d.text||'';
    const r=$(res);
    if(r)r.textContent=t('слов: {n} · {src}',{n:d.count||0,src:d.custom?t('свой список'):t('список из поставки')});});}
async function loadCensor(){if(!$('bad_list'))return;
  try{const d=await (await fetch('/api/censor_words')).json();
    if(!d.error)censorFill(d.lists);}catch(e){}}
function saveCensor(kind){const el=$(kind==='ok'?'ok_list':'bad_list');if(!el)return;
  const body={};body[kind]=el.value||'';
  return censorQ(async()=>{
    try{const d=await (await fetch('/api/censor_words',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(body)})).json();
      if(d.error){toast('⚠ '+errText(d));return;}
      censorFill(d.lists);
      uiLog(t('цензура: ')+(kind==='ok'?t('исключений'):t('стоп-слов'))+' — '+((d.lists[kind]||{}).count||0));
    }catch(e){toast(t('⚠ сервер не ответил: ')+e);}});}
function resetCensor(kind){
  return censorQ(async()=>{
    try{const d=await (await fetch('/api/censor_words',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({reset:kind})})).json();
      if(d.error){toast('⚠ '+errText(d));return;}
      censorFill(d.lists);toast(t('Вернул список из поставки'));
    }catch(e){toast(t('⚠ сервер не ответил: ')+e);}});}
// Приписки к промпту: профиль спикера -> пусто.
// pa/pb — слоты вставок с галкой «на подложке»: у них свой стиль предмета,
// и кнопки 1/2 на карточке такой вставки шлют именно их.
function imgPrompts(spkKey){
  const spk=(typeof SPEAKERS!=='undefined'&&spkKey)?SPEAKERS[spkKey]:null;
  const spkP=(spk&&spk.image_prompts)||{};
  const slot=k=>(spkP[k]&&spkP[k].extra)?spkP[k]:{extra:'',pos:'suffix'};
  return {a:slot('a'),b:slot('b'),pa:slot('pa'),pb:slot('pb')};
}
// Приписки к видео независимы от image_prompts: одинаковые две кнопки на карточке
// не означают общий стиль, у моделей картинки и видео разные инструкции.
function videoPrompts(spkKey){
  const spk=(typeof SPEAKERS!=='undefined'&&spkKey)?SPEAKERS[spkKey]:null;
  const spkP=(spk&&spk.video_prompts)||{};
  return {
    a:(spkP.a&&spkP.a.extra)?spkP.a:{extra:'',pos:'suffix'},
    b:(spkP.b&&spkP.b.extra)?spkP.b:{extra:'',pos:'suffix'},
  };
}
function imgGenOn(){return !!(AICFG&&AICFG.active_image&&AICFG.active_image!=='__off__');}
async function setImageProfile(name){
  // Сервер недоступен — молча терять смену профиля картинок нельзя: тост и
  // возврат селекта к сохранённому состоянию (задание по UI-состояниям).
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_active_image',name})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillAIProfileSelects();return;}
  if(d.error)toast('⚠ '+errText(d));
  else{AICFG.active_image=d.active_image;AICFG.image_rembg=d.image_rembg;AICFG.rembg_model=d.rembg_model;}
  fillAIProfileSelects();renderInsHost();}
async function setImageRembg(on){
  // Сервер недоступен — молча терять настройку нельзя: тост и возврат галки
  // к сохранённому состоянию (задание по UI-состояниям).
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_image_rembg',value:!!on})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillAIProfileSelects();return;}
  if(d.error)toast('⚠ '+errText(d));else AICFG.image_rembg=d.image_rembg;}
async function setRembgModel(v){
  // Как у галки: сервер недоступен или отказ — тост и выпадашка возвращается к сохранённой модели
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_rembg_model',value:v})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillAIProfileSelects();return;}
  if(d.error){toast('⚠ '+errText(d));fillAIProfileSelects();}
  else AICFG.rembg_model=d.rembg_model;}
// Снятие фона на видеокарте (⚙ → Генерация): onnxruntime-gpu ставится из настроек в СВОЮ
// папку, системный onnxruntime не трогается (core/ort_gpu.py). Строка говорит, что стоит и
// что загружено в процессе: перезапуск нужен, только если системный onnxruntime уже загружен
// (иначе пакет встаёт в путь сам и включится при первой вырезке). Ход установки — опрос
// раз в секунду, пока задание идёт.
//   ORTGPU       — последний ответ /api/ort_gpu (статус и ход установки);
//   ORTGPU_TIMER — таймер опроса (0 — опроса нет).
let ORTGPU=null,ORTGPU_TIMER=0;
// Что написать в строке и видна ли кнопка. Зелёный — только «работает» (правило DESIGN).
function ortGpuView(s){
  const job=s.job||{};
  if(job.running){
    const last=(job.log||[]).slice(-1)[0];
    return {text:last?fmtLog(last):t('ставлю onnxruntime-gpu…'),btn:true,busy:true,ok:false};}
  // системный onnxruntime-gpu (стоит по инструкции): своя копия не нужна, кнопки нет
  if(s.system_gpu){
    if(s.cuda===false)return {text:t('Системный onnxruntime-gpu стоит, но видеокарта не подключилась — фон на процессоре'),btn:false,busy:false,ok:false};
    return {text:t('Работает на видеокарте (системный onnxruntime-gpu)'),btn:false,busy:false,ok:true};}
  if(s.gpu===false)return {text:t('Нет видеокарты NVIDIA'),btn:false,busy:false,ok:false};
  if(s.cuda===true)return {text:t('Работает на видеокарте'),btn:false,busy:false,ok:true};
  if(s.installed){
    // перезапуск нужен, только если системный onnxruntime уже загружен в процессе
    if(s.loaded_cpu)return {text:t('Скачано — перезапустите сервер'),btn:false,busy:false,ok:false};
    if(s.cuda===false)return {text:t('Скачано, но видеокарта не подключилась — фон на процессоре'),btn:false,busy:false,ok:false};
    return {text:t('Скачано — включится при первой вырезке'),btn:false,busy:false,ok:false};}
  if(job.step==='fail')return {text:t('Не установилось: {err}',{err:job.error||''}),btn:true,busy:false,ok:false};
  return {text:t('Не установлено'),btn:true,busy:false,ok:false};
}
function ortGpuApply(){
  const st=$('ort_gpuState'),btn=$('ort_gpuBtn');
  if(!st||!btn||!ORTGPU)return;
  const v=ortGpuView(ORTGPU);
  st.textContent=v.text;
  st.style.color=v.ok?'var(--ok)':'var(--mut)';
  btn.style.display=v.btn?'':'none';
  btn.disabled=!!v.busy;
  if(ORTGPU.job&&ORTGPU.job.running)ortGpuWatch();}
// Возвращает true, если ответ пришёл: опрос без ответа не продолжаем (иначе вечный цикл).
async function ortGpuFill(){
  let d;
  try{d=await (await fetch('/api/ort_gpu')).json();}
  catch(e){uiLog('ort_gpu: '+e);return false;}
  if(d&&d.error){uiLog('ort_gpu: '+errText(d));return false;}
  ORTGPU=d;ortGpuApply();return true;}
async function ortGpuInstall(){
  const btn=$('ort_gpuBtn');if(btn)btn.disabled=true;
  let d;
  try{d=await (await fetch('/api/ort_gpu_install',{method:'POST'})).json();}
  catch(e){toast(t('Установка не запустилась — сервер не ответил'));uiLog('ort_gpu_install: '+e);ortGpuFill();return;}
  if(d&&d.error){toast(errText(d));uiLog('ort_gpu_install: '+JSON.stringify(d).slice(0,200));ortGpuFill();return;}
  ortGpuWatch();}
function ortGpuWatch(){
  if(ORTGPU_TIMER)return;                                // опрос уже идёт
  ORTGPU_TIMER=setTimeout(async()=>{
    ORTGPU_TIMER=0;
    const ok=await ortGpuFill();
    const job=ok&&ORTGPU?ORTGPU.job:null;
    if(!job||job.running)return;                          // ещё идёт — ortGpuApply взвёл следующий тик
    if(job.step==='fail')toast(t('onnxruntime-gpu не установился: {err}',{err:job.error||''}));
    else if(job.done){
      // как в строке: перезапуск — только если системный onnxruntime уже загружен
      if(ORTGPU&&ORTGPU.loaded_cpu)toast(t('onnxruntime-gpu стоит — перезапустите сервер, чтобы фон пошёл на видеокарте'));
      else toast(t('onnxruntime-gpu стоит — фон пойдёт на видеокарте при первой вырезке'));}
  },1000);}
async function setGlitchGlow(v){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_glitch_glow',value:v})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillAIProfileSelects();return;}
  if(d.error){toast('⚠ '+errText(d));fillAIProfileSelects();}
  else AICFG.glitch_glow=d.glitch_glow;}
async function setAeBuildWorkers(v){
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_ae_build_workers',value:v})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillAIProfileSelects();return;}
  if(d.error){toast('⚠ '+errText(d));fillAIProfileSelects();}
  else AICFG.ae_build_workers=d.ae_build_workers;}
// Видеокодек (⚙ → Инструменты → Экспорт): чем Reelsi кодирует СВОЁ видео — черновой
// рендер и видео камер с прожжённым LUT. «Авто» — первое, что реально работает на этой
// машине; проба — микро-энкод, поэтому список живых кодеков спрашиваем отдельным
// запросом при заходе на вкладку (/api/encoders), а не тянем в каждом ответе ai_config.
// Недоступные на этой машине пункты гасим с пометкой: выбор такого кодека сервер молча
// заменит авто (encoders.pick предупредит в лог) — лучше не дать выбрать вовсе.
let VENC=null;   // {available:['nvidia','cpu'], auto:'nvidia'} из GET /api/encoders
const VENC_LABELS={nvidia:'NVIDIA (NVENC)',intel:'Intel (Quick Sync)',amd:'AMD (AMF)',
  apple:'Apple (VideoToolbox)',cpu:'Процессор (x264/x265)'};
// Короткие имена — для подписи «Авто (сейчас: …)»: вложенные скобки там не читаются.
const VENC_SHORT={nvidia:'NVIDIA NVENC',intel:'Intel Quick Sync',amd:'AMD AMF',
  apple:'Apple VideoToolbox',cpu:'Процессор x264/x265'};
function vencLabel(f){return t(VENC_SHORT[f]||f);}
function fillVideoEncoder(){if(!AICFG)return;
  const sel=$('vencoder');if(!sel)return;
  const cur=AICFG.video_encoder||'auto';
  const av=(VENC&&VENC.available)||null, auto=(VENC&&VENC.auto)||null;
  let html='<option value="auto">'+esc(t('Авто')+(auto?' ('+t('сейчас: ')+vencLabel(auto)+')':''))+'</option>';
  Object.keys(VENC_LABELS).forEach(f=>{
    const off=!!(av&&av.indexOf(f)<0);
    html+='<option value="'+f+'"'+(f===cur?' selected':'')+(off?' disabled':'')+'>'
      +esc(t(VENC_LABELS[f])+(off?t(' — нет на этой машине'):''))+'</option>';});
  sel.innerHTML=html;
  // Кодек мог остаться в конфиге с прошлого железа: показываем «Авто», а не пустой
  // селект — сервер в этом случае тоже уходит в авто (encoders.pick).
  sel.value=(cur==='auto'||(av&&av.indexOf(cur)>=0))?cur:'auto';}
async function loadVideoEncoders(){
  if(VENC)return;            // проба кэширована на процесс и на сервере — хватит одного раза
  try{VENC=await (await fetch('/api/encoders')).json();}catch(e){VENC=null;}
  if(VENC&&VENC.error)VENC=null;
  fillVideoEncoder();}
async function setVideoEncoder(v){
  // Сервер недоступен — молча терять выбор нельзя: тост и возврат селекта к сохранённому.
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_video_encoder',value:v})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillVideoEncoder();return;}
  if(d.error){toast('⚠ '+errText(d));fillVideoEncoder();return;}
  AICFG.video_encoder=d.video_encoder;fillVideoEncoder();}
// Ключи стоков (⚙ → Генерация → Стоки). Наружу сервер отдаёт ТОЛЬКО маску «•••xxxx»,
// её и показываем в поле: не тронешь — ключ не изменится (маска = «не менял»), очистишь
// поле — провайдер выключится. Заполняется при открытии настроек, как профиль картинок.
// Openverse — единственный без ключа: поля ключа у него нет, зато есть галка
// stk_openverse_on (выключатель списком off), поэтому список полей задан явно, а не собран
// из ключей ответа.
// Порядок полей = порядок опроса стоков (core/stock.PROVIDERS): Pexels, Unsplash, Pixabay, Coverr.
const STK_FIELDS=['pexels','unsplash','pixabay','coverr'];
function fillStockKeys(){if(!AICFG)return;
  const s=AICFG.stock||{};
  STK_FIELDS.forEach(p=>{const el=$('stk_'+p);if(el)el.value=s[p+'_key']||'';});
  // Галка Openverse: включён, пока его нет в списке off (по умолчанию включён)
  const ov=$('stk_openverse_on');if(ov)ov.checked=!(s.off||[]).includes('openverse');}
async function saveStockKeys(){
  // Сервер недоступен — молча терять введённый ключ нельзя: тост и возврат полей
  // к сохранённому состоянию (задание по UI-состояниям).
  let d;
  const body={action:'set_stock_keys'};
  STK_FIELDS.forEach(p=>{body[p+'_key']=val('stk_'+p);});
  const ov=$('stk_openverse_on');if(ov)body.openverse_on=ov.checked;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillStockKeys();return;}
  const res=$('stk_res');
  if(d.error){toast('⚠ '+errText(d));if(res)res.textContent='';fillStockKeys();return;}
  AICFG.stock=d.stock;fillStockKeys();
  if(res)res.textContent=t('ключи стоков сохранены');}
// «Фон долой» у картинки вставки — переключатель «без фона», а не отдельное снятие: файл в базе
// не плодим, флаг стоит на самой вставке. Фон снимает план сцены (кэш insertlib.nobg_path — тот
// же, что в сборке). Флаг запоминается к картинке (insMemoSave), маршрут /api/rembg тут не зовём.
function insRembg(i){if(curIns<0)return;const x=CLIPS[curIns].inserts[i];if(!x||!x.media)return;
  if(insKind(x.media)!=='photo')return;
  x.nobg=!x.nobg;insMemoSave(x);
  saveState();ipvRefresh();renderInsHost();}
// Время, за которое генерация картинки обязана уложиться. Серверный urlopen ждёт
// ответа 300с и ретраит один раз; зависший между шагами запрос (rembg, запись в
// базу) таймаута не имеет вообще. Без лимита кнопка «…» виснет навсегда: гвардия
// двойного клика (x.genBusy) снимается только по возврату fetch, и зависший сервер
// запирает карточку до перезагрузки страницы (поймано 2026-08-10).
const GEN_FETCH_MS=330000;   // 5.5 мин: одна попытка 300с + запас на rembg/сохранение
// ядро генерации — по вставке любого клипа (не только открытого), без UI-зависимостей.
// -> true если файл появился; ошибку кидаем наверх, чтобы пачка не молотила N раз
// подряд в один и тот же отвал (нет ключа / 402 / 429).
async function insGenCore(x,slot,speaker,c){
  // Кнопка 1/2 — это слот приписки: у вставки с галкой «на подложке» свои слоты pa/pb
  // у обычной — прежние a/b. Выбор ОДИН на все двери: insGenOne и
  // insGenBatch зовут с 'a'/'b', подложка сама превращает их в 'pa'/'pb'.
  const second=(slot==='b'||slot==='pb');
  const use=x.plate?(second?'pb':'pa'):(second?'b':'a');
  const ac=new AbortController();
  const timer=setTimeout(()=>ac.abort(),GEN_FETCH_MS);
  let d;
  try{
    const body={query:x.query,prompt:(x.prompt||''),slot:use,dest:(val('illdest')||'').trim()};
    if(speaker) body.speaker=speaker;
    d=await (await fetch('/api/ai_genimage',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(body),signal:ac.signal})).json();
  }finally{clearTimeout(timer);}
  if(d.error)throw errText(d);
  insSetMedia(x,d.path,c);x.genAuto=true;x.libAuto=false;x.libOpts=null;x.noAuto=false;
  // в логе видно, какой промпт ушёл: номер кнопки и «подложка» у вставок на подложке
  uiLog(t('✨ сгенерено (промпт {p})',{p:(second?'2':'1')+(x.plate?t(' · подложка'):'')})+': '+d.path.replace(/^.*[\\\/]/,'')
    +(d.nobg?t(' · фон убран'):'')+t(' (в базе)')+(d.warn?' ⚠ '+d.warn:''));
  return true;}
async function insGenOne(i,slot){if(curIns<0)return;const x=CLIPS[curIns].inserts[i];if(!x)return;
  if(!(x.query||'').trim()){toast(t('У вставки нет запроса — нечего генерить'));return;}
  if(x.genBusy)return;
  x.genBusy=true;renderInsHost();
  // Генерим ПОВЕРХ картинки, которую подставили автоматом (база/прошлая генерация) =
  // «эта не та». Бракуем её под этот запрос, иначе следующий автоподбор вернёт ровно её:
  // у сгенерённого desc == запрос, score ~1.0, и она перебьёт свежую.
  // Флаг genBusy ставим ДО await: без него второй клик проскакивал гвардию, пока шёл
  // reject, и стартовала вторая ПЛАТНАЯ генерация (аудит, гонка двойного клика).
  if(x.media&&(x.libAuto||x.genAuto))await insRejectMedia(x.media,x.query);
  const c=CLIPS[curIns];
  const spkKey=clipSpeaker(c)||undefined;
  try{await insGenCore(x,slot,spkKey,c);}
  catch(e){toast('⚠ '+e);uiLog(t('✨ генерация: ОШИБКА — ')+e);}
  x.genBusy=false;renderInsHost();syncClipLists();saveState();}
// фото-вставки без файла (после автоподбора из базы) -> сгенерить. ask=false — молча,
// для авто-режима при разметке; при первой же ошибке останавливаемся.
async function insGenBatch(c,ask){
  // noAuto — картинку тут сняли руками. В АВТО-режиме при разметке (ask=false) молча
  // генерить новую за деньги нельзя — снял, значит не надо, вернуть юзер может сам (✨).
  // Явная кнопка с подтверждением цены (ask=true) — осознанный запрос: генерим и снятое.
  const need=(c.inserts||[]).filter(x=>x.type!=='video'&&!x.media&&(ask||!x.noAuto)&&(x.query||'').trim());
  if(!need.length){if(ask)toast(t('Все фото-вставки уже с файлами'));return 0;}
  const imgProf=(typeof AICFG!=='undefined'&&AICFG&&AICFG.profiles&&AICFG.profiles[AICFG.active_image])||{};
  const askText=(imgProf.provider==='unsloth')
    ? t('Сгенерить {n} картинок локально (~{min} мин)?',{n:need.length,min:Math.ceil(need.length*55/60)})
    : t('Сгенерить {n} картинок (~{cost})?',{n:need.length,cost:'$'+(need.length*0.04).toFixed(2)});
  if(ask&&!await askConfirm(askText+'\n'
    +t('Каждая упадёт в базу вставок и переиспользуется в следующих роликах.')))return 0;
  uiLog(t('✨ генерация недостающих ({name}): {n} шт…',{name:c.name,n:need.length}));
  let n=0;const t0=performance.now();
  const spkKey=clipSpeaker(c)||undefined;
  for(const x of need){                            // последовательно — не ловить 429
    if(typeof UICANCEL!=='undefined'&&UICANCEL)break;
    const ti=performance.now();
    try{await insGenCore(x,'a',spkKey,c);n++;}
    catch(e){toast(t('⚠ генерация: ')+e);uiLog(t('✨ генерация: ОШИБКА — ')+e+t(' — дальше не идём'));break;}
    uiLog('  ✨ ['+n+'/'+need.length+'] '+(performance.now()-ti).toFixed(0)+t(' мс'));}
  uiLog(t('✨ сгенерено картинок: {n} из {m}',{n:n,m:need.length})+t(' · всего ')+(performance.now()-t0).toFixed(0)+t(' мс'));
  return n;}
async function insGenMissing(){if(curIns<0)return;
  await insGenBatch(CLIPS[curIns],true);
  renderInsHost();syncClipLists();saveState();}
// после ИИ-разметки вставок: сперва база (бесплатно), потом — если юзер включил
// галку «и сразу генерить» — генерация остатка. -> строчка-хвост для статуса.
async function insAfterAI(c){
  let auto=0,gen=0;
  if(illCfg().auto!==false)auto=await insLibAuto(c);
  if(illCfg().gen&&imgGenOn())gen=await insGenBatch(c,false);
  return (auto?t(' · из базы: ')+auto:'')+(gen?t(' · сгенерено: ')+gen:'');}
async function setOmniProfile(name){
  const LOCALS=['__local__','__gigaam__'];
  if(!LOCALS.includes(name)&&AICFG.profiles[name]&&AICFG.profiles[name].provider==='anthropic'){
    toast(t('Claude API не принимает аудио — для Omni нужна аудио-модель (Gemini на OpenRouter) или локальная'));
    fillAIProfileSelects();return;}
  // Сервер недоступен — молча терять смену профиля слуха нельзя: тост и возврат
  // селекта к сохранённому состоянию (задание по UI-состояниям).
  let d;
  try{d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_active_omni',name})})).json();}
  catch(e){toast(t('Сервер не ответил: ')+e);fillAIProfileSelects();return;}
  if(d.error)toast('⚠ '+errText(d));else AICFG.active_omni=d.active_omni;
  fillAIProfileSelects();}
async function openAISettings(tab){
  if(!AICFG)await loadAIProfiles();
  if(!AICFG){toast(t('Сервер не ответил — /api/ai_config'));return;}
  loadCutStages();
  renderCutStagesUI();
  // сверху — первое подключение (или новое, если их ещё нет), снизу — активный профиль
  const firstConn=Object.keys(connsOf())[0];
  if(firstConn)connPick(firstConn);else connNew();
  aiSetPick(AICFG.active in AICFG.profiles?AICFG.active:Object.keys(AICFG.profiles)[0]);
  aiSetTab(tab||'models');   // со страницы приходим сразу на её вкладку
  loadTerms();               // словарь и списки цензуры живут на сервере (файлами рядом
  loadCensor();              // с censor.py) — перечитываем на каждом заходе в настройки
  loadModelCap();            // потолок слотов сервиса моделей — под «Роликов одновременно»
  openModal('mbAISettings');
  setTimeout(()=>vidSyncCaps(),0);
  aiStatsLoad();             // сводка вызовов — всегда свежая при открытии ⚙
}
// Сводка ИИ-вызовов (/api/ai_stats): медианы токенов и времени по (модель, шаг, ум).
// Показывает, кто реально думает и во что это обходится — без неё догадка «кто
// сколько думает» была перевёрнутой.
let AISTATS=[];
async function aiStatsLoad(){
  const el=$('aistats_host');if(!el)return;
  try{
    const d=await (await fetch('/api/ai_stats')).json();
    if(d.error){el.textContent='';return;}
    AISTATS=d.groups||[];
    const rows=AISTATS.map(g=>'<tr><td>'+esc(g.model)+'</td><td>'+esc(g.step)+'</td><td>'+esc(g.lvl)
      +'</td><td>'+g.n+'</td><td>'+g['in']+'</td><td>'+g.out+'</td><td>'+g.rt+'</td><td>'+g.rtpct
      +'%</td><td>'+g.sec.toFixed(1)+'</td><td>'+g.err+'</td></tr>').join('');
    el.innerHTML='<table><thead><tr><th>'+t('модель')+'</th><th>'+t('шаг')+'</th><th>'+t('ум')+'</th>'
      +'<th>n</th><th>in</th><th>out</th><th>rt</th><th>rt%</th><th>'+t('сек')+'</th><th>'+t('ошибки')+'</th></tr></thead>'
      +'<tbody>'+(rows||'<tr><td colspan="10" class="muted">'+t('пока нет вызовов')+'</td></tr>')+'</tbody></table>';
  }catch(e){el.textContent='';}}
function aiSetList(){AISNAMES=Object.keys(AICFG.profiles);
  // Имя профиля — в свой span (.aisItem .nm): обрезка многоточием работает только
  // на блоке, а на самом .aisItem (flex-контейнер) текст резался краем без многоточия.
  // Полное имя — в title: в списке оно обрезано.
  $('aisList').innerHTML=AISNAMES.map((n,i)=>
      '<div class="aisItem'+(n===AIEDIT?' on':'')+'" tabindex="0" role="button" onclick="aiSetPick(AISNAMES['+i+'])" data-t="'+esc(n)+'" title="'+esc(n)+'">'
      +(n===AICFG.active?'<span class="dot">●</span>':'')+'<span class="nm">'+esc(n)+'</span></div>').join('')
    +'<div class="aisItem" style="color:var(--mut)" tabindex="0" role="button" onclick="aiSetNew()">'
      +'<span class="nm">'+esc(t('＋ Новый профиль'))+'</span></div>';}
// ---- Подключения (ключ один раз) и профили (модель) ------------------------------
// Слева два списка: подключения (провайдер, адрес, ключ) и профили (подключение + модель).
// Справа две формы: СВЕРХУ подключение (старые поля provider/url/key/headers — их ids
// и функции прежние), ниже профиль (подключение из списка + модель). У каждой формы свой
// снимок полей и свой признак несохранённых правок: правка одной не мажет другую.
let CONNSEL=null;   // имя выбранного подключения (null — новое)
let CONNNAMES=[];   // порядок имён подключений для onclick по индексу
let CONNSNAP=null;  // снимок полей формы подключения (см. connSnap)
let CONNPROF_SNAP=null; // снимок полей формы профиля
function connsOf(){return (AICFG&&AICFG.connections)||{};}
// Ответ действия /api/ai_config -> состояние страницы. Одно место вместо копий по функциям.
function applyAICfg(d){
  AICFG.active=d.active;AICFG.profiles=d.profiles;AICFG.connections=d.connections||AICFG.connections;
  // step_models — подключение и модель каждого шага: переименование подключения и
  // смена профиля меняют их, без этого строки шагов показывали бы старое имя.
  AICFG.step_models=d.step_models||AICFG.step_models;
  AICFG.active_omni=d.active_omni;AICFG.active_image=d.active_image;AICFG.image_rembg=d.image_rembg;
  AICFG.rembg_model=d.rembg_model;AICFG.glitch_glow=d.glitch_glow;AICFG.ae_build_workers=d.ae_build_workers;
  // Эффективный путь нарезки зависит от модели шага cut_audio: смена профиля или подключения
  // может его переключить, поэтому берём из каждого ответа сервера.
  if(d.cut_path_effective!=null)AICFG.cut_path_effective=d.cut_path_effective;}
// Провайдер профиля — от его подключения: адреса и ключа сам профиль не несёт.
function profProv(){const c=connsOf()[val('ais_conn')];return (c&&c.provider)||'lmstudio';}
function connStatus(msg,cls){const el=$('conn_status');if(!el)return;el.className=cls||'muted';el.textContent=msg||'';}
function connListRender(){
  const conns=connsOf();CONNNAMES=Object.keys(conns);
  $('connList').innerHTML=CONNNAMES.map((n,i)=>{
    const c=conns[n]||{};
    const pl=((AICFG.presets||{})[c.provider]||{}).label||c.provider||'';
    return '<div class="aisItem'+(n===CONNSEL?' on':'')+'" tabindex="0" role="button" onclick="connPick(CONNNAMES['+i+'])" data-t="'+esc(n)+'" title="'+esc(n)+'">'
      +'<span class="nm">'+esc(n)+'</span><span class="muted connsub">'+esc(pl)+(c.api_key?' · '+esc(c.api_key):'')+'</span></div>';}).join('')
    +'<div class="aisItem" style="color:var(--mut)" tabindex="0" role="button" onclick="connNew()">'
      +'<span class="nm">'+esc(t('＋ Новое подключение'))+'</span></div>';}
// Выбор в списке подключений: поля формы подключения — из сохранённого
function connPick(name){CONNSEL=name;const c=connsOf()[name]||{};
  $('conn_name').value=name||'';
  $('ais_provider').value=c.provider||'lmstudio';
  $('ais_url').value=c.base_url||'';
  $('ais_key').value=c.api_key||'';       // сервер отдаёт маску •••…; не тронешь — не изменится
  aiSyncKeyType(c.api_key);
  const hdrs=c.headers||{};
  $('ais_headers').value=(typeof hdrs==='object'&&!Array.isArray(hdrs))
    ?Object.entries(hdrs).map(([k,v])=>k+': '+v).join('\n'):'';
  $('conn_del').style.display='';
  const kw=$('ais_key_warn');
  if(kw){
    if(c.key_env_ok===false){
      kw.textContent=t('переменная окружения {n} не задана',{n:(c.api_key||'').replace(/^env:/,'').trim()});
      kw.style.display='';
    }else{kw.textContent='';kw.style.display='none';}
  }
  aiSetUrlRow();connStatus('');connSecTestClear();connSnap();connListRender();}
function connNew(){CONNSEL=null;
  $('conn_name').value='';$('ais_provider').value='lmstudio';
  $('ais_url').value=((AICFG.presets||{}).lmstudio||{}).base_url||'';
  $('ais_key').value='';aiSyncKeyType('');
  $('ais_headers').value='';
  const kw=$('ais_key_warn');if(kw){kw.textContent='';kw.style.display='none';}
  $('conn_del').style.display='none';
  aiSetUrlRow();connStatus('');connSecTestClear();connSnap();connListRender();}
// Поля формы подключения в том виде, в каком их принимает save_connection
function connBody(){return {provider:$('ais_provider').value,base_url:val('ais_url').trim(),
  api_key:$('ais_key').value,headers_text:val('ais_headers')};}
function connSecForm(){return Object.assign({name:val('conn_name').trim()},connBody());}
function connSnap(){CONNSNAP=JSON.stringify(connSecForm());connSnapDirtyUI();}
function connSecDirty(){return CONNSNAP!=null&&JSON.stringify(connSecForm())!==CONNSNAP;}
function connSnapDirtyUI(){const el=$('conn_dirty');if(!el)return;
  el.textContent=connSecDirty()?t('есть несохранённые правки'):'';}
// Результат «Проверить» у подключения гаснет, как только тронули поля
function connSecTestClear(){const el=$('conn_res');if(el){el.textContent='';el.className='muted';}}
function connSecTestShow(msg,cls){const el=$('conn_res');if(!el)return;el.className=cls||'muted';el.textContent=msg||'';}
async function connSave(){
  const name=val('conn_name').trim();if(!name){connStatus(t('⚠ дай имя подключению'),'err');return;}
  const d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'save_connection',name,old_name:CONNSEL,connection:connBody()})})).json();
  if(d.error){connStatus('⚠ '+errText(d),'err');return;}
  applyAICfg(d);fillProfConn();
  connPick(name);connStatus(t('сохранено'),'ok');}
async function connDelete(){if(!CONNSEL)return;
  if(!await askConfirm(t('Удалить подключение «{n}»?',{n:CONNSEL})))return;
  const d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'delete_connection',name:CONNSEL})})).json();
  if(d.error){connStatus('⚠ '+errText(d),'err');return;}
  applyAICfg(d);fillProfConn();
  const next=Object.keys(connsOf())[0];
  if(next)connPick(next);else connNew();
  connStatus(t('подключение удалено'),'ok');}
function connCancel(){if(CONNSEL)connPick(CONNSEL);else connNew();connStatus(t('правки отменены'));}
// «Проверить» подключения: список моделей по СОХРАНЁННОМУ подключению. Несохранённые
// правки не проверяем — иначе ответ был бы про другие ключ и адрес.
async function connCheck(){
  if(!CONNSEL||connSecDirty()){connSecTestShow(t('сначала сохрани подключение'),'err');return;}
  connSecTestShow(t('проверяю…'),'muted');
  try{const d=await (await fetch('/api/ai_models',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({connection:CONNSEL})})).json();
    if(d.error){connSecTestShow('✗ '+errText(d),'err');return;}
    REASONING_IDS=new Set((d.reasoning_models||[]).map(x=>x.toLowerCase()));
    MODEL_EFFORTS=d.efforts||{};
    MODEL_DEFAULTS=d.default_enabled||{};
    MODEL_CAPS=Object.assign(MODEL_CAPS||{},d.caps||{});
    aiSetHints(d.models);aiSetModelInput();
    connSecTestShow(t('ок, моделей {n}',{n:d.models.length}),'ok');}
  catch(e){connSecTestShow('✗ '+e,'err');}}
// ---- Профиль: подключение из списка + модель ------------------------------------
// Селект подключения в профиле. Текущий выбор сохраняем, если такое подключение ещё есть.
function fillProfConn(){const sel=$('ais_conn');if(!sel)return;
  const cur=sel.value,names=Object.keys(connsOf());
  sel.innerHTML='<option value="">'+esc(t('— выбери подключение —'))+'</option>'
    +names.map(n=>'<option value="'+esc(n)+'">'+esc(n)+'</option>').join('');
  sel.value=names.indexOf(cur)>=0?cur:'';}
function aiSetConnChange(){aiSetHints();aiSetModelInput();}
// Поля профиля для сравнения со снимком (ключ и адрес сюда не входят — они у подключения)
function profFormSnap(){return {name:val('ais_name').trim(),connection:val('ais_conn'),
  model:val('ais_model').trim(),concurrency:val('ais_concurrency').trim()};}
function connDirty(){return CONNPROF_SNAP!=null&&JSON.stringify(profFormSnap())!==CONNPROF_SNAP;}
function connSnapProf(){CONNPROF_SNAP=JSON.stringify(profFormSnap());connDirtyUI();}
function connDirtyUI(){const el=$('connDirty');if(!el)return;
  el.textContent=connDirty()?t('есть несохранённые правки'):'';}
// Результат «Проверить» гаснет, как только тронули поля: он про ту конфигурацию,
// которую проверяли, а не про новую.
function connTestClear(){const el=$('connTestRes');if(el){el.textContent='';el.className='muted';}}
function connTestShow(msg,cls){const el=$('connTestRes');if(!el)return;
  el.className=cls||'muted';el.textContent=msg||'';}
function _bindConnForm(){
  const box=$('connBody');
  if(!box||!box.addEventListener)return;
  const touched=()=>{connTestClear();connDirtyUI();};
  box.addEventListener('input',touched);
  box.addEventListener('change',touched);
  const sec=$('connSec');
  if(sec&&sec.addEventListener){
    const secTouched=()=>{connSecTestClear();connSnapDirtyUI();};
    sec.addEventListener('input',secTouched);
    sec.addEventListener('change',secTouched);
  }
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',_bindConnForm);
else _bindConnForm();
function aiSetCancel(){if(AIEDIT)aiSetPick(AIEDIT);else aiSetNew();
  aiSetStatus(t('правки отменены'));}
function aiSetPick(name){AIEDIT=name;const p=AICFG.profiles[name]||{};
  $('ais_name').value=name||'';
  fillProfConn();
  $('ais_conn').value=p.connection||'';
  $('ais_model').value=p.model||'';
  $('ais_concurrency').value=p.concurrency!=null?p.concurrency:'';
  $('aisDel').style.display='';
  const cl=$('aisClone');if(cl)cl.style.display='';
  const ab=$('aisActive');if(ab)ab.style.display=(name&&AICFG&&name===AICFG.active)?'none':'';
  // Профиль старого формата: ключ и адрес у него свои, подключения нет — выбрать его надо
  aiSetStatus(p.connection?'':t('старый формат — выбери подключение'),p.connection?'':'muted');
  aiSetHints();aiSetModelInput();aiSetList();connListRender();connTestClear();connSnapProf();}
function aiSetNew(){AIEDIT=null;
  $('ais_name').value='';
  fillProfConn();
  $('ais_conn').value=Object.keys(connsOf())[0]||'';
  $('ais_model').value='';
  $('ais_concurrency').value='';
  $('aisDel').style.display='none';
  const cl=$('aisClone');if(cl)cl.style.display='none';
  const ab=$('aisActive');if(ab)ab.style.display='none';
  aiSetHints();aiSetModelInput();aiSetStatus('');aiSetList();connTestClear();connSnapProf();}
function aiSetUrlRow(){
  const row=$('conn_url_row'),p=$('ais_provider');
  if(row)row.style.display=(p&&p.value==='openai')?'':'none';}
function aiSyncKeyType(val){
  const el=$('ais_key');
  if(!el)return;
  el.type=(typeof val==='string'&&val.startsWith('env:'))?'text':'password';
}
function aiClearMaskKeyOnUrlChange(){
  const k=$('ais_key');
  if(k&&(k.value||'').trim().startsWith('•••')){
    k.value='';aiSyncKeyType('');
    const kw=$('ais_key_warn');
    if(kw){kw.textContent=t('Сменился адрес или провайдер — введи ключ заново: сохранённый ключ к новому адресу не подставляется');kw.style.display='';}
  }
}
function aiSetProv(){const pre=(AICFG.presets||{})[$('ais_provider').value]||{};
  $('ais_url').value=pre.base_url||'';    // автозаполнение по провайдеру, поле редактируемое
  aiClearMaskKeyOnUrlChange();
  aiSetUrlRow();
  connSnapDirtyUI();}
function aiSetHints(models){const pre=(AICFG.presets||{})[profProv()]||{};
  let ms=models||pre.models||[];
  // OpenRouter без подтянутого списка: сразу покажем известные reasoning-модели,
  // чтобы юзер видел, какие модели умеют extended thinking, ещё до «Обновить список».
  if(!ms.length && profProv()==='openrouter' && AICFG.reasoning_examples){
    ms=AICFG.reasoning_examples.slice();
  }
  // Рядом с моделью — контекст, потолок вывода и цена: каталог
  // models.dev знает их для каждой модели, показываем их, а не «reasoning».
  $('ais_models').innerHTML=ms.map(m=>{
    const c=MODEL_CAPS[(m||'').toLowerCase()]||{};
    let tail='';
    const ctx=fmtN(c.ctx_limit), out=fmtN(c.out_limit);
    const cost=(c.cost&&c.cost.input!=null)?(' · $'+c.cost.input+'/M'):'';
    if(ctx||out)tail=' · '+t('контекст')+' '+(ctx||'?')+(out?', '+t('вывод')+' '+out:'')+cost;
    return '<option value="'+esc(m)+'"'+(tail?' data-t="'+esc(m+tail)+'"':'')+'>';}).join('');
  // помечаем reasoning-модели прямо в подсказках дата-листа (точный список
  // провайдера ИЛИ фолбэк-подстроки из AICFG.reasoning_models)
  const dl=$('ais_models'); if(dl)for(const o of dl.options){
    const m=o.value;
    const c=MODEL_CAPS[m.toLowerCase()]||{};
    let tag=modelSupportsReasoning(m)?' · reasoning':'';
    if(c.default)tag+=' · '+t('думает по умолч.');
    o.textContent=m+tag+(o.dataset.t?o.dataset.t:'');}
}
function aiSetStatus(msg,cls){const el=$('aisStatus');el.className=cls||'muted';el.textContent=msg||'';}
function aiSetForm(){return {connection:val('ais_conn'),model:val('ais_model').trim(),
  concurrency:val('ais_concurrency').trim()};}
async function aiSetSave(){
  const name=val('ais_name').trim();if(!name){aiSetStatus(t('⚠ дай имя профилю'),'err');return;}
  if(!val('ais_conn')){aiSetStatus(t('⚠ выбери подключение'),'err');return;}
  const d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'save_profile',name,old_name:AIEDIT,profile:aiSetForm()})})).json();
  if(d.error){aiSetStatus('⚠ '+errText(d),'err');return;}
  applyAICfg(d);
  fillAIProfileSelects();aiSetPick(name);aiSetStatus(t('сохранено'),'ok');}
async function aiSetMakeActive(){if(!AIEDIT)return;
  const d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_active',name:AIEDIT})})).json();
  if(d.error){aiSetStatus('⚠ '+errText(d),'err');return;}
  applyAICfg(d);
  fillAIProfileSelects();aiSetPick(AIEDIT);aiSetStatus(t('активный профиль: {n}',{n:AIEDIT}),'ok');}
async function aiSetClone(){if(!AIEDIT)return;
  const baseName=AIEDIT;
  const existing=new Set(Object.keys(AICFG.profiles||{}));
  let newName=baseName+' '+t('копия');
  if(existing.has(newName)){
    let i=2;
    while(existing.has(baseName+' '+t('копия')+' '+i)){
      i++;
    }
    newName=baseName+' '+t('копия')+' '+i;
  }
  const d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'clone_profile',name:baseName,new_name:newName})})).json();
  if(d.error){aiSetStatus('⚠ '+errText(d),'err');return;}
  applyAICfg(d);
  fillAIProfileSelects();aiSetPick(newName);aiSetStatus(t('профиль продублирован'),'ok');}
async function aiSetDelete(){if(!AIEDIT)return;
  if(!await askConfirm(t('Удалить профиль «{n}»?',{n:AIEDIT})))return;
  const d=await (await fetch('/api/ai_config',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'delete_profile',name:AIEDIT})})).json();
  if(d.error){aiSetStatus('⚠ '+errText(d),'err');return;}
  applyAICfg(d);
  fillAIProfileSelects();aiSetPick(d.active);}
// Результат проверки — РЯДОМ с кнопкой (#connTestRes), а не в подвале и не тостом:
// он относится к кнопке, которую нажали, и читается там же. Проверяем профиль по его
// подключению: ключ и адрес — сохранённые у подключения, модель — из формы.
async function aiSetTest(){
  if(!val('ais_conn')){connTestShow(t('⚠ выбери подключение'),'err');return;}
  connTestShow(t('проверяю…'),'muted');
  try{const d=await (await fetch('/api/ai_test',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({name:AIEDIT,connection:val('ais_conn'),model:val('ais_model').trim()})})).json();
    if(d.error)connTestShow('✗ '+errText(d),'err');
    else connTestShow(t('✓ работает · {ms} мс',{ms:d.ms}),'ok');}
  catch(e){connTestShow(t('✗ сервер не ответил: ')+e,'err');}}
// «Обновить список» профиля: модели того подключения, которое выбрано в профиле.
async function aiSetModels(){
  if(!val('ais_conn')){aiSetStatus(t('⚠ выбери подключение'),'err');return;}
  aiSetStatus(t('запрашиваю список моделей…'));
  try{const d=await (await fetch('/api/ai_models',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({connection:val('ais_conn')})})).json();
    if(d.error){aiSetStatus('✗ '+errText(d),'err');return;}
    REASONING_IDS=new Set((d.reasoning_models||[]).map(x=>x.toLowerCase()));
    MODEL_EFFORTS=d.efforts||{};
    MODEL_DEFAULTS=d.default_enabled||{};
    MODEL_CAPS=Object.assign(MODEL_CAPS||{},d.caps||{});
    aiSetHints(d.models);
    aiSetModelInput(); // пересчитать доступность reasoning под уже введённую модель
    fillStepReasoning(); // селекты «Ум» на страницах — под уровни выбранных моделей
    aiSetStatus(t('моделей: {n}',{n:d.models.length})
      +(REASONING_IDS.size?t(' · reasoning: {n}',{n:REASONING_IDS.size}):'')
      +((d.image_models||[]).length?t(' · картинки: {n}',{n:d.image_models.length}):'')
      +t(' — открой подсказки в поле «Модель»'),'ok');}
  catch(e){aiSetStatus('✗ '+e,'err');}}

function _bindAisUrl(){
  const u=$('ais_url');
  if(u)u.addEventListener('input',aiClearMaskKeyOnUrlChange);
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',_bindAisUrl);
else _bindAisUrl();
