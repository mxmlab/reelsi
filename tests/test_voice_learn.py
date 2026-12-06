# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Самообучение ступени «Голос» (VD): правленые клипы, решение «не хуже», замок, файлы.

Всё во временных папках: профили, клипы, модели и состояние. Личных файлов не касаемся.
Сравнение с текущей моделью делаем на синтетике: общая модель подменяется «плохой» константой, поэтому
первое обучение принимается детерминированно; «не хуже» проверяем на обучающих метках, перемешанных
наполовину. Клипы делаем с сайдкаром VC (`.voicefeat.npz`) и проектом владельца.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from core import speakers
from core.gigaam_cut import voice_keep
from core.gigaam_cut import voice_learn
from core.project_file import write_project

T0 = 1_700_000_000.0          # базовое время: клипы идут по возрастанию времени проекта


def _const_model(path: Path, baseline: float) -> str:
    """Модель без деревьев: одна вероятность на все кадры. Плохая общая модель — пусть её побьют."""
    path.write_text(json.dumps({"kind": "бустинг", "features": voice_keep.FEATURES, "baseline": baseline,
                                "version": voice_keep.MODEL_VERSION, "trees": []}), encoding="utf-8")
    return str(path)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Изоляция: папка моделей, нет базового набора, пустая папка профилей, плохая общая модель."""
    models = tmp_path / "models"
    speakers_dir = tmp_path / "speakers"
    speakers_dir.mkdir()
    monkeypatch.setenv("REELSI_VOICE_MODEL_DIR", str(models))
    monkeypatch.setenv("REELSI_VOICE_BASE", str(tmp_path / "нет_базы.npz"))
    monkeypatch.setattr(speakers, "SPEAKER_DIR", str(speakers_dir))
    general = _const_model(tmp_path / "general.json", baseline=-10.0)
    monkeypatch.setattr(voice_keep, "GENERAL", general)
    return {"tmp": tmp_path, "models": models, "speakers": speakers_dir, "general": general}


def _profile(env: dict[str, Any], label: str, outdir: Path) -> str:
    """Профиль спикера с папкой результата; возвращает ключ файла (= `_key(label)`)."""
    outdir.mkdir(parents=True, exist_ok=True)
    key = speakers._key(label)
    (env["speakers"] / (key + ".json")).write_text(
        json.dumps({"label": label, "outdir": str(outdir)}, ensure_ascii=False), encoding="utf-8")
    return key


def _clip(outdir: Path, name: str, speaker: str, idx: int, inverted: bool = False, seed: int = 0) -> str:
    """Правленый клип: сайдкар `.voicefeat.npz`, проект владельца новее `cuts.json` на час.

    Признак 4 — вероятность речи. Метки владельца — речь там, где она больше 0.5 (или наоборот, если
    `inverted`). Время проекта растёт с `idx`: самые новые клипы — отложенные.
    """
    outdir.mkdir(parents=True, exist_ok=True)
    stem = str(outdir / name)
    # 30 с кадров: модели нужны сотни строк на клип (через один кадр), иначе дерево с листом ≥ 50 строк
    # не выучит признак и выдаст 0.5 на всём — оба кандидата тогда одинаково «плохи» и сравнение пустое.
    n = 3000
    rng = np.random.default_rng(seed)
    # Речь и тишина блоками по 40–120 кадров: пауза ≥ 20 кадров — настоящий рез в post. Кадр за кадром
    # случайные метки дают паузы в 1–2 кадра, и post не режет ничего: сравнивать тогда нечего.
    firered = np.empty(n)
    pos, val = 0, int(rng.integers(0, 2))
    while pos < n:
        ln = int(rng.integers(40, 121))
        firered[pos:pos + ln] = val
        pos += ln
        val = 1 - val
    firered = np.clip(firered + rng.normal(0.0, 0.05, n), 0.0, 1.0)
    X = rng.normal(0.0, 1.0, (n, 14)).astype(np.float32)
    X[:, 4] = firered
    lab = firered > 0.5
    if inverted:
        lab = ~lab
    owner = []
    start = None
    for i, v in enumerate(list(lab) + [False]):
        if v and start is None:
            start = i
        if not v and start is not None:
            owner.append([round(start * 0.01, 3), round(i * 0.01, 3)])
            start = None
    np.savez_compressed(stem + ".voicefeat.npz", X=X, pieces=np.array([[0.0, n * 0.01]]),
                        words_start=np.array([0.05, 10.0, 20.0]), words_end=np.array([9.0, 19.0, 29.0]),
                        words_text=np.array(["а", "б", "в"]), n=np.array(n),
                        model=np.array(["voice_keep_model.json", "x"]), post=np.array(voice_keep.POST, float),
                        version=np.array(1))
    write_project(stem + ".project.json", {"cams": [], "offsets": [0.0], "fps": 60, "cam_return": 2,
                                           "scale": 50.4, "keep": owner, "speaker": speaker})
    open(stem + ".cuts.json", "w", encoding="utf-8").write("[]")
    t = T0 + idx * 100.0
    os.utime(stem + ".project.json", (t, t))
    os.utime(stem + ".cuts.json", (t - 3600, t - 3600))
    return stem


def _count_learn(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Считаем вызовы самого обучения (кандидат + итоговая модель — это одно обучение)."""
    calls = [0]
    real = voice_learn._learn

    def counting(*a: Any, **k: Any) -> Any:
        calls[0] += 1
        return real(*a, **k)

    monkeypatch.setattr(voice_learn, "_learn", counting)
    return calls


