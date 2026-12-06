// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 Maxim Si
// окно вставок и база вставок: скан, автоподбор, импорт
//
// Часть интерфейса Reelsi. Файлы static/app/ грузятся ПО ПОРЯДКУ ИМЁН обычными
// <script>-тегами (не модулями): один общий скоуп, как было в едином app.js.
// Порядок важен — объявления функций поднимаются в пределах своего файла.

// ================= inserts modal =================
// заметки бэкенда о вставках (снап тайминга к фразе, сдвиги запретных зон) — в UI-лог
function insLog(d){(d&&d.log||[]).forEach(l=>{const s=fmtLog(l);if(!/^анализ модели/.test(s))uiLog('  '+s);});}
let curIns=-1;
const INS_PARTS=['inserts','subs'];
let INS_ACTIVE_PART='inserts';
function openInsPart(name){
  INS_ACTIVE_PART=name;
  try{localStorage.setItem('reelsi_ins_tab',name);}catch(e){}
  INS_PARTS.forEach(n=>{
    const el=$('inspart_'+n);if(el)el.style.display=(n===name)?'':'none';
  });
  const r=document.querySelector('#insparts input[name=inspart][value="'+name+'"]');
  if(r)r.checked=true;
  segUI();
  if(name==='subs')renderSubTab();
}
function syncSubTabUI(){
  const s=CURSTYLE||{};
  const sw=s.sub_words_per_row||1;
  const sr=s.sub_rows_max||1;
  if($('insp_subwords'))$('insp_subwords').value=sw;
  if($('insp_subrows'))$('insp_subrows').value=sr;
}
let _inspSubPatchTimer = null;
function patchSubStyleSoon(sw, sr){
  if(_inspSubPatchTimer)clearTimeout(_inspSubPatchTimer);
  _inspSubPatchTimer=setTimeout(async ()=>{
    _inspSubPatchTimer=null;
    const c=(curAE>=0&&CLIPS[curAE])?CLIPS[curAE]:null;
    const spkKey=c?clipSpeaker(c):'';
    if(!spkKey){
      uiLog(t('настройки сабов не сохранены в файл: у клипа нет тега спикера'));
      return;
    }
    const spk=(typeof SPEAKERS!=='undefined')?SPEAKERS[spkKey]:null;
    if(!spk||!spk.style){
      uiLog(t('настройки сабов не сохранены в файл: у спикера не задан стиль'));
      return;
    }
    const styleKey=spk.style;
    if(typeof BUILTIN_STYLES!=='undefined'&&BUILTIN_STYLES[styleKey]){
      const sLabel=(typeof STYLES!=='undefined'&&STYLES[styleKey]&&STYLES[styleKey].label)||styleKey;
      uiLog(t('настройки сабов не сохранены в файл: стиль «{s}» встроенный',{s:t(sLabel)}));
      return;
    }
    const patch={sub_words_per_row:sw,sub_rows_max:sr};
    try{
      const res=await fetch('/api/style_patch',{
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({name:styleKey,patch})
      });
      const d=await res.json();
      if(d.error){
        uiLog(t('ошибка сохранения стиля «{n}»: {e}',{n:styleKey,e:(typeof errText==='function'?errText(d):(d.error||''))}));
      }else{
        if(typeof STYLES!=='undefined'&&STYLES[styleKey]){
          Object.assign(STYLES[styleKey],patch);
        }
        if(typeof STYLE_EDIT_ORIG!=='undefined'&&STYLE_EDIT_ORIG&&STYLE_EDITING===styleKey){
          Object.assign(STYLE_EDIT_ORIG,patch);
        }
      }
    }catch(e){
      uiLog(t('ошибка сети при сохранении стиля «{n}»: {e}',{n:styleKey,e:String(e)}));
    }
  },400);
}
function inspSubEdit(){
  if(!CURSTYLE)CURSTYLE=JSON.parse(JSON.stringify(STYLES.base||{}));
  let sw=parseInt(val('insp_subwords'));
  CURSTYLE.sub_words_per_row=isNaN(sw)||sw<1?1:Math.min(6,sw);
  let sr=parseInt(val('insp_subrows'));
  CURSTYLE.sub_rows_max=isNaN(sr)||sr<1?1:sr;
  if(typeof stRefresh==='function'){
    stRefresh('sub_words_per_row');
    stRefresh('sub_rows_max');
  }
  syncSubTabUI();
  if(typeof styleTouched==='function')styleTouched();
  captureAE();
  ipvPlanSoon();
  patchSubStyleSoon(CURSTYLE.sub_words_per_row,CURSTYLE.sub_rows_max);
}
function renderSubTab(){
  syncSubTabUI();
  renderSubRowsList();
}
function renderSubRowsList(){
  const host=$('subrowslist');if(!host)return;
  const subs=(IPV.plan&&IPV.plan.subs)||[];
  if(!subs.length){
    host.innerHTML='<span class="hint">'+t('Субтитры не загружены или ещё рассчитываются.')+'</span>';
    return;
  }
  host.innerHTML='';
  subs.forEach((sub,idx)=>{
    const el=document.createElement('div');
    el.className='subrow-item'+(sub.row?' subrow-r1':'');
    el.dataset.idx=idx;
    el.dataset.s=sub.s;
    el.dataset.e=sub.e;
    el.tabIndex=0;
    el.setAttribute('role','button');
    el.dataset.t=t('Клик — перейти к этой строке');
    el.innerHTML='<span class="subrow-time mono muted">'+fmtT(sub.s)+' – '+fmtT(sub.e)+'</span><span class="subrow-text">'+esc(sub.w)+'</span>';
    el.onclick=()=>subrowGo(sub.s);
    el.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();subrowGo(sub.s);}};
    host.appendChild(el);
  });
  subrowHighlight(ipvNow());
}
// Клик или Enter по строке списка субтитров — явный переход к ней: плейхед на начало строки, а лента
// вставок показывает это место (itlRevealAt, 85-inserts-view.js), если оно вне видимого окна.
function subrowGo(s){ipvSeekTo(s);itlRevealAt(s);}
function subrowHighlight(tm){
  const host=$('subrowslist');if(!host)return;
  const subs=(IPV.plan&&IPV.plan.subs)||[];
  const items=host.querySelectorAll('.subrow-item');
  items.forEach((el,idx)=>{
    const sub=subs[idx];
    if(!sub)return;
    const on=(tm>=sub.s&&tm<=(sub.gend!=null?sub.gend:sub.e));
    el.classList.toggle('active',on);
  });
}
function openInsertsFor(i){if(i==null||i<0||!CLIPS[i]){toast(t('Выбери клип'));return;}
  curIns=i;IPVMODE='clips';
  // typeof — стенды вырезают openInsertsFor без 40-queue.js, где живёт markLastClip (как stateObj в 99-boot.js).
  if(typeof markLastClip==='function')markLastClip(2,i);
  insEnsureUids(CLIPS[i]);insHistReset(CLIPS[i]);   // uid карточек + история правок — в рамках сеанса окна
  if(curAE!==i||AEXML!==CLIPS[i].xml)selectAE(i);
  $('mbInserts').querySelector('.modal').classList.remove('aemode');
  $('mbInsTitle').textContent=t('Вставки');
  $('insres').textContent='';$('insname').textContent=CLIPS[i].name||'';
  renderInsHost();
  let savedTab='inserts';
  try{savedTab=localStorage.getItem('reelsi_ins_tab')||'inserts';}catch(e){}
  openInsPart(savedTab);
  openModal('mbInserts');ipvOpen(CLIPS[i].xml);}
// предпросмотр AE-вкладки: та же модалка, но вставки = INS (шаг 3) + оверлей интро;
// правая колонка карточек прячется (AE-вставки редактируются на странице, блоками на полосе — тоже)
function openAEPreview(){if(curAE<0){toast(t('Выбери клип'));return;}captureAE();
  ensureJobs();                                   // подтянуть вставки, добавленные на шаге 2 ПОСЛЕ выбора клипа
  INS=(CLIPS[curAE].job.ins||[]).map(x=>({...x}));renderIns();
  IPVMODE='ae';curIns=-1;insHistReset(CLIPS[curAE]);   // история правок вставок — своя на клип
  $('mbInserts').querySelector('.modal').classList.add('aemode');
  $('mbInsTitle').textContent=t('Предпросмотр AE — вставки · интро · слова');
  $('insres').textContent='';$('insname').textContent=CLIPS[curAE].name||'';
  openModal('mbInserts');ipvOpen(CLIPS[curAE].xml);
  if(AEWMODE==='style')styleToModal();                 // вкладка осталась с прошлого раза — вернуть блок в модалку
  introAllCount();aewLoadCaption(CLIPS[curAE].xml);aewRender();}

// ===== панель слов в AE-превью: ТЕ ЖЕ данные, что панель шага AE (WORDS/HL/BRK/INTRO) =====
// всё, что меняется здесь, сразу видно в задании сборки (captureAE) и на таймлайне интро.
// Вкладок «Жёлтые / Интро / Правка слов» больше нет (2026-07-30): переключаться между ними
// приходилось на каждое слово, а работа идёт по одному и тому же списку. Теперь один режим
// 'words' и три жеста по чипу: клик — жёлтое, двойной — в интро, Ctrl+клик — правка текста.
let AEWMODE='words';
function aewOn(){return $('mbInserts').classList.contains('on')&&IPVMODE==='ae';}
function aewSetMode(m){AEWMODE=m;
  document.querySelectorAll('#aewmode label').forEach(l=>l.classList.toggle('on',l.querySelector('input').checked));
  if(m==='style'){styleToModal();const p=$('stpanel');if(p&&!p.children.length&&typeof renderStylePanel==='function')renderStylePanel();}else styleHome();
  aewRender();}
