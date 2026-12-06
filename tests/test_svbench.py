# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Тесты стендов предрасчёта рендера и сэмплера ресурсов: только чистые функции.

Без GPU и без ffmpeg. Проверяем: hx_from_mask побайтово совпадает с прежней инлайн-формулой
из track() (эталон переписан в тесте); сопоставление трека и масок по времени и статистика
п. 2c на ручных списках, включая None; разбор строк Get-Counter (несколько экземпляров одного
pid, мусорная строка).

Запуск:  python -m pytest tests/test_svbench.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.headtrack import hx_from_mask  # noqa: E402
from tools.bench_render_pre import (  # noqa: E402
    match_heads,
    percentile,
    pick_ranges,
    round_robin,
    summarize_heads,
)
from tools.res_sampler import parse_gpu_process_memory, parse_nvsmi_row  # noqa: E402

MIB = 1024 * 1024


def _inline_hx(mask: np.ndarray) -> float | None:
    """Эталон: прежняя инлайн-формула из track() до выноса в hx_from_mask (та же логика, та же запись)."""
    oh, ow = mask.shape
    if not np.any(mask):
        hx = None
    else:
        ys, xs = np.where(mask)
        top = int(ys.min())
        stripe = (ys >= top) & (ys < top + 0.12 * oh)
        stripe_xs = xs[stripe]
        if len(stripe_xs) == 0:
            hx = None
        else:
            hx = round(float(np.mean(stripe_xs)) / ow, 4)
    return hx


def _mask_head_and_shoulders(h: int = 90, w: int = 160) -> np.ndarray:
    yy, xx = np.ogrid[:h, :w]
    m = (yy - 20) ** 2 + (xx - 50) ** 2 <= 12 ** 2
    m[30:, 30:72] = True
    return m


def _mask_two_people(h: int = 90, w: int = 160) -> np.ndarray:
    yy, xx = np.ogrid[:h, :w]
    m = (yy - 22) ** 2 + (xx - 40) ** 2 <= 10 ** 2
    m |= (yy - 18) ** 2 + (xx - 120) ** 2 <= 12 ** 2
    m[32:, 20:60] = True
    m[28:, 100:140] = True
    return m


def _mask_random(seed: int = 7, h: int = 72, w: int = 120) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.random((h, w)) > 0.6


# ---------------------------------------------------------------- hx_from_mask

def test_hx_from_mask_пустая_маска_даёт_none():
    assert hx_from_mask(np.zeros((10, 20), dtype=bool)) is None


def test_hx_from_mask_прямоугольник_даёт_центр_верхней_полосы():
    m = np.zeros((100, 200), dtype=bool)
    m[20:80, 50:150] = True
    # top = 20, полоса строк 20..31 (12 % от 100), столбцы 50..149 -> среднее 99.5 / 200
    assert hx_from_mask(m) == 0.4975


def test_hx_from_mask_читает_только_верхнюю_полосу():
    m = np.zeros((100, 200), dtype=bool)
    m[10:12, 10:20] = True      # голова: верхняя полоса 10..21 строк -> столбцы 10..19
    m[50:90, 100:190] = True    # корпус ниже полосы не влияет
    assert hx_from_mask(m) == round(14.5 / 200, 4)


@pytest.mark.parametrize("make", [_mask_head_and_shoulders, _mask_two_people,
                                  lambda: _mask_random(seed=7), lambda: _mask_random(seed=11)])
def test_hx_from_mask_совпадает_с_прежней_формулой(make):
    m = make()
    assert hx_from_mask(m) == _inline_hx(m)


# ---------------------------------------------------------------- 2c: сопоставление по времени

