# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Вздохи, «кхе» и причмоки на границах кусков нарезки.

Зачем отдельный модуль. `gigaam_cut.refine_keep` убирает из кусков то, где НЕТ
слова и ТИХО. Остаётся третье: звук есть, слова нет — вдох, «кхм», чмоканье,
стук. Громкостью они не ловятся (кашель бывает громче речи), а маска речи их
накрывает добором волны, потому что паузы между словом и вздохом нет.

Как решаем. Три источника, каждый отвечает на то, в чём силён:
  * Silero VAD — покадрово (32мс) «речь / не речь», 0.9с на ролик на CPU;
  * CED-tiny (AudioSet, 5.5M) — участок В ИЗОЛЯЦИИ: речь от не-речи отделяет
    идеально (AUC 1.00 на ручной разметке), длинные вздохи зовёт Gasp/Breathing;
  * акустика — громкость, доля ВЧ, длительность, место в куске.
Ни один по отдельности вздох от хвоста слова не отличает (лучший AUC 0.84).
Поэтому решает логистическая регрессия, обученная на РУЧНОЙ доводке юзера
(`breath_model.json`, обучение — `tools/train_breath.py`): метка = убрал он этот
участок руками или оставил.

Две рабочие точки, а не одна: `p >= P_CUT` — режем сами (юзер: «что точно вдохи
и кашель — отметать»), `p >= P_MARK` — только помечаем в редакторе нарезки, режет
он одним кликом. Ложная метка ничего не стоит, ложный рез стоит слова.

