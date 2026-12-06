# Reelsi — Style Reference

Russian version: [docs/DESIGN.ru.md](DESIGN.ru.md).

> Чертёж, процарапанный в обсидиане: типографика и волосяные границы вырезают
> светом пространство из чистого чёрного. Плотный инструментальный UI.
> Реализация: `static/app.css` (токены `:root`), иконки `IC{}` в `static/app/20-widgets.js`.

**Тема:** тёмная, единственная. Никаких светлых режимов.

### Пакетный мастер

Основной сценарий — пакетный: пользователь проходит три шага («Нарезка» →
«Разметка» → «After Effects») и может не открывать отдельные клипы. Список клипов
на шаге 3 — это выбор состава пакета и статусы; точечный просмотр остаётся
дополнительным действием. Панель «Собрать» находится сразу после списка файлов,
рядом с областью выбора, а папки и расширенные параметры — ниже.

Google Drive остаётся первым на шаге «Нарезка» обычной карточкой, не свёрнутой
(`#gdrive_card`); скрывается в ⚙ → «Нарезка» → «Страница нарезки». Вторичные
действия (Видео, база вставок, очистка временных файлов) живут на отдельной вкладке
«Инструменты» в настройках; шапка остаётся для навигации, логов, настроек и языка.

Модалка настроек — фиксированного responsive-размера: её шапка и навигация
вкладок неподвижны, а прокручивается только содержимое выбранной вкладки.

Структура настроек ИИ — шесть вкладок в фиксированном порядке: «Подключения»
(CRUD-профилей и закрытая по умолчанию диагностика), «Нарезка», «Разметка»,
«Генерация», «Слова» и «Инструменты». В «Разметке» три задачи (жёлтые,
вставки, интро) показаны компактной матрицей «Задача | Модель | Ум».
«Генерация» содержит настройки картинок и видео, а «Инструменты» — действия
и формат экспорта. В «Словах» словарь и цензура — два native details с одним
name="aiswords"; одновременно открыта только одна секция.

---

## Обязательные правила

1. **Зелёный = «над этим я уже поработал».** Pulse Green `#98ff38` — маркер
   готовности/сделанности: теги статусов (`субтитры ✓`, `жёлтые N`, `правлено`)
   с точкой-индикатором, зелёный хеарлайн+подсветка готового клипа, зелёный
   прогресс-бар по завершении, выбранный файл вставки. НЕ убирать, НЕ приглушать —
   юзер по нему ориентируется.
2. **Мелкий справочный текст НЕ показывать инлайн.** Вся справка, пояснения,
   предупреждения — ТОЛЬКО во всплывающих тултипах (`data-t`, hover И
   focus, единый плавающий `#tipbox`). Видимый текст на экране — только данные и
   подписи полей.
   - **Клавиша НА кнопке — часть кнопки, а не справка.** `.kbd` внутри кнопки
     (`Резать C`, `Удалить D`, `Отмена Ctrl+Z` в редакторе нарезки) — это подпись
     контрола: кнопка и клавиша делают одно и то же, и видно это должно быть сразу,
     без наведения. Такие бейджи в тултипы НЕ убирать. Правило про справку касается
     пояснений, а не подписей: шпаргалка вида «жесты по слову» живёт в «!», а клавиша
     работающей рядом кнопки — на ней самой. Динамические статусы (`.hint` с id: wordsinfo, styleinfo,
   introres, aewres, pvwres) — можно, это данные, не справка. Режимных подписей
   `aewhint`/`pvwhint` нет: обе панели слов одномодовые, жесты по слову описаны
   в «!» в шапке панели.
   - **Справку о КНОПКЕ/контроле вешаем на сам контрол** (`data-t` на кнопке, ⚙,
     галке) — всплывает при наведении на него. Отдельный кружок «!» рядом с
     кнопкой не ставим.
   - **Кружок «!»** (`.i[data-t]`) остаётся только там, где пояснять нечего
     навести: у **заголовков секций** (`.card h2`, `.sect`, шапки модалок) и
     **у подписей полей** (`Камер !`, `Высота субтитров !`, `ИИ-профиль !`).
   - Механизм один на всё: любой элемент с `data-t` показывает `#tipbox`
     (делегированный `mouseover`/`focusin` в `static/app/50-chrome.js`). `#tipbox` — `position:fixed`,
     сам прижимается к краю и переворачивается вверх, так что работает и на кнопке
     у правого края (клипинга нет).
