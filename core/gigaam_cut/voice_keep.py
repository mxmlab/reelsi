# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Ступень «Голос» нарезки: что оставить по кадрам 10 мс.

Зачем. Вырезание пауз, вздохов и хвостов по громкости и порогам давало недорез (спикер B)
и срезы голоса (спикер A: 175 кусков, из них 29 целых слов). Здесь одна модель градиентного
бустинга решает «оставить / вырезать» по кадру. Признаки и постобработка — ЭТАЛОН стенда
(`speechbench/voice_keep_ref.py`): числа, порядок операций и float32/float64 — как
в эталоне, перенос один в один. Тест сверяет результаты побайтно с копией эталона.

Модель — бустинг, разобранный в JSON (как `data/breath_model.json`): в проде не нужен sklearn.
sklearn нужен только для обучения (`train`, `tools/train_voice_keep.py`).

Порядок аргументов постобработки в эталоне: `post(speech, pieces_fr, ph, pt, G, n)`, а
`POST = (θ, G, ph, pt)`. Вызов в `run` собирает их явно, по именам.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import numpy as np

from core import paths
from core.umsg import ReelsiError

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

# ---------------------------------------------------------------------------------------------------------
# Модель: бустинг, разобранный в JSON. Формат тот же, что у `core/breath.py`: на дерево — списки узлов
# (feature, thr, left, right, leaf, value), плюс базовый логит `baseline`. Значения листьев sklearn уже
# умножил на learning_rate, поэтому сумма листьев + baseline и есть логит.
MODEL_VERSION = 1
GENERAL = paths.data("voice_keep_model.json")
# Параметры обучения; менять можно только вместе с переобучением общей модели.
TRAIN_PARAMS = dict(max_iter=300, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=50,
                    l2_regularization=1.0, early_stopping=False, random_state=0)


def train(X: Any, y: Any, w: Any, *, return_clf: bool = False) -> Any:
    """Обучить бустинг (sklearn) и разобрать его в JSON-словарь. sklearn импортируется только здесь.

    `w` — веса строк (нормируются так, чтобы среднее было 1). `return_clf=True` возвращает
    пару (словарь, классификатор): тест сверяет предсказания разобранной модели с sklearn.
    Пропуски в признаках не учим: `predict` ведёт NaN вправо (как `X <= thr` с NaN — ложь), а
    sklearn послал бы их по своему флагу `missing_go_to_left`. В данных стенда пропусков нет.
    """
    from sklearn.ensemble import HistGradientBoostingClassifier
    X = np.asarray(X, np.float64)
    y = np.asarray(y)
    w = np.asarray(w, np.float64)
    if not np.isfinite(X).all():
        raise ValueError("voice_keep: в признаках есть пропуски или бесконечности")
    clf = HistGradientBoostingClassifier(**TRAIN_PARAMS)
    clf.fit(X, y, sample_weight=w * len(w) / w.sum())
    trees = []
    for stage in clf._predictors:
        nd = stage[0].nodes
        trees.append(dict(feature=[int(v) for v in nd["feature_idx"]],
                          thr=[float(v) for v in nd["num_threshold"]],
                          left=[int(v) for v in nd["left"]],
                          right=[int(v) for v in nd["right"]],
                          leaf=[bool(v) for v in nd["is_leaf"]],
                          value=[float(v) for v in nd["value"]]))
    mdl = dict(kind="бустинг", features=list(FEATURES),
               baseline=float(np.ravel(clf._baseline_prediction)[0]),
               version=MODEL_VERSION, trees=trees)
    return (mdl, clf) if return_clf else mdl


def _depth(t: dict[str, Any]) -> int:
    """Глубина дерева: сколько шагов нужно от корня до самого глубокого листа."""
    best, stack = 0, [(0, 0)]
    while stack:
        k, d = stack.pop()
        best = max(best, d)
        if not t["leaf"][k]:
            stack.append((t["left"][k], d + 1))
            stack.append((t["right"][k], d + 1))
    return best


def _pack(mdl: dict[str, Any]) -> tuple[np.ndarray, ...]:
    """Деревья — в общие прямоугольные массивы [деревья, узлы]: обход идёт по всем деревьям разом.

    У листа оба потомка — он сам: после нужного числа шагов обход на листе стоит на месте.
    """
    trees = mdl["trees"]
    T = len(trees)
    M = max(len(t["feature"]) for t in trees)
    feat = np.zeros((T, M), np.int64)
    thr = np.zeros((T, M))
    left = np.zeros((T, M), np.int64)
    right = np.zeros((T, M), np.int64)
    val = np.zeros((T, M))
    depth = 0
    for i, t in enumerate(trees):
        m = len(t["feature"])
        leaf = np.asarray(t["leaf"], bool)
        ids = np.arange(m)
        feat[i, :m] = np.where(leaf, 0, t["feature"])
        thr[i, :m] = t["thr"]
        left[i, :m] = np.where(leaf, ids, t["left"])
        right[i, :m] = np.where(leaf, ids, t["right"])
        val[i, :m] = t["value"]
        depth = max(depth, _depth(t))
    return feat, thr, left, right, val, depth