// Блок стиля НЕ дублируется в модалке — сам узел #stylebox переезжает туда и обратно.
// Копия ломала бы всё: id перестали бы быть уникальными, onStyleChange/stEdit писали бы
// в невидимую копию, а captureAE читал бы старую.
// Хозяин у блока один — вкладка «Стиль» предпросмотра AE (#aewstyle); styleHome
// возвращает блок на страницу, в слот #styleslot.
function styleToModal(){const box=$('stylebox'),host=$('aewstyle');if(!box||!host)return;
  if(box.parentNode!==host)host.appendChild(box);
  host.style.display='';const aw=$('styleaway');if(aw)aw.style.display='';}
function styleHome(){const box=$('stylebox'),slot=$('styleslot');if(!box||!slot)return;
  if(box.parentNode!==slot)slot.insertBefore(box,slot.firstChild);
  const host=$('aewstyle');if(host)host.style.display='none';
  const aw=$('styleaway');if(aw)aw.style.display='none';
  rotoMaskHide();}   // маска рото не должна висеть после ухода со вкладки «Стиль»
function aewSync(){renderIntro();captureAE();aewRender();}   // изменение → джоб + таймлайн + панель
// ---- подпись о ролике в панели AE ----
function aewUpdateCaptionUI(){
  const box=$('aewcaption');if(!box)return;
  const on=!!(AEWMODE==='words'&&IPV.plan&&IPV.plan.caption);
  box.style.display=on?'':'none';
  // Кнопка «Рассчитать рото и трекинг» живёт на той же вкладке, что подпись. Показ
  // снимается/ставится по стилю клипа: после смены галки план перезапрашивается, а
  // кэш масок добирает ipvPlanFetch (static/app/87-roto-preview.js) — второго запроса
  // за кэшем здесь нет, иначе вышел бы цикл «план -> кэш -> план».
  if(typeof ipvCalcUI==='function')ipvCalcUI(IPVCALC_UP);
}
async function aewLoadCaption(xml){
  const box=$('aewcaption');if(!box)return;
  const inp=$('aewcaption_text');if(inp)inp.value='';
  const res=$('aewcaptionres');if(res)res.textContent='';
  aewUpdateCaptionUI();
  if(!xml)return;
  try{
    const d=await (await fetch('/api/caption',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({xml})})).json();
    if(d.ok&&inp)inp.value=d.text||'';
    aewUpdateCaptionUI();
  }catch(e){}
}
async function aewSaveCaption(){
  const xml=IPV.xml;if(!xml)return;
  const inp=$('aewcaption_text');const text=inp?(inp.value||'').trim():'';
  const btn=$('aewcaptionsave');if(btn)btn.disabled=true;
  const res=$('aewcaptionres');
  if(res){res.className='muted';res.textContent=t('сохраняю…');}
  try{
    const d=await (await fetch('/api/caption',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({xml,text})})).json();
    if(d.error){if(res){res.className='err';res.textContent='⚠ '+errText(d);}return;}
    if(res){res.className='ok';res.textContent=t('сохранено');}
    if(typeof ipvPlanSoon==='function')ipvPlanSoon();
  }catch(e){
    if(res){res.className='err';res.textContent='⚠ '+e;}
  }finally{
    if(btn)btn.disabled=false;
  }
}
function aewRender(){if(!aewOn())return;if(typeof applyStyleHlColor==='function')applyStyleHlColor();const host=$('aewwords');if(!host)return;host.innerHTML='';
  const words=(AEWMODE==='words');
  host.style.display=words?'':'none';
  $('aewintro').style.display=words?'':'none';
  {const bar=$('aewintrobar');if(bar)bar.style.display=words?'':'none';}
  aewUpdateCaptionUI();
  if(!words)return;
  if(!WORDS.length){host.innerHTML='<span class="hint">'+t('Слова не загружены — в XML нет субтитров или ещё грузятся.')+'</span>';
    aewRenderIntro();return;}
  // слова, уже ушедшие в интро, живут в списке групп выше — в общем списке их не дублируем
  const cons=introConsumed();
  const shown=WORDS.filter(o=>!cons.has(o.i));
  const cfg={
    words:WORDS,
    hl:HL,
    brk:BRK,
    cnt:CNT,
    jns:JNS,
    syncBreak:()=>aewSyncLight(),
    syncCount:(wi,ev)=>aewToggleCount(wi,ev),
    tip:(o)=>t('{s}с · двойной клик — в интро · Ctrl+клик — правка текста',{s:o.start}),
    chipClick:(o,wi,c,e)=>aewChip(o,wi,c,e),
    chipKeydown:(o,wi,c,e)=>{
      if(e.ctrlKey||e.metaKey)aewEditChip(o,wi,c);
      else if(e.shiftKey)aewToggleAccent(wi);
      else aewChip(o,wi,c,null);
    }
  };
  shown.forEach((o,k)=>{const prev=shown[k-1];
    if(prev)host.appendChild(wordBreakEl(cfg,prev,o));
    host.appendChild(wordChipEl(cfg,o,k));});
  // двойной клик = слово в интро. Делегируем на host: чип может быть заменён инпутом правки.
  host.ondblclick=(e)=>{const ch=e.target.closest&&e.target.closest('.chip');if(!ch)return;
    if(e.ctrlKey||e.metaKey)return;                   // Ctrl — правка, её сделал уже первый клик
    const wi=+ch.dataset.wi;const o=WORDS[wi];if(!o)return;
    e.preventDefault();aewUndoClicks(o);aewToggleAccent(wi);};
  aewPaint();aewRenderIntro();}
function aewToggleCount(wi,ev){
  if(ev){ev.stopPropagation();ev.preventDefault();}
  const o=WORDS[wi];if(!o)return;
  if(CNT.has(o.i))CNT.delete(o.i);
  else CNT.add(o.i);
  aewSyncLight();
}
// Жёлтое/разрыв — это ТОЛЬКО классы на уже existing узлах. Пересобирать список нельзя:
// Chrome выдаёт dblclick, лишь когда оба клика пришлись на ОДИН И ТОТ ЖЕ узел, а полная
// перерисовка на первом клике заменяет чип — и «двойной клик = в интро» не срабатывал
// вообще (2026-07-30, пойман настоящими кликами: dblclick не приходил ни разу).
function aewPaint(){const host=$('aewwords');wordsPaint(host,{words:WORDS,hl:HL,brk:BRK,cnt:CNT,jns:JNS});}
function aewSyncLight(){renderIntro();captureAE();aewPaint();}   // жёлтое/разрыв: джоб + таймлайн, список НЕ трогаем
// Жёлтый ставится СРАЗУ по первому клику (это самое частое действие, откладывать его на 220мс
// ради двойного — заметная задержка). Пара кликов двойного щёлкает жёлтым туда-обратно, и перед
// уходом слова в интро состояние возвращается ровно к тому, что было до первого клика.
let AEWDBL=null,AEWDBLT=null;
function aewMark(o){
  if(!AEWDBL||AEWDBL.i!==o.i)AEWDBL={i:o.i,hl:HL.has(o.i),brk:BRK.has(o.i),jns:JNS.has(o.i)};
  if(AEWDBLT)clearTimeout(AEWDBLT);
  AEWDBLT=setTimeout(()=>{AEWDBL=null;AEWDBLT=null;},450);}
function aewUndoClicks(o){
  if(!AEWDBL||AEWDBL.i!==o.i)return;
  AEWDBL.hl?HL.add(o.i):HL.delete(o.i);
  AEWDBL.brk?BRK.add(o.i):BRK.delete(o.i);
  AEWDBL.jns?JNS.add(o.i):JNS.delete(o.i);
  AEWDBL=null;if(AEWDBLT){clearTimeout(AEWDBLT);AEWDBLT=null;}}
function aewChip(o,wi,el,ev){
  if(ev&&(ev.ctrlKey||ev.metaKey)){ev.preventDefault();aewEditChip(o,wi,el);return;}
  // прицел «начать группу со слова» из строки интро — он взведён явно, жёлтый тут ни при чём
  if(INTRO_PICK>=0&&INTRO[INTRO_PICK]){INTRO[INTRO_PICK].from=wi;INTRO_PICK=-1;aewSync();return;}
  aewMark(o);
  if(HL.has(o.i)){HL.delete(o.i);BRK.delete(o.i);JNS.delete(o.i);}else HL.add(o.i);   // hl: как на вкладке AE
  aewSyncLight();}
// Двойной клик по слову ставит/снимает жёлтый акцент интро прямо с него — не надо ни выбирать
// слово, ни переключать вкладку. «Жёлтый» здесь — это color самой строки-акцента (не HL-набор субтитров):
// слово, ушедшее в интро, из жёлтых субтитров всё равно вычищается (hlDropIntro).
function aewToggleAccent(wi){
  const at=INTRO.findIndex(r=>r.from===wi&&(r.count|0)===1&&r.break);
  if(at>=0)INTRO.splice(at,1);                                    // повтор → снять акцент
  // Белый, а не жёлтый: двойной клик ставил жёлтый ВСЕГДА, и вся ручная добивка акцентов
  // выходила жёлтой (в наборе C1387-C1395 — 75% против 42% у ИИ). Жёлтый теперь ставится
  // осознанно — галкой «жёлтый» в строке группы.
  else INTRO.push({count:1,color:'white',break:true,from:wi});    // акцент с середины ролика
  INTRO_PICK=-1;AEW_TOEND=true;aewSync();}