def test_match_heads_счётчики_и_статистика_на_ручных_списках():
    mask_pts = [(0.0, 0.5), (0.1, 0.5), (0.2, None), (0.3, 0.4), (0.4, None)]
    track_pts = [
        (0.0, 0.5),     # пара, оба есть, |Δ| = 0
        (0.1, 0.52),    # пара, оба есть, |Δ| = 2 %
        (0.2, 0.6),     # маска пуста -> only_mask_none
        (0.3, None),    # трек пуст -> only_track_none
        (0.5, 0.3),     # ближайшая маска 0.4 дальше 0.05 -> без пары
        (0.4, None),    # оба пусты -> both_none
        (0.92, 0.7),    # маски рядом нет -> без пары
    ]
    res = match_heads(track_pts, mask_pts)
    assert res["track_points"] == 7
    assert res["track_with_hx"] == 5
    assert res["pairs"] == 5
    assert res["both_none"] == 1
    assert res["only_track_none"] == 1
    assert res["only_mask_none"] == 1
    assert res["covered"] == 2
    assert sorted(res["deltas"]) == pytest.approx([0.0, 2.0])
    summ = summarize_heads([res])
    assert summ["coverage"] == 0.4          # 2 из 5 точек трека с головой
    assert summ["delta_max_pct"] == pytest.approx(2.0)


def test_match_heads_допуск_по_времени_включительно():
    mask_pts = [(0.1, 0.3)]
    assert match_heads([(0.15, 0.3)], mask_pts)["pairs"] == 1   # ровно 0.05 с — в допуске
    assert match_heads([(0.16, 0.3)], mask_pts)["pairs"] == 0   # 0.06 с — мимо


def test_match_heads_пустые_списки():
    res = match_heads([(0.0, 0.5)], [])
    assert res["pairs"] == 0
    assert res["track_with_hx"] == 1
    assert summarize_heads([res])["coverage"] == 0.0


def test_summarize_heads_сводит_по_роликам_не_складывая_времена():
    a = match_heads([(0.0, 0.5), (0.1, 0.5)], [(0.0, 0.5), (0.1, 0.4)])     # Δ 0 и 10
    b = match_heads([(0.0, 0.2), (0.1, 0.2)], [(0.0, 0.22), (0.1, 0.2)])    # Δ 2 и 0
    summ = summarize_heads([a, b])
    assert summ["pairs"] == 4
    assert summ["covered"] == 4
    assert summ["delta_mean_pct"] == pytest.approx(3.0)
    assert summ["delta_max_pct"] == pytest.approx(10.0)
    assert summ["coverage"] == 1.0


def test_percentile_линейная_интерполяция():
    assert percentile([1.0, 2.0, 3.0, 4.0], 50) == pytest.approx(2.5)
    assert percentile([0.0, 2.0, 10.0], 95) == pytest.approx(9.2)
    assert percentile([], 95) is None


# ---------------------------------------------------------------- план прогона

def test_pick_ranges_по_сумме_и_пропуск_коротких():
    got = pick_ranges([(0.0, 3.0), (10.0, 10.1), (20.0, 25.0)], max_sec=4.0, min_sec=0.15)
    assert got == [(0.0, 3.0), (20.0, 21.0)]


def test_round_robin_по_кругу_между_роликами():
    got = round_robin([["a1", "a2", "a3"], ["b1"]], 3)
    assert got == [(0, "a1"), (1, "b1"), (0, "a2")]


# ---------------------------------------------------------------- сэмплер: разбор

def test_parse_gpu_process_memory_складывает_экземпляры_одного_pid():
    lines = [
        "pid_1234_luid_0x00000000_0x0000C3D9_phys_0_eng_0_engtype_3D|1048576",
        "pid_1234_luid_0x00000000_0x0000C3D9_phys_0_eng_1_engtype_Copy|2097152",
        "pid_99_luid_0x0_phys_0|мусор",
        "совсем не счётчик",
        "pid_42_luid_0x0_phys_0|3145728",
        "",
    ]
    got = parse_gpu_process_memory(lines)
    assert got == pytest.approx({1234: 3.0, 42: 3.0})
    assert 99 not in got


def test_parse_nvsmi_row_пропуски_в_None():
    assert parse_nvsmi_row("1234, 56, [N/A]") == [1234.0, 56.0, None]