def _proba(X: Any, mdl: dict[str, Any]) -> np.ndarray:
    """Вероятность «оставить голос» в float64 — тот же счёт, что у sklearn `predict_proba`."""
    X = np.asarray(X, np.float64)
    n = len(X)
    base = float(mdl["baseline"])
    if not mdl["trees"] or n == 0:
        raw = np.full(n, base)
    else:
        feat, thr, left, right, val, depth = _pack(mdl)
        ti = np.arange(len(feat))[:, None]
        rows = np.arange(n)[None, :]
        node = np.zeros((len(feat), n), np.int64)
        for _ in range(depth):                       # шаг по глубине, сразу для всех деревьев и строк
            go_left = X[rows, feat[ti, node]] <= thr[ti, node]
            node = np.where(go_left, left[ti, node], right[ti, node])
        raw = base + val[ti, node].sum(0)
    return 1.0 / (1.0 + np.exp(-raw))


def predict(X: Any, mdl: dict[str, Any]) -> np.ndarray:
    """Вероятность речи по строкам признаков [n, 14] — float32, как ждёт `run`.

    Внутри счёт в float64 (`_proba`), наружу — float32: память и формат меток не тратим на лишние
    знаки. Обход векторный: 300 деревьев на 12 000 кадров — несколько шагов по глубине.
    """
    return _proba(X, mdl).astype(np.float32)


def model_path(speaker: str | None = None) -> str:
    """Путь к модели ступени для спикера: выученная по его правкам, иначе общая (`voice_learn.ensure_model`).

    Без спикера — общая. Импорт ленивый: модуль самообучения тянет профили спикеров и обучение.
    """
    if not speaker:
        return GENERAL
    from . import voice_learn
    return voice_learn.ensure_model(speaker)


def load_model(path: str = GENERAL) -> dict[str, Any]:
    """Общая модель с диска. Другие признаки или версия — `ReelsiError`: переобучить."""
    try:
        with open(path, encoding="utf-8") as f:
            mdl = json.load(f)
    except OSError as ex:
        raise ReelsiError("voice_keep: нет модели %s (%s)" % (path, ex)) from ex
    if mdl.get("features") != FEATURES or mdl.get("version") != MODEL_VERSION:
        raise ReelsiError("voice_keep: модель обучена на других признаках или версии — "
                          "переобучи: python tools/train_voice_keep.py")
    return mdl


# ---------------------------------------------------------------------------------------------------------
# Решение ступени: куски, причины вырезания, метки редактора.
MIN_REMOVED = 4      # кадров (0.04 с): короче — не вырезанный кусок, а стык
MIN_MARK = 10        # кадров (0.1 с): короче — не метка для редактора
MARK_P = 0.5         # метка — где вероятность речи ниже этого
# Громкость выреза относительно голоса, дБ: тише — «тишина», громче — «вдох или шум». Порог только для
# текста причины: на рез и на модель не влияет.
QUIET_DB = -35.0


def reason(span: tuple[float, float], words: list[dict[str, Any]], rms_rel: float) -> str:
    """Причина вырезания куска `span` (секунды) словами — для `.cuts.json` и лога.

    Порядок: вырезан хвост слова (кусок начинается внутри слова) → вырезано начало слова (кусок
    кончается внутри слова) → иначе пауза. Паузу делим по громкости: `rms_rel` — медиана громкости
    кадров выреза относительно голоса (столбец «громк_голос»). Порог `QUIET_DB` влияет только на
    текст причины; на сам рез он не влияет.
    """
    t0, t1 = span
    for w in sorted(words, key=lambda w: w["start"]):
        if w["start"] < t0 < w["end"]:
            return "хвост слова «%s»: голос кончился" % w["w"]
    for w in sorted(words, key=lambda w: w["start"]):
        if w["start"] < t1 < w["end"]:
            return "начало слова «%s»: голос ещё не начался" % w["w"]
    ms = int(round((t1 - t0) * 1000))
    if rms_rel < QUIET_DB:
        return "пауза %d мс, тишина" % ms
    return "пауза %d мс: вдох или шум" % ms


