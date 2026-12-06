# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
# Копия эталона стенда без изменений: speechbench/voice_keep_ref.py (19.11.2026)
# -*- coding: utf-8 -*-
"""ЭТАЛОН ступени «Голос» — продуктовое подмножество стенда speechbench (19.11.2026).

Это то, что ступень нарезки обязана считать ДО БИТА (признаки, куски, постобработка).
Перенос в `core/gigaam_cut/voice_keep.py` — один в один; копия этого файла кладётся в
`tests/fixtures/voice_keep_ref.py`, и golden-тест сверяет продукт с ней. Менять числа
и порядок проверок можно только вместе с пересчётом на стенде (`speechbench`).

Кадр i = [0.01·i, 0.01·(i+1)) с, всего n = len(samples_16k) // 160 кадров.
Вход — моно 16 кГц float32 (как soundfile.read(..., dtype="float32"), стерео — среднее каналов).
"""
from __future__ import annotations

import numpy as np

SR = 16000
FR = 0.01
WIN, HOP = 480, 160            # окно 30 мс, шаг 10 мс
HEAD_EXT, TAIL_EXT = 0.15, 0.35  # запас куска до первого слова и после последнего (пределы прежнего подгона)
PERIODIC = 0.5                 # кадр звонкий — опора громкости голоса
SMOOTH_K = 5                   # сглаживание ±5 кадров
FEATURES = ["громк_голос", "громк_пол", "период", "вч", "firered", "громк_сгл", "firered_сгл",
            "период_сгл", "ядро_слова", "до_слова", "в_слове_от_края", "пауза_между",
            "от_начала_куска", "до_конца_куска"]
# Постобработка — параметры режима «обычно», ОБЩИЕ для всех спикеров (решение владельца 19.11: ручки «строгость»
# нет, вкус спикера подхватывает его модель): порог вероятности речи θ, минимальная пауза G (кадров), запас головы
# ph и хвоста pt (кадров; плюс — оставить воздух, минус — зайти внутрь речи). Подбор на стенде: 170 клипов, 7 спикеров.
POST = (0.3, 20, 3, 4)


def fit(a, n):
    """Длина ровно n: короче — дополняем последним значением, длиннее — режем."""
    a = np.asarray(a, np.float32)
    if len(a) >= n:
        return a[:n]
    return np.concatenate([a, np.full(n - len(a), a[-1] if len(a) else 0, np.float32)])


