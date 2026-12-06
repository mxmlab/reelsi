# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Края кусков по звуку голоса — как режет владелец (ступень «Края по звуку»).

Откуда правило. Владелец почти в каждом клипе подрезает край куска на ~0.12 с
(выдох после фразы, хвост) и вырезает вдохи в паузах. Стенд на 56 его клипах
(`vadbench/edge_rule.py`, режим `old`; маска — `probs.volume` и
`run_grid.make_mask`, 28.10) выбрал правило громкости: кадр 10 мс — «речь», если
громче медианы речи клипа − 22 дБ; край ставится в 45 мс до начала речи и в 160 мс
после её конца; участок без речи внутри куска длиннее 0.3 с вырезается. На
проверке: −42 % и −46 % расхождения с его правками на двух спикерах стенда.

Этот модуль — перенос стенда один в один: на тех же входах тот же результат.
Сверка с эталоном — в tests/test_edge_snap.py (копия функций стенда лежит в
tests/fixtures/edge_rule_ref.py). Менять константы или порядок проверок можно
только вместе с пересчётом на стенде: иначе правило перестанет совпадать с тем,
что выбрал владелец.

Ступень в pipeline поверх `snap_keep` только подрезает края и режет дыры: куски
не расширяются за свои исходные края (`shrink_only`). Стенд расширял, и на живой нарезке
это возвращало в монтаж вырезанные паузы.