function aewEditChip(o,wi,el){if(el.tagName==='INPUT')return;
  if(!el.isConnected)el=$('aewwords').querySelector('.chip[data-wi="'+wi+'"]');   // список успели перерисовать
  if(!el)return;
  const inp=document.createElement('input');inp.type='text';inp.value=o.w;
  inp.style.cssText='width:'+Math.max(60,o.w.length*11+20)+'px;font-size:13px';
  let done=false;                                  // Esc/сохранение уже закрыли — blur не должен сохранять второй раз
  const commit=()=>{if(done)return;done=true;aewSaveWord(o,inp.value);};
  inp.onkeydown=(e)=>{e.stopPropagation();
    if(e.key==='Enter'){commit();}
    else if(e.key==='Escape'){done=true;aewRender();}};
  inp.onblur=commit;                               // клик мимо = закрыть и сохранить
  inp.onclick=(e)=>e.stopPropagation();
  el.replaceWith(inp);inp.focus();inp.select();}
function aewAddLine(){INTRO.push({count:1,color:'white'});AEW_TOEND=true;aewSync();}
let AEW_TOEND=false;   // к низу списка крутим только когда строку реально добавили в конец
function aewRenderIntro(){const host=$('aewintro');if(!host)return;
  const old=$('aewintrolist'),keep=old?old.scrollTop:0;   // не дёргать список при правке в середине
  // кнопки СВЕРХУ (вне прокрутки), группы — компактным скролл-списком: не крутить весь экран
  host.innerHTML='<div class="row" style="gap:8px;margin-bottom:6px">'
    +(INTRO.length?'':'<button class="sm" onclick="aewAddLine()">'+ico('plus')+t(' первая строка')+'</button>')
    +'<span class="muted grow" style="font-size:11px;align-self:center" id="aewintrocnt"></span></div>'
    +'<div id="aewintrolist" class="aewintrolist"></div>';
  const list=$('aewintrolist');let total=0,gi=0;
  const cfg={arr:'INTRO',rows:INTRO,sync:'aewSync()',words:WORDS,
    pick:INTRO_PICK,clearPick:'INTRO_PICK=-1',add:'aewAddLineIn',grow:'aewGrowLeft',
    arm:i=>'INTRO_PICK=(INTRO_PICK==='+i+')?-1:'+i+';aewRender()',
    edit:'aewEditIntroWord'};
  introWalk((r,i,idxs)=>{total+=idxs.length;if(introIsHead(INTRO,i))gi++;
    list.insertAdjacentHTML('beforeend',introRowHtml(cfg,r,i,idxs,gi));});
  $('aewintrocnt').textContent=INTRO.length?t('{n} групп · {m} слов',{n:INTRO.length,m:total}):t('групп нет — добавь строку или акцент');
  if(AEW_TOEND){list.scrollTop=list.scrollHeight;AEW_TOEND=false;}   // новая группа в конце — показать её
  else list.scrollTop=keep;
  INTROPLAY=-2;if(IPV.vids.length)ipvIntro(ipvNow());}   // вернуть подсветку текущей группы
function aewHighlight(tm){if(!aewOn()||!WORDS.length)return;   // подсветка текущего слова по плейхеду
  let k=-1;for(let i=0;i<WORDS.length;i++){const s=WORDS[i].start,ns=(i+1<WORDS.length?WORDS[i+1].start:1e9);
    if(tm>=s&&tm<ns){k=i;break;}}
  const chips=$('aewwords').querySelectorAll('.chip');
  chips.forEach(ch=>ch.classList.toggle('cur',+ch.dataset.wi===k));}
function syncClipLists(){renderClips2();renderClips3();}   // теги «вставок X из Y» в списках — сразу, без F5
function insAdd(type){if(curIns<0)return;const c=CLIPS[curIns];if(!c.inserts)c.inserts=[];
  const vid=type==='video';
  // at, а не t: имя t занято функцией перевода, а тост ниже её зовёт (см. ipvUI/ipvOverlay)
  const at=Math.round(Math.max(0,ipvNow())*10)/10;   // на месте плейхеда предпросмотра
  c.inserts.push({type:vid?'video':'photo',start_sec:at,duration_sec:vid?3:2,query:'',prompt:'',mosaic:false,plate:false,media:''});
  c.inserts.sort((a,b)=>(a.start_sec||0)-(b.start_sec||0));
  renderInsHost();syncClipLists();saveState();
  if(IPV.vids.length&&!IPV.playing)ipvSeekTo(at+0.01);   // показать заглушку сразу (без сдвига t>=start даёт флоат-промах)
  toast((vid?t('Видео'):t('Фото'))+t('-вставка на ')+fmtIns(at)+t(' — выбери файл'));}
// Смена типа вставки — это смена ТОГО, ЧТО искать: и сток, и база берут тип из запроса.
// Прежняя версия меняла только x.type, а stockOpts/libOpts оставались от старого типа и
// висели на карточке навсегда — владелец и просил «чтобы они перенаходили результаты».
// Автоподобранный файл был под прежний тип и под новый не годится — убираем его; файл,
// выбранный руками или сгенерированный (за него плачено), не трогаем.
async function insToggleType(i){const c=CLIPS[curIns];if(!c||!c.inserts)return;const x=c.inserts[i];if(!x)return;
  // _typeBusy — гвардия двойного клика на время переискивания. Флаг живой, на вставке,
  // в состояние НЕ уезжает (stateObj его вычищает, как genBusy): залипший пережил бы F5 и
  // навсегда глотал бы клики по бейджу — та же ловушка, что с genBusy (2026-08-10).
  if(x._typeBusy)return;x._typeBusy=true;
  try{
  const stockWas=!!x.stockShown,libWas=!!x.libShown;
  x.type=(x.type==='video')?'photo':'video';
  x.stockOpts=null;x.libOpts=null;x.stockShown=false;x.libShown=false;   // старые варианты — про прежний тип
  if(x.libAuto&&x.media&&insKind(x.media)!==x.type){x.media='';x.libAuto=false;}   // автофайл — под прежний тип
  renderInsHost();   // бейдж и карточка — сразу, до сетевых запросов: клик не выглядит «зависшим»
  const spkKey=clipSpeaker(c)||undefined;
  if(stockWas)await insStockFor(i);          // открытые панели переискиваем и оставляем открытыми
  if(libWas)await insLibFor(i);
  const auto=illCfg().auto!==false;          // автоподбор для пустой вставки — как при правке запроса
  if(auto&&(x.query||'').trim()&&!x.media)await insLibFill([x],spkKey,c);
  renderInsHost();syncClipLists();saveState();
  }finally{delete x._typeBusy;}}
// удаление карточки ЦЕЛИКОМ: ИИ-предложение (есть query) запоминаем в ins_rejected —
// повторная разметка/«заново» передаст это модели («юзер удалил — не предлагай похожее»).
// В базу вставок при этом НЕ лезем: «эта вставка тут не нужна» — не то же самое, что
// «эта картинка не подходит под запрос» (см. insClearMedia).
function insDel(i){const c=CLIPS[curIns];if(!c||!c.inserts)return;const x=c.inserts[i];
  if(x&&(x.query||'').trim())
    c.ins_rejected=((c.ins_rejected||[]).concat([{type:x.type,start_sec:x.start_sec,query:x.query||''}])).slice(-30);
  c.inserts.splice(i,1);renderInsHost();syncClipLists();saveState();}
// ---- история правок вставок: многошаговая отмена и повтор ЛЮБОЙ правки ----
// Одна дверь на всё: снимок состояния вставок клипа {inserts, ins_rejected, insTarget,
// job_ins}. Пишет в историю ровно одна функция — insHistTouch: сравнивает сериализованный
// текущий снимок с последним записанным, и её зовёт saveState (99-boot.js). Перечислять
// двери (удаление, выбор файла, тайминг, драг, маска, масштаб, стиль, отбраковка) не надо:
// любая правка доходит до saveState — и попадает в историю. Стек на клип (по xml): открыт
// один клип, а смена клипа в окне историю сбрасывает (insHistReset).
const INS_HIST={},INS_HIST_MAX=100;
let INS_HIST_APPLY=false;   // идёт применение снимка: saveState в историю не пишет
// Стек на клип (ключ — xml) в общей механике histStack (00-core.js). Клип в замыкании берётся
// из h.clip: его ставит каждый вызов, так что после пересборки списка клипов стек не смотрит в старый объект.
function insHistFor(c){
  let h=INS_HIST[c.xml];
  if(!h){
    h=INS_HIST[c.xml]=histStack({max:INS_HIST_MAX,
      snapshot:()=>JSON.stringify(insHistState(h.clip)),
      apply:s=>insHistApply(h.clip,JSON.parse(s)),
      onUi:insUndoUI});
  }
  h.clip=c;
  return h;}