def _need_sklearn() -> None:
    """Тест сравнивает НАСТОЯЩИЕ выученные модели (формат файла, решение «не хуже» по цене) — без
    sklearn проверять нечего. В CI sklearn не ставят: там тест пропускается с этой причиной."""
    pytest.importorskip("sklearn", reason="тест проверяет настоящее обучение, в CI sklearn нет")


def _fast_train(monkeypatch: pytest.MonkeyPatch) -> None:
    """Обучение без sklearn: постоянная модель. Для тестов отбора клипов, состояния и замка —
    им важно, ЧТО и СКОЛЬКО раз учится, а не качество модели. Без подмены в CI (sklearn нет)
    `_learn` падал на импорте, ошибку глушил `ensure_model`, состояние не писалось — и тесты
    замка и отбора клипов на Linux не проверяли ничего."""
    def const(X: Any, y: Any, w: Any, **kw: Any) -> dict[str, Any]:
        return {"kind": "бустинг", "features": list(voice_keep.FEATURES), "baseline": 0.0,
                "version": voice_keep.MODEL_VERSION, "trees": []}

    monkeypatch.setattr(voice_keep, "train", const)


def _state(env: dict[str, Any], key: str) -> dict[str, Any]:
    return json.loads((env["models"] / ("voice_keep_state.%s.json" % key)).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------------------------------


def test_меньше_трёх_правленых_берём_общую_модель(env: dict[str, Any]) -> None:
    key = _profile(env, "Спикер A", env["tmp"] / "a")
    _clip(env["tmp"] / "a", "c0", "Спикер A", 0)
    _clip(env["tmp"] / "a", "c1", "Спикер A", 1)
    assert voice_learn.ensure_model("Спикер A", lambda *a, **k: None) == env["general"]
    assert not (env["models"] / ("voice_keep_model.%s.json" % key)).exists()
    assert not (env["models"] / ("voice_keep_state.%s.json" % key)).exists()


def test_три_новых_учится_и_пишет_модель_и_состояние(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _need_sklearn()
    key = _profile(env, "Спикер A", env["tmp"] / "a")
    stems = [_clip(env["tmp"] / "a", "c%d" % i, "Спикер A", i, seed=i) for i in range(3)]
    calls = _count_learn(monkeypatch)
    path = voice_learn.ensure_model("Спикер A", lambda *a, **k: None)
    assert calls[0] == 1
    assert path == str(env["models"] / ("voice_keep_model.%s.json" % key))
    model = json.loads(open(path, encoding="utf-8").read())
    assert model["kind"] == "бустинг" and model["meta"]["clips"] and model["features"] == voice_keep.FEATURES
    st = _state(env, key)
    assert st["decision"] == "принята" and st["clips"] == 3
    assert sorted(st["seen"]) == sorted(os.path.basename(s) + "@" + str(int(T0 + i * 100.0))
                                        for i, s in enumerate(stems))


def test_повторный_вызов_без_новых_клипов_не_учится(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_train(monkeypatch)
    _profile(env, "Спикер A", env["tmp"] / "a")
    for i in range(3):
        _clip(env["tmp"] / "a", "c%d" % i, "Спикер A", i, seed=i)
    calls = _count_learn(monkeypatch)
    first = voice_learn.ensure_model("Спикер A", lambda *a, **k: None)
    second = voice_learn.ensure_model("Спикер A", lambda *a, **k: None)
    assert calls[0] == 1, "без новых клипов обучение не должно повторяться"
    assert second == first


def test_не_хуже_отвергает_и_модель_не_меняется(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Текущая модель выучена на верных метках. Новые клипы с перемешанными метками в учебной части
    делают кандидата хуже на отложенных (верные метки) — текущая остаётся, файл не трогаем."""
    _need_sklearn()
    key = _profile(env, "Спикер A", env["tmp"] / "a")
    for i in range(3):
        _clip(env["tmp"] / "a", "c%d" % i, "Спикер A", i, seed=i)
    voice_learn.ensure_model("Спикер A", lambda *a, **k: None)            # принята: текущая становится выученной
    model_path = env["models"] / ("voice_keep_model.%s.json" % key)
    before = model_path.read_bytes()
    assert _state(env, key)["decision"] == "принята"

    for i in range(3, 8):                                                 # 8 клипов: отложенные — две самые новые
        _clip(env["tmp"] / "a", "c%d" % i, "Спикер A", i, inverted=(i < 6), seed=i)
    path = voice_learn.ensure_model("Спикер A", lambda *a, **k: None)

    assert _state(env, key)["decision"] == "осталась прежняя"
    assert model_path.read_bytes() == before, "модель спикера не должна меняться при «хуже»"
    assert path == str(model_path)


def test_веса_спикер_в_три_раза_и_равенство_спикеров() -> None:
    groups = np.array(["a", "a", "b", "b", "b", "c"], dtype=object)
    w = voice_learn._weights(groups, "b")
    assert np.isclose(w[groups == "a"].sum(), 1.0)
    assert np.isclose(w[groups == "c"].sum(), 1.0)
    assert np.isclose(w[groups == "b"].sum(), 3.0)


def test_клип_чужого_спикера_не_в_его_правленых(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Клипы B не попадают в правленые A (но идут в учебный набор как чужие)."""
    _fast_train(monkeypatch)
    key_a = _profile(env, "Спикер A", env["tmp"] / "a")
    _profile(env, "Спикер B", env["tmp"] / "b")
    for i in range(3):
        _clip(env["tmp"] / "a", "a%d" % i, "Спикер A", i, seed=i)
    for i in range(3, 6):
        _clip(env["tmp"] / "b", "b%d" % i, "Спикер B", i, seed=i)
    voice_learn.ensure_model("Спикер A", lambda *a, **k: None)
    st = _state(env, key_a)
    assert st["clips"] == 3
    assert all(s.startswith("a") for s in st["seen"])


def test_клип_в_корзине_учитывается(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_train(monkeypatch)
    key = _profile(env, "Спикер A", env["tmp"] / "a")
    stems = [_clip(env["tmp"] / "a", "c%d" % i, "Спикер A", i, seed=i) for i in range(3)]
    trash = env["tmp"] / "a" / "_reelsi_trash" / "запись1"
    trash.mkdir(parents=True)
    for stem in stems[:1]:
        base = os.path.basename(stem)
        for ext in (".voicefeat.npz", ".project.json", ".cuts.json"):
            os.replace(stem + ext, trash / (base + ext))
    voice_learn.ensure_model("Спикер A", lambda *a, **k: None)
    assert _state(env, key)["clips"] == 3


def test_папка_моделей_из_переменной(env: dict[str, Any]) -> None:
    assert voice_learn.model_dir() == os.path.abspath(str(env["models"]))


def test_без_спикера_общая_модель(env: dict[str, Any]) -> None:
    assert voice_keep.model_path(None) == env["general"]
    assert voice_keep.model_path("такого_нет") == env["general"]


def test_два_потока_обучение_одно(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Две нарезки одного спикера разом: вторая ждёт замок и берёт готовую модель, обучение одно."""
    _fast_train(monkeypatch)
    _profile(env, "Спикер A", env["tmp"] / "a")
    for i in range(3):
        _clip(env["tmp"] / "a", "c%d" % i, "Спикер A", i, seed=i)
    calls = _count_learn(monkeypatch)
    real_learn = voice_learn._learn

    def slow(*a: Any, **k: Any) -> Any:
        time.sleep(0.3)                    # держим замок, чтобы второй поток реально ждал
        return real_learn(*a, **k)

    monkeypatch.setattr(voice_learn, "_learn", slow)
    out: list[str] = []
    threads = [threading.Thread(target=lambda: out.append(voice_learn.ensure_model("Спикер A", lambda *a, **k: None)))
               for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=120)
    assert len(out) == 2 and out[0] == out[1]
    assert calls[0] == 1
