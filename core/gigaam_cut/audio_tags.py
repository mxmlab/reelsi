# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Метки звука к фразам решения нарезки: как фраза ЗВУЧИТ, а не только что в ней сказано.

Владелец выбирает дубль на слух, а модель решения видит только текст. Замер 25.10
(стенд `cutcheck/audio_bench.py`): если подать расшифровку фразами с
метками звука, ошибок на −21 % (240 → 190 на 5 клипах × 2 прогона). Поэтому
каждая фраза получает метки ⟨…⟩: эмоционально, громко/тихо, живая интонация/монотонно,
быстро/медленно. Формулы здесь — ЭТАЛОН стенда, перенесены один в один: что меняется
в стенде, меняется и здесь.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Sequence

from core.app_meta import console_emit, wrap_emit
from core.applog import get_logger

log = get_logger(__name__)

# Граница фразы: пауза между словами не короче этого — новая фраза (замер 25.10).
PAUSE_S = 0.3
# Частота дискретизации звука фраз: тот же 16 кГц, что у wav пайплайна (замер 25.10).
SR = 16000
# Эмоция фразы (1 − p(neutral)) от этого порога — метка «эмоционально» (замер 25.10).
EMO_TAG_MIN = 0.5
# Окно эмоции: короче этого — эмоцию не считаем (как в стенде, замер 25.10).
EMO_MIN_WIN_S = 0.3
# Окно эмоции не короче этого: короткую фразу дополняем до 0.4 с (как в стенде).
EMO_PAD_S = 0.4
# z-оценка по клипу: |z| от этого порога — метка громко/тихо, живая/монотонно,
# быстро/медленно (замер 25.10, −21 % ошибок).
Z_TAG_MIN = 0.8
# Меньше стольких значений по клипу — z-меток нет: медиана и std ничего не значат.
Z_MIN_N = 3
# Тон фразы берём, если в ней не меньше стольких озвученных кадров.
LIVE_MIN_FRAMES = 5
# Темп (слогов в секунду речи) — только если речи во фразе больше этого (с).
TEMPO_MIN_SPEECH_S = 0.15
# Опорная частота для полутонов тона (Гц) — как в стенде.
F0_REF_HZ = 100.0

VOWELS = set("аеёиоуыэюяaeiouy")

_TAG_RE = re.compile(r"⟨[^⟩]*⟩")


def phrases(words: Sequence[dict[str, Any]]) -> list[list[int]]:
    """Индексы слов по фразам: новая фраза — там, где пауза >= PAUSE_S."""
    if not words:
        return []
    segs: list[list[int]] = []
    cur = [0]
    for i in range(1, len(words)):
        if words[i]["start"] - words[i - 1]["end"] >= PAUSE_S:
            segs.append(cur)
            cur = [i]
        else:
            cur.append(i)
    segs.append(cur)
    return segs


def _load_emo_or_none(emit: Callable[..., Any]) -> Any | None:
    """Модель эмоций или None, если её не загрузить (нет gigaam, сервиса и весов).

    Без эмоции остальные метки считаем: громкость, тон и темп работают без неё.
    Причину пишем в лог, нарезку не роняем.
    """
    from core import emphasis as E
    from core.umsg import ReelsiError
    try:
        return E.load_emo_model()
    except ReelsiError:
        raise                              # сервиса нет — задача падает (30.10), а не режет без эмоции
    except Exception as ex:
        emit("  эмоция фраз не посчитана ({причина}) — метки громкости, тона и темпа есть",
             причина=f"{type(ex).__name__}: {str(ex)[:120]}", flush=True)
        return None