// genBusy/_typeBusy — мгновенные флаги (их не пишет и stateObj): в снимке они дали бы
// «шаг истории» на каждое мерцание кнопки и залипшую «…» после отката.
function insHistState(c){return {
  inserts:(c.inserts||[]).map(x=>{const xx={...x};delete xx.genBusy;delete xx._typeBusy;return xx;}),
  ins_rejected:c.ins_rejected===undefined?null:c.ins_rejected,
  insTarget:c.insTarget===undefined?null:c.insTarget,
  job_ins:(c.job&&c.job.ins)||[]};}
// Клип, чьи вставки сейчас правят: открыто окно вставок шага 2 (curIns) или превью
// шага 3 (curAE + открытое превью). Другое окно/шаг — истории не касается.
function insHistClip(){
  if(INS_HIST_APPLY)return null;
  const mb=(typeof $==='function')?$('mbInserts'):null;
  if(!mb||!mb.classList||!mb.classList.contains('on'))return null;
  if(IPVMODE==='ae')return (curAE>=0&&CLIPS[curAE])?CLIPS[curAE]:null;
  return (curIns>=0&&CLIPS[curIns])?CLIPS[curIns]:null;}
function insHistTouch(c){
  if(INS_HIST_APPLY)return;
  c=c||insHistClip();
  if(!c||!c.xml)return;
  insHistFor(c).touch();}
// Сброс истории при открытии окна/смене клипа: база — то, что было на экране.
function insHistReset(c){
  if(!c||!c.xml)return;
  insHistFor(c).reset();}
function insUndoUI(){
  const c=insHistClip();
  const h=(c&&c.xml)?insHistFor(c):null;
  const b=$('insUndoBtn');if(b)b.disabled=!(h&&h.canUndo());
  const rb=$('insRedoBtn');if(rb)rb.disabled=!(h&&h.canRedo());}
// Применение снимка: вернуть поля клипу, перерисовать тем же путём, что правку
// (ipvAfterEdit), и сохранить БЕЗ записи в историю — иначе откат сам стал бы шагом.
function insHistApply(c,state){
  if(!c||!state)return;
  c.inserts=JSON.parse(JSON.stringify(state.inserts||[]));
  if(state.ins_rejected==null)delete c.ins_rejected;else c.ins_rejected=JSON.parse(JSON.stringify(state.ins_rejected));
  if(state.insTarget==null)delete c.insTarget;else c.insTarget=state.insTarget;
  if(c.job)c.job.ins=JSON.parse(JSON.stringify(state.job_ins||[]));
  insEnsureUids(c);
  // Открытая панель шага 3 рисует INS — вернуть её из восстановленного задания, иначе на
  // экране останется отменённый список (renderIns читает глобальный INS, а не задание).
  if(IPVMODE==='ae'&&curAE>=0&&CLIPS[curAE]===c&&typeof INS!=='undefined')
    INS=((c.job&&c.job.ins)||[]).map(x=>({...x}));
  INS_HIST_APPLY=true;
  try{ipvAfterEdit();}finally{INS_HIST_APPLY=false;}}
// Шаг стека делает histStack: текущий снимок уходит в противоположный стек, apply → insHistApply
// (с флагом INS_HIST_APPLY внутри), кнопки обновляет insUndoUI.
function insUndo(){
  const c=insHistClip();if(!c||!c.xml)return;
  if(insHistFor(c).undo())uiLog(t('вставки: правка отменена'));}
function insRedo(){
  const c=insHistClip();if(!c||!c.xml)return;
  if(insHistFor(c).redo())uiLog(t('вставки: правка повторена'));}
// Две кнопки генерации — по одной на личную приписку из профиля спикера («1» и «2»).
// У фото и видео конфиги разные, но смысл одинаков: цифра — не декор, а выбор слота;
// сама приписка видна в тултипе и финальный промпт собирает сервер.
function insGenBtns(i,x){
  const c=(curIns>=0&&CLIPS[curIns])?CLIPS[curIns]:null;
  const spkKey=clipSpeaker(c);
  const video=x.type==='video',ips=video?videoPrompts(spkKey):imgPrompts(spkKey);
  // у вставки с галкой «на подложке» кнопки 1/2 шлют слоты pa/pb: в тултипе
  // должна быть видна ТА приписка, которая реально уйдёт в генерацию
  const keys=(!video&&x.plate)?['pa','pb']:['a','b'];
  const action=video?'insGenVideo':'insGenOne',kind=video?t('видео'):t('картинку');
  return keys.map((s,n)=>{
    const ex=(ips[s].extra||'').trim();
    return '<button class="sm" onclick="'+action+'('+i+',\''+s+'\')"'
      +' aria-label="'+t('Сгенерить {kind} промптом {n}',{kind:kind,n:n+1})+'"'
      +' data-t="'+t('Сгенерить {kind} по запросу промптом {n}.',{kind:kind,n:n+1})
      +t(' Приписка: ')+(ex?esc(ex):t('нет — генерим предмет как есть'))+'"'
      +(x.genBusy?' disabled':'')+'>'
      +(x.genBusy?'…':(ico('ai','gold')+'<span class="mono">'+(n+1)+'</span>'))+'</button>';}).join('');}
