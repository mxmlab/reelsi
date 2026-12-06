# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Ступень «Голос и паузы» в нарезке: пайплайн, сайдкары, журнал, флаг CLI.

Что проверяем без тяжёлых моделей. Вероятности речи подменены (FireRedVAD в сервисе), модель —
маленькая, обученная на признаке «громк.» (`voice_keep.train`), слова и звук — свои. Настоящие
`voice_keep.run` и `_voice_stage` работают целиком: куски, причины, метки, сайдкары.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf

from core import cutstages
from core import model_service
from core.gigaam_cut import pipeline
from core.gigaam_cut import voice_keep
from core.gigaam_cut.takes import build_cutlog
from core.umsg import ReelsiError


@pytest.fixture(autouse=True)
def _mock_pipeline_sidecars(monkeypatch: pytest.MonkeyPatch) -> None:
    """Внешние зависимости — подмены: VRAM, XML, черновик, вздохи (сервис), как в test_pipeline_stages."""
    monkeypatch.setattr(pipeline.aicut, "unload_ours", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.aicut, "warn_foreign_models", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.xmlbuild, "build", lambda *a, **k: {"total_s": 10.0, "segments": 1})
    monkeypatch.setattr(pipeline.draftrender, "clean_tmp", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.model_service, "preload_breath", lambda: None)
    monkeypatch.setattr(pipeline, "_cut_breaths", lambda k, a, *args, **kw: (k, a, []))
    # Слова подменены на голове GigaAM (`model_service.transcribe`). Без пакета gigaam (в CI его нет)
    # нарезка откатывается на CTC-движок мимо этой подмены. Зелёными тесты были лишь после соседа по
    # воркеру, который через `model_service._install_subst` оставил заглушку gigaam в sys.modules.
    monkeypatch.setattr("core.aicut.config.gigaam_installed", lambda: True)


def _voiced(firered: np.ndarray, seed: int = 2) -> np.ndarray:
    """Звук по кадрам: тон 200 Гц там, где речь, почти тишина в остальных."""
    rng = np.random.default_rng(seed)
    x = rng.normal(0, 1e-3, len(firered) * 160).astype(np.float32)
    tone = (0.3 * np.sin(2 * np.pi * 200 * np.arange(len(firered) * 160) / 16000)).astype(np.float32)
    on = np.repeat(firered > 0.5, 160)
    x[on] = tone[on]
    return x


def _example() -> tuple[np.ndarray, np.ndarray, list[dict[str, Any]]]:
    """Клип на 3.5 с: три слова, две паузы без слов (громкая и тихая) — как в тесте voice_keep."""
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
    return x, firered, words


def _toy_model() -> dict[str, Any]:
    """Модель, которая знает одно: речь там, где firered > 0.5 (признак 4).

    Собрана руками в формате `voice_keep.train` (один пень), а не обучена: тест проверяет ступень,
    а не sklearn — в CI его нет, и обучение роняло тест на импорте.
    """
    stump = dict(feature=[4, 0, 0], thr=[0.5, 0.0, 0.0], left=[1, 1, 2], right=[2, 1, 2],
                 leaf=[False, True, True], value=[0.0, -6.0, 6.0])
    return dict(kind="бустинг", features=list(voice_keep.FEATURES), baseline=0.0,
                version=voice_keep.MODEL_VERSION, trees=[stump])


def _wav(tmp_path: Path, x: np.ndarray) -> str:
    path = str(tmp_path / "a.wav")
    sf.write(path, x, 16000, subtype="PCM_16")
    return path