Кадры: кадр i = [FR·i, FR·(i+1)). Все времена — секунды.
"""
from __future__ import annotations

from typing import Any

import numpy as np
import soundfile as sf

SR = 16000
# Кадр маски 10 мс — как в стенде: мельче — шум, крупнее — не поймать край выдоха.
FR = 0.01
# Кусок короче 20 мс после подгона — не кусок, выкидываем (стенд MIN_PIECE).
MIN_PIECE = 0.02
# Окна поиска речи от края куска (стенд _tail_old / _head_old): хвост ищем
# назад на 0.8 с и вперёд на 0.25 с, голову — назад на 0.25 с и вперёд на 0.8 с.
TAIL_BACK = 0.8
TAIL_FWD = 0.25
HEAD_BACK = 0.25
HEAD_FWD = 0.8
# Край не схлопывается: кусок после подгона не короче 0.1 с (стенд, «+0.1»).
MIN_LEN = 0.1
# Дыра, которую режем, должна оставить после себя хотя бы 0.06 с (стенд, «c1 - c0 >= 0.06»):
# иначе кусок-огрызок между двумя дырами не нужен.
MIN_HOLE_PIECE = 0.06
# Разрывы речи короче 60 мс (6 кадров) заливаем: это провал внутри слова (смычка,
# стык слогов), а не пауза (стенд bridge, max_gap=6).
BRIDGE_GAP = 6
# Признаки громкости — ровно как probs.volume: окно 30 мс, шаг 10 мс, 16 кГц.
VOL_WIN = 480
VOL_HOP = 160
# Периодичность 60–400 Гц по автокорреляции; «речь для опорного уровня» — кадры
# с периодичностью выше 0.5 (голос, а не шум комнаты). Так берём медиану речи,
# а не медиану всего клипа, в котором полно тишины.
F0_MIN = 60
F0_MAX = 400
PERIODIC = 0.5
# Кадры обрабатываем пачками: на 10 минутах полный массив окон — сотни МБ.
_CHUNK = 20000
# Срезы доводки короче 40 мс в cuts.json не пишем: это шум округления границ.
MIN_CUT_LOG = 0.04


def _read_mono16k(wav_path: str) -> np.ndarray:
    """Звук как у tune._envelope (sf.read, среднее по каналам), в 16 кГц.

    Признаки стенда считались на 16 кГц. Нарезка подаёт именно 16 кГц, но если
    вход другой — приводим, иначе окно 30 мс означало бы другое время."""
    x, sr = sf.read(wav_path, dtype="float32")
    if x.ndim > 1:
        x = x.mean(1)
    if sr != SR:
        from math import gcd
        from scipy.signal import resample_poly
        g = gcd(SR, int(sr))
        x = resample_poly(x, SR // g, int(sr) // g).astype(np.float32)
    return x


def bridge(s: np.ndarray, max_gap: int = BRIDGE_GAP) -> np.ndarray:
    """Заливает разрывы речи короче max_gap кадров, стоящие между двумя участками речи."""
    s = s.copy()
    d = np.diff(np.concatenate([[1], s.astype(np.int8), [1]]))
    st = np.where(d == -1)[0]          # начало неречевого участка
    en = np.where(d == 1)[0]           # конец (исключая)
    for a, b in zip(st, en):
        if b - a < max_gap and a > 0 and b < len(s):
            s[a:b] = True
    return s


def speech_mask(wav_path: str, rel_db: float) -> np.ndarray:
    """Булева маска речи по кадрам 10 мс: кадр — речь, если громче опоры − rel_db.

    Опора — медиана громкости по кадрам с периодичностью голоса (если таких нет —
    медиана всех кадров). Потом заливаются короткие разрывы (bridge). Пустой
    массив — звук короче окна 30 мс: краёв двигать не по чему."""
    x = _read_mono16k(wav_path)
    n = (len(x) - VOL_WIN) // VOL_HOP
    if n <= 0:
        return np.zeros(0, dtype=bool)
    win = np.hanning(VOL_WIN)[None, :]
    rms_parts: list[np.ndarray] = []
    per_parts: list[np.ndarray] = []
    for k0 in range(0, n, _CHUNK):
        k1 = min(n, k0 + _CHUNK)
        idx = np.arange(VOL_WIN)[None, :] + VOL_HOP * np.arange(k0, k1)[:, None]
        fr = x[idx] * win
        rms_parts.append(10 * np.log10((fr ** 2).mean(1) + 1e-10))
        ac = np.fft.irfft(np.abs(np.fft.rfft(fr, 2 * VOL_WIN)) ** 2)[:, :VOL_WIN]
        ac = ac / (ac[:, :1] + 1e-12)
        per_parts.append(ac[:, SR // F0_MAX: SR // F0_MIN].max(1))
    # float32 — как в стенде: там кеш признаков лежит в float32, и сравнение с опорой
    # на границе порога решает те же кадры.
    rms = np.concatenate(rms_parts).astype(np.float32)
    per = np.concatenate(per_parts).astype(np.float32)
    sp = rms[per > PERIODIC]
    ref = np.median(sp) if len(sp) else np.median(rms)
    return bridge(rms > ref - rel_db)


def _frame_of(t: float) -> int:
    return int(np.floor(t / FR + 1e-9))


def _holes(new_a: float, new_b: float, s: np.ndarray, pad_head: float, pad_tail: float,
           G: float) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Дыры внутри куска: участок без речи между речью длиннее G режется до pad.

    Возвращает (куски, вырезанные дыры). Дыра у самого края куска — не дыра:
    край правит _tail_old / _head_old. Вырезанное считаем по (c0, c1), это
    то, что уйдёт из монтажа, — его видно в cutlog и в логе."""
    N = len(s)
    pieces: list[tuple[float, float]] = []
    cuts: list[tuple[float, float]] = []
    cur = new_a
    fa, fb = int(np.ceil(new_a / FR - 1e-9)), min(int(np.floor(new_b / FR + 1e-9)), N)
    if G != np.inf and fb - fa > 2:
        seg = s[fa:fb]
        d = np.diff(np.concatenate([[0], (~seg).astype(np.int8), [0]]))
        rs = np.where(d == 1)[0]
        re = np.where(d == -1)[0]
        for r0, r1 in zip(rs, re):
            if r0 == 0 or r1 >= len(seg):
                continue                # у края куска — правит правило края
            t0, t1 = (fa + r0) * FR, (fa + r1) * FR
            if (t1 - t0) <= G:
                continue
            # Хвост речи перед дырой отдаёт pad_tail, голова речи после дыры — pad_head:
            # это те же 160 и 45 мс, что у краёв куска, только внутри куска.
            c0, c1 = t0 + pad_tail, t1 - pad_head
            if c1 - c0 >= MIN_HOLE_PIECE and c0 > cur:
                pieces.append((cur, c0))
                cuts.append((c0, c1))
                cur = c1
    pieces.append((cur, new_b))
    return [(x, y) for x, y in pieces if y - x >= MIN_PIECE], cuts


