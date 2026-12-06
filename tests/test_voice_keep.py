# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Ступень «Голос»: перенос эталона, модель в JSON, решение ступени.

Golden сверяет `core/gigaam_cut/voice_keep.py` с копией эталона стенда
(`tests/fixtures/voice_keep_ref.py`): признаки, куски, постобработка, область учёбы и цена
должны совпасть до бита. Синтетический звук — из `frvad_synth_ref.npz` (VA), вероятности речи —
`default_rng(0)`, 20 синтетических слов и 3 куска.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from core.gigaam_cut import voice_keep as vk
from core.umsg import ReelsiError

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _ref() -> Any:
    """Копия эталона стенда как модуль (без изменений, только загрузка из файла)."""
    spec = importlib.util.spec_from_file_location("voice_keep_ref", FIXTURES / "voice_keep_ref.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _synthetic() -> tuple[np.ndarray, np.ndarray, list[dict[str, Any]], list[tuple[float, float]]]:
    """Звук, вероятности речи, 20 слов и 3 куска — одинаковые для продукта и эталона."""
    x = np.load(FIXTURES / "frvad_synth_ref.npz")["x"].astype(np.float32) / 32768
    n = len(x) // 160
    firered = np.random.default_rng(0).random(n)
    words = [{"w": "слово%d" % i, "start": 0.05 + 0.16 * i, "end": 0.05 + 0.16 * i + 0.12}
             for i in range(20)]
    keep = [(0.2, 1.0), (1.3, 2.2), (2.5, 3.3)]
    return x, firered, words, keep


def _same(a: Any, b: Any) -> None:
    assert np.array_equal(np.asarray(a), np.asarray(b)), "продукт разошёлся с эталоном"


# --------------------------------------------------------------------------------------------------
# 1. Golden: признаки, куски, постобработка, область учёбы и цена — один в один с эталоном.


def test_golden_перенос_эталона_один_в_один() -> None:
    ref = _ref()
    x, firered, words, keep = _synthetic()
    n = len(x) // 160
    dur = len(x) / 16000
    W = sorted(words, key=lambda w: w["start"])

    rms, per, hf = vk.envelope(x)
    r_rms, r_per, r_hf = ref.envelope(x)
    _same(rms, r_rms), _same(per, r_per), _same(hf, r_hf)

    pieces = vk.extend(keep, W, dur)
    _same(pieces, ref.extend(keep, W, dur))

    X = vk.features(rms, per, hf, firered, W, pieces, n)
    _same(X, ref.features(r_rms, r_per, r_hf, firered, W, ref.extend(keep, W, dur), n))

    speech = firered > 0.5
    pieces_fr = list(zip(*[a.tolist() for a in vk.runs(vk.mask(pieces, n))]))
    ref_fr = list(zip(*[a.tolist() for a in ref.runs(ref.mask(pieces, n))]))
    assert pieces_fr == ref_fr
    # Порядок аргументов эталона: post(speech, pieces_fr, ph, pt, G, n).
    kept = vk.post(speech, pieces_fr, 3, 4, 20, n)
    _same(kept, ref.post(speech, ref_fr, 3, 4, 20, n))

    owner = [(0.25, 0.9), (1.35, 2.0)]
    reg, owner_fr = vk.region(W, keep, owner, n)
    r_reg, r_owner_fr = ref.region(W, keep, owner, n)
    _same(reg, r_reg), _same(owner_fr, r_owner_fr)

    _same(vk.errors(kept, owner_fr, reg, W, n), ref.errors(kept, owner_fr, reg, W, n))


# --------------------------------------------------------------------------------------------------
# 2. Модель: предсказания разобранного бустинга == sklearn.


def _random_xy(seed: int = 0) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(2000, 14))
    y = (X[:, 0] + 0.5 * X[:, 4] ** 2 + rng.normal(0, 0.3, 2000) > 0).astype(int)
    return X, y