function renderInsHost(){const host=$('insHost');if(!host)return;host.innerHTML='';
  const gb=$('insGenBtn');
  if(gb){
    // Счёт — по той же выборке, что insGenBatch (ask=true): фото-карточки без файла
    // с запросом. Ноль — генерить нечего: кнопка гаснет, а не молчит на клик.
    const need=(curIns>=0&&CLIPS[curIns]?(CLIPS[curIns].inserts||[]):[])
      .filter(x=>x.type!=='video'&&!x.media&&(x.query||'').trim()).length;
    // Иконка к этому моменту уже <svg> (boot заменил data-ic по outerHTML) — правим
    // только текстовый узел счёта; innerHTML кнопки трогать нельзя, иначе иконка исчезла бы.
    const cnt=$('insGenCnt');
    if(cnt)cnt.textContent=need?String(need):'';
    // Число — и в подсказке: слово с кнопки ушло (остались иконка генерации и счёт), и без
    // него «сгенерировать недостающие» не сказало бы, о скольких карточках речь. data-t
    // читает #tipbox в момент наведения, поэтому пересчёт на каждом рендере обязателен.
    gb.dataset.t=t('Сгенерировать картинки для карточек без файла ({n})',{n:need});
    gb.disabled=!need;
    gb.style.display=imgGenOn()?'':'none';
  }
  if(curIns<0)return;
  const arr=CLIPS[curIns].inserts||[];
  if(!arr.length){host.innerHTML='<div class="empty">'+t('Вставок нет — добавь фото или видео вручную.')+'</div>';ipvMarks();ipvRefresh();return;}
  arr.forEach((x,i)=>{const vid=x.type==='video';const card=document.createElement('div');
    const fname=(x.media||'').replace(/^.*[\\\/]/,'');
    insScrubInit(x);                                  // скрабберы тянут значение объекта
    // зелёная полоска — только у файла, выбранного ОСОЗНАННО: автоподбор из базы и
    // генерация её не получают (у них свои теги «авто»/«ген»), иначе «зелёное = проверено»
    // теряет смысл — весь список загорался сам собой сразу после разметки
    const picked=fname&&!x.libAuto&&!x.genAuto;
    // общая карточка с кусками подкаста (.edcard): фон, рамка, поля; выбор — .playing (.sel по смыслу)
    card.className='edcard inscard '+(vid?'tvideo':'tphoto')+(picked?' chosen':'');
    card.innerHTML='<div class="top">'
      // в узкой карточке (.inslbl) остаётся значок типа; название типа — в aria-label и подсказке.
      // Длительность — в подсказке времени: в узком окне на строке её не видно (замер: не влезала).
      +'<span class="badge '+(vid?'video':'photo')+'" style="cursor:pointer" tabindex="0" role="button" aria-label="'+(vid?t('ВИДЕО'):t('ФОТО'))+'. '+t('Переключить фото/видео')+'" data-t="'+(vid?t('ВИДЕО'):t('ФОТО'))+'. '+t('Клик — переключить фото/видео')+'" onclick="insToggleType('+i+')">'+ico(vid?'film':'img','gold')+'<span class="inslbl">'+(vid?t('ВИДЕО'):t('ФОТО'))+'</span></span>'
      +'<span class="mono muted insTime" data-t="'+t('Длительность: {n} с',{n:Math.round((x.duration_sec||2)*10)/10})+'">'+fmtIns(x.start_sec)+'<span class="inslbl"> ('+(Math.round((x.duration_sec||2)*10)/10)+t('с')+')</span></span>'
      +scrubXY('CLIPS[curIns].inserts['+i+']',x.x,x.y,'ipvRefresh()','saveState();insMemoSave(CLIPS[curIns].inserts['+i+'])')
      +scrubScale('CLIPS[curIns].inserts['+i+']',x.sc,'ipvRefresh()','saveState();insMemoSave(CLIPS[curIns].inserts['+i+'])')                // крупность (и от неё — анимация)
      +(vid?scrubSin('CLIPS[curIns].inserts['+i+']',x.sin,'ipvRefresh()','saveState()')            // у видео — откуда играть файл
           :((CURSTYLE&&(CURSTYLE.insert_fx||'card')==='card')                                                // у фото — форма маски, но только при «card» (дефолт как в сборке)
             ?scrubMask('CLIPS[curIns].inserts['+i+']',x.mw,x.mh,'ipvRefresh()','saveState();insMemoSave(CLIPS[curIns].inserts['+i+'])'):''))      +'<label class="chk" style="display:flex;gap:6px;align-items:center;margin:0" data-t="'+t('mosaic')+'"><input type="checkbox" aria-label="'+t('mosaic')+'" '+(x.mosaic?'checked':'')+' onchange="CLIPS[curIns].inserts['+i+'].mosaic=this.checked;this.blur();saveState();ipvRefresh()"><span class="chklbl"> '+t('mosaic')+'</span></label>'
      // галка «на подложке» — рядом с mosaic, тот же путь сохранения: вставка
      // едет на картинке-подложке из стиля, фон с фото снимается, промпт — свой (pa/pb)
      +'<label class="chk" style="display:flex;gap:6px;align-items:center;margin:0" data-t="'+t('вставка встаёт на картинку-подложку из стиля («Подложка (файл)»), фон с фото снимается, а промпт генерации берётся из «Подложка: приписка к промпту 1/2» профиля спикера')+'"><input type="checkbox" aria-label="'+t('на подложке')+'" '+(x.plate?'checked':'')+' onchange="CLIPS[curIns].inserts['+i+'].plate=this.checked;this.blur();saveState();ipvRefresh()"><span class="chklbl"> '+t('на подложке')+'</span></label>'
      // корзина — абсолютно в правом верхнем углу карточки (.insdel), под неё в .top оставлено поле:
      // в узком окне вёрстка переносила её на вторую строку и растягивала карточку
      +'<button class="icon insdel" aria-label="'+t('Удалить вставку')+'" data-t="'+t('Удалить вставку целиком')+'" onclick="insDel('+i+')">'+ico('trash')+'</button></div>'
      +'<div style="display:flex;gap:8px;align-items:center"><input class="qedit" data-noi18n value="'+esc(x.query||'')+'" placeholder="'+t('что искать в базе / генерить — по-английски, 2–4 слова')+'"'
      +' aria-label="'+t('Описание вставки')+'" data-t="'+t('Описание для подбора и генерации')+'"'
      +' onchange="insQuery('+i+',this.value)" onkeydown="if(event.key===\'Enter\')this.blur()"></div>'
      +(x.prompt?'<div class="muted" data-noi18n style="margin-top:4px;font-size:12px">'+esc(x.prompt)+'</div>':'')
      // текстовые кнопки ряда в узкой карточке становятся значками (.insbtn: иконка + подпись
      // в .inslbl); подпись остаётся в aria-label и data-t, порог — в CSS (@container у .inscard)
      +'<div class="insrow"><button class="sm insbtn" onclick="insPick('+i+')" aria-label="'+t('Выбрать файл…')+'" data-t="'+t('Выбрать файл…')+'">'+ico('folder')+'<span class="inslbl">'+t('Выбрать файл…')+'</span></button>'
      +'<button class="sm" onclick="insLibFor('+i+')" aria-label="'+t('Варианты из базы вставок')+'" data-t="'+t('Варианты из базы вставок')+'">'+ico('book')+'</button>'
      +'<button class="sm insbtn" onclick="insStockFor('+i+')" aria-label="'+t('Сток')+'" data-t="'+t('Сток')+'. '+t('Кадры со стоков Pexels/Pixabay по запросу карточки')+'">'+ico('stock')+'<span class="inslbl">'+t('Сток')+'</span></button>'
      +((vid?vidGenOn():imgGenOn())?insGenBtns(i,x):'')
      +(!vid&&fname?'<button class="sm insbtn'+(x.nobg?' key':'')+'" aria-pressed="'+(x.nobg?'true':'false')+'" onclick="insRembg('+i+')" aria-label="'+t('Фон долой')+'" data-t="'+t('Фон долой')+'. '+t('Снять фон у этой картинки (запоминается к картинке)')+'">'+ico('bgdel')+'<span class="inslbl">'+t('Фон долой')+'</span></button>':'')
      +'<button class="sm insbtn" onclick="insCopy('+i+')" aria-label="'+t('Копировать')+'" data-t="'+t('Копировать')+'. '+t('Скопировать поисковый запрос')+'">'+ico('copy')+'<span class="inslbl">'+t('Копировать')+'</span></button>'
      // имя файла — отдельный элемент: одна строка с «…», полное имя в title; галочка и
      // крестик «убрать» сидят в той же обёртке, чтобы не переноситься отдельно от имени
      +'<span class="insfile '+(fname?'ok':'muted')+'"'
        +(!fname&&x.noAuto?' data-t="'+t('Файл убрали крестиком — автоподбор и автогенерация сюда больше не лезут. Поставь файл сам: варианты из базы, «Выбрать файл…» или генерация.')+'"':'')
        +'>'+(fname
          ?(ico('check')+'<span class="insfname" data-noi18n title="'+esc(fname)+'">'+esc(fname)+'</span>'
            +'<span class="del" tabindex="0" role="button" aria-label="'+t('Убрать файл')+'" onclick="insClearMedia('+i+')" data-t="'+t('Убрать файл (вставка останется)')+'">'+ico('x')+'</span>')
          :t('файл не выбран'))+'</span>'
      +(x.libAuto?'<span class="tag on" data-t="'+t('Файл подобран из базы автоматически — проверь, замени или выбери файл вручную')+'">'+ico('book')+t('авто')+'</span>':'')
      +(x.genAuto?'<span class="tag on" data-t="'+t(vid?'Ролик сгенерирован ИИ и будет перенесён в базу при сборке':'Картинка сгенерирована ИИ (Nano Banana) и добавлена в базу вставок')+'">'+ico('ai')+t('ген')+'</span>':'')+'</div>'
      +(x.libShown?insLibRow(x,i):'')
      +(x.stockShown?insStockRow(x,i):'');
    host.appendChild(card);});
  ipvMarks();ipvRefresh();}
function insLibRow(x,i){const opts=x.libOpts||[];
  return '<div class="librow">'+opts.map((o,j)=>{
    const img=isPhotoPath(o.path);
    const cur=(x.media===o.path);
    return '<div class="libopt'+(cur?' cur':'')+'" tabindex="0" role="button" onclick="insLibPick('+i+','+j+')" title="'+esc(o.path)+' · score '+o.score+'">'
      +(img?('<img loading="lazy" src="/api/media?path='+encodeURIComponent(o.path)+'">')
           :('<span class="vph">'+ico('film','gold')+'</span>'))
      +'<span class="nm" data-noi18n>'+esc(o.name)+'</span><span class="sc">'+Math.round(o.score*100)+'%'+(o.used?' · '+o.used+'×':'')+'</span></div>';
  }).join('')+'</div>';}
function insCopy(i){const q=CLIPS[curIns].inserts[i].query||'';navigator.clipboard.writeText(q).then(()=>{$('insres').className='ok';$('insres').textContent=t('скопировано');});}
// тип вставки ВСЕГДА по расширению файла: он решает в AE всё (фото = стоп-кадр с
// наездом, видео = футаж с переходом и whoosh), а файл может приехать любой — руками
// через «Выбрать файл…» или из вкладки AE. Список расширений — как IMG_EXT в insertlib.py.
function insKind(p){p=(p||'').trim();if(!p)return '';
  return isPhotoPath(p)?'photo':'video';}
// какой тип у базы ЗАПРАШИВАТЬ в АВТОподборе: пожелание, а не требование (в match_many
// это +0.05 к score) — заметно более подходящее видео пусть едет вместо фото. Тип может
// отсутствовать в старых сохранённых состояниях — тогда считаем фото (как в insGenBatch).
// Ручная выдача 📚 тип тоже передаёт (с 2026-10-02): раньше он не слал его вовсе, и при
// переключении фото↔видео варианты оставались от прежнего типа. Приоритет у типа мягкий,
// так что «смотрю глазами» не пострадало — просто нужный тип идёт первым.
function insWant(x){return (x&&x.type==='video')?'video':'photo';}
// ДВЕРЬ привязки файла к вставке: сюда ходит КАЖДОЕ место, где путь картинки попадает в
// x.media (выбор файлом, 📚, автоподбор, сток, генерация, шаг 3). Память картинки живёт за
// файлом в базе (insertlib.remember_look): маска, масштаб, точка покоя и «без фона» едут
// вместе с ним. Здесь — только применение; что запоминать, решает insMemoSave.
//   c    — клип ВСТАВКИ: от его спикера берётся «без фона» по умолчанию (ins_nobg);
//   memo — поля памяти, если место их уже принесло (ответ базы); иначе спросим сами.
function insSetMedia(x,p,c,memo){x.media=p||'';
  // Файл выбран — ряды выбора («База» 📚 и «Стоки») больше не нужны. Через эту дверь идут все
  // способы выбора (файлом, база, сток, автоподбор, генерация), поэтому закрываем её тут, а не
  // в каждом способе: иначе закрывался бы только ряд того способа, которым выбрали.
  x.libShown=false;x.stockShown=false;
  const k=insKind(p);if(k)x.type=k;
  if(p)x.noAuto=false;           // файл снова есть — запрет на автоподбор больше не нужен
  if(k!=='photo')return;         // видео: память картинки не трогаем, путь как раньше
  if(memo)insApplyMemo(x,memo);
  // «без фона» выставляется заново для КАЖДОЙ новой картинки: из памяти картинки, если там
  // есть, иначе — из настройки спикера клипа. От прежней картинки на карточке не наследуется
  // (иначе галка «без фона» у старого файла перешла бы на новый). План сцены читает только
  // флаг самой вставки, про спикера он не знает.
  if(!memo||typeof memo.nobg!=='boolean')x.nobg=insSpeakerNobg(c);
  if(!memo)insMemoFetch(x,p);}