3. **Иконки без подписи, если значок однозначен.** ⚙ = настройки, 📖/книга = база,
   метла = очистка — текст рядом не пишем. Имя действия — в `aria-label` (скринридер) +
   `data-t` (всплывающая справка). Подпись оставляем только там, где иконки нет
   или она неоднозначна («Логи», «Разметить всё», навигация шагов).
4. **Минимум кнопок на строке клипа.** Черновой рендер на клипе — только через
   глобальный чекбокс «черновик mp4» при нарезке. Новые пер-клип действия
   добавлять только по явной просьбе юзера.
5. **Справка на контролах всплывает с задержкой ~0.65с, «!» — сразу.**
   `data-t` на кнопках, полях, галках и прочем хроме показывает `#tipbox` через
   `TIP_DELAY_MS` (650мс): мгновенная карточка под каждым элементом мигала бы при
   движении мыши по панели — навёл мимоходом, получил подсказку. «!»-кружки
   (`.i[data-t]`) — осознанный заход за справкой, им задержка не нужна и не
   ставится. Реализация: `tipShowDelayed` в `static/app/50-chrome.js`.

---

## Токены — цвета (как в `static/app.css :root`)

| Имя | Значение | Переменная | Роль |
|---|---|---|---|
| Obsidian | `#101010` | `--bg`, `--panel` | канва страницы и карточек |
| Carbon | `#080808` | `--bg2`, `--panel2` | инпуты, модалки, оверлеи — глубина |
| Chalk | `#f3f3f3` | `--tx` | основной текст |
| Smoke | `#9c9c9c` | `--mut` | вторичный текст, подписи полей |
| Graphite | `#212121` | `--bd` | ОСНОВНАЯ 1px-граница — структура всей страницы |
| Graphite+ | `#2e2e2e` | `--bd2` | граница контролов (инпуты, кнопки) |
| Iron | `#474747` | `--iron` | граница hover/active |
| Signal White | `#ffffff` | `--acc` | заливка primary-пилюли, идущий прогресс |
| Compass Gold | `#6f6759` | `--mut2` | ТОЛЬКО контуры иконок (ИИ-акцент) и «◆»-маркеры. Не для текста, не для фонов |
| Pulse Green | `#98ff38` | `--ok` | статус «готово/поработал» (правило №1) |
| Danger | `#f2637f` | `--dng` | ошибки, удаление |

### Функциональные цвета ДАННЫХ (не хром — не перекрашивать)

| Значение | Где | Смысл |
|---|---|---|
| `#f5c518` (`--yel`) | чипы слов, разрывы стопки | жёлтые слова — доменное понятие проекта |
| `#6ea8ff` (`--blue`) | блоки таймлайна вставок, бейдж ФОТО | тип «фото» |
| `#e0a865` (`--amber`) | блоки таймлайна, бейдж ВИДЕО | тип «видео» |
| `#98ff38` | блок таймлайна | вставка с выбранным файлом |

## Типографика

- **Шрифт:** Inter, система как фолбэк;
  `font-feature-settings:'ss01','cv11'`. Моно — `ui-monospace` (номера, время, kbd).
- **Вес 400 везде** — иерархия размером/капсом/трекингом, не жирностью.
  Исключения-жир: чипы жёлтых слов (700 — имитация субтитров = данные),
  подписи на цветных блоках таймлайна.
- **Заголовки карточек** (`.card h2`): 14px, 400, UPPERCASE, letter-spacing .06em.
- **Секции** (`.sect`): 12px, 400, uppercase, smoke, нижний хеарлайн.
- **Подписи полей** (`label`): 12px smoke. Меньше 11px не опускаться нигде.
- База плотного UI — 14px; display-размеры в инструменте не используются.

## Формы и радиусы