def test_predict_как_sklearn() -> None:
    """Float64-счёт `_proba` == `predict_proba` sklearn до 1e-9; наружу `predict` отдаёт float32.

    Допуск 1e-9 — про внутренний счёт. Выход float32 округляет до ~6e-8 у единицы, поэтому
    для `predict` сверяем с float32-округлением эталона (допуск 1e-7).
    Мутация: убрать `baseline` из суммы — тест краснеет.
    """
    # Сверка идёт с НАСТОЯЩИМ sklearn (его предсказания — эталон). В CI sklearn не ставят
    # (тяжёлый, нужен только самообучению ступени), там тест пропускается с этой причиной.
    pytest.importorskip("sklearn", reason="эталон — предсказания настоящего sklearn, в CI его нет")
    X, y = _random_xy()
    mdl, clf = vk.train(X, y, np.ones(len(X)), return_clf=True)
    ref = clf.predict_proba(X)[:, 1]
    assert float(np.max(np.abs(vk._proba(X, mdl) - ref))) < 1e-9
    got = vk.predict(X, mdl)
    assert got.dtype == np.float32
    assert float(np.max(np.abs(got.astype(np.float64) - ref))) < 1e-7


def test_train_не_принимает_пропуски(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пропуски не учим: `predict` ведёт NaN вправо, sklearn — по своему флагу; в данных стенда их нет."""
    # Проверка пропусков — наша, до обучения; sklearn ей не нужен, а в CI его нет. Подменяем пакет
    # целиком: классификатор-заглушка падает, если до него всё-таки дошло (значит, проверку убрали).
    class _NoFit:
        def __init__(self, **kw: Any) -> None:
            raise AssertionError("до обучения дойти не должно: пропуски ловятся раньше")

    sk = types.ModuleType("sklearn")
    ens = types.ModuleType("sklearn.ensemble")
    ens.HistGradientBoostingClassifier = _NoFit  # type: ignore[attr-defined]
    sk.ensemble = ens  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sklearn", sk)
    monkeypatch.setitem(sys.modules, "sklearn.ensemble", ens)
    X, y = _random_xy()
    X[3, 2] = np.nan
    with pytest.raises(ValueError):
        vk.train(X, y, np.ones(len(X)))


# --------------------------------------------------------------------------------------------------
# 3. Решение ступени: куски, родители, причины, метки.


def _toy_model() -> dict[str, Any]:
    """Модель, которая знает одно: речь там, где firered > 0.5 (признак номер 4).

    Собрана руками в формате `train` (один пень), а не обучена: тесты решения ступени проверяют
    `run`, а не sklearn — в CI его нет, и обучение роняло их на импорте.
    """
    stump = dict(feature=[4, 0, 0], thr=[0.5, 0.0, 0.0], left=[1, 1, 2], right=[2, 1, 2],
                 leaf=[False, True, True], value=[0.0, -6.0, 6.0])
    return dict(kind="бустинг", features=list(vk.FEATURES), baseline=0.0,
                version=vk.MODEL_VERSION, trees=[stump])


def _example() -> tuple[np.ndarray, np.ndarray, list[dict[str, Any]], list[tuple[float, float]]]:
    """Вручную собранный клип на 3.5 с: два куска keep, три слова, одна дыра внутри слова.

    Слово «первое» 0.2–0.6 с: речь до 0.5 с, потом тихо — срез начинается внутри слова (хвост).
    Пауза 0.5–0.9 с между словами — вырезается (голоса нет). Во втором куске пауза 2.3–2.9 с —
    вырезается целиком, а в слове «второе» есть дыра 1.0–1.15 с короче G — остаётся и даёт метку.
    """
    n = 350
    firered = np.zeros(n)
    firered[20:50] = 1.0                 # «первое»: речь 0.2–0.5
    firered[90:100] = 1.0                # «второе»: речь 0.9–1.0 ...
    firered[115:120] = 1.0               # ... и 1.15–1.2
    firered[290:330] = 1.0               # «третье»: речь 2.9–3.3
    words = [{"w": "первое", "start": 0.2, "end": 0.6},
             {"w": "второе", "start": 0.8, "end": 1.2},
             {"w": "третье", "start": 2.9, "end": 3.3}]
    keep = [(0.15, 1.25), (2.45, 3.35)]
    return _voiced(firered), firered, words, keep


def test_run_куски_родители_причины_метки() -> None:
    x, firered, words, keep = _example()
    res = vk.run(x, firered, words, keep, _toy_model())
    assert len(res.pieces) == len(keep)                       # 1:1 с keep
    assert res.parents == [0, 0, 1]
    assert len(res.pieces_new) == 3
    for (a, b), parent in zip(res.pieces_new, res.parents):   # новый кусок лежит внутри своего родителя
        lo, hi = res.pieces[parent]
        assert lo - vk.FR <= a and b <= hi + vk.FR

    reasons = [r["причина"] for r in res.removed]
    assert any(r.startswith("хвост слова «первое»: голос кончился") for r in reasons), reasons
    # Вырезанное считается только внутри исходного куска keep (с 2.45 с), а не внутри расширенного.
    assert any(r.startswith("пауза 420 мс, тишина") for r in reasons), reasons
    for r in res.removed:
        assert set(r) == {"t0", "t1", "причина"}
        assert r["t1"] - r["t0"] >= 0.04 - 1e-9

    assert res.marks, "метка внутри слова «второе» не появилась"
    keys = {"t0", "t1", "p", "класс", "вырезано", "источник"}
    for m in res.marks:
        assert set(m) == keys
        assert m["класс"] == "не речь?" and m["вырезано"] is False and m["источник"] == "голос"
        assert m["t1"] - m["t0"] >= 0.1 - 1e-9
    mark = res.marks[0]
    assert abs(mark["t0"] - 1.0) < 0.02 and abs(mark["t1"] - 1.15) < 0.02, mark

    assert res.X.dtype == np.float32 and res.X.shape == (350, 14)


def test_reason_три_вида_причин() -> None:
    """Причины словами: хвост слова, начало слова, пауза (тишина или вдох/шум по громкости)."""
    words = [{"w": "слово", "start": 0.2, "end": 0.6}]
    assert vk.reason((0.3, 0.5), words, -10.0) == "хвост слова «слово»: голос кончился"
    assert vk.reason((0.1, 0.3), words, -10.0) == "начало слова «слово»: голос ещё не начался"
    assert vk.reason((0.7, 0.9), words, -40.0) == "пауза 200 мс, тишина"
    assert vk.reason((0.7, 0.9), words, -10.0) == "пауза 200 мс: вдох или шум"


def _voiced(firered: np.ndarray, seed: int = 2) -> np.ndarray:
    """Звук по кадрам: тон 200 Гц там, где речь (firered > 0.5), почти тишина в остальных кадрах."""
    rng = np.random.default_rng(seed)
    x = rng.normal(0, 1e-3, len(firered) * 160).astype(np.float32)
    tone = (0.3 * np.sin(2 * np.pi * 200 * np.arange(len(firered) * 160) / 16000)).astype(np.float32)
    on = np.repeat(firered > 0.5, 160)
    x[on] = tone[on]
    return x


def test_run_два_вида_паузы_тихая_и_громкая() -> None:
    """Через `run`: громкая пауза (шум 0.05) и тихая (1e-3) без слов — две разные причины.

    Громкость — медиана «громк_голос» по кадрам выреза: в тихой паузе около −45 дБ, в громкой около −12 дБ,
    порог −35 дБ. Пауза по 330 мс: [0.54, 0.87) громкая и [1.24, 1.57) тихая.
    """
    n = 350
    firered = np.zeros(n)
    firered[10:50] = 1.0
    firered[90:120] = 1.0
    firered[160:190] = 1.0
    x = _voiced(firered)
    rng = np.random.default_rng(3)
    x[50 * 160:90 * 160] = rng.normal(0, 0.05, 40 * 160)     # громкая пауза
    x[120 * 160:160 * 160] = rng.normal(0, 1e-3, 40 * 160)   # тихая пауза
    words = [{"w": "а", "start": 0.1, "end": 0.5},
             {"w": "б", "start": 0.9, "end": 1.2},
             {"w": "в", "start": 1.6, "end": 1.9}]
    res = vk.run(x, firered, words, [(0.05, 1.95)], _toy_model())
    reasons = [r["причина"] for r in res.removed]
    assert "пауза 330 мс: вдох или шум" in reasons, reasons
    assert "пауза 330 мс, тишина" in reasons, reasons


# --------------------------------------------------------------------------------------------------
# 4. Загрузка: чужие признаки или версия — ошибка, а не тихий счёт.


def test_load_model_чужие_признаки_ReelsiError(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"kind": "бустинг", "features": ["x"], "version": 1,
                               "baseline": 0.0, "trees": []}), encoding="utf-8")
    with pytest.raises(ReelsiError):
        vk.load_model(str(bad))


def test_load_model_общая_модель_на_месте() -> None:
    """Закоммиченная общая модель читается и совпадает с признаками ступени."""
    mdl = vk.load_model()
    assert mdl["features"] == vk.FEATURES and mdl["version"] == vk.MODEL_VERSION
    assert mdl["kind"] == "бустинг" and len(mdl["trees"]) == 300