// «Без фона» по умолчанию — из профиля спикера КЛИПА вставки (ins_nobg). Клипа, спикера или
// галки нет — выключено. Спикера берём только через clipSpeaker — сторож: test_two_speakers.
function insSpeakerNobg(c){
  const sp=c?clipSpeaker(c):'';
  const prof=(sp&&typeof SPEAKERS!=='undefined'&&SPEAKERS[sp])||null;
  return !!(prof&&prof.ins_nobg);}
// Поля памяти — на вставку, какие пришли. Поля, которых в ответе нет, не трогаем: в базе
// не запомнено (см. remember_look), а значит и менять нечего.
function insApplyMemo(x,m){
  if(!m)return;
  if(m.mw!=null)x.mw=m.mw;if(m.mh!=null)x.mh=m.mh;if(m.sc!=null)x.sc=m.sc;
  if(m.x!=null)x.x=m.x;if(m.y!=null)x.y=m.y;
  if(typeof m.nobg==='boolean')x.nobg=m.nobg;}
// Память картинки из базы — когда место привязки её не принесло (выбор файлом, сток, шаг 3).
// Ответ применяем, только если на карточке по-прежнему эта картинка: за время запроса могли
// выбрать другой файл.
async function insMemoFetch(x,p){
  let d;try{d=await (await fetch('/api/insert_memo?path='+encodeURIComponent(p))).json();}
  catch(e){uiLog(t('память картинки: ')+e);return;}
  if(!d||!d.ok||!d.memo||x.media!==p)return;
  insApplyMemo(x,d.memo);
  renderInsHost();syncClipLists();saveState();ipvRefresh();}
// ЕДИНАЯ приёмка ответа ИИ-вставок — для обеих разметок (конвейер «Разметить всё» и по
// клипу). Вставки по названиям приходят уже с картинкой и её памятью (`memo` — из базы,
// insertlib.find_named): картинку ставим ДВЕРЬЮ insSetMedia, иначе её последние настройки и
// «без фона» спикера на такой вставке не появятся. memo всегда объект, даже пустой: запроса
// памяти по сети нет, а «без фона» без памяти берётся от спикера клипа. Поле memo в самой
// вставке не остаётся — память держит база, а не сохранённое состояние клипа.
function insFromAI(c,d){
  c.inserts=(d.inserts||[]).map(x=>({...x,media:(x&&(x.auto==='named'||x.auto==='drug'))?(x.media||''):''}));
  c.insTarget=Math.max(d.insTarget||0,c.inserts.length);
  c.inserts.forEach(x=>{
    if((x.auto==='named'||x.auto==='drug')&&x.media)insSetMedia(x,x.media,c,x.memo||{});
    delete x.memo;});
}
// Память картинки пишем в базу с задержкой 600 мс после последней правки: скраббер шлёт
// сохранение на каждое отпускание, а число в поле — на каждый ввод. Одна запись на серию правок.
// Копия полей берётся СРАЗУ при правке — поэтому смена картинки на карточке уже ничего не
// теряет: отложенная запись уйдёт со значениями той картинки, которую правили.
const INSMEMO_DELAY=600;const INSMEMO_Q={};   // путь -> {body, t}
function insMemoSave(x){
  if(!x||!x.media||insKind(x.media)!=='photo')return;
  const p=x.media,q=INSMEMO_Q[p];if(q)clearTimeout(q.t);
  INSMEMO_Q[p]={body:{path:p,mw:x.mw,mh:x.mh,sc:x.sc,x:x.x,y:x.y,nobg:x.nobg},
    t:setTimeout(()=>insMemoFlush(p),INSMEMO_DELAY)};}
function insMemoFlush(p){const q=INSMEMO_Q[p];if(!q)return;
  clearTimeout(q.t);delete INSMEMO_Q[p];
  fetch('/api/insert_memo',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(q.body)}).then(r=>r.json())
    .catch(e=>uiLog(t('память картинки: ')+e));}
// Ссылка VJOB -> вставка не может быть индексом: карточки сортируются, редактор
// переключает клипы, а F5 восстанавливает их заново. Opaque-token хранится в самой
// вставке и уходит серверу только заголовком, чтобы status вернул его вместе с key.
let INSVIDSEQ=0;
function insVideoTarget(c,x){if(!x.video_target){const rnd=(window.crypto&&crypto.randomUUID)
  ?crypto.randomUUID():((Date.now().toString(36))+'_'+(++INSVIDSEQ));
  x.video_target='iv_'+rnd;}
  return {xml:c.xml||'',token:x.video_target};}
function insVideoFindTarget(target){if(!target||!target.token)return null;
  const c=CLIPS.find(v=>v&&v.xml===target.xml);
  const x=c&&(c.inserts||[]).find(v=>v&&v.video_target===target.token);
  return x?{c,x}:null;}
function insVideoClearLink(x){delete x.video_job;delete x.video_slot;delete x.video_target;}
function insVideoJobMatches(x,key){return !!(x&&x.video_job&&(x.video_job==='pending'||(key&&x.video_job===key)));}
function insVideoBindJob(target,key){const found=insVideoFindTarget(target);if(!found)return;
  found.x.video_job=key||'pending';found.x.genBusy=true;saveState();renderInsHost();}
function insVideoApplyResult(target,res,slot){const found=insVideoFindTarget(target);if(!found)return;
  const x=found.x;insSetMedia(x,res.path,found.c);x.genAuto=true;x.libAuto=false;x.libOpts=null;x.stockOpts=null;x.noAuto=false;
  uiLog(t('✨ сгенерено (промпт {p})',{p:(slot==='b'?'2':'1')})+': '+res.path.replace(/^.*[\\\/]/,''));}
function insVideoSettle(target,d){const found=insVideoFindTarget(target);if(!found)return;
  const x=found.x;x.genBusy=false;
  // При локальном обрыве status ключ оставляем: следующий F5 снова спросит VJOB и
  // доставит уже готовый оплаченный файл, вместо второго платного запуска.
  if(!(d&&d.transport))insVideoClearLink(x);
  saveState();syncClipLists();renderInsHost();}
function insVideoContext(target,slot){return {type:'insert',token:target.token,
  doneText:t('Готово — видео добавлено во вставку'),
  onStart:d=>insVideoBindJob(target,d.key),
  onResult:res=>insVideoApplyResult(target,res,slot),
  onError:d=>toast('⚠ '+errText(d)),
  onCancel:d=>toast(errText(d)||t('Генерация видео остановлена')),
  onSettled:d=>insVideoSettle(target,d),
};}
// Восстановление F5: status возвращает и key, и server-side token. Сначала ищем
// токен (он переживает даже reload между POST и его ответом), key — compatibility
// fallback для ещё незавершённого состояния. После settle связь очищается, поэтому
// старый terminal status не может повторно положить результат. Никаких curIns/индексов здесь нет.
function insVideoContextForJob(key,token){let found=null;
  if(token)for(const c of CLIPS){if(!c)continue;const x=(c.inserts||[]).find(v=>v&&v.video_target===token&&insVideoJobMatches(v,key));
    if(x){found={c,x};break;}}
  if(!found&&key)for(const c of CLIPS){if(!c)continue;const x=(c.inserts||[]).find(v=>v&&v.video_job===key);
    if(x){found={c,x};break;}}
  if(!found)return null;
  const target=insVideoTarget(found.c,found.x);found.x.video_job=key||found.x.video_job||'pending';
  found.x.genBusy=true;saveState();renderInsHost();
  return insVideoContext(target,found.x.video_slot||'a');}
function insVideoForgetPending(){let changed=false;
  for(const c of CLIPS)for(const x of (c.inserts||[]))if(x&&x.video_job==='pending'){
    insVideoClearLink(x);x.genBusy=false;changed=true;}
  if(changed){saveState();renderInsHost();}}
// Видео-карточка использует тот же VJOB и pollVideo, что отдельная вкладка. Нельзя
// заводить свой poller: один из них увидит done первым, второй не снимет genBusy.
async function insGenVideo(i,slot){if(curIns<0)return;const c=CLIPS[curIns],x=c&&c.inserts[i];if(!x)return;
  if(!(x.query||'').trim()){toast(t('У вставки нет запроса — нечего генерить'));return;}
  if(x.genBusy)return;
  if(x.video_job){toast(t('Статус прошлого видео-запуска ещё не получен'));return;}
  const actualSlot=(slot==='b'?'b':'a'),target=insVideoTarget(c,x);
  // Mark before fetch: F5 между отправкой POST и ответом всё равно знает карточку.
  x.video_job='pending';x.video_slot=actualSlot;x.genBusy=true;saveState();renderInsHost();
  const speaker=clipSpeaker(c)||undefined;
  logReset();progOpen({title:t('Генерация видео')});
  progUpdate(null,t('отправляю запрос…'));
  try{await videoStart({query:x.query,slot:(slot==='b'?'b':'a'),speaker:speaker,
    insert_duration:x.duration_sec,xml:c.xml},insVideoContext(target,actualSlot));}
  catch(e){const found=insVideoFindTarget(target);if(found){found.x.genBusy=false;
      // JSON error means VJOB did not start. A transport error is ambiguous, so the
      // token stays persisted and boot can reattach rather than risk charging twice.
      if(e.data)insVideoClearLink(found.x);
      saveState();syncClipLists();renderInsHost();}
    hideProg();toast('⚠ '+(e.message||e));}
}
async function insPick(i){try{const d=await (await fetch('/api/pickmedia')).json();if(d.path){const x=CLIPS[curIns].inserts[i];insSetMedia(x,d.path,CLIPS[curIns]);x.libAuto=false;x.libOpts=null;x.stockOpts=null;renderInsHost();syncClipLists();saveState();}}
  catch(e){toast(t('Не открылся выбор файла — сервер не ответил'));uiLog(t('pickmedia: ')+e);}}

