# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Промпты решения и разбор ответа модели: разметка.

Модель возвращает ВЕСЬ текст, заключив в [ ] то, что выкинуть: позиция реза
задана самим текстом, арифметики нет вообще, и решение целиком смысловое
(важно, когда спикер повторяет фразу по 5 раз, каждый раз начиная с другого
слова — под такое правил в коде не напишешь). Личная поправка спикера
(`hint`) добавляется через tune._sys.
"""
from __future__ import annotations
import base64
import difflib
import os
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Sequence
from core import aicut
from core.app_meta import console_emit, env, wrap_emit
from .takes import _tok, _words_text
from .audio_tags import strip_tags

from .tune import _ranges, _sys
from core.umsg import ReelsiError
# Размышления ТОЛЬКО для шага нарезки (жёлтым/вставкам/интро они не нужны — там
# reasoning жёг весь бюджет, см. ARCHITECTURE). Замер на C1353, режим разметки:
# без размышлений модель систематически брала в скобки ПОЗДНИЙ заход дубля и
# уносила с ним уникальное продолжение; с medium — все скобки встали на ранние
# заходы, а чистовые остались целыми. Плата: 130с против 12с на клип.
# Уровень берём из настроек шага «Нарезка» (UI), env — только для тестов.
def _decide_reasoning(step: str = "cut") -> Any:
    return env("DECIDE_REASONING") or aicut.step_reasoning(step)
DECIDE_MARKUP_SYS = (
    "Ты — редактор talking-head видео. Тебе дана ПОЛНАЯ пословная расшифровка "
    "ролика (без знаков препинания, как услышала модель). Верни ЭТОТ ЖЕ ТЕКСТ "
    "ЦЕЛИКОМ, слово в слово, ничего не переписывая и не пропуская, но ЗАКЛЮЧИ В "
    "КВАДРАТНЫЕ СКОБКИ [ ] всё, что надо ВЫКИНУТЬ из ролика.\n"
    "ЖЕЛЕЗНЫЕ ТРЕБОВАНИЯ К ФОРМАТУ:\n"
    "- текст возвращается ПОЛНОСТЬЮ, от первого слова до последнего, в том же "
    "порядке и в той же орфографии — включая оборванные слова («произво», «воло») "
    "и ошибки распознавания. НИЧЕГО не исправляй, не дописывай окончания, не "
    "добавляй запятые и точки;\n"
    "- единственное, что ты добавляешь, — скобки [ ] вокруг выкидываемых кусков. "
    "Скобки всегда парные;\n"
    "- если выкидывать нечего — верни текст без единой скобки.\n"
    "ЧТО ЗАКЛЮЧАТЬ В СКОБКИ:\n"
    "- ПЕРЕСЪЁМКИ — ПРОЦЕДУРА. 1) Пройди весь текст и найди ВСЕ соседние "
    "группы близких или перекрывающихся заходов одной реплики; далёкое "
    "повторение после законченной мысли не группа. 2) Посчитай заходы каждой "
    "группы; перечисление, анафора, параллель и антитеза не группа, если обе "
    "части имеют самостоятельную мысль. 3) Оставь РОВНО ОДИН самый полный и "
    "чистый заход: обычно последний, но при обрыве, недосказанном слове, "
    "запинке или NG оставь предыдущий полный; при равной полноте оставь "
    "последний. 4) Остальные заходы заключи в скобки ЦЕЛИКОМ, без островков; "
    "уникальные слова и продолжения вне повторяемой реплики сохрани. 5) Сделай "
    "финальный аудит: в настоящей группе остался один полный заход, уникальные "
    "продолжения, перечисления и антитезы сохранены; совпадение двух слов не "
    "группа.\n"
    "- ПЕРЕЧИСЛЕНИЕ И ПАРАЛЛЕЛЬ — НЕ ПЕРЕСЪЁМКА, скобок в них нет. Если "
    "одинаковое начало продолжается РАЗНЫМ содержанием («многие думают так-то, "
    "многие думают так-то», «где он сделал вот это а где он сделал другое», "
    "«сначала одно а потом другое»), это параллельная конструкция: оставляй ОБЕ "
    "половины целиком. Союз НЕ обязателен — анафора строится и без него "
    "(«кто то испытывает сильный голод, кто то переносит препарат спокойнее»). "
    "Пересъёмка выглядит иначе — у брошенного захода нет своей мысли, он "
    "обрывается на паразите или на полуслове;\n"
    "- АНТИТЕЗА — тоже не пересъёмка. Если второй заход ОТРИЦАЕТ первый "
    "(«мы думаем, что вот это правильно — нет, вот это правильно», «это не "
    "безопасно, а наоборот опасно»), первая половина — посылка, без неё вторая "
    "бессмысленна: оставляй ОБЕ половины целиком;\n"
    "- склейка должна читаться как связная речь: смотри, что стоит СЛЕВА и "
    "СПРАВА от скобок, и следи, чтобы оставшееся стыковалось по смыслу и "
    "грамматике, без обрубков и без повторов;\n"
    "- слова-паразиты («ну», «вот», «короче», «ээ», «мм»), запинки, ложные "
    "старты, брошенные на полуслове мысли;\n"
    "- NG-реплики («стоп», «давай заново», «блин забыл»), мат, оффтопик, куски "
    "не по теме ролика, бред распознавания;\n"
    "- ОДНО И ТО ЖЕ содержание, сказанное дважды разными словами — оставь тот "
    "вариант, который звучит чище и полнее.\n"
    "ЧТО НЕ ТРОГАТЬ: уникальные мысли, факты, цифры, названия, выводы, призывы, "
    "хук в начале ролика и призыв к действию в конце — если они сказаны один раз "
    "и не бракованы.\n"
    "ПРИМЕР (кусками с разных мест, чистовой — последний):\n"
    "вход: попадая в организм диси попадая в организм дисип нормализует "
    "естественную архитектуру сна\n"
    "ответ: [попадая в организм диси] попадая в организм дисип нормализует "
    "естественную архитектуру сна\n"
    "ПРИМЕР (перечисление — ни одной скобки):\n"
    "вход: где он сделал вот это а где он сделал другое\n"
    "ответ: где он сделал вот это а где он сделал другое\n"
    "ПРИМЕР (антитеза — ни одной скобки):\n"
    "вход: мы думаем что вот это правильно нет вот это правильно\n"
    "ответ: мы думаем что вот это правильно нет вот это правильно\n"
    "ПРИМЕР (последний заход оборван — оставить предыдущий полный):\n"
    "вход: мы обсуждали новый проект мы обсуждали новый про\n"
    "ответ: мы обсуждали новый проект [мы обсуждали новый про]\n"
    "ПРИМЕР (перефразировка с перекрытием — оставить один самый полный):\n"
    "вход: это помогает коже это средство помогает коже и волосам\n"
    "ответ: [это помогает коже] это средство помогает коже и волосам\n"
    "ПРИМЕР (перечисление и антитеза — групп нет):\n"
    "вход: сначала проверяем кожу потом волосы это не вредно а полезно\n"
    "ответ: сначала проверяем кожу потом волосы это не вредно а полезно\n"
    "Обязательно верни top-level duplicate_groups: для каждой группы объект с "
    "takes (integer >= 2), kept (integer >= 1, номер захода слева, 1-based) и "
    "reason (string). Не повторяй в metadata тексты заходов. Если групп нет, "
    "верни []. Metadata не разрешает переписывать или сокращать text.\n"
    "Возвращай СТРОГО JSON: {\"text\": \"весь текст со скобками\", "
    "\"notes\": \"кратко что и почему выкинул\", \"duplicate_groups\": []}."
)
DECIDE_MARKUP_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "notes": {"type": "string"},
        "duplicate_groups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "takes": {"type": "integer", "minimum": 2},
                    "kept": {"type": "integer", "minimum": 1},
                    "reason": {"type": "string"},
                },
                "required": ["takes", "kept", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["text", "notes", "duplicate_groups"],
    "additionalProperties": False,
}


def parse_markup(text: str | None) -> list[tuple[str, bool]]:
    """Размеченный моделью текст -> [(токен, выкинуть?)]. Скобки [ ] могут быть
    не закрыты (модель оборвалась) — тогда всё до конца считается вырезанным."""
    out, depth = [], 0
    for chunk in re.findall(r"[\[\]]|[а-яёa-zA-Z0-9]+", text or "", re.I):
        if chunk == "[":
            depth += 1
        elif chunk == "]":
            depth = max(0, depth - 1)
        else:
            out.append((_tok(chunk) or chunk.lower(), depth > 0))
    return out
# Минимальная доля слов ролика, найденных в ответе модели (0..1).
# Если совпало меньше — модель вернула отказ, пустышку или текст из другого ролика;
# пустой drop при этом маскирует сбой под «резать нечего».
MIN_COVER = 0.5
# Если модель не нашла что вырезать (drop пуст), ответ обязан содержать почти
# весь текст ролика. Иначе обрыв по лимиту вывода на середине текста без скобок
# ошибочно сочтётся за решение «оставить всё как есть».
MIN_COVER_NO_CUT = 0.9


def align_markup(words: Sequence[Any], marked: Sequence[tuple[str, bool]], emit: Callable[..., Any] = console_emit) -> tuple[set[int], float]:
    """Наложить разметку модели на НАШИ слова (у нас тайминги, у неё — решение).

    Модель обязана вернуть текст дословно, но может подправить окончание,
    пропустить слово или, наоборот, что-то вставить. Поэтому выравниваем
    difflib-ом: где токены совпали — переносим флаг «выкинуть»; где модель
    напутала — слово ОСТАЁТСЯ (лучше оставить лишнее, чем молча вырезать то,
    чего модель не показывала). Возвращает (drop:set, покрытие 0..1)."""
    emit = wrap_emit(emit)
    ours = [_tok(w["w"]) for w in words]
    theirs = [t for t, _ in marked]
    flags = [f for _, f in marked]
    drop, matched = set(), 0
    sm = difflib.SequenceMatcher(None, ours, theirs, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            continue
        matched += i2 - i1
        for k in range(i2 - i1):
            if flags[j1 + k]:
                drop.add(i1 + k)
    cover = matched / max(1, len(ours))
    if cover < 0.95:
        emit("  разметка: совпало {pct:.0f}% слов — остальные оставлены как есть",
             pct=100 * cover, flush=True)
    return drop, cover


# Абзац system про метки звука ⟨…⟩ (замер 25.10, стенд audio_bench.py — дословно).
AUDIO_SYS = (
    "\n\nЗВУК. Расшифровка разбита на фразы по паузам (одна фраза — одна строка). После фразы в ⟨ ⟩ "
    "может стоять, как она ЗВУЧИТ относительно остального ролика: эмоционально, громко/тихо, живая "
    "интонация/монотонно, быстро/медленно. Метки нет — фраза звучит обычно. Владелец выбирает дубль НА "
    "СЛУХ: из нескольких заходов одной мысли оставляет тот, что звучит увереннее и живее, без запинки и "
    "без сбившейся интонации, даже если он не последний. Используй метки, чтобы выбрать заход. Метки ⟨ ⟩ "
    "и переносы строк в ответ НЕ переписывай: верни только слова со скобками [ ]."
)

# Абзац system для пути «звук» (замер 25.10, стенд argon_cut.py — дословно). Модель слушает
# весь клип сама, поэтому метки ⟨ ⟩ здесь не нужны и не шлются: звук уходит целиком.
AUDIO_NOTE = ("\n\nК расшифровке приложен ЗВУК этого ролика. Слушай его: дубль владелец выбирает на слух — "
              "оставляет тот заход, что звучит чище и увереннее, без оговорки и запинки. Текст в ответе "
              "возвращай ДОСЛОВНО по расшифровке (не по тому, что слышишь): те же слова, тот же порядок.")


def clip_mp3_b64(wav_path: str, t0: float, t1: float) -> str:
    """Отрезок wav [t0, t1] как mp3 (моно, 16 кГц, 48 кбит/с) в base64 — звук для модели пути «звук».

    Временный mp3 лежит рядом с wav (в рабочем каталоге ролика) и удаляется сразу после чтения.
    Звук не логируется: в ошибке только код возврата ffmpeg.
    """
    fd, fn = tempfile.mkstemp(suffix=".mp3", dir=os.path.dirname(os.path.abspath(wav_path)))
    os.close(fd)
    try:
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, t0):.2f}",
                            "-t", f"{max(0.0, t1 - t0):.2f}", "-i", wav_path,
                            "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", fn],
                           capture_output=True, timeout=600)
        if r.returncode != 0:
            raise ReelsiError(f"ffmpeg не смог вырезать звук для модели (код {r.returncode})")
        with open(fn, "rb") as f:
            return base64.b64encode(f.read()).decode("ascii")
    finally:
        try:
            os.remove(fn)
        except OSError:
            # файла уже нет (ffmpeg не создал его) — удалять нечего, это не сбой нарезки
            pass


def _src_name(audio: tuple[str, str] | None) -> str:
    """Имя решения в логе и cutlog: «звук» на пути со звуком, «27b» — на тексте (как было)."""
    return "звук" if audio is not None else "27b"


def decide_markup(words: Sequence[Any], full_text: str, model: str | None = None, emit: Callable[..., Any] = console_emit, silence_bounds: Any = None, audio_text: str | None = None,
                  audio: tuple[str, str] | None = None) -> tuple[set[int], set[int], str, list[dict[str, Any]]]:

    """Модель возвращает ВЕСЬ текст ролика, заключив в [ ] то, что надо выкинуть.
    Никакой арифметики и никакого поиска цитат: позиция куска задана самим
    текстом, а тайминги мы берём из своих слов. Смысловые решения целиком на
    модели — код только выравнивает её ответ на наш пословный поток.

    audio_text — расшифровка фразами с метками звука (audio_tags.tagged_text).
    Задана — модель видит метки и правило AUDIO_SYS; метки из её ответа снимаем
    до выравнивания. Не задана — запрос тот же, что был до меток.

    audio — путь «звук»: (base64, формат) отрезка клипа. Модель шага cut_audio слушает
    ролик и читает ту же сплошную расшифровку, что и без меток; правило AUDIO_NOTE.
    Метки звука на этом пути не считаются. audio и audio_text вместе — ошибка: это разные пути."""
    if audio is not None and audio_text is not None:
        raise ValueError("audio и audio_text задаются вместе: это разные пути решения нарезки")
    emit = wrap_emit(emit)
    src = _src_name(audio)
    text_in = " ".join(w["w"] for w in words) if audio_text is None else audio_text
    user = ("ПОЛНАЯ расшифровка ролика:\n" + text_in +
            "\n\nВерни этот же текст целиком, заключив в [ ] всё, что выкинуть.")
    if audio is not None:
        system = _sys(DECIDE_MARKUP_SYS) + AUDIO_NOTE
    else:
        system = _sys(DECIDE_MARKUP_SYS) if audio_text is None else _sys(DECIDE_MARKUP_SYS) + AUDIO_SYS
    # бюджет: сам текст (~12 токенов на слово) + место на размышления
    step = "cut_audio" if audio is not None else "cut"
    lvl = _decide_reasoning() if audio is None else _decide_reasoning("cut_audio")
    # Аргументы вызова на пути «текст» — ровно прежние (без audio): тесты и прогоны видят то же.
    extra: dict[str, Any] = {} if audio is None else {"audio": audio}
    data = aicut._ask_json(system, user, DECIDE_MARKUP_SCHEMA, model=model,
                           max_tokens=aicut.reason_budget(max(2000, len(words) * 12), lvl),
                           emit=emit, temperature=0.2, reasoning=lvl,
                           profile=aicut.step_profile(step), step="cut-audio" if audio is not None else "cut-markup",
                           **extra)
    # Metadata нужна только для диагностики: источником резов остаётся text.
    groups = []
    raw_groups = data.get("duplicate_groups", []) if isinstance(data, dict) else []
    if not isinstance(raw_groups, list):
        raw_groups = []
    for item in raw_groups:
        if not isinstance(item, dict):
            continue
        takes, kept_take, reason = item.get("takes"), item.get("kept"), item.get("reason")
        if (type(takes) is not int or takes < 2 or type(kept_take) is not int or
                kept_take < 1 or kept_take > takes or not isinstance(reason, str)):
            continue
        groups.append((takes, kept_take, " ".join(reason.split())[:120]))
    summary = "; ".join(f"{takes}→{kept_take}/{reason}" for takes, kept_take, reason in groups)
    emit(f"duplicate_groups: {len(groups)}{f' ({summary})' if summary else ''}", flush=True)
    raw_text = data.get("text", "") if isinstance(data, dict) else ""
    if audio_text is not None:
        raw_text = strip_tags(raw_text)
    marked = parse_markup(raw_text)
    drop, cover = align_markup(words, marked, emit=emit)
    min_cover = MIN_COVER_NO_CUT if not drop else MIN_COVER
    if cover < min_cover:
        raise ReelsiError(
            f"ответ модели не про этот ролик (совпало {100 * cover:.0f}%) — "
            f"ничего не перезаписываю — прошлая нарезка цела. "
            f"Проверь модель и промпт в настройках ⚙ и запусти ещё раз.")
    kept = set(i for i in range(len(words)) if i not in drop)
    cutlog = [{"t0": round(words[a]["start"], 2), "t1": round(words[b]["end"], 2),
               "text": _words_text(words, a, b),
               "reason": f"слова (GigaAM + {src}, разметка)", "source": f"{src} (разметка)"}
              for a, b in _ranges(sorted(drop))]
    emit("GigaAM+{src} (разметка): выкинуто слов {drop} из {total} "
         "({ranges} диапазонов, совпало {pct:.0f}%). notes: {notes}",
         src=src, drop=len(drop), total=len(words), ranges=len(_ranges(sorted(drop))),
         pct=100 * cover, notes=data.get('notes', '') if isinstance(data, dict) else '', flush=True)
    return kept, drop, data.get("notes", "") if isinstance(data, dict) else "", cutlog


def decide_markup_voted(words: Sequence[Any], full_text: str, model: str | None = None, emit: Callable[..., Any] = console_emit, silence_bounds: Any = None, votes: int = 1, audio_text: str | None = None,
                        audio: tuple[str, str] | None = None) -> tuple[set[int], set[int], str, list[dict[str, Any]]]:
    """Голосование прогонов `decide_markup`: слово вырезается, если за вырез проголосовало
    БОЛЬШЕ половины удачных прогонов (`votes_drop * 2 > n_ok`).

    Зачем: модель решения шумит от прогона к прогону (тот же промпт то оставит кусок,
    то вырежет). Замер на 70 клипах с эталоном правок: большинство из трёх прогонов даёт
    ошибок на 12 % меньше. Для двух прогонов это «вырезать, только если оба вырезали».
    Прогон с ошибкой голоса не даёт; упали все — пробрасываем ошибку первого.
    votes <= 1 — ровно один вызов `decide_markup`, без потоков и без строки лога.
    """
    # Без метки звука вызов остаётся прежним (без лишнего аргумента): тесты и прогоны без меток
    # видят ровно те же параметры, что раньше.
    if audio is not None and audio_text is not None:
        raise ValueError("audio и audio_text задаются вместе: это разные пути решения нарезки")
    extra: dict[str, Any] = {} if audio_text is None else {"audio_text": audio_text}
    if audio is not None:
        extra = {"audio": audio}
    if votes <= 1:
        return decide_markup(words, full_text, model=model, emit=emit, silence_bounds=silence_bounds, **extra)
    emit = wrap_emit(emit)
    with ThreadPoolExecutor(max_workers=votes) as pool:
        futs = [pool.submit(decide_markup, words, full_text, model, emit, silence_bounds, **extra)
                for _ in range(votes)]
        results: list[tuple[set[int], set[int], str, list[dict[str, Any]]]] = []
        errors: list[BaseException] = []
        for fut in futs:
            try:
                results.append(fut.result())
            except Exception as ex:
                # Упавший прогон голоса не даёт, но виден в логе: иначе «голосование 2 из 3»
                # выглядело бы как обычная работа, а причина сбоя модели терялась.
                errors.append(ex)
                emit("  прогон решения не удался: {err}", err=f"{type(ex).__name__}: {str(ex)[:120]}")
    if not results:
        raise errors[0]
    n_ok = len(results)
    drop = set(i for i in range(len(words))
               if sum(1 for r in results if i in r[1]) * 2 > n_ok)
    kept = set(i for i in range(len(words)) if i not in drop)
    # cutlog пересобираем из ИТОГОВОГО drop тем же способом, что в decide_markup:
    # потребители cutlog не должны заметить, голосовали или нет.
    src = _src_name(audio)
    cutlog = [{"t0": round(words[a]["start"], 2), "t1": round(words[b]["end"], 2),
               "text": _words_text(words, a, b),
               "reason": f"слова (GigaAM + {src}, разметка)", "source": f"{src} (разметка)"}
              for a, b in _ranges(sorted(drop))]
    emit("голосование: {ok} из {n} прогонов, выкинуто слов {drop} из {total}",
         ok=n_ok, n=votes, drop=len(drop), total=len(words), flush=True)
    return kept, drop, results[0][2], cutlog
