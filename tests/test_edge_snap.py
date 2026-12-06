# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Ступень «Края по звуку» (core/gigaam_cut/edge_snap.py, 28.10).

Правило владельца с его правок: край куска — за речью + 160 мс хвоста и − 45 мс
головы, дыра без речи длиннее 0.3 с режется. Сверка — с функциями стенда
(tests/fixtures/edge_rule_ref.py): на тех же входах тот же результат.

Звук синтетический: известно, где тон-речь (220 Гц), где выдох (−30 дБ к речи),
где тишина. Тесты тянут звук через _edge_stage, а не через голую функцию: тогда
мутация на вызове (pad_tail в pipeline) ломает именно эти тесты.
"""
import os
import sys

import numpy as np
import pytest
import soundfile as sf

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(HERE, "fixtures"))

from core import cutstages  # noqa: E402
from core import speakers  # noqa: E402
from core.gigaam_cut import edge_snap  # noqa: E402
from core.gigaam_cut import pipeline  # noqa: E402
from core.gigaam_cut import takes  # noqa: E402
from core.gigaam_cut import tune  # noqa: E402
import edge_rule_ref as ref  # noqa: E402

SR = 16000


def _signal(parts, total, seed=0):
    """parts: (вид, t0, t1). tone — речь 220 Гц ~0.13 rms; breath — выдох −30 дБ к речи."""
    rng = np.random.default_rng(seed)
    x = np.zeros(int(round(total * SR)), dtype=np.float32)
    t = np.arange(len(x)) / SR
    for kind, t0, t1 in parts:
        i0, i1 = int(round(t0 * SR)), int(round(t1 * SR))
        if kind == "tone":
            x[i0:i1] = 0.3 * np.sin(2 * np.pi * 220 * t[i0:i1])
        elif kind == "breath":
            x[i0:i1] = rng.normal(0, 0.3 * 10 ** (-30 / 20), i1 - i0)
    return x


def _wav(tmp_path, parts, total=4.0, name="a.wav"):
    p = str(tmp_path / name)
    sf.write(p, _signal(parts, total), SR, subtype="FLOAT")
    return p


def _emit_log():
    lines = []

    def emit(*a, **k):
        text = a[0] if a else ""
        try:
            text = text.format(**k) if k else text
        except (KeyError, IndexError, ValueError):
            pass
        lines.append(str(text))
    return lines, emit


def _frames(*ranges):
    """Маска по кадрам: ranges — пары [s, e) в кадрах 10 мс."""
    n = max(e for _, e in ranges) + 50
    m = np.zeros(n, dtype=bool)
    for s, e in ranges:
        m[s:e] = True
    return m


def _run_stage(tmp_path, parts, keep, assign=None, stages=None, total=4.0):
    wav = _wav(tmp_path, parts, total)
    lines, emit = _emit_log()
    return pipeline._edge_stage(stages if stages is not None else {"edges": True},
                                keep, assign, wav, emit), lines


# --------------------------------------------------------------------------- #
# Правило на синтетике через _edge_stage
# --------------------------------------------------------------------------- #
def test_tail_lands_160ms_after_tone(tmp_path):
    """Хвост встаёт на конец тона + 160 мс; выдох за тоном не входит в кусок."""
    (keep, _, _), _ = _run_stage(tmp_path, [("tone", 1.0, 2.0), ("breath", 2.0, 2.5)],
                                 [(0.9, 2.5)])
    assert len(keep) == 1
    assert keep[0][1] == pytest.approx(2.0 + 0.16, abs=0.015)


def test_head_lands_45ms_before_tone(tmp_path):
    (keep, _, _), _ = _run_stage(tmp_path, [("breath", 0.6, 0.95), ("tone", 1.0, 2.0)],
                                 [(0.9, 2.5)])
    # Кадр речи — окно 30 мс с шагом 10 мс: первый «речевой» кадр может начаться до
    # фронта тона на 20 мс, поэтому допуск 30 мс (эталон стенда работает так же).
    assert keep[0][0] == pytest.approx(1.0 - 0.045, abs=0.03)


def test_half_second_pause_inside_piece_is_cut(tmp_path):
    """Пауза 0.5 с внутри куска вырезается, с запасами по краям."""
    parts = [("tone", 1.0, 1.5), ("tone", 2.0, 2.5)]
    (keep, _, _), lines = _run_stage(tmp_path, parts, [(0.9, 2.6)])
    assert len(keep) == 2
    assert keep[0][1] == pytest.approx(1.5 + 0.16, abs=0.02)
    assert keep[1][0] == pytest.approx(2.0 - 0.045, abs=0.03)   # см. допуск в test_head_lands_45ms
    assert any("подрезано краёв" in s for s in lines)


def test_two_tenths_pause_is_kept(tmp_path):
    """Пауза 0.2 с — не дыра (порог 0.3 с): кусок остаётся один."""
    parts = [("tone", 1.0, 1.5), ("tone", 1.7, 2.5)]
    (keep, _, _), _ = _run_stage(tmp_path, parts, [(0.9, 2.6)])
    assert len(keep) == 1


def test_parents_follow_split(tmp_path):
    """Дыра делит первый кусок надвое: оба наследуют его камеру (0), второй — свою (1)."""
    parts = [("tone", 1.0, 1.5), ("tone", 2.0, 2.5), ("tone", 3.0, 3.4)]
    (keep, assign, _), _ = _run_stage(tmp_path, parts, [(0.9, 2.6), (2.95, 3.5)],
                                      assign=[0, 1])
    assert len(keep) == 3
    assert assign == [0, 0, 1]


# --------------------------------------------------------------------------- #
# Чистая логика на масках
# --------------------------------------------------------------------------- #
def test_snap_parents_on_mask():
    mask = _frames((100, 150), (200, 250), (400, 460))
    keep = [(0.9, 3.5), (4.0, 4.6)]
    out, parents = edge_snap.snap_keep(keep, mask, 0.045, 0.16, 0.30)
    assert parents == [0, 0, 1]
    assert out[0][0] == pytest.approx(0.955, abs=1e-6)
    assert out[1][0] == pytest.approx(1.955, abs=1e-6)


def test_dropped_piece_has_no_parent():
    mask = _frames((100, 150))
    out, parents = edge_snap.snap_keep([(0.9, 1.5), (9.0, 9.01)], mask, 0.045, 0.16, 0.30)
    assert parents == [0] * len(out)


def test_empty_mask_keeps_everything():
    keep = [(0.5, 1.0), (2.0, 3.0)]
    out, parents = edge_snap.snap_keep(keep, np.zeros(0, dtype=bool), 0.045, 0.16, 0.30)
    assert out == keep and parents == [0, 1]


def test_removed_spans_reports_cut_hole():
    before = [(0.9, 2.6)]
    after = [(0.955, 1.66), (1.955, 2.66)]
    spans = edge_snap.removed_spans(before, after)
    # два места: подрезана голова (0.9→0.955) и дыра (1.66→1.955); хвост 2.6→2.66 — добор, не срез
    assert len(spans) == 2
    assert spans[0] == pytest.approx((0.9, 0.955)) and spans[1] == pytest.approx((1.66, 1.955))


def test_removed_spans_skips_short_bits():
    spans = edge_snap.removed_spans([(0.0, 1.0)], [(0.0, 0.99)])
    assert spans == []


# --------------------------------------------------------------------------- #
# Сверка с эталоном стенда
# --------------------------------------------------------------------------- #
def _rand_mask(seed, n=2000):
    rng = np.random.default_rng(seed)
    m, i, on = np.zeros(n, dtype=bool), 0, bool(rng.integers(2))
    while i < n:
        ln = int(rng.integers(1, 60))
        m[i:i + ln] = on
        i += ln
        on = not on
    return m


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_matches_reference_rule(seed):
    mask = _rand_mask(seed)
    rng = np.random.default_rng(100 + seed)
    starts = np.sort(rng.uniform(0, 18, 30))
    keep = [(float(s), float(s + rng.uniform(0.2, 3.0))) for s in starts]
    got, _ = edge_snap.snap_keep(keep, mask, 0.045, 0.16, 0.30)
    want = ref.predict(keep, mask, 0.045, 0.16, 0.30, mode="old")
    assert got == want


# --------------------------------------------------------------------------- #
# Выключатель, сбой чтения, камеры, лог, cutlog, профиль
# --------------------------------------------------------------------------- #
def test_stage_off_keeps_keep(tmp_path):
    parts = [("tone", 1.0, 2.0), ("breath", 2.0, 2.5)]
    (keep, assign, spans), _ = _run_stage(tmp_path, parts, [(0.9, 2.5)], stages={"edges": False})
    assert keep == [(0.9, 2.5)] and assign is None and spans == []


def test_unreadable_audio_keeps_keep_and_warns(tmp_path):
    lines, emit = _emit_log()
    keep = [(0.9, 2.5)]
    got_keep, got_assign, spans = pipeline._edge_stage(
        {"edges": True}, keep, None, str(tmp_path / "нет_такого.wav"), emit)
    assert got_keep == keep and spans == []
    assert any("звук не прочитан" in s for s in lines)


def test_assign_follows_parents_after_hole(tmp_path):
    """Дыра режет кусок надвое — оба куска на камере родителя."""
    parts = [("tone", 1.0, 1.5), ("tone", 2.0, 2.5)]
    (keep, assign, _), _ = _run_stage(tmp_path, parts, [(0.9, 2.6)], assign=[1])
    assert len(keep) == 2
    assert assign == [1, 1]


def test_build_cutlog_writes_edge_records():
    words = [{"w": "а", "start": 0.0, "end": 1.0}]
    log = takes.build_cutlog(words, set(), edge_spans=[(1.0, 1.3)])
    rec = [c for c in log if c.get("rule") == "edges"]
    assert len(rec) == 1
    assert rec[0]["source"] == "звук" and rec[0]["reason"] == "край по звуку"
    assert rec[0]["t0"] == 1.0 and rec[0]["t1"] == 1.3


def test_stage_is_registered_after_breath():
    # При включённом «Голосе» края гасятся им; проверяем собственное умолчание ступени — при выключенном.
    norm, _ = cutstages.normalize({"voice": False})
    assert norm["edges"] is True
    keys = [s["key"] for s in cutstages.STAGES]
    assert keys.index("edges") == keys.index("breath") + 1
    assert cutstages.normalize({"edges": False})[0]["edges"] is False


def test_profile_defaults_wired():
    for k in ("edge_db", "edge_pad_head", "edge_pad_tail", "edge_hole"):
        assert k in speakers.CUT_DEFAULTS and k in tune._CUT_GLOBALS
    assert speakers.CUT_DEFAULTS["edge_db"] == tune.EDGE_DB == 22.0
    assert speakers.CUT_DEFAULTS["edge_hole"] == tune.EDGE_HOLE == 0.30


def test_profile_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(speakers, "SPEAKER_DIR", str(tmp_path))
    with pytest.raises(ValueError):
        speakers.save("Т", {"cut": {"edge_db": 5}})
    with pytest.raises(ValueError):
        speakers.save("Т", {"cut": {"edge_hole": True}})
    with pytest.raises(ValueError):
        speakers.save("Т", {"cut": {"edge_pad_tail": 0.9}})
    speakers.save("Т", {"cut": {"edge_db": 18, "edge_hole": 0.5}})


# --------------------------------------------------------------------------- #
# Обрезка по границам звука (защита ступени, не часть правила стенда)
# --------------------------------------------------------------------------- #
def test_piece_start_never_negative(tmp_path):
    """Машинный кусок с 0.05 с, речь с нуля: голова уходит в минус без обрезки."""
    (keep, _, _), _ = _run_stage(tmp_path, [("tone", 0.0, 1.0)], [(0.05, 1.5)], total=2.0)
    assert len(keep) == 1
    assert keep[0][0] >= 0.0


def test_piece_end_never_past_audio(tmp_path):
    """Речь до 1.9 с, файл 2.0 с: хвост с запасом 160 мс не выходит за конец звука."""
    (keep, _, _), _ = _run_stage(tmp_path, [("tone", 1.0, 1.9)], [(1.5, 2.3)], total=2.0)
    assert len(keep) == 1
    assert keep[0][1] <= 2.0 + 1e-6


def test_piece_beyond_audio_dropped_with_parent(tmp_path):
    """Кусок целиком за концом звука выбрасывается вместе с родителем; assign идёт за ним."""
    (keep, assign, _), _ = _run_stage(tmp_path, [("tone", 0.0, 1.0)],
                                      [(0.05, 1.5), (2.2, 2.5)], assign=[0, 1], total=2.0)
    assert len(keep) == 1
    assert assign == [0]


def test_clamp_keep_pure():
    out, par = edge_snap.clamp_keep([(-0.04, 1.0), (1.9, 2.4), (2.2, 2.5)], [0, 1, 2], 2.0)
    assert out == [(0.0, 1.0), (1.9, 2.0)]
    assert par == [0, 1]


# --------------------------------------------------------------------------- #
# Подрезка (shrink_only): куски не шире исходных, наложений нет
# --------------------------------------------------------------------------- #
def _no_overlap(keep):
    return all(a <= b for a, b in keep) and all(
        keep[j][1] <= keep[j + 1][0] + 1e-9 for j in range(len(keep) - 1))


def test_shrink_only_keeps_inside_original():
    """Сплошная речь, куски встык: доводка тянет края наружу, подрезка возвращает их к входу."""
    mask = np.ones(400, dtype=bool)
    keep = [(0.5, 1.0), (1.0, 2.0)]
    snapped, parents = edge_snap.snap_keep(keep, mask, 0.045, 0.16, 0.30)
    assert snapped != keep                                # доводка действительно расширила
    out, par = edge_snap.shrink_only(keep, snapped, parents)
    assert out == keep and par == parents


def test_shrink_only_keeps_cut_pause():
    """Пауза 0.06 с между кусками на сплошной речи: после доводки и подрезки не уже исходной."""
    mask = np.ones(400, dtype=bool)
    keep = [(0.5, 1.5), (1.56, 2.5)]
    snapped, parents = edge_snap.snap_keep(keep, mask, 0.045, 0.16, 0.30)
    out, _ = edge_snap.shrink_only(keep, snapped, parents)
    assert _no_overlap(out)
    assert out[1][0] - out[0][1] >= 0.06 - 1e-9


def test_stage_has_no_overlaps(tmp_path):
    """Через _edge_stage: два куска встык на речи — наложений в выходе нет."""
    (keep, assign, _), _ = _run_stage(tmp_path, [("tone", 1.0, 3.5)],
                                      [(0.9, 2.0), (2.0, 3.0)], assign=[0, 1])
    assert _no_overlap(keep)
    assert len(assign) == len(keep)


def _rand_keep(seed, n=8):
    """Упорядоченный keep без наложений: часть кусков встык, часть с паузами 0.02–0.5 с."""
    rng = np.random.default_rng(200 + seed)
    keep, t = [], float(rng.uniform(0.5, 1.5))
    for _ in range(n):
        ln = float(rng.uniform(0.3, 1.5))
        keep.append((t, t + ln))
        t += ln + (0.0 if rng.random() < 0.4 else float(rng.uniform(0.02, 0.5)))
    return keep


@pytest.mark.parametrize("seed", list(range(1, 21)))
def test_shrink_fuzz(seed):
    mask = _rand_mask(seed)
    keep = _rand_keep(seed)
    dur = len(mask) * edge_snap.FR
    snapped, parents, _ = edge_snap.snap_keep_stats(keep, mask, 0.045, 0.16, 0.30)
    snapped, parents = edge_snap.clamp_keep(snapped, parents, dur)
    out, par = edge_snap.shrink_only(keep, snapped, parents)
    assert _no_overlap(out)
    assert len(out) == len(par)
    assert all(b - a >= edge_snap.MIN_PIECE - 1e-12 for a, b in out)
    # каждый кусок лежит внутри своего исходного родителя
    for (a, b), p in zip(out, par):
        assert a >= keep[p][0] - 1e-9 and b <= keep[p][1] + 1e-9
