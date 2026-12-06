# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
# Эталон для сверки: функции стенда vadbench/edge_rule.py (режим old), без изменений.
# Копия нужна, потому что стенд вне репозитория. Не править: если правило меняется — меняется стенд.
# Модель доводки машинной нарезки по кадрам речи. Кадр i = [0.01·i, 0.01·(i+1)).
# Вход: машинный keep M (список (a,b) с), булева маска речи s (по кадрам), параметры.
# Выход: новый keep P (список (a,b) с).
# mode="old"    — круг 1: край всегда подгоняется к границе речи (+pad), в пределах окон.
# mode="hybrid" — круг 2: край двигается ТОЛЬКО если неречь между краем машины и границей речи длиннее
#                 pad+slack; расширения нет (детектор слышит речь за краем — край остаётся).
import numpy as np

FR = 0.01
MIN_PIECE = 0.02


def bridge(s, max_gap=6):
    """Заливает разрывы речи короче max_gap кадров (60 мс), стоящие между двумя участками речи."""
    s = s.copy()
    d = np.diff(np.concatenate([[1], s.astype(np.int8), [1]]))
    st = np.where(d == -1)[0]          # начало неречевого участка
    en = np.where(d == 1)[0]           # конец (исключая)
    for a, b in zip(st, en):
        if b - a < max_gap and a > 0 and b < len(s):
            s[a:b] = True
    return s


def _frame_of(t):
    return int(np.floor(t / FR + 1e-9))


def _holes(new_a, new_b, s, pad_head, pad_tail, G):
    """Дыры внутри куска: неречевой участок (между речью внутри) длиннее G режется до pad."""
    N = len(s)
    pieces = []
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
            c0, c1 = t0 + pad_tail, t1 - pad_head
            if c1 - c0 >= 0.06 and c0 > cur:
                pieces.append((cur, c0))
                cur = c1
    pieces.append((cur, new_b))
    return [(x, y) for x, y in pieces if y - x >= MIN_PIECE]


def _tail_old(a, b, s, N, pad_tail):
    lo, hi = max(_frame_of(b - 0.8), 0), min(_frame_of(b + 0.25), N - 1)
    new_b = b
    if hi >= lo:
        i = hi
        while i >= lo and not s[i]:
            i -= 1
        if i >= lo:
            off = (i + 1) * FR
            new_b = min(off + pad_tail, b + 0.25)
            new_b = max(new_b, a + 0.1)
    return new_b


def _head_old(a, b, s, N, pad_head, new_b):
    lo, hi = max(_frame_of(a - 0.25), 0), min(_frame_of(a + 0.8), N - 1)
    new_a = a
    if hi >= lo:
        i = lo
        while i <= hi and not s[i]:
            i += 1
        if i <= hi:
            on = i * FR
            new_a = max(on - pad_head, a - 0.25)
            new_a = min(new_a, new_b - 0.1)
    return new_a


def _tail_hybrid(a, b, s, N, pad_tail, slack):
    lo, hi = max(_frame_of(b - 0.8), 0), min(_frame_of(b + 0.25), N - 1)
    if hi < lo:
        return b
    i = hi
    while i >= lo and not s[i]:
        i -= 1
    if i < lo:
        return b                        # речи в окне нет — край машины
    off = (i + 1) * FR
    if off > b + 0.02:
        return b                        # речь за краем дальше 20 мс: не расширять
    if b - off > pad_tail + slack:      # неречь длиннее pad+slack — подрезать
        return max(off + pad_tail, a + 0.1)
    return b


def _head_hybrid(a, b, s, N, pad_head, slack, new_b):
    lo, hi = max(_frame_of(a - 0.25), 0), min(_frame_of(a + 0.8), N - 1)
    if hi < lo:
        return a
    i = lo
    while i <= hi and not s[i]:
        i += 1
    if i > hi:
        return a                        # речи в окне нет — край машины
    on = i * FR
    if a - on > 0.02:
        return a                        # речь раньше края дальше 20 мс: не расширять
    if on - a > pad_head + slack:       # неречь длиннее pad+slack — подрезать
        return min(max(on - pad_head, a + 0.0), new_b - 0.1)
    return a


def predict(M, s, pad_head, pad_tail, G, mode="old", slack=0.0):
    """M — машинный keep [(a,b)], s — маска речи (bool, по кадрам), pad и slack в секундах, G — секунды (inf = выкл)."""
    N = len(s)
    if N == 0:
        return list(M)
    out = []
    for a, b in M:
        if mode == "old":
            new_b = _tail_old(a, b, s, N, pad_tail)
            new_a = _head_old(a, b, s, N, pad_head, new_b)
        else:
            new_b = _tail_hybrid(a, b, s, N, pad_tail, slack)
            new_a = _head_hybrid(a, b, s, N, pad_head, slack, new_b)
        if new_b - new_a < MIN_PIECE:
            continue
        out += _holes(new_a, new_b, s, pad_head, pad_tail, G)
    return out