@dataclass
class VoiceResult:
    """Итог ступени «Голос» для одного клипа."""
    pieces: list[tuple[float, float]]      # куски решения модели, расширенные (секунды), 1:1 с keep
    pieces_new: list[tuple[float, float]]  # куски, которые остаются (секунды)
    parents: list[int]                     # для каждого нового куска — номер куска keep, в котором он лежит
    removed: list[dict[str, Any]]          # вырезанные части: {"t0", "t1", "причина"}
    marks: list[dict[str, Any]]            # метки редактора (формат `.breaths.json`)
    X: np.ndarray                          # признаки [n, 14] float32 — для самообучения
    p: np.ndarray                          # вероятность речи по кадрам — float32


def run(x: Any, firered: Any, words: list[dict[str, Any]], keep: list[tuple[float, float]],
        model: dict[str, Any]) -> VoiceResult:
    """Ступень «Голос»: куски решения модели → признаки → модель → постобработка → причины и метки.

    `x` — моно 16 кГц float32; `firered` — вероятность речи FireRedVAD по кадрам (длина n);
    `words` — слова CTC; `keep` — куски решения модели в секундах (как их строит `keep_intervals`).
    """
    x = np.asarray(x, np.float32)
    n = len(x) // HOP
    dur = len(x) / SR
    W = sorted(words, key=lambda w: w["start"])
    keep = [(float(a), float(b)) for a, b in keep]
    pieces = extend(keep, W, dur)
    rms, per, hf = envelope(x)
    X = features(rms, per, hf, fit(np.asarray(firered, np.float32), n), W, pieces, n)
    p = predict(X, model)
    # Постобработка. Порядок аргументов эталона — post(speech, pieces_fr, ph, pt, G, n).
    theta, G, ph, pt = POST
    s0, e0 = runs(mask(pieces, n))
    pieces_fr = list(zip(s0.tolist(), e0.tolist()))
    kfr = post(p >= theta, pieces_fr, ph, pt, G, n)
    s1, e1 = runs(kfr)
    new_fr = list(zip(s1.tolist(), e1.tolist()))
    # Маска речи общая, а монтажные границы нужны, чтобы куски унаследовали свои камеры.
    # В общей части расширенных интервалов ставим стык посередине исходной паузы,
    # в пределах перекрытия. Кадры по обе стороны остаются в монтаже по одному разу.
    fr_piece = [(max(0, fidx(s)), max(0, min(n, fidx(e)))) for s, e in pieces]
    owners = np.full(n, -1, dtype=np.int32)
    for i in reversed(range(len(fr_piece))):
        a, b = fr_piece[i]
        owners[a:b] = i
    for i, ((_, left_end), (right_start, right_end)) in enumerate(zip(fr_piece, fr_piece[1:])):
        overlap_end = min(left_end, right_end)
        if right_start < overlap_end:
            midpoint = fidx((keep[i][1] + keep[i + 1][0]) / 2)
            seam = min(overlap_end, max(right_start, midpoint))
            owners[seam:overlap_end] = i + 1

    owners[~kfr] = -1
    boundaries = np.flatnonzero(np.diff(owners, prepend=-1, append=-1)).tolist()
    pieces_new = []
    parents = []
    for a, b in zip(boundaries, boundaries[1:]):
        if owners[a] >= 0:
            pieces_new.append((a * FR, b * FR))
            parents.append(int(owners[a]))

    # Вырезанное: кадры исходного куска keep, которых нет в новых; короче 0.04 с — не учитываем.
    s2, e2 = runs(mask(keep, n) & ~kfr)
    removed = []
    for a, b in zip(s2.tolist(), e2.tolist()):
        if b - a < MIN_REMOVED:
            continue
        span = (a * FR, b * FR)
        rel = float(np.median(X[a:b, 0]))          # столбец 0 — «громк_голос»: громкость относительно голоса
        removed.append({"t0": round(span[0], 3), "t1": round(span[1], 3),
                        "причина": reason(span, W, rel)})

    # Метки редактора: внутри новых кусков — где речи мало (p < 0.5) и это длиннее 0.1 с.
    marks = []
    for a, b in new_fr:
        low = p[a:b] < MARK_P
        s3, e3 = runs(low)
        for u, v in zip(s3.tolist(), e3.tolist()):
            if v - u < MIN_MARK:
                continue
            seg = p[a + u:a + v]
            marks.append({"t0": round((a + u) * FR, 3), "t1": round((a + v) * FR, 3),
                          "p": round(1 - float(np.mean(seg)), 2), "класс": "не речь?",
                          "вырезано": False, "источник": "голос"})
    return VoiceResult(pieces=pieces, pieces_new=pieces_new, parents=parents, removed=removed,
                       marks=marks, X=X, p=p)