def _features(wav_path: str, words: Sequence[dict[str, Any]], emit: Callable[..., Any]) -> list[dict[str, Any]]:
    import librosa
    import numpy as np
    from core import emphasis as E

    # Весь wav читаем один раз: времена слов уже в его координатах, сдвига нет.
    y, sr_raw = librosa.load(wav_path, sr=SR, mono=True)
    sr = int(sr_raw)                      # librosa отдаёт частоту как число с плавающей точкой по типу
    track = E.tone_track(y, sr)
    model = _load_emo_or_none(emit)
    rows: list[dict[str, Any]] = []
    try:
        for seg in phrases(words):
            a, b = words[seg[0]]["start"], words[seg[-1]]["end"]
            s0, s1 = int(a * sr), int(b * sr)
            emo = None
            if model is not None:
                win = y[s0:max(s1, s0 + int(EMO_PAD_S * sr))]
                if len(win) >= int(EMO_MIN_WIN_S * sr):
                    emo = E.emotion_score(E.emotion_probs(win, model, sr))
            f0a, f0b = s0 // track.hop, s1 // track.hop
            db = track.rms_db[f0a:f0b]
            vo = track.voiced[f0a:f0b]
            f0 = track.f0[f0a:f0b][vo] if len(vo) else []
            loud = float(np.percentile(db[vo], 75)) if len(vo) and vo.any() else None
            semis = 12 * np.log2(np.asarray(f0) / F0_REF_HZ) if len(f0) >= LIVE_MIN_FRAMES else None
            live = float(np.std(semis)) if semis is not None else None
            syl = sum(ch in VOWELS for i in seg for ch in words[i]["w"].lower())
            speech = sum(words[i]["end"] - words[i]["start"] for i in seg)
            tempo = syl / speech if speech > TEMPO_MIN_SPEECH_S else None
            rows.append({"seg": seg, "emo": emo, "loud": loud, "live": live, "tempo": tempo})
    finally:
        if model is not None:
            E.release_emo(model)
    return rows


def phrase_features(wav_path: str, words: Sequence[dict[str, Any]],
                    emit: Callable[..., Any] = console_emit) -> list[dict[str, Any]] | None:
    """Признаки звука по фразам: {"seg", "emo", "loud", "live", "tempo"} на каждую фразу.

    Любой сбой расчёта (битый wav, ошибка модели) — строка в лог и None: нарезка идёт
    по одному тексту, как до меток. Исключение наружу не идёт.
    """
    emit = wrap_emit(emit)
    try:
        return _features(wav_path, words, emit)
    except Exception as ex:
        log.warning("метки звука не посчитаны: %s", ex, exc_info=True)
        emit("  метки звука не посчитаны ({причина}) — решение по одному тексту",
             причина=f"{type(ex).__name__}: {str(ex)[:120]}", flush=True)
        return None


def _z(vals: Sequence[float | None]) -> list[float | None]:
    """z-оценка по клипу: (v − медиана) / std; меньше Z_MIN_N значений — все None."""
    import numpy as np
    xs = [v for v in vals if v is not None]
    if len(xs) < Z_MIN_N:
        return [None] * len(vals)
    m, s = float(np.median(xs)), float(np.std(xs)) or 1.0
    return [None if v is None else (v - m) / s for v in vals]


def tagged_text(words: Sequence[dict[str, Any]], rows: Sequence[dict[str, Any]]) -> str:
    """Фразы по строкам; после фразы — метки звука в ⟨…⟩. Без меток строка голая."""
    zl = _z([r["loud"] for r in rows])
    zv = _z([r["live"] for r in rows])
    zt = _z([r["tempo"] for r in rows])
    lines = []
    for r, lo, li, te in zip(rows, zl, zv, zt):
        tags = []
        if r["emo"] is not None and r["emo"] >= EMO_TAG_MIN:
            tags.append("эмоционально")
        if lo is not None and abs(lo) >= Z_TAG_MIN:
            tags.append("громко" if lo > 0 else "тихо")
        if li is not None and abs(li) >= Z_TAG_MIN:
            tags.append("живая интонация" if li > 0 else "монотонно")
        if te is not None and abs(te) >= Z_TAG_MIN:
            tags.append("быстро" if te > 0 else "медленно")
        text = " ".join(words[i]["w"] for i in r["seg"])
        lines.append(text + (" ⟨" + ", ".join(tags) + "⟩" if tags else ""))
    return "\n".join(lines)


def strip_tags(text: str) -> str:
    """Убрать метки ⟨…⟩ из ответа модели: их слова не должны лечь в выравнивание."""
    return _TAG_RE.sub(" ", text)