def _tail_old(a: float, b: float, s: np.ndarray, N: int, pad_tail: float) -> float:
    """Конец куска: за последним кадром речи в окне, + pad_tail (стенд `_tail_old`)."""
    lo, hi = max(_frame_of(b - TAIL_BACK), 0), min(_frame_of(b + TAIL_FWD), N - 1)
    new_b = b
    if hi >= lo:
        i = hi
        while i >= lo and not s[i]:
            i -= 1
        if i >= lo:
            off = (i + 1) * FR
            new_b = min(off + pad_tail, b + TAIL_FWD)
            new_b = max(new_b, a + MIN_LEN)
    return new_b


def _head_old(a: float, b: float, s: np.ndarray, N: int, pad_head: float, new_b: float) -> float:
    """Начало куска: за первым кадром речи в окне, − pad_head (стенд `_head_old`)."""
    lo, hi = max(_frame_of(a - HEAD_BACK), 0), min(_frame_of(a + HEAD_FWD), N - 1)
    new_a = a
    if hi >= lo:
        i = lo
        while i <= hi and not s[i]:
            i += 1
        if i <= hi:
            on = i * FR
            new_a = max(on - pad_head, a - HEAD_BACK)
            new_a = min(new_a, new_b - MIN_LEN)
    return new_a


def snap_keep_stats(keep: list[tuple[float, float]], mask: np.ndarray, pad_head: float,
                    pad_tail: float, hole: float) -> tuple[list[tuple[float, float]], list[int], dict[str, Any]]:
    """Доводка keep по маске речи. Возвращает (новый keep, родители, статистика).

    Порт `predict(mode="old")` стенда и `parents`: дыра делит кусок надвое, и оба
    куска наследуют исходный индекс (камеру и её смену); кусок, который не
    выжил (короче MIN_PIECE), родителя не имеет. Статистика — для строки лога:
    краёв подрезано (кусок, у которого сдвинулся край), дыр вырезано и сколько
    секунд ушло. Пустая маска (звук короче окна) — keep без изменений."""
    stats: dict[str, Any] = {"edges": 0, "holes": 0, "sec": 0.0}
    N = len(mask)
    if N == 0:
        return [(float(a), float(b)) for a, b in keep], list(range(len(keep))), stats
    out: list[tuple[float, float]] = []
    parents: list[int] = []
    for pi, (a0, b0) in enumerate(keep):
        a, b = float(a0), float(b0)
        new_b = _tail_old(a, b, mask, N, pad_tail)
        new_a = _head_old(a, b, mask, N, pad_head, new_b)
        if new_b - new_a < MIN_PIECE:
            continue
        if new_a != a or new_b != b:
            stats["edges"] += 1
        pieces, cuts = _holes(new_a, new_b, mask, pad_head, pad_tail, hole)
        for p in pieces:
            out.append(p)
            parents.append(pi)
        stats["holes"] += len(cuts)
        stats["sec"] += sum(c1 - c0 for c0, c1 in cuts)
    return out, parents, stats


def snap_keep(keep: list[tuple[float, float]], mask: np.ndarray, pad_head: float, pad_tail: float,
              hole: float) -> tuple[list[tuple[float, float]], list[int]]:
    """Доводка keep по маске речи: (новый keep, родители) без статистики."""
    out, parents, _ = snap_keep_stats(keep, mask, pad_head, pad_tail, hole)
    return out, parents