class _Log:
    """Запись вызовов emit: (шаблон, аргументы)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, msg: str, **kw: Any) -> None:
        self.calls.append((msg, kw))

    def lines(self) -> list[str]:
        return [m for m, _ in self.calls]


def _run_with(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stages: dict[str, Any],
              words: list[dict[str, Any]]) -> tuple[Any, Any]:
    monkeypatch.setattr(pipeline.model_service, "transcribe", lambda *a, **k: words)
    monkeypatch.setattr(pipeline, "decide_markup_voted", lambda *a, **k: (set(range(len(words))), set(), "", []))
    out = str(tmp_path / "out.xml")
    keep, cutlog, _draft, _info = pipeline._run("dummy.wav", ["cam1.mp4"], [0.0], out, 50.4,
                                                stages=stages, emit=lambda *a, **k: None)
    return keep, cutlog


# --------------------------------------------------------------------------------------------------
# 1. _voice_stage: куски, причины, метки и сайдкары.


def test_voice_stage_куски_причины_сайдкары(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Настоящие `voice_keep.run`: вырезы с причинами, `.breaths.json` и `.voicefeat.npz` пишутся."""
    x, firered, words = _example()
    monkeypatch.setattr(pipeline.model_service, "frvad_probs", lambda wav: firered.astype(np.float32))
    monkeypatch.setattr(pipeline.voice_keep, "load_model", lambda path=None: _toy_model())
    wav = _wav(tmp_path, x)
    out = str(tmp_path / "out.xml")
    log = _Log()

    new_keep, new_assign, marks, cuts = pipeline._voice_stage([(0.05, 1.95)], None, wav, words, out, None, log)

    assert len(new_keep) >= 2
    assert new_assign is None
    reasons = [c["причина"] for c in cuts]
    assert "пауза 330 мс: вдох или шум" in reasons, reasons
    assert "пауза 330 мс, тишина" in reasons, reasons
    assert isinstance(marks, list)

    base = os.path.splitext(out)[0]
    with open(base + ".breaths.json", encoding="utf-8") as f:
        assert isinstance(json.load(f), list)

    with np.load(base + ".voicefeat.npz", allow_pickle=False) as d:
        assert d["X"].shape == (350, 14) and d["X"].dtype == np.float32
        assert int(d["version"]) == 1 and int(d["n"]) == 350
        assert d["words_text"].tolist() == ["а", "б", "в"]
        assert d["pieces"].tolist() == [[0.05, 1.95]]
        assert d["model"][0] == "voice_keep_model.json" and len(str(d["model"][1])) == 64
        assert d["post"].tolist() == list(voice_keep.POST)

    assert any(m.startswith("  голос: кусков") for m in log.lines()), log.lines()


@pytest.mark.parametrize(("second_start", "seam"), [(1.45, 1.30), (1.05, 1.00)],
                         ids=["касание", "перекрытие"])
def test_voice_stage_сохраняет_стык_и_камеры(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          second_start: float, seam: float) -> None:
    """Непрерывный звук через стык не должен склеить два монтажных куска и потерять камеры."""
    firered = np.ones(200, dtype=np.float32)
    words = [{"w": "первое", "start": 0.3, "end": 0.95},
             {"w": "второе", "start": second_start, "end": 1.7}]
    monkeypatch.setattr(pipeline.model_service, "frvad_probs", lambda wav: firered)
    monkeypatch.setattr(voice_keep, "predict", lambda X, model: firered)
    wav = _wav(tmp_path, _voiced(firered))
    out = str(tmp_path / "out.xml")

    keep, assign, _, cuts = pipeline._voice_stage(
        [(0.3, 0.95), (second_start, 1.7)], [0, 1], wav, words, out, None, _Log())

    assert np.allclose(keep, [(0.15, seam), (seam, 2.0)])
    assert assign == [0, 1]
    assert cuts == []