Радиусов ровно **три**, все через токены — новых значений не вводить,
инлайн-`border-radius` в HTML/JS не писать.

| Токен | Значение | Где |
|---|---|---|
| `--r` | 8px | кнопки, инпуты, селекты, карточки, модалки, клипы, `.lnk`, `.chk` |
| `--r-sm` | 4px | теги, чипы слов, бейджи, чекбокс, `.kbd`, превьюшки, блоки таймлайна |
| `--r-pill` | 9999px | `button.primary`, `.seg`, **и все кнопки в ряду действий** (см. ниже) |

### Ряд действий (`.navbar` / `.actbar`)

Ряд с главным действием — это **пара**: все кнопки в нём одной формы (пилюля) и
одной высоты (`--h`), отличаются **только заливкой** — белая = главное, ghost =
остальное. Иначе «← Назад» (32px, 8px) стоял вплотную к белой пилюле 40px и читался
как контрол из другого набора.

- `.navbar` — навигация по шагам, уже размечена. Обязателен `flex-wrap:wrap`:
  без него ряд с галками не влезал в окно 760px и тянул скролл всей страницы.
- `.actbar` — вешается на любой ряд, где есть `button.primary`
  (класс `.acts` занят под кнопки строки клипа — не путать)
  («Собрать набор», «Сохранить раскладку», «Сканировать», «Сохранить» в ⚙).
- Одиночные `.sm` в панелях инструментов (шапки карточек, тулбары редактора)
  остаются прямоугольными 32px — они не пара ничему, и пилюли там были бы шумом.
- `button.icon` внутри такого ряда сохраняет свою геометрию.

### Переполнение: содержимое не распирает колонку

- **Flex-элемент с текстом или полями — `min-width:0`.** Авто-минимум flex-элемента
  равен ширине его содержимого, поэтому колонка с полем или длинной строкой распирает
  родителя вбок вместо того, чтобы сжаться: у окна появляется горизонтальная прокрутка,
  правый край полей и кнопок уезжает за границу (⚙ «Настройки» → «Подключения»).
  Общее правило висит на `.grow` (`flex:1;min-width:0`).
- **Ряд контролов переносится** (`flex-wrap:wrap` — `.row`, `.navbar`, `.actbar`), а не
  выдавливает соседа за край. Внутри ряда поле сжимается, а кнопка остаётся целой
  (`.ais-modelrow`: `input{flex:1;min-width:140px}`, `button{flex:none;white-space:nowrap}`).
- **Длинный текст в одну строку — многоточие + `title`** с полным текстом
  (`overflow:hidden;text-overflow:ellipsis;white-space:nowrap`). Обрезка работает только
  на блочном элементе: внутри flex-контейнера текст оборачивается в свой span
  (`.aisItem .nm`, `.clip .nm`), иначе он режется краем без многоточия.
- **Ноль — не везде выход:** там, где сжатие прячет контрол целиком (`input[type=range].grow`,
  `#edcut`), ставится нижняя граница `min-width`.

## Размеры контролов

Высот ровно **две**, через токены. Всё, что стоит в одном `.row`/`.navbar`,
обязано попадать в одну из них — иначе ряд «пляшет».

| Токен | Значение | Кто |
|---|---|---|
| `--h` | 40px | `button` (в т.ч. `.primary`), `input`, `select`, `textarea` |
| `--h-sm` | 32px | `button.sm`, `.lnk`, `label.chk`, `.aisItem` |

- Высота задаётся `min-height` + `display:inline-flex`, **не** вертикальным
  паддингом: иначе она уезжает вслед за кеглем. Внутри кнопки `gap:6px` —
  разделять иконку и слово пробелом в разметке не нужно.
- Исключены из шкалы (своя геометрия, `min-height:0`): `button.icon`/`a.icon`,
  `.nud`, `.qedit`, чекбокс, `input[type=color]`, `input[type=range]`.
- `button.sm` **не переопределяет радиус** — иначе при `class="primary sm"`
  правило `.sm` идёт позже и перебивает пилюлю на 8px.

- **Без теней. Совсем.** Глубина = хеарлайн-границы + контраст (исключение:
  text-shadow субтитров и drop-shadow вставки в превью плеера — это имитация
  рендера AE, т.е. контент, не хром).