// ---- база вставок: скан прошлых проектов + автоподбор файла под ИИ-запрос ----
function illCfg(){try{return JSON.parse(localStorage.getItem('reelsi_inslib')||'{}');}catch(e){return {};}}
function illSaveCfg(){const c=illCfg();c.dirs=val('illdirs');c.auto=$('illauto').checked;
  c.gen=$('illgen')?$('illgen').checked:false;    // генерить недостающие прямо при разметке (платно)
  localStorage.setItem('reelsi_inslib',JSON.stringify(c));}
// Дверь в окно базы вставок. Из панели вставок кнопку «База» убрали (там остались
// только действия над карточками), и окно осталось без входа: папки скана, импорт,
// описания и список файлов открыть стало нечем. Вход теперь в ⚙ → «Инструменты»,
// рядом с «Обновить»; настройки модалки закрывает разметка кнопки — иначе окно
// базы уходит ПОД неё (у всех .backdrop один z-index, решает порядок в DOM).
async function openInsLib(){openModal('mbInsLib');const c=illCfg();
  if(c.dirs!=null)$('illdirs').value=c.dirs;if(c.auto!=null)$('illauto').checked=!!c.auto;
  if($('illgen')){$('illgen').checked=!!c.gen;$('illgenRow').style.display=imgGenOn()?'flex':'none';}
  if(c.src)$('illsrc').value=c.src;if(c.dest)$('illdest').value=c.dest;if(c.since)$('illsince').value=c.since;
  illInfo();illList();}
async function illInfo(){try{const d=await (await fetch('/api/insertlib_info')).json();
  $('illinfo').textContent=d.built?(t('В базе {n} файлов · эмбеддер: {e} · папки: {p}',{n:d.count,e:(d.emb_model||t('нет (матч по именам)')),p:(d.dirs||[]).join(' · ')})):t('База ещё не построена — укажи папки и нажми «Сканировать».');
  if(d.built&&!val('illdirs').trim())$('illdirs').value=(d.dirs||[]).join('\n');}
  catch(e){uiLog(t('база вставок: статус не прочитан — ')+e);}}
async function pickdirInto(id){try{const d=await (await fetch('/api/pickdir')).json();
  if(d.path){const el=$(id);el.value=(el.value.trim()?el.value.trim()+'\n':'')+d.path;illSaveCfg();}}
  catch(e){toast(t('Не открылся выбор папки — сервер не ответил'));uiLog(t('pickdir: ')+e);}}
async function illScan(){const dirs=val('illdirs').split('\n').map(s=>s.trim()).filter(Boolean);
  if(!dirs.length){toast(t('Укажи папки'));return;}
  illSaveCfg();const btn=$('illscan');btn.disabled=true;$('illres').className='muted';$('illres').textContent=t('сканирую…');$('illlog').textContent='';
  try{const d=await (await fetch('/api/insertlib_scan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dirs})})).json();
    $('illlog').textContent=(d.log||[]).map(fmtLog).join('\n');
    if(d.error){$('illres').className='err';$('illres').textContent='⚠ '+errText(d);return;}
    $('illres').className='ok';$('illres').textContent=t('{n} файлов',{n:d.count})+(d.emb?'':t(' (без эмбеддера)'));
    uiLog(t('база вставок: ')+d.count+t(' файлов')+(d.emb?t(' + эмбеддинги'):''));illInfo();
  }catch(e){$('illres').className='err';$('illres').textContent='⚠ '+e;}
  finally{btn.disabled=false;}}
// автоподбор: для вставок с query и без файла спросить базу, opts[0].auto -> проставить media
// подбор из базы для СПИСКА вставок (один batch-запрос): всем заполняем libOpts,
// а файл ставим только тем, у кого его нет — выбранное руками не затираем.
async function insLibFill(arr,speaker,c){
  arr=(arr||[]).filter(x=>(x.query||'').trim());
  if(!arr.length)return 0;
  let d;try{d=await (await fetch('/api/insertlib_match',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({queries:arr.map(x=>({q:x.query,type:insWant(x)})),k:5,speaker:speaker||undefined})})).json();}catch(e){return 0;}
  if(d.error||!Array.isArray(d.results))return 0;
  let n=0;
  // noAuto (юзер снял картинку крестиком) — варианты для 📚 всё равно заполняем,
  // но САМИ файл не ставим: раз убрал, значит не надо, и вернуть его должен он сам.
  arr.forEach((x,j)=>{const opts=d.results[j]||[];x.libOpts=opts;
    if(!x.media&&!x.noAuto&&opts.length&&opts[0].auto){
      insSetMedia(x,opts[0].path,c,opts[0]);x.libAuto=true;n++;}});
  return n;}
async function insLibAuto(c){
  const spkKey=clipSpeaker(c)||undefined;
  const n=await insLibFill((c.inserts||[]).filter(x=>!x.media),spkKey,c);
  if(n)uiLog(t('база вставок: автоподобрано {n} файлов',{n:n}));
  return n;}
// правка описания прямо в карточке: это же описание идёт и в подбор из базы, и в
// генерацию. После правки сразу перематчиваем из базы — но НЕ трогаем файл, выбранный
// руками или сгенерённый (за него плачено): его сперва убери крестиком.
async function insQuery(i,v){if(curIns<0)return;const x=CLIPS[curIns].inserts[i];if(!x)return;
  const q=(v||'').trim();
  if(q===(x.query||''))return;
  x.query=q;x.libOpts=null;x.stockOpts=null;x.libShown=false;x.stockShown=false;   // старые варианты — не про этот запрос
  const auto=illCfg().auto!==false;
  const spkKey=clipSpeaker(CLIPS[curIns])||undefined;
  if(auto&&x.libAuto){x.media='';x.libAuto=false;}   // старый автофайл был под старое описание
  if(q&&!x.media&&auto)await insLibFill([x],spkKey,CLIPS[curIns]); // ...и сразу ищем под новое
  renderInsHost();syncClipLists();saveState();
  uiLog(t('описание вставки: «{q}»',{q:q})+(x.media?t(' → {f}',{f:x.media.replace(/^.*[\\\/]/,'')}):''));}
// «этот файл не под этот запрос»: автоподбор его больше не предложит (руками через 📚 —
// пожалуйста). Бракуем пару файл+запрос, а не файл целиком: под другую тему он ещё сгодится.
async function insRejectMedia(media,query){
  if(!media||!(query||'').trim())return false;
  try{const d=await (await fetch('/api/insertlib_reject',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({path:media,query})})).json();
    if(d.ok)uiLog(t('в базе забраковано под «{q}»: {f}',{q:query,f:media.replace(/^.*[\\\/]/,'')}));
    return !!d.ok;}
  catch(e){return false;}}
// крестик у имени файла: убрать ТОЛЬКО картинку, вставка (тайминг/описание) остаётся.
// Ставим noAuto: следующий проход автоподбора/автогенерации эту вставку не трогает.
// Иначе получалось издевательство — снял картинку, добрал вставки ИИ (или поправил
// описание), и ровно она же приехала обратно: в базе мы её НЕ бракуем, значит она снова
// первая по score. Руками (📚 / «Выбрать файл…» / ✨) поставить можно всегда — там флаг
// снимается, это осознанный выбор юзера.
// В базе НИЧЕГО не бракуем (2026-07-22): раньше снятие автоподбора само писало файлу
// «не подходит под этот запрос», и юзер, который просто чистил вставку (или сносил её
// целиком), молча портил базу — брак всплывал потом, в других роликах. Пометка «не та
// картинка» осталась только там, где это сказано явно: ✨ перегенерация поверх (insGenOne).
async function insClearMedia(i){if(curIns<0)return;const x=CLIPS[curIns].inserts[i];
  if(!x||!x.media)return;
  uiLog(t('убрана картинка: {f} (в базе не бракуем, автоподбор сюда больше не лезет)',{f:x.media.replace(/^.*[\\\/]/,'')}));
  x.media='';x.libAuto=false;x.genAuto=false;x.libOpts=null;x.stockOpts=null;x.noAuto=true;
  renderInsHost();syncClipLists();saveState();}
// кнопка 📚 на карточке: показать топ-варианты из базы (клик по варианту = выбрать)
async function insLibFor(i){const x=CLIPS[curIns].inserts[i];if(!x)return;
  if(x.libShown){x.libShown=false;renderInsHost();return;}
  if(!x.libOpts){const q=(x.query||'').trim()||((x.media||'').replace(/^.*[\\\/]/,''));
    if(!q){toast(t('У вставки нет запроса — нечем искать'));return;}
    const spkKey=clipSpeaker(CLIPS[curIns])||undefined;
    try{const d=await (await fetch('/api/insertlib_match',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({queries:[{q,type:insWant(x)}],k:8,speaker:spkKey||undefined})})).json();   // тип — как в автоподборе
      x.libOpts=(d.results&&d.results[0])||[];}catch(e){x.libOpts=[];}}
  if(!x.libOpts.length){toast(t('База пуста или нет совпадений — открой ⚙ → Инструменты → База вставок и просканируй папки'));return;}
  x.libShown=true;renderInsHost();}