Без silero-vad/transformers или без весов модуль молча выключается: нарезка
работает как раньше (`available()` вернёт False с причиной).
"""
from __future__ import annotations
import os
import json
from typing import Any

import numpy as np

from core import paths
from core.device import pick_device
from core.app_meta import console_emit, wrap_emit

SR = 16000
MIN_DUR = 0.10        # сек: короче — не участок, а стык волн
MAX_DUR = 1.20        # сек: длиннее — это уже не вздох, туда лезть страшно
P_CUT = 0.95          # вероятность, с которой режем сами (точность 77% на отложенных)
P_MARK = 0.50         # вероятность, с которой помечаем в редакторе (~7 меток на ролик)
SPEECH_MAX = 0.25     # выше этой вероятности речи не режем НИКОГДА (страховка)
AIR = 0.03            # сек: воздух, который оставляем у речи при резе
CED_ID = "mispeech/ced-tiny"
CED_REVISION = "ace276d29dd0bb3f3517b0fa8cf300738c409019"
MODEL_JSON = paths.data("breath_model.json")

# AudioSet: что считаем событием (не речью) и что речью
EVENT_IDS = {"вздох": 41, "выдох": 26, "оханье": 44, "кашель": 47,
             "кхе": 48, "чих": 49, "шмыг": 50}
SPEECH_IDS = [0, 1, 2, 3, 70]

# Кашель и «кхе» короткими окнами (замер 25.10). Участок между словами их не видит:
# распознавание приклеивает кашель к началу слова, и кандидата-паузы нет вовсе
# (в клипе кашель 18.20–18.40 приклеен к слову «большинство»). А длинное
# окно CED размазывает кашель речью: весь участок дал «прочистке горла» 0.06, окно
# 0.2 с в изоляции — 0.40. Замер на 39 клипах с правками владельца при пороге 0.12:
# ложных 0, его ручной кашель пойман.
COUGH_WIN = 0.2          # сек: окно CED (в изоляции, как ced_probs)
COUGH_HOP = 0.05         # сек: шаг окон
COUGH_P = 0.12           # вероятность класса, с которой окно — кашель/«кхе»
COUGH_SPEECH_MAX = 0.35  # речь на окне выше этого — кашля там нет, как бы ни был силён класс
COUGH_IDS = {47: "кашель", 48: "кхе", 49: "чих", 50: "шмыг"}   # индексы AudioSet, как в EVENT_IDS
COUGH_HEAD_TOL = 0.15    # сек: кашель «в голове» куска начинается не позже первого слова + это
COUGH_JOIN = 0.01        # сек: стык окон-событий, который ещё склеиваем

_CED: Any = None           # (feature_extractor, model, device) — грузим один раз
_VAD: Any = None


# --------------------------------------------------------------------------- #
# Доступность
# --------------------------------------------------------------------------- #
def available(path: str | None = None) -> tuple[bool, str]:
    """(bool, причина). Проверяем ДО нарезки, чтобы не падать в середине джоба.

    path — модель конкретного спикера (у каждого свои вдохи и своя комната,
    см. speakers.py); None = общая breath_model.json."""
    try:
        import silero_vad            # noqa: F401
    except Exception as e:
        # необязательный пакет: причина уходит в возвращаемую строку, а не в исключение
        return False, f"нет silero-vad ({type(e).__name__})"
    try:
        import transformers          # noqa: F401
    except Exception as e:
        # необязательный пакет: причина уходит в возвращаемую строку, а не в исключение
        return False, f"нет transformers ({type(e).__name__})"
    p = path or MODEL_JSON
    if not os.path.exists(p):
        return False, f"нет {os.path.basename(p)} (обучи: tools/train_breath.py)"
    return True, ""


# --------------------------------------------------------------------------- #
# Кандидаты
# --------------------------------------------------------------------------- #
def candidates(
    keep: Any, words: list[dict[str, Any]], min_dur: float = MIN_DUR, max_dur: float = MAX_DUR
) -> list[dict[str, Any]]:
    """Места внутри кусков, где НЕТ слова: начало куска, хвост куска, середина.

    Ровно то же, что юзер правит руками. Позиция важна: хвост куска — самый
    частый случай (13 из 18 в разборе), и цена ошибки там другая, чем в середине.
    """
    out = []
    for pi, (s, e) in enumerate(keep):
        inside = [w for w in words if w["end"] > s and w["start"] < e]
        inside.sort(key=lambda w: w["start"])
        edges = [s] + [x for w in inside for x in (w["start"], w["end"])] + [e]
        for i in range(0, len(edges) - 1, 2):
            a, b = edges[i], edges[i + 1]
            if not (min_dur <= b - a <= max_dur):
                continue
            pos = ("голова" if i == 0 else
                   "хвост" if i == len(edges) - 2 else "середина")
            out.append({"t0": round(a, 3), "t1": round(b, 3), "pos": pos, "piece": pi})
    return out


# --------------------------------------------------------------------------- #
# Признаки
# --------------------------------------------------------------------------- #
def _vad_probs(y: Any) -> tuple[Any, float]:
    """Вероятность речи на каждые 32мс. Модель — ONNX (torch-JIT падал на Windows)."""
    global _VAD
    import torch
    from silero_vad import load_silero_vad
    if _VAD is None:
        _VAD = load_silero_vad(onnx=True)
    _VAD.reset_states()
    return np.array([float(_VAD(torch.from_numpy(y[i:i + 512]), SR))
                     for i in range(0, max(0, len(y) - 512), 512)]), 512.0 / SR


def read_mono(wav_path: str) -> Any:
    """Звук файла моно float32 — ОДНА дверь чтения на локальный путь и сервис.

    Читают двое: процесс ролика (признаки и VAD) и сервис моделей (CED по границам
    окон). Две разные реализации чтения дали бы разные числа на одном и том же
    файле, и «через сервис == локально» перестало бы быть правдой.
    """
    import soundfile as sf
    y, _ = sf.read(wav_path, dtype="float32")
    if y.ndim > 1:
        y = y.mean(1)
    return y


def load_ced() -> Any:
    """Прочитать веса CED-tiny (фронтенд, модель, устройство) — БЕЗ кеша.

    Общая дверь к весам: ею пользуется и локальный путь (`ced_model`, кеш на
    процесс), и сервис моделей (кеш у него свой, по имени и ревизии). Ревизия
    закреплена нарочно: `mispeech/ced-tiny` без неё обновляется молча, и детектор
    вздохов поехал бы на других весах без единой правки в коде.
    """
    import torch  # noqa: F401  (нужен для `.to(dev)`)
    from transformers import AutoModelForAudioClassification, AutoFeatureExtractor
    dev = pick_device()
    fe = AutoFeatureExtractor.from_pretrained(
        CED_ID, revision=CED_REVISION, trust_remote_code=True)
    m = AutoModelForAudioClassification.from_pretrained(
        CED_ID, revision=CED_REVISION, trust_remote_code=True).to(dev).eval()
    return (fe, m, dev)


def ced_model() -> Any:
    """CED-tiny ЭТОГО процесса: веса читаются один раз и живут до выхода.

    Так было до сервиса (`_CED`): веса читал процесс ролика под файловым замком `.gpu`.
    Когда CED считает сервис, сюда не заходят
    вовсе — веса уже в его памяти, а счёт ограничен его слотами.
    """
    global _CED
    if _CED is None:
        _CED = load_ced()
    return _CED


def ced_probs(y: Any, spans: list[tuple[float, float]], batch: int = 32,
              ced: Any = None) -> Any:
    """AudioSet-вероятности для каждого участка В ИЗОЛЯЦИИ.

    Участок кладём в середину 10с тишины — родная длина модели. Тайлинг (зациклить
    кусок) пробовали: получается периодический гул, и модель слышит «Music».
    Скользящее окно по всему ролику тоже пробовали — соседняя речь забивает окно
    (AUC 0.53). Работает только изоляция.

    Счёта здесь и только здесь: `ced` — уже прочитанные веса (у сервиса свои, у
    локального пути — `ced_model`), поэтому матрица признаков одна на оба пути.
    """
    import torch
    fe, m, dev = ced if ced is not None else ced_model()
    n = int(10.0 * SR)
    out = np.zeros((len(spans), m.config.num_labels), dtype="float32")
    with torch.no_grad():
        for i in range(0, len(spans), batch):
            clips = []
            for a, b in spans[i:i + batch]:
                x = y[max(0, int(a * SR)):int(b * SR)][:n]
                z = np.zeros(n, dtype="float32")
                z[(n - len(x)) // 2:(n - len(x)) // 2 + len(x)] = x
                clips.append(z)
            enc = fe(clips, sampling_rate=SR, return_tensors="pt")
            enc = {k: v.to(dev) for k, v in enc.items()}
            # ВАЖНО: CED отдаёт УЖЕ вероятности, sigmoid поверх схлопывает всё в 0.5
            out[i:i + len(clips)] = m(**enc).logits.float().cpu().numpy()
    return out


def _ced(wav_path: str, y: Any, spans: list[tuple[float, float]], batch: int = 32,
         service: bool = False) -> Any:
    """AudioSet-вероятности участков: их считает СЕРВИС моделей, если он есть.

    `service=True` — нарезка уже убедилась, что сервис жив и веса CED у него в
    памяти: тогда веса здесь НЕ читаются и файловый замок `.gpu` не нужен (его
    заменяют слоты сервиса). Сервис отказал — `ServiceUnavailable` наружу: вздохи не
    считаются вовсе (запасного пути нет), задача падает с причиной, а не молча здесь мимо замка.

    `service=False` (по умолчанию) — прежний локальный путь; `y` уже прочитан, и
    сервису ехать некуда.
    """
    if service:
        from core import model_service
        return model_service.breath_probs(wav_path, spans)
    return ced_probs(y, spans, batch=batch)


FEATURES = ["длительность", "хвост", "голова", "громкость_макс", "громкость_ср",
            "вч", "vad_ср", "vad_мин", "vad_макс", "ced_речь", "ced_событие",
            "пауза_до", "пауза_после"]


def features(
    wav_path: str, cands: list[dict[str, Any]], words: list[dict[str, Any]],
    service: bool = False
) -> tuple[Any, list[tuple[str, float]]]:
    """Матрица признаков (len(cands) x len(FEATURES)) в порядке FEATURES.

    `service=True` — CED по участкам считает сервис моделей (`wav_path` уезжает
    туда целиком): веса он читает один раз на всех, и файловый замок `.gpu` тогда
    не нужен. Отказал — `ServiceUnavailable` наружу: запасного пути нет, задача падает
    с причиной (см. `gigaam_cut.pipeline._breath_stage`).
    """
    from core import gigaam_cut as G  # ленивый импорт: G импортирует нас
    y = read_mono(wav_path)
    db, hf, floor, hop = G._envelope(wav_path)
    vad, vhop = _vad_probs(y)
    ced = _ced(wav_path, y, [(c["t0"], c["t1"]) for c in cands], service=service)
    ev = np.array([EVENT_IDS[k] for k in EVENT_IDS])
    X = np.zeros((len(cands), len(FEATURES)), dtype="float32")
    for i, c in enumerate(cands):
        a, b = c["t0"], c["t1"]
        i0, i1 = int(a / hop), min(len(db) - 1, int(b / hop))
        seg = db[i0:i1 + 1] - floor if i1 >= i0 else np.array([0.0])
        j0, j1 = int(a / vhop), min(len(vad) - 1, int(b / vhop))
        v = vad[j0:j1 + 1] if j1 >= j0 and len(vad) else np.array([1.0])
        prev = [w["end"] for w in words if w["end"] <= a + 0.01]
        nxt = [w["start"] for w in words if w["start"] >= b - 0.01]
        X[i] = [b - a,
                1.0 if c["pos"] == "хвост" else 0.0,
                1.0 if c["pos"] == "голова" else 0.0,
                float(seg.max()), float(seg.mean()),
                float(hf[i0:i1 + 1].mean()) if i1 >= i0 else 0.0,
                float(v.mean()), float(v.min()), float(v.max()),
                float(ced[i, SPEECH_IDS].max()), float(ced[i, ev].max()),
                float(a - max(prev)) if prev else 9.0,
                float(min(nxt) - b) if nxt else 9.0]
    cls = []
    for i in range(len(cands)):
        k = max(EVENT_IDS, key=lambda k: ced[i, EVENT_IDS[k]])
        cls.append((k, float(ced[i, EVENT_IDS[k]])))
    return X, cls


# --------------------------------------------------------------------------- #
# Модель
# --------------------------------------------------------------------------- #
def load_model(path: str = MODEL_JSON) -> dict[str, Any]:
    d = json.load(open(path, encoding="utf-8"))
    if d.get("features") != FEATURES:
        raise ValueError("breath_model.json обучен на других признаках — переобучи "
                         "(python tools/train_breath.py)")
    return d


def predict(X: Any, mdl: dict[str, Any]) -> Any:
    """Вероятность «это вздох/кхе, который юзер бы убрал».

    Модель — градиентный бустинг, но хранится РАЗОБРАННОЙ в json (пороги и листья
    деревьев), а не пиклом sklearn: в проде не нужен ни sklearn, ни совпадение его
    версии. sklearn нужен только для обучения (`train_breath.py`).
    """
    X = np.asarray(X, dtype="float64")
    if mdl.get("kind") == "линейная":
        z = (X - np.array(mdl["mean"])) / np.array(mdl["std"])
        return 1.0 / (1.0 + np.exp(-(z @ np.array(mdl["w"]) + mdl["b"])))
    out = np.full(len(X), float(mdl["baseline"]))
    for t in mdl["trees"]:
        f, thr = t["feature"], t["thr"]
        left, right, leaf, val = t["left"], t["right"], t["leaf"], t["value"]
        for i in range(len(X)):
            k = 0
            while not leaf[k]:
                k = left[k] if X[i, f[k]] <= thr[k] else right[k]
            out[i] += val[k]
    return 1.0 / (1.0 + np.exp(-out))


def detect(
    wav_path: str, keep: Any, words: list[dict[str, Any]], model: dict[str, Any] | None = None, emit: Any = console_emit, path: str | None = None,
    service: bool = False
) -> list[dict[str, Any]]:
    """[{t0,t1,p,pos,класс,piece}] — по убыванию вероятности.

    path — json модели этого спикера (профиль, поле `breath_model`); model —
    уже загруженная модель, приоритетнее path. `service=True` — CED считает сервис
    моделей (см. `features`): тогда веса читает он, а не этот процесс.
    """
    emit = wrap_emit(emit)
    ok, why = available(path if model is None else None)
    if not ok:
        emit("  детектор вздохов выключен: {why}", why=why, flush=True)
        return []
    mdl = model or load_model(path or MODEL_JSON)
    cands = candidates(keep, words)
    if not cands:
        return []
    X, cls = features(wav_path, cands, words, service=service)
    p = predict(X, mdl)
    isp = FEATURES.index("ced_речь")
    for c, pi, xi, (k, pk) in zip(cands, p, X, cls):
        c["p"] = round(float(pi), 3)
        c["класс"] = k
        c["p_класс"] = round(pk, 3)
        c["речь"] = round(float(xi[isp]), 3)
    return sorted(cands, key=lambda c: -c["p"])


def apply(
    keep: Any, marks: list[dict[str, Any]], p_cut: float = P_CUT, air: float = AIR, min_island: float = 0.35, speech_max: float = SPEECH_MAX
) -> tuple[Any, list[dict[str, Any]], list[int]]:
    """Вырезать уверенные метки. Возвращает (keep, что вырезано).

    Порога вероятности мало: страховка — CED-вероятность РЕЧИ на этом участке.
    Разбор ложных срабатываний на ручной разметке: у них речь 0.04 (то есть это
    тоже не речь, юзер просто не стал чистить), а единственный спорный случай был
    ровно с высокой речью. Поэтому речь выше speech_max не режем НИКОГДА, какой
    бы ни была вероятность модели — метку в редакторе он увидит и решит сам."""
    cut = [m for m in marks
           if m["p"] >= p_cut and m.get("речь", 0.0) < speech_max]
    if not cut:
        return keep, [], list(range(len(keep)))
    from core import align
    drops = [(m["t0"] + air, m["t1"] - air) for m in cut if m["t1"] - m["t0"] > 2 * air]
    out: list[tuple[float, float]]
    parents: list[int]
    out, parents = [], []
    for a, b in align.subtract_ranges(keep, drops):
        if b - a < min_island:
            continue
        mid = 0.5 * (a + b)
        src = [i for i, (s, e) in enumerate(keep) if s <= mid <= e]
        out.append((a, b))
        parents.append(src[0] if src else 0)      # камеру наследуем от родителя
    return out, cut, parents


# --------------------------------------------------------------------------- #
# Кашель и «кхе» короткими окнами
# --------------------------------------------------------------------------- #
def _cough_windows(keep: Any) -> list[tuple[float, float, int]]:
    """Окна COUGH_WIN с шагом COUGH_HOP ВНУТРИ каждого куска keep: (t0, t1, кусок).

    Окно не выходит за кусок: за его краем уже другой участок звука, и окно,
    склеенное из двух кусков, слушало бы чужое слово."""
    out: list[tuple[float, float, int]] = []
    for pi, (s, e) in enumerate(keep):
        k = 0
        while s + k * COUGH_HOP + COUGH_WIN <= e + 1e-9:
            a = s + k * COUGH_HOP
            out.append((round(a, 3), round(a + COUGH_WIN, 3), pi))
            k += 1
    return out


def _cough_where(t0: float, t1: float, piece: int, keep: Any,
                 words: list[dict[str, Any]]) -> str:
    """«пауза» / «голова» / «слово» — где событие относительно слов.

    «голова» — кашель приклеен распознаванием к ПЕРВОМУ слову куска и начинается
    не позже его начала + COUGH_HEAD_TOL: кусок начинается после кашля (`apply_cough`).
    «слово» — посреди слова: только метка, резать не будем."""
    def cross(w: dict[str, Any]) -> bool:
        return w["end"] > t0 and w["start"] < t1
    if not any(cross(w) for w in words):
        return "пауза"
    s, e = keep[piece]
    inside = sorted((w for w in words if w["end"] > s and w["start"] < e),
                    key=lambda w: w["start"])
    if inside and cross(inside[0]) and t0 <= inside[0]["start"] + COUGH_HEAD_TOL:
        return "голова"
    return "слово"


def cough_events(wav_path: str, keep: Any, words: list[dict[str, Any]],
                 service: bool = False) -> list[dict[str, Any]]:
    """Кашель и «кхе» по окнам: [{t0,t1,p,класс,p_класс,речь,piece,pos,где,источник}].

    Окно — событие, если главный класс в нём кашель/«кхе»/чих/шмыг, его p >= COUGH_P
    и речь < COUGH_SPEECH_MAX. Соседние окна склеиваются ТОЛЬКО внутри одного куска.
    p — максимум по окнам события, он же p_класс (своей модели у кашля нет).
    `service` — как у вздохов: CED считает сервис моделей или этот процесс.
    Сбой CED наружу не глушится: вызывающий решает, что делать (`_cut_cough`)."""
    wins = _cough_windows(keep)
    if not wins:
        return []
    y = read_mono(wav_path)
    P = np.asarray(_ced(wav_path, y, [(a, b) for a, b, _ in wins], service=service))
    hits: list[tuple[float, float, int, str, float, float]] = []
    for i, (a, b, pi) in enumerate(wins):
        row = P[i]
        top = int(np.argmax(row))
        if top not in COUGH_IDS or float(row[top]) < COUGH_P:
            continue
        speech = float(row[SPEECH_IDS].max())
        if speech >= COUGH_SPEECH_MAX:
            continue
        hits.append((a, b, pi, COUGH_IDS[top], float(row[top]), speech))
    ev: list[dict[str, Any]] = []
    for a, b, pi, k, p, speech in hits:
        last = ev[-1] if ev else None
        if last is not None and last["piece"] == pi and a <= last["t1"] + COUGH_JOIN:
            last["t1"] = b
            if p > last["p"]:
                last["p"], last["класс"] = p, k
            last["речь"] = max(last["речь"], speech)
        else:
            ev.append({"t0": a, "t1": b, "p": p, "класс": k, "речь": speech, "piece": pi})
    for e in ev:
        s, t = keep[e["piece"]]
        e["t0"], e["t1"] = round(e["t0"], 3), round(e["t1"], 3)
        e["p"] = round(e["p"], 3)
        e["p_класс"] = e["p"]
        e["речь"] = round(e["речь"], 3)
        if e["t0"] - s <= COUGH_JOIN:
            e["pos"] = "голова"
        elif t - e["t1"] <= COUGH_JOIN:
            e["pos"] = "хвост"
        else:
            e["pos"] = "середина"
        e["где"] = _cough_where(e["t0"], e["t1"], e["piece"], keep, words)
        e["источник"] = "окна"
    return ev


def apply_cough(
    keep: Any, events: list[dict[str, Any]], air: float = AIR, min_island: float = 0.35
) -> tuple[Any, list[dict[str, Any]], list[int]]:
    """Вырезать кашель из keep. Возвращает (keep, что вырезано, родители).

    «пауза» — режем сам кашель с воздухом по краям, как вздох. «голова» — кусок
    начинается после кашля: режем от начала куска до его конца. «слово» НЕ режем
    никогда: кашель внутри слова — метка для редактора, решает юзер. Родители —
    как в `apply`: камеру наследует тот исходный кусок, в котором лежит середина."""
    cut = [e for e in events if e["где"] in ("пауза", "голова")]
    if not cut:
        return keep, [], list(range(len(keep)))
    drops: list[tuple[float, float]] = []
    for e in cut:
        if e["где"] == "пауза":
            a, b = e["t0"] + air, e["t1"] - air
        else:
            a, b = keep[e["piece"]][0], e["t1"]
        if b > a:
            drops.append((a, b))
    from core import align
    out: list[tuple[float, float]] = []
    parents: list[int] = []
    for a, b in align.subtract_ranges(keep, drops):
        if b - a < min_island:
            continue
        mid = 0.5 * (a + b)
        src = [i for i, (s, e) in enumerate(keep) if s <= mid <= e]
        out.append((a, b))
        parents.append(src[0] if src else 0)
    return out, cut, parents