- Отступы: карточка 24px, gap 12–16px, base unit 4px. Контент ≤1200px.

## Компоненты

- **Primary-пилюля** — одно главное действие на экран («ИИ-нарезка»,
  «Разметить всё», «Собрать набор», «Далее»). Белая заливка, чёрный текст, caps.
- **Ghost-кнопка** — всё остальное. Прозрачная, граница graphite, hover iron.
- **Тег статуса** — фон `#1a1a1a`, граница `--bd2` (Graphite+), 4px, 11px caps smoke;
  `.ok` = зелёная точка + зелёный текст (правило №1).
- **«!»-тултип** (`.i[data-t]`) — кружок 16px с золотым «!», по hover/focus
  показывает карточку: carbon-фон, iron-граница, ≤320px. Единственное место
  для справки (правило №2). Всплывает СРАЗУ, без задержки (правило №5):
  «!» — осознанный заход за справкой, в отличие от кнопок и полей, где
  карточка ждёт `TIP_DELAY_MS`.
- **Степпер** — 3 шага в шапке; активный = белый номер-кружок + iron-граница;
  пройденный кликабелен. Всё с клавиатуры (tabindex, Enter/Space).
- **Прогресс** — оверлей с баром (белый = идёт, зелёный = готово) + сворачивание
  в чип справа внизу. Данные прогресса — структурные (`kind/label/progress`
  из /api/status), не парсинг лога.
- **Иконки** — только встроенный SVG-набор `IC{}`/`ico()`: контур 1.5px,
  `currentColor` (chalk) или `.gold` (Compass Gold — ИИ-действия).
  **Эмодзи в хроме запрещены** (в логах/тостах-тексте — допустимы).

## Unified look — owner rules

Rules the owner checks by eye. Class and function names are taken from the code.

### Timelines

- One header: `[label !] … [+ − ⛶]`; "!" is single, to the right of the label; the word "Таймлайн" is not in the header; header buttons have one height; 6px from the header to the canvas frame. One header in the step-1 cut editor (`70-editor.js`), the insert preview (`85-inserts-view.js`) and the podcast "Вся запись" (`46-podcast-editor.js`).
- Playhead is blue `var(--tl-ph)` with a dark outline. Only `tlDrawPlayhead` (`00-core.js`) draws it; colors come from `TL_COL`. There is no yellow playhead.
- Ruler: step from `tlTickStep`, labels from `tlRulerLabel`: tenths when the step is under 1 s; labels do not repeat.
- Playback and sound are in the timeline header; under the video there is only the video, full column width.
- Editing: C or S — cut, D, Delete or Backspace — delete, Ctrl+Z / Ctrl+Y — undo and redo, double-click on empty space — new segment. Keys: `tlEditKey`. Undo and redo: one history per timeline, `histStack`; keys: `histKey` (also "я" and "н" in the Russian layout). The "Резать" and "Удалить" buttons are on the left, with `.kbd` (rule 2).
- Gestures are the same on all three: click or drag the field or the playhead — seek (dragging does not pause playback); a left click or drag on the ruler — the playhead goes to the pointer and follows it while the button is held (the view does not move); the middle button — scroll the view (`tlMidPan`, cursor grab / grabbing); wheel — zoom, Shift or horizontal wheel — scroll (`tlWheelBind`). Grab order is one for step 1 and "Вся запись" (`tlHitOrder`): the edge of a piece, then the playhead, then the ruler, then the middle of a piece.
- Waveform — the peak maximum per pixel (`tlPaintWave`), not a point sample. Ruler and segment frames: `tlPaintRuler`, `tlDrawSpan`.
- The view does not follow the playhead: during playback, on keyboard seeks and on a click or drag on the field, the window stays and the playhead leaves the edge. An explicit jump from a list or a button (play piece in the podcast editor, double click on an insert, a subtitle row) shows its target through `tlReveal`: the target lands 10 % of the width from the left edge; a target already inside the window does not move it. A left press or drag on the ruler puts the playhead under the pointer and keeps it there while the button is held; the view does not move. The middle button pans the view and does not move the playhead; the view starts to move once the pointer is more than 3 px away from the press point (`TL_CLICK_MAX_PX`).
- Shared in `00-core.js`: `TL_COL`, `TL_ZOOM_STEP`, `tlTickStep`, `tlRulerLabel`, `tlPaintRuler`, `tlDrawSpan`, `tlPaintWave`, `tlDrawPlayhead`, `tlWheelIsPan`, `tlWheelDelta`, `tlWheelBind`, `tlMidPan`, `tlMidGuard`, `tlPanning`, `tlClampView`, `tlZoomSpan`, `tlReveal`, `tlHitOrder`, `tlEditKey`, `histStack`, `histKey`. New code shared by the timelines goes there.