function insLibPick(i,j){const x=CLIPS[curIns].inserts[i];const o=(x.libOpts||[])[j];if(!o)return;
  insSetMedia(x,o.path,CLIPS[curIns],o);x.libAuto=false;
  renderInsHost();syncClipLists();saveState();}
// кнопка «Сток» на карточке: кадры со стоков (Pexels первым, Unsplash вторым, Pixabay третьим) по тому же
// запросу, что идёт в базу. Показываем только превью: файл скачивается по клику, ложится
// в базу вставок — и дальше это обычная вставка, сток для неё больше не нужен.
function insStockRow(x,i){const opts=x.stockOpts||[];
  return '<div class="librow">'+opts.map((o,j)=>{
    const who=[(o.provider||''),(o.author||'')].filter(Boolean).join(' · ');
    const dim=(o.width&&o.height)?(o.width+'×'+o.height+(o.duration?' · '+Math.round(o.duration)+t('с'):'')):'';
    return '<div class="libopt" tabindex="0" role="button" onclick="insStockPick('+i+','+j+')" title="'+esc(who+' · '+(o.page_url||''))+'">'
      +'<img loading="lazy" src="'+esc(o.thumb||'')+'">'
      +'<span class="nm" data-noi18n>'+esc(who)+'</span><span class="sc">'+esc(dim)+'</span></div>';
  }).join('')+'</div>';}
// Формат ролика клипа (ключ core/frame.py) — для поиска стоков. Роут
// /api/stock_search берёт по нему ОРИЕНТАЦИЮ кадра и целевой размер файла: в
// вертикаль нужен вертикальный кадр, в квадрат — квадратный, иначе вставка
// приезжает обрезанной по краям. Спикер — у СВОЕГО клипа (как LUT и рамка камеры).
function insClipFormat(c){
  const spk=clipSpeaker(c);
  const p=(spk&&typeof SPEAKERS!=='undefined'&&SPEAKERS[spk])||null;
  return (p&&p.format)||'';}
async function insStockFor(i){const x=CLIPS[curIns].inserts[i];if(!x)return;
  if(x.stockShown){x.stockShown=false;renderInsHost();return;}
  if(!x.stockOpts){const q=(x.query||'').trim()||((x.media||'').replace(/^.*[\\\/]/,''));
    if(!q){toast(t('У вставки нет запроса — нечем искать'));return;}
    const kind=(x.type==='video')?'video':'photo';    // тип вставки решает, что искать
    try{const d=await (await fetch('/api/stock_search',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({query:q,type:kind,format:insClipFormat(CLIPS[curIns])||undefined})})).json();
      if(d.error){toast('⚠ '+errText(d));x.stockOpts=[];}
      else x.stockOpts=d.results||[];
    }catch(e){x.stockOpts=[];toast('⚠ '+e);}}
  if(!x.stockOpts.length){toast(t('Сток ничего не нашёл — попробуй другой запрос или впиши ключи в ⚙ → Генерация → Стоки'));return;}
  x.stockShown=true;renderInsHost();}
async function insStockPick(i,j){const x=CLIPS[curIns].inserts[i];const o=(x.stockOpts||[])[j];
  if(!o||x.genBusy)return;
  x.genBusy=true;toast(t('качаю со стока…'));   // скачивание идёт секунды — без тоста кнопка «мертвая»
  try{const d=await (await fetch('/api/stock_pick',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({candidate:o,dest:(val('illdest')||'').trim()})})).json();
    if(d.error)toast('⚠ '+errText(d));
    else{insSetMedia(x,d.path,CLIPS[curIns]);renderInsHost();syncClipLists();saveState();
      uiLog(t('сток: ')+d.path.replace(/^.*[\\\/]/,''));}
  }catch(e){toast('⚠ '+e);}
  finally{x.genBusy=false;}
  renderInsHost();}
// импорт новых файлов в свою папку базы
async function illImport(){const src=val('illsrc').trim(),dest=val('illdest').trim(),since=val('illsince');
  if(!src||!dest){toast(t('Укажи источник и папку базы'));return;}
  const c=illCfg();c.src=src;c.dest=dest;c.since=since;localStorage.setItem('reelsi_inslib',JSON.stringify(c));
  if(!await askConfirm(t('Перенести (не скопировать) вставки из\n{src}\nс {since} в\n{dest}\n\nСтарые XML-проекты, ссылающиеся на эти файлы, потеряют пути (лог переноса сохранится).',{src:src,dest:dest,since:since})))return;
  $('illres').className='muted';$('illres').textContent=t('переношу…');
  try{const d=await (await fetch('/api/insertlib_import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dirs:[src],dest,since})})).json();
    $('illlog').textContent=(d.log||[]).map(fmtLog).join('\n');
    if(d.error){$('illres').className='err';$('illres').textContent='⚠ '+errText(d);return;}
    $('illres').className='ok';$('illres').textContent=t('перенесено {n}',{n:d.count});
    uiLog(t('база вставок: импорт {n} файлов в {d}',{n:d.count,d:dest}));
    // добавить папку базы в скан-лист и пересканировать
    const dirs=val('illdirs');if(!dirs.includes(dest))$('illdirs').value=(dirs.trim()?dirs.trim()+'\n':'')+dest;
    illSaveCfg();await illScan();illList();
  }catch(e){$('illres').className='err';$('illres').textContent='⚠ '+e;}}
// «📚 Обновить базу» в шапке: пересканировать папки индекса. Векторы новых файлов считает сам
// скан (сервис моделей) — отдельного прохода «описать через ИИ» больше нет.
async function illRefresh(){
  let dirs=[];try{const inf=await (await fetch('/api/insertlib_info')).json();dirs=inf.dirs||[];}catch(e){}
  if(!dirs.length)dirs=(illCfg().dirs||'').split('\n').map(s=>s.trim()).filter(Boolean);
  if(!dirs.length){toast(t('База не настроена — открой ⚙ → Инструменты → База вставок и укажи папки'));return;}
  $('illhdrtxt').textContent=t(' скан…');uiLog(t('база вставок: пересканирую {n} папок…',{n:dirs.length}));
  try{const d=await (await fetch('/api/insertlib_scan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dirs})})).json();
    $('illhdrtxt').textContent='';
    if(d.error){toast('⚠ '+errText(d));return;}
    toast(t('База обновлена: {n} файлов',{n:d.count}));
    uiLog(t('база вставок: ')+d.count+t(' файлов')+(d.emb?t(' + эмбеддинги'):''));
  }catch(e){toast('⚠ '+e);$('illhdrtxt').textContent='';}}
// список файлов с редактируемыми описаниями
let ILLDEB=0;
function illListDeb(){clearTimeout(ILLDEB);ILLDEB=setTimeout(illList,300);}
async function illList(){
  let d;try{d=await (await fetch('/api/insertlib_items',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({q:val('illq'),limit:60})})).json();}
  catch(e){$('illlist').innerHTML='<div class="empty">'+t('Список не загрузился — сервер не ответил')+'</div>';uiLog(t('insertlib_items: ')+e);return;}
  if(d.error)return;
  $('illcount').textContent=d.total?t('показано {a} из {b}',{a:Math.min(60,d.total),b:d.total}):t('пусто');
  const host=$('illlist');host.innerHTML='';
  if(!(d.items||[]).length){host.innerHTML='<div class="empty">'+(val('illq').trim()
    ?t('Ничего не нашлось по запросу')
    :t('База пуста — укажи папки выше и нажми «Сканировать»'))+'</div>';return;}
  (d.items||[]).forEach(it=>{const img=isPhotoPath(it.path);
    const row=document.createElement('div');row.className='illrow';
    row.innerHTML=(img?('<img loading="lazy" src="/api/media?path='+encodeURIComponent(it.path)+'">')
        :('<span class="vph">'+ico('film','gold')+'</span>'))
      +'<div class="meta"><div class="nm" title="'+esc(it.path)+'">'+esc(it.name)+(it.used?(' <span class="muted">· '+it.used+'×</span>'):'')+'</div>'
      +'<input class="desc" value="'+esc(it.desc)+'" aria-label="'+t('Описание файла')+'" data-t="'+t('Описание для поиска — правь свободно; Enter/клик мимо = сохранить')+'"></div>'
      +'<span class="tag'+(it.desc_src==='ai'?' on':'')+'">'+(it.desc_src==='ai'?t('ИИ'):it.desc_src==='user'?t('моё'):t('имя'))+'</span>';
    const inp=row.querySelector('.desc');
    inp.onkeydown=(e)=>{if(e.key==='Enter')inp.blur();};
    inp.onchange=async()=>{const r=await (await fetch('/api/insertlib_desc',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:it.path,desc:inp.value})})).json();
      if(r.error){toast('⚠ '+errText(r));return;}
      row.querySelector('.tag').textContent=t('моё');row.querySelector('.tag').classList.add('on');};
    host.appendChild(row);});}

