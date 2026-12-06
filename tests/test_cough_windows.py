# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Кашель и «кхе» короткими окнами: события, «где», вырезание, сайдкар.

Настоящий CED здесь не грузим: `breath._ced` подменяем матрицей, в которой кашель
задан диапазоном ЦЕНТРОВ окон. Центр окна — (a + b) / 2; диапазоны выбраны так,
чтобы не попадать на границы сетки шага 0.05 с.

Запуск:  py -3.10 -m pytest tests/test_cough_windows.py -q
"""
import json
import os
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from core import breath  # noqa: E402
from core.gigaam_cut import tune  # noqa: E402


def _fake_ced(cough_centers, *, speech=0.0, cls=47, p=0.40):
    """Подмена `breath._ced`: окна, чей центр попал в один из диапазонов, — класс cls
    с вероятностью p и речью speech; остальные окна — тишина (главный класс Speech 0.0)."""
    def fake(wav_path, y, spans, batch=32, service=False):
        M = np.zeros((len(spans), 527), dtype="float32")
        for i, (a, b) in enumerate(spans):
            c = (a + b) / 2
            if any(lo <= c <= hi for lo, hi in cough_centers):
                M[i, cls] = p
                M[i, 0] = speech
        return M
    return fake


@pytest.fixture
def wav(tmp_path, monkeypatch):
    """Файл звука-заглушка: читать его не нужно, `read_mono` подменён."""
    f = tmp_path / "clip.wav"
    f.write_bytes(b"")
    monkeypatch.setattr(breath, "read_mono", lambda path: np.zeros(16000 * 30, dtype="float32"))
    return str(f)


def test_adjacent_windows_merge_into_one_event(monkeypatch, wav):
    """Кашель 18.20–18.40 даёт окна с центрами 18.25..18.35 — одно событие после склейки."""
    monkeypatch.setattr(breath, "_ced", _fake_ced([(18.22, 18.38)]))
    ev = breath.cough_events(wav, [(17.0, 20.0)], [])
    assert len(ev) == 1
    assert ev[0]["t0"] == pytest.approx(18.15, abs=1e-6)
    assert ev[0]["t1"] == pytest.approx(18.45, abs=1e-6)
    assert ev[0]["класс"] == "кашель"
    assert ev[0]["источник"] == "окна"
    assert ev[0]["piece"] == 0


def test_windows_do_not_cross_piece_boundary(monkeypatch, wav):
    """Два куска, кашель на стыке: события не склеиваются через границу куска."""
    monkeypatch.setattr(breath, "_ced", _fake_ced([(2.9, 3.2)]))
    ev = breath.cough_events(wav, [(0.0, 3.0), (3.0, 6.0)], [])
    assert len(ev) == 2
    assert [e["piece"] for e in ev] == [0, 1]


@pytest.mark.parametrize("kw", [
    {"speech": 0.40, "p": 0.45},   # речь 0.40 >= COUGH_SPEECH_MAX: кашля нет
    {"speech": 0.60, "p": 0.30},   # главный класс — речь
    {"p": 0.10},                   # p ниже COUGH_P = 0.12
    {"cls": 100, "p": 0.50},       # главный класс не из COUGH_IDS
])
def test_not_cough_when_speech_or_weak_or_other_class(monkeypatch, wav, kw):
    monkeypatch.setattr(breath, "_ced", _fake_ced([(0.0, 3.0)], **kw))
    assert breath.cough_events(wav, [(0.0, 3.0)], []) == []


def test_where_pause_head_word(monkeypatch, wav):
    """«пауза» — мимо слов; «голова» — в начале куска, на первом слове; «слово» — посреди слова."""
    keep = [(0.0, 3.0)]
    words = [{"w": "а", "start": 1.0, "end": 1.5},
             {"w": "б", "start": 2.0, "end": 2.5}]

    monkeypatch.setattr(breath, "_ced", _fake_ced([(2.62, 2.88)]))      # между словами
    ev = breath.cough_events(wav, keep, words)
    assert [e["где"] for e in ev] == ["пауза"]

    monkeypatch.setattr(breath, "_ced", _fake_ced([(1.02, 1.18)]))      # перед «а», касается её
    ev = breath.cough_events(wav, keep, words)
    assert [e["где"] for e in ev] == ["голова"]

    monkeypatch.setattr(breath, "_ced", _fake_ced([(1.27, 1.33)]))      # посреди «а»
    ev = breath.cough_events(wav, keep, words)
    assert [e["где"] for e in ev] == ["слово"]


def test_apply_cough_cuts_pause_with_air_and_head_from_start(monkeypatch):
    keep = [(0.0, 3.0)]
    pause = [{"где": "пауза", "t0": 2.5, "t1": 2.9, "piece": 0}]
    out, cut, parents = breath.apply_cough(keep, pause, air=0.03, min_island=0.1)
    assert [(round(a, 2), round(b, 2)) for a, b in out] == [(0.0, 2.53), (2.87, 3.0)]
    assert len(cut) == 1 and parents == [0, 0]

    head = [{"где": "голова", "t0": 0.95, "t1": 1.25, "piece": 0}]
    out, cut, parents = breath.apply_cough(keep, head, air=0.03, min_island=0.1)
    assert [(round(a, 2), round(b, 2)) for a, b in out] == [(1.25, 3.0)]
    assert parents == [0]


def test_apply_cough_never_cuts_inside_word():
    keep = [(0.0, 3.0)]
    inside = [{"где": "слово", "t0": 1.2, "t1": 1.4, "piece": 0}]
    out, cut, parents = breath.apply_cough(keep, inside, air=0.03, min_island=0.1)
    assert out == keep and cut == [] and parents == [0]


def test_cut_breaths_runs_cough_without_breath_marks(monkeypatch, tmp_path, wav):
    """Вздохов нет (detect пуст) — кашель всё равно обработан и попадает в .breaths.json."""
    monkeypatch.setattr(breath, "detect", lambda *a, **k: [])
    event = {"t0": 2.5, "t1": 2.9, "p": 0.4, "класс": "кашель", "p_класс": 0.4,
             "речь": 0.0, "piece": 0, "pos": "середина", "где": "пауза", "источник": "окна"}
    monkeypatch.setattr(breath, "cough_events", lambda *a, **k: [dict(event)])
    out = str(tmp_path / "clip.xml")

    # кусок длинный: куски по краям реза должны пережить MIN_ISLAND (0.35 с)
    keep, assign, show = tune._cut_breaths([(0.0, 6.0)], [7], wav, [], out,
                                           emit=lambda *a, **k: None)

    assert [(round(a, 2), round(b, 2)) for a, b in keep] == [(0.0, 2.53), (2.87, 6.0)]
    assert assign == [7, 7]
    data = json.load(open(tmp_path / "clip.breaths.json", encoding="utf-8"))
    assert len(data) == 1
    assert data[0]["класс"] == "кашель" and data[0]["вырезано"] is True


def test_sidecar_overwritten_with_empty_list_when_nothing_found(monkeypatch, tmp_path, wav):
    """Прошлый прогон оставил метки; новый прогон ничего не нашёл — файл перезаписан `[]`,
    иначе редактор показал бы старые метки после перенарезки."""
    out = str(tmp_path / "clip.xml")
    side = tmp_path / "clip.breaths.json"
    side.write_text(json.dumps([{"t0": 1.0, "t1": 1.4, "p": 0.9, "класс": "вздох"}]),
                    encoding="utf-8")
    monkeypatch.setattr(breath, "detect", lambda *a, **k: [])
    monkeypatch.setattr(breath, "cough_events", lambda *a, **k: [])

    keep, assign, show = tune._cut_breaths([(0.0, 6.0)], None, wav, [], out,
                                           emit=lambda *a, **k: None)

    assert show == []
    assert json.load(open(side, encoding="utf-8")) == []