def clamp_keep(keep: list[tuple[float, float]], parents: list[int],
               duration: float) -> tuple[list[tuple[float, float]], list[int]]:
    """Обрезка доводки по границам звука: кусок внутри [0, duration].

    Не часть правила стенда, а защита ступени: `snap_keep` может увести начало
    в минус (край уходит на pad_head до нуля клипа), а конец — за последний кадр
    файла (расширение хвоста). Вне звука резать нечего, поэтому обрезаем здесь, а
    не в snap_keep — сверка с эталоном стенда должна оставаться точной. Кусок,
    который после обрезки короче MIN_PIECE, выкидывается вместе с родителем."""
    out: list[tuple[float, float]] = []
    par: list[int] = []
    for (a0, b0), p in zip(keep, parents):
        a = max(0.0, float(a0))
        b = min(float(duration), float(b0))
        if b - a < MIN_PIECE:
            continue
        out.append((a, b))
        par.append(p)
    return out, par


def shrink_only(orig: list[tuple[float, float]], keep: list[tuple[float, float]],
                parents: list[int]) -> tuple[list[tuple[float, float]], list[int]]:
    """Ступень только подрезает края: кусок не выходит за свой исходный кусок-родитель.

    Зачем. Правило стенда (`snap_keep`) расширяет края: хвост ставит на 160 мс после
    речи, голову — на 45 мс до неё, а окно поиска речи заходит на 0.25 с за край
    куска. На одном из спикеров это растягивало куски обратно в паузы, которые подгон уже
    вырезал: в монтаже пауза возвращалась целиком, и на её месте оставался рез.
    Замер на стенде 03.11 (`vadbench/accept_shrink.py`): на 56 клипах
    с правками владельца итог по звуку тот же, принятые им края держатся в 98–99 %
    случаев против 38–46 % у расширения.

    Почему отдельная функция, а не правка `snap_keep`. Сверка с эталоном стенда
    (`test_matches_reference_rule`) должна оставаться точной, а эталон о подрезке
    не знает.

    orig — keep ДО доводки, keep/parents — после доводки и `clamp_keep`. Каждый кусок
    обрезается по краям своего родителя: (max(a, orig[p][0]), min(b, orig[p][1])).
    Кусок короче MIN_PIECE после обрезки выкидывается вместе с родителем. Порядок
    кусков и соответствие parents сохраняются.
    """
    out: list[tuple[float, float]] = []
    par: list[int] = []
    for (a, b), p in zip(keep, parents):
        a2 = max(float(a), float(orig[p][0]))
        b2 = min(float(b), float(orig[p][1]))
        if b2 - a2 < MIN_PIECE:
            continue
        out.append((a2, b2))
        par.append(p)
    return out, par


def removed_spans(before: list[tuple[float, float]], after: list[tuple[float, float]],
                  min_len: float = MIN_CUT_LOG) -> list[tuple[float, float]]:
    """Места, которые были в before и выпали из after, длиннее min_len.

    Это и есть «срезанное доводкой» для cuts.json: добор края (расширение) сюда
    не входит, потому что это не вырез. Разница интервалов, не сравнение по парам:
    дыра режет кусок внутри, и «пара до — пара после» тут бы ничего не сказала."""
    spans: list[tuple[float, float]] = []
    after_sorted = sorted((float(x), float(y)) for x, y in after)
    for a0, b0 in before:
        a, b = float(a0), float(b0)
        cur = a
        for x, y in after_sorted:
            if y <= cur:
                continue
            if x >= b:
                break
            if x > cur:
                spans.append((cur, x))
            cur = max(cur, y)
        if cur < b:
            spans.append((cur, b))
    return [(x, y) for x, y in spans if y - x >= min_len]