def envelope(x):
    """Громкость (дБ), звонкость (максимум нормированной автокорреляции на 60–400 Гц), доля верхов > 3 кГц."""
    x = np.asarray(x, np.float32)
    n_frames = len(x) // HOP
    n = (len(x) - WIN) // HOP
    if n > 0:
        idx = np.arange(WIN)[None, :] + HOP * np.arange(n)[:, None]
        fr = x[idx] * np.hanning(WIN)[None, :]
        rms = 10 * np.log10((fr ** 2).mean(1) + 1e-10)
        ac = np.fft.irfft(np.abs(np.fft.rfft(fr, 2 * WIN)) ** 2)[:, :WIN]
        ac = ac / (ac[:, :1] + 1e-12)
        per = ac[:, SR // 400: SR // 60].max(1)
    else:
        rms = np.zeros(0, np.float32); per = np.zeros(0, np.float32)
    rms = fit(rms.astype(np.float32), n_frames)
    per = fit(per.astype(np.float32), n_frames)
    xp = np.concatenate([x, np.zeros(WIN + HOP * n_frames, np.float32)])[:HOP * n_frames + WIN]
    idx = np.arange(WIN)[None, :] + HOP * np.arange(n_frames)[:, None]
    sp = np.abs(np.fft.rfft(xp[idx] * np.hanning(WIN)[None, :], axis=1)) ** 2
    f = np.fft.rfftfreq(WIN, 1 / SR)
    hf = (sp[:, f > 3000].sum(1) / (sp.sum(1) + 1e-12)).astype(np.float32)
    return rms, per, hf


def fidx(t):
    return int(np.ceil(t / FR - 0.5))


def mask(rngs, n):
    m = np.zeros(n, bool)
    for s, e in rngs:
        m[max(0, fidx(s)):max(0, min(n, fidx(e)))] = True
    return m


def runs(b):
    d = np.diff(np.concatenate([[0], np.asarray(b).astype(np.int8), [0]]))
    return np.flatnonzero(d == 1), np.flatnonzero(d == -1)


def extend(pieces, words, dur, head=HEAD_EXT, tail=TAIL_EXT):
    """Куски решения модели (начало первого слова — конец последнего) → куски ступени: на HEAD_EXT раньше
    и на TAIL_EXT позже, но не на соседнее слово и не за звук. Соседнее слово — любое слово распознавателя,
    кончившееся до начала куска (слева) или начавшееся после его конца (справа)."""
    W = sorted(words, key=lambda w: w["start"])
    ends = np.array([w["end"] for w in W]); starts = np.array([w["start"] for w in W])
    out = []
    for s, e in pieces:
        left = ends[ends <= s + 1e-6]
        right = starts[starts >= e - 1e-6]
        a = s - head
        if len(left):
            a = max(a, float(left.max()))
        b = e + tail
        if len(right):
            b = min(b, float(right.min()))
        out.append((max(0.0, a), min(dur, b)))
    return out


def features(rms, per, hf, firered, words, pieces, n):
    """Матрица признаков [n, 14] в порядке FEATURES. pieces — куски ступени (секунды, после extend)."""
    W = sorted(words, key=lambda w: w["start"])
    Wcore = mask([(w["start"] + 0.03, w["end"] - 0.03) for w in W if w["end"] - w["start"] > 0.07], n)
    voiced = per > PERIODIC
    vref = float(np.median(rms[voiced])) if voiced.any() else float(np.median(rms))
    floor = float(np.percentile(rms, 20))
    t = (np.arange(n) + 0.5) * FR
    if W:
        st = np.array([w["start"] for w in W]); en = np.array([w["end"] for w in W])
        j = np.clip(np.searchsorted(st, t, side="right") - 1, 0, len(W) - 1)
        inside = (t >= st[j]) & (t <= en[j])
        nxt = np.minimum(j + 1, len(W) - 1)
        next_st = np.where(j + 1 < len(W), st[nxt], 1e9)
        prev_end = np.where(t >= st[j], en[j], -1e9)
        dist_out = np.where(inside, 0.0, np.minimum(np.abs(t - prev_end), np.abs(next_st - t)))
        dist_in = np.where(inside, np.minimum(t - st[j], en[j] - t), 0.0)
        gap = np.where(inside, 0.0, np.clip(next_st - prev_end, 0, 3))
    else:
        dist_out = np.full(n, 9.0); dist_in = np.zeros(n); gap = np.zeros(n)
    pstart = np.zeros(n); pend = np.zeros(n)
    for a, b in zip(*runs(mask(pieces, n))):
        r = np.arange(a, b)
        pstart[a:b] = (r - a) * FR; pend[a:b] = (b - r) * FR
    rr = rms - vref
    def sm(a):
        return np.convolve(a, np.ones(2 * SMOOTH_K + 1) / (2 * SMOOTH_K + 1), mode="same")
    return np.stack([rr, rms - floor, per, hf, firered, sm(rr), sm(firered), sm(per), Wcore.astype(float),
                     np.minimum(dist_out, 1.0), np.minimum(dist_in, 1.0), gap,
                     np.minimum(pstart, 2), np.minimum(pend, 2)], 1).astype(np.float32)


def post(speech, pieces_fr, ph, pt, G, n):
    """Речь по кадрам → кадры, которые остаются. Внутри куска (кадры [a, b)): от первой до последней речи
    с запасами ph/pt; паузы ≥ G кадров внутри вырезаются с теми же запасами (минус — заход внутрь речи)."""
    keep = np.zeros(n, bool)
    for a, b in pieces_fr:
        idx = np.flatnonzero(speech[a:b])
        if not idx.size:
            continue
        f, l = a + idx[0], a + idx[-1] + 1
        keep[max(a, f - ph):min(b, l + pt)] = True
        s0, e0 = runs(~speech[f:l])
        for s1, e1 in zip(s0, e0):
            if e1 - s1 >= G:
                c0, c1 = f + s1 + pt, f + e1 - ph
                if c1 > c0:
                    keep[max(a, c0):min(b, c1)] = False
    return keep


# ---------------------------------------------------------------------------------------------------------
# Самообучение: где учимся и чем меряем (та же мера, что у стенда; цена среза голоса W = 10).
LEARN_HEAD, LEARN_TAIL = 0.3, 0.5   # область учёбы и проверки шире кусков ступени: срезанное за краем тоже в счёт
W_VOICE = 10.0


def region(words, pieces, owner, n):
    """Кадры, по которым учимся и меряем: куски решения модели с запасом LEARN_HEAD/LEARN_TAIL, без слов,
    которые владелец удалил по смыслу (≥ 80 % слова вне его итога, ±5 кадров). pieces — куски решения
    модели ДО extend (начало первого слова — конец последнего), owner — итог владельца (секунды)."""
    W = sorted(words, key=lambda w: w["start"])
    dur = n * FR
    S = mask(extend(pieces, W, dur), n)
    O = mask(owner, n)
    ign = np.zeros(n, bool)
    for w in W:
        a, b = max(0, fidx(w["start"])), min(n, fidx(w["end"]))
        if b <= a or S[a:b].mean() < 0.5:
            continue
        if O[a:b].mean() <= 0.2:
            ign[max(0, a - 5):min(n, b + 5)] = True
    return mask(extend(pieces, W, dur, LEARN_HEAD, LEARN_TAIL), n) & ~ign, O


def errors(keep_fr, owner_fr, reg, words, n):
    """Секунды: [срезано в слове, срезано у слова (до 150 мс), срезано воздуха, оставлено мусора, минут итога]."""
    W = sorted(words, key=lambda w: w["start"])
    Wc = mask([(w["start"] + 0.03, w["end"] - 0.03) for w in W if w["end"] - w["start"] > 0.07], n)
    Wn = mask([(w["start"] - 0.15, w["end"] + 0.15) for w in W], n) & ~Wc
    cut = owner_fr & reg & ~keep_fr
    left = ~owner_fr & reg & keep_fr
    return np.array([(cut & Wc).sum() * FR, (cut & Wn).sum() * FR, (cut & ~Wc & ~Wn).sum() * FR,
                     left.sum() * FR, (owner_fr & reg).sum() * FR / 60])


def cost(err):
    """Цена ошибок на минуту итога: мусор + срезанный воздух + W_VOICE · срезанный голос. err — сумма errors()."""
    return (err[3] + err[2] + W_VOICE * (err[0] + err[1])) / max(err[4], 1e-9)