### Cards and selection

- Edit card uses the shared class `.edcard` (inserts, podcast segments). Selected: `.edcard.sel` (for inserts — `.inscard.playing`): blue border and `rgba(110,168,255,.08)` highlight. Not yellow.
- Blue is the color of selection and playhead, functional like timeline data colors. Blue is absent from the rest of the chrome: this refines the "синий в хроме нельзя" rule in "Можно / нельзя".
- "Like X" = take exactly what is named (border, color, icon); do not change content or layout.

### Deletion and trash

- Delete = trash icon (`trash`). The `x` cross is only for "close window" and "remove a mark, tag or pair from the queue".
- Clip-list rows have no own delete button: tick them → "Удалить выбранные" in the header. On steps 1, 2 and 3 one set in the header: "Корзина" (icon `bin` and text) and "Удалить выбранные" (square, `trash` icon), both in a frame.
- Delete = always to trash, which can be restored; together with sources — optional. A source needed by other clips is not deleted. There is no "убрать из списка".
- Emptying the trash permanently — only in ⚙ → "Инструменты", next to "Временные файлы": trash files are needed to retrain the program.

### Lists

- The "last worked" mark — class `.cur` (white stripe on the left) on clips at all three steps and on podcasts (`.podrow`); survives F5.
- New clips join the list in queue order, not in readiness order.

### Menus and fields

- A dropdown is its own menu, not the system `<select>`, where styling or loading is needed: `.spkpick` (clip speaker), `.podmenu` (podcast track). An open menu sits above sticky panels: `z-index:var(--z-pop)`. Closing is one mechanism (`dropdownBind`, `20-widgets.js`): a click outside, Esc (focus goes back to the button) and focus moving to another element close it; only one menu is open at a time (the speaker list).
- Rows of the same structure (camera folders) — one grid `.camgrid`; columns are the same for all rows.
- Big windows (podcast, step-2 inserts, AE preview) share one shell: `.modal.fill94` (94vh, column) and `.mbody.fill`. Modifiers: `.cropped` — overflow hidden, only the step-2 inserts window (`:not(.aemode)`); `.scroll` — the podcast body scrolls; `.tight` — 12 px top and bottom (AE keeps 20). There are no copies of the window rule.
- Cut-page blocks (Google Drive, podcast) — ordinary cards, not collapsible; hidden in ⚙ → "Нарезка" → "Страница нарезки".
- "!" — centered in the circle: `.i{line-height:14px}`.

## Можно / нельзя

**Можно (и нужно):**
- Хеарлайн `#212121` как главный структурный элемент — граница у всего.
- Uppercase + letter-spacing для заголовков вместо жирного.
- Золото — исключительно контуры иконок и декоративные «◆».
- Зелёные маркеры готовности везде, где юзер «поработал».

**Нельзя:**
- Тени, градиенты, цветные заливки под текстом (кроме белой primary-пилюли,
  жёлтых чипов-слов и цветных блоков таймлайна — это данные).
- Жирные заголовки; кегль <11px; инлайн-простыни справки.
- Эмодзи-иконки; синий/мультиколор в хроме (синий — только выбор и плейхед таймлайна, см. «Единый вид»).
- Скругления >8px где угодно, кроме пилюль.
- Новые пер-клип кнопки без явной просьбы юзера.

## Компактная панель свойств (стиль)