def test_voice_stage_без_сервиса_ошибка_с_кодом(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервис моделей не запустился — ReelsiError с кодом voice_no_service; запасного пути нет."""
    x, _firered, words = _example()

    def no_service(wav: str) -> Any:
        raise model_service.ServiceUnavailable("нет сервиса")

    monkeypatch.setattr(pipeline.model_service, "frvad_probs", no_service)
    wav = _wav(tmp_path, x)
    with pytest.raises(ReelsiError) as info:
        pipeline._voice_stage([(0.05, 1.95)], None, wav, words, str(tmp_path / "out.xml"), None, _Log())
    assert info.value.code == "voice_no_service"


# --------------------------------------------------------------------------------------------------
# 2. _run: ступень заменяет подгон, вздохи и края; журнал и сайдкары.


def test_run_голос_заменяет_подгон_вздохи_края(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """При voice: `_voice_stage` вызван, refine/вздохи/края — нет; в .cuts.json запись rule=voice с причиной."""
    _x, _firered, words = _example()
    stages = cutstages.normalize({"voice": True, "pauses": "off", "sense": False, "draft": False})[0]
    assert stages["refine"] is False and stages["breath"] is False and stages["edges"] is False

    calls: list[Any] = []

    def fake_voice(keep: Any, assign: Any, wav: str, ws: Any, out: str, speaker: Any, emit: Any) -> Any:
        calls.append(keep)
        cuts = [{"t0": 0.54, "t1": 0.87, "причина": "пауза 330 мс, тишина"}]
        return [(0.05, 1.95)], assign, [], cuts

    def forbidden(*a: Any, **k: Any) -> Any:
        raise AssertionError("при voice эта ступень не должна вызываться")

    monkeypatch.setattr(pipeline, "_voice_stage", fake_voice)
    monkeypatch.setattr(pipeline, "refine_keep", forbidden)
    monkeypatch.setattr(pipeline, "_breath_stage", forbidden)
    monkeypatch.setattr(pipeline, "_edge_stage", forbidden)

    keep, cutlog = _run_with(monkeypatch, tmp_path, stages, words)

    assert len(calls) == 1
    assert keep == [(0.05, 1.95)]
    voice_entries = [c for c in cutlog if c["rule"] == "voice"]
    assert len(voice_entries) == 1
    entry = voice_entries[0]
    assert entry["source"] == "голос"
    assert entry["reason"] == "пауза 330 мс, тишина"
    assert entry["text"] == "(пауза)"
    with open(os.path.splitext(str(tmp_path / "out.xml"))[0] + ".cuts.json", encoding="utf-8") as f:
        saved = json.load(f)
    assert any(c.get("rule") == "voice" and c.get("reason") == "пауза 330 мс, тишина" for c in saved)


def test_voice_off_снимает_старый_voicefeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ступень выключена: старый .voicefeat.npz от прошлой нарезки снимается, как и другие сайдкары."""
    _x, _firered, words = _example()
    stale = os.path.splitext(str(tmp_path / "out.xml"))[0] + ".voicefeat.npz"
    with open(stale, "wb") as f:
        f.write(b"old")
    stages = cutstages.normalize({"voice": False, "pauses": "off", "sense": False, "draft": False,
                                  "refine": False, "breath": False, "edges": False})[0]
    monkeypatch.setattr(pipeline, "refine_keep", lambda k, *a, **kw: (k, list(range(len(k)))))
    monkeypatch.setattr(pipeline, "_voice_stage", lambda *a, **k: pytest.fail("при voice=False ступень не зовётся"))
    _run_with(monkeypatch, tmp_path, stages, words)
    assert not os.path.exists(stale)


def test_voice_guard_речь_больше_30_секунд_одним_куском(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Зеркальный гард работает и при voice: ролик вернулся одним куском дольше 30 с — отказ."""
    words = [{"w": "а", "start": 0.0, "end": 40.0}]
    stages = cutstages.normalize({"voice": True, "pauses": "off", "sense": False, "draft": False})[0]
    monkeypatch.setattr(pipeline, "_voice_stage", lambda keep, assign, *a, **k: ([(0.0, 40.0)], assign, [], []))
    with pytest.raises(ReelsiError):
        _run_with(monkeypatch, tmp_path, stages, words)


# --------------------------------------------------------------------------------------------------
# 3. Журнал: текст выреза — слова, которые он задевает; пустой — «(пауза)».


def test_build_cutlog_голос_текст_и_причина() -> None:
    words = [{"w": "а", "start": 0.1, "end": 0.5},
             {"w": "б", "start": 0.9, "end": 1.2}]
    log = build_cutlog(words, set(), (), [], None,
                       voice_spans=[{"t0": 0.95, "t1": 1.05, "причина": "x"},
                                    {"t0": 0.6, "t1": 0.8, "причина": "пауза 200 мс, тишина"}])
    voice = [c for c in log if c["rule"] == "voice"]
    assert {c["text"] for c in voice} == {"б", "(пауза)"}
    assert all(c["source"] == "голос" for c in voice)
    assert {c["reason"] for c in voice} == {"x", "пауза 200 мс, тишина"}


# --------------------------------------------------------------------------------------------------
# 4. CLI: флаг --no-voice передаётся, когда ступень выключена.


def test_jobs_передаёт_no_voice_когда_ступень_выключена(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import api.jobs as jobs

    captured: list[list[str]] = []

    class FakePopen:
        def __init__(self, cmd: list[str], *args: Any, **kwargs: Any) -> None:
            captured.append(cmd)
            self.stdout = []

        def wait(self) -> int:
            return 0

        def poll(self) -> int:
            return 0

    monkeypatch.setattr(jobs.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(jobs, "items_init", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "item_set", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "job_finish", lambda: None)

    jobs.run_omnicut_job(str(tmp_path), [["cam1.mp4"]], stages={"draft": True, "voice": False})
    assert "--no-voice" in captured[-1]

    jobs.run_omnicut_job(str(tmp_path), [["cam1.mp4"]], stages={"draft": True})
    assert "--no-voice" not in captured[-1]


# --------------------------------------------------------------------------------------------------
# 5. Ошибка FireRedVAD — свой код, а не автозвуковый.


def test_frvad_ошибка_сервиса_своим_кодом(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервис ответил отказом по FireRedVAD: код `frvad_failed`, текст про детектор речи, не про автозвук."""
    monkeypatch.setattr(model_service, "call", lambda *a, **k: {"ok": False, "error": "нет весов"})
    with pytest.raises(ReelsiError) as info:
        model_service.frvad_probs("x.wav")
    assert info.value.code == "frvad_failed"
    assert "FireRedVAD" in str(info.value) and "нет весов" in str(info.value)
    assert "автозвук" not in str(info.value)