Инспектор свойств в стиле After Effects / Premiere Effect Controls — осознанное исключение
из правила «контролы от `--h` 40px»: иначе 80+ параметров стиля занимали бы 3000+ пикселей
высоты. Где применяется — **только `#stpanel`** (дерево настроек внутри `#stylebox`);
остальной интерфейс живёт по общим высотам.

- Строка: высота 24px (compact dense controls), flex, gap 6px, отступ уровня 14px, hover-фон `#171717`.
- Иерархия слоёв и групп с шевронами разворота (`sttw`), состояние раскрытия — в localStorage.
- Драг чисел (drag-to-scrub) с пунктирным подчёркиванием и переходом в инпут по клику.
- Inline-слайдеры по раскрытию (отдельная компактная строка 20px).
- Угловой dial 32px для углов градиента и теней.
- Точки отличия от родителя (6px, контур `--iron`, заполненная `--tx`) с кликом для сброса —
  НЕ зелёные: зелёный `--ok` в интерфейсе значит «готово», а не «изменено» (правило №1).

## Чек-лист для новых фич UI

1. Справка новой фичи — в «!»-тултип, не в текст на экране.
2. Состояние «сделано» — зелёным по паттерну `.tag.ok` / `.ready`.
3. Одна primary-пилюля на экран, остальное ghost.
4. Иконка — из `IC{}` (добавить контурную, если нет), не эмодзи.
5. Кликабельные не-кнопки: `tabindex="0" role="button"` (Enter/Space уже работают).
6. Цвета — только из токенов `:root`; новые цвета не вводить.
7. Радиус и высота — только из токенов (`--r`/`--r-sm`/`--r-pill`, `--h`/`--h-sm`).
   Инлайн-`border-radius` и вертикальные паддинги для высоты — нельзя.

## Доступность — обязательный минимум

1. **Ничего не прятать через `display:none`, если это контрол.** Радио сегментов
   (`.seg input`) скрыты визуально (`position:absolute;opacity:0`), но остаются в
   tab-порядке: с `display:none` число камер и вкладки панелей нельзя было
   переключить с клавиатуры вообще.
2. **Иконочная кнопка обязана иметь имя** — `aria-label` с коротким ДЕЙСТВИЕМ
   («Закрыть», «Настройки ИИ»), а не абзац справки. Абзац живёт в «!»-тултипе рядом.
3. **Модалка забирает фокус** (`openModal`), держит его по кругу на Tab и возвращает
   на место при закрытии.
4. **Несохранённое не выбрасывать молча.** Окно с ручной правкой (нарезка,
   раскладка камер) при закрытии спрашивает — см. `modalDirty`.
5. **Длинная задача блокирует свой запуск повторно** (`uiBusyGuard`): оверлей
   прогресса сворачивается, и без флага второй клик стартовал параллельный проход.
6. **«!»-подсказка — плавающий `#tipbox`**, а не `::after` внутри «!»:
   псевдоэлемент обрезался скролл-контейнерами и уезжал за правый край окна.
7. **Справка — `data-t`, не нативный `title`.** `title` всплывает через секунду,
   не стилизован и не показывается при фокусе с клавиатуры. Он остаётся ТОЛЬКО
   для данных: полный путь обрезанного имени, тайминги блока таймлайна,
   score варианта из базы.
8. **Пробел на кнопке принадлежит кнопке** (`spaceOnControl`): модалки с плеером
   ловят пробел как play/pause, и на сфокусированном чипе слова выходило два
   действия сразу. Исключение — чекбокс: на нём пробел намеренно отдан плееру.
9. **Модалка — `role="dialog"` + `aria-modal="true"` + имя**; вкладки —
   `aria-selected`; прогресс — `aria-live` (иначе смена этапа не озвучивается вовсе).
10. **`.i[data-t]`, нарисованный динамически, надо «вооружить»** — `tipArm(root)`
    после отрисовки (и он же зовётся в `openModal`). Разовый проход на boot их
    не видит.

Доступность, токены, радиусы и кегль стережёт `tests/test_ui_static.py` —
статические проверки по `app.css`/`app/*.js`/`index.html`, гонять вместе
с остальными тестами.
