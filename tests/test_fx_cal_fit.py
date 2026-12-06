# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Подгонка калибровки (tools/fx_cal/fit.py) без After Effects: подстановкой.

Метод тот же, что у AE_BLUR_PER_SIGMA: синтетический кадр с ИЗВЕСТНЫМ ответом
(сдвиг и σ тени, σ блюра, ширина свечения) подаётся в подгонку, и подгонка обязана
вернуть тот же ответ. Если метод врёт, это видно здесь, а не на первом рендере AE.

Проверяется:
1. тень: сдвиг и σ восстанавливаются на кадре 1080×1920 (и на масштабе 2 — там
   квадрат 600 px, а базовый кадр 300 px: это ровно та ошибка маски, которую
   поймали на Chrome-кадрах);
2. блюр: σ по краю совпадает с σ гауссова размытия и с формулой Box Blur
   (`layout.box_blur_css_px`, σ = sqrt(n·r·(r+1)/3));
3. свечение: ширина на 50 % и 10 % совпадает с экспонентой, для которой она известна;
4. константы: K Gaussian Blur восстанавливается из σ = amt/K; степени свечения — из
   синтетической зависимости; систематика метода на точных значениях равна 1.

Без внешних научных библиотек: его нативные библиотеки роняли воркеры xdist (access violation при сборе).
Синтетика строится своим кодом: erf из math, свёртки numpy.

Запуск: python -m pytest tests/test_fx_cal_fit.py -q
"""
import importlib.util
import math
import os
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

FIT = os.path.join(ROOT, "tools", "fx_cal", "fit.py")
_spec = importlib.util.spec_from_file_location("fx_cal_fit", FIT)
fit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fit)

from core.xml2ae.layout import AE_BLUR_PER_SIGMA, box_blur_css_px  # noqa: E402

W, H = 1080, 1920
BG = 128.0
_ERF = np.vectorize(math.erf, otypes=[float])


def _edge(c, half, coords, sig):
    """Φ((c+half−x)/σ) − Φ((c−half−x)/σ): краевой профиль квадрата, размытого гауссом σ."""
    z1 = (c + half - coords) / sig
    z2 = (c - half - coords) / sig
    return 0.5 * (_ERF(z1 / np.sqrt(2.0)) - _ERF(z2 / np.sqrt(2.0)))


def _conv1d(a, kernel, axis):
    """Свёртка вдоль оси с краевым продолжением пикселя (граница кадра растягивается)."""
    r = len(kernel) // 2
    pad = [(0, 0)] * a.ndim
    pad[axis] = (r, r)
    p = np.pad(a, pad, mode="edge")
    n = a.shape[axis]
    out = np.zeros_like(a, dtype=float)
    for i, k in enumerate(kernel):
        sl = [slice(None)] * a.ndim
        sl[axis] = slice(i, i + n)
        out += k * p[tuple(sl)]
    return out


def _gauss2d(img, sig):
    r = int(math.ceil(4 * sig))
    x = np.arange(-r, r + 1, dtype=float)
    k = np.exp(-x * x / (2 * sig * sig))
    k /= k.sum()
    return _conv1d(_conv1d(img, k, 1), k, 0)


def _box1d(a, r, axis):
    """Box-фильтр радиуса r (окно 2r+1) вдоль оси."""
    return _conv1d(a, np.full(2 * r + 1, 1.0 / (2 * r + 1)), axis)


def _square_frame(half=150, dark=None):
    """Кадр: серый фон, белый квадрат по центру; dark — добавка затемнения фона."""
    img = np.full((H, W), BG)
    ys, xs = np.mgrid[0:H, 0:W].astype(float)
    sq = (np.abs(xs - 539.5) < half) & (np.abs(ys - 959.5) < half)
    img[sq] = 255.0
    base = img.copy()
    if dark is not None:
        img = img + dark
    return img, base, sq


def _shadow_frame(dx, dy, sig, a, half=150):
    """Тень-модель поверх фона: затемнение фона на долю a·(разделимый краевой профиль)."""
    cx, cy = 539.5 + dx, 959.5 + dy
    fx = _edge(cx, half, np.arange(W, dtype=float), sig)
    fy = _edge(cy, half, np.arange(H, dtype=float), sig)
    img, base, sq = _square_frame(half, dark=-BG * a * np.outer(fy, fx))
    img = np.where(sq, 255.0, img)
    return np.round(np.clip(img, 0, 255)), base


def test_shadow_shift_and_sigma_recovered():
    """Сдвиг (28.28, −10) и σ 27.7 с непрозрачностью 0.9 — возвращаются по кадру."""
    frame, base = _shadow_frame(28.28, -10.0, 27.7, 0.9)
    r = fit.fit_shadow(frame, base, half=150.0)
    assert abs(r["dx"] - 28.28) < 0.4, r
    assert abs(r["dy"] + 10.0) < 0.4, r
    assert abs(r["sigma"] - 27.7) < 1.0, r
    assert abs(r["A"] - 0.9) < 0.03, r


def test_shadow_recovered_at_scale_two():
    """Масштаб 2: квадрат 600 px в кадре, базовый кадр 300 px — маска берётся из кадра."""
    frame, _ = _shadow_frame(40.0, 40.0, 20.0, 1.0, half=300)
    base = np.full((H, W), BG)
    ys, xs = np.mgrid[0:H, 0:W].astype(float)
    base[(np.abs(xs - 539.5) < 150) & (np.abs(ys - 959.5) < 150)] = 255.0
    r = fit.fit_shadow(frame, base, half=300.0)
    assert abs(r["dx"] - 40.0) < 0.5, r
    assert abs(r["dy"] - 40.0) < 0.5, r


def test_gaussian_edge_sigma_recovered():
    """σ гауссова размытия по краю совпадает с заданной (погрешность ≤ 0.5 px)."""
    img, base, _ = _square_frame(150)
    for sig in (5.0, 11.0):
        got = fit.blur_sigma(_gauss2d(img, sig), base)
        assert abs(got - sig) <= 0.5, (sig, got)


def test_box_blur_sigma_matches_formula():
    """Box Blur: σ по краю совпадает с формулой превью sqrt(n·r·(r+1)/3)."""
    img, base, _ = _square_frame(150)
    for r_, n in ((5, 1), (15, 3)):
        out = img.copy()
        for _ in range(n):
            out = _box1d(out, r_, 1)
        got = fit.blur_sigma(out, base)
        want = box_blur_css_px(r_, n)
        assert abs(got - want) <= 0.04 * want + 0.3, (r_, n, got, want)


def test_glow_widths_match_exponential_halo():
    """Свечение e^(−d/λ) от края букв: ширины 50 % и 10 % — 1 + λ·ln2 и 1 + λ·ln10.

    Расстояние до прямоугольника букв считается аналитически, без EDT: проверка не
    зависит от реализации, которую она стережёт.
    """
    lam, amp = 20.0, 40.0
    x0, x1, y0, y1 = 300, 699, 800, 899          # «буквы», границы включительно
    base = np.full((H, W), BG)
    base[y0:y1 + 1, x0:x1 + 1] = 255.0
    ys, xs = np.mgrid[0:H, 0:W].astype(float)
    dxr = np.maximum(np.maximum(x0 - xs, 0), xs - x1)
    dyr = np.maximum(np.maximum(y0 - ys, 0), ys - y1)
    dist = np.hypot(dxr, dyr)
    mask = base > 190
    frame = base + amp * np.exp(-dist / lam) * (~mask)
    g = fit.glow_widths(frame, base)
    # Ширина отсчитывается от края букв: первый пиксель свечения — d = 1, поэтому
    # половина пика стоит на d = 1 + λ·ln2 (а не на λ·ln2).
    assert abs(g["w50"] - (1 + lam * math.log(2))) < 0.6, g
    assert abs(g["w10"] - (1 + lam * math.log(10))) < 0.6, g


def test_edt_bounded_matches_exact_distance():
    """Собственный EDT (fit._edt_bounded) сверен с аналитическим расстоянием до прямоугольника."""
    mask = np.zeros((120, 200), dtype=bool)
    mask[40:60, 50:90] = True
    got = fit._edt_bounded(mask, 30)
    ys, xs = np.mgrid[0:120, 0:200].astype(float)
    dxr = np.maximum(np.maximum(50 - xs, 0), xs - 89)
    dyr = np.maximum(np.maximum(40 - ys, 0), ys - 59)
    want = np.hypot(dxr, dyr)
    near = want <= 30
    assert np.allclose(got[near], want[near], atol=1e-9)


def test_gaussian_k_recovered():
    """σ = amt/K на сетке: K восстанавливается (AE_BLUR_PER_SIGMA как точка отсчёта)."""
    pairs = [(a, a / 4.2) for a in (5, 20, 49)]
    assert abs(fit.fit_k_gauss(pairs) - 4.2) < 1e-6
    assert AE_BLUR_PER_SIGMA == 4.2


def test_glow_exponents_recovered():
    """Степени (rad, int, 255−thr) восстанавливаются из синтетической ширины."""
    rows = []
    for thr in (60, 149, 211):
        for rad in (42, 77, 93):
            for it in (0.42, 0.62, 1.0):
                rows.append((thr, rad, it, 0.3 * rad * it * (255 - thr)))
    coef = fit.fit_glow_exponents(rows)
    assert abs(coef[1] - 1) < 1e-6 and abs(coef[2] - 1) < 1e-6 and abs(coef[3] - 1) < 1e-6, coef


def test_method_bias_is_one_on_exact_css_values():
    """Если измерения точны, систематика метода равна 1 — проверка самой подгонки."""
    grid = {"variants": [
        {"name": "g5", "kind": "gauss", "amt": 5},
        {"name": "b15", "kind": "box", "radius": 15, "iter": 3},
    ]}
    ch = {"g5": {"sigma": css_gauss(5)}, "b15": {"sigma": box_blur_css_px(15, 3)}}
    assert abs(fit.method_bias(ch, grid) - 1.0) < 1e-9


def css_gauss(amt):
    from core.xml2ae.layout import css_blur_px
    return css_blur_px(amt)


@pytest.mark.parametrize("name", ["shadow", "glow", "gauss", "box"])
def test_predicted_keys_exist(name):
    """Предсказания для каждого вида варианта: нужные ключи есть."""
    v = {"shadow": {"kind": "shadow", "dir": 135, "dist": 40, "soft": 74},
         "glow": {"kind": "glow", "thr": 60, "rad": 42, "int": 0.42},
         "gauss": {"kind": "gauss", "amt": 5},
         "box": {"kind": "box", "radius": 5, "iter": 1}}[name]
    p = fit.predicted(v)
    if name == "shadow":
        assert {"dx", "dy", "sigma_css"} <= set(p)
    elif name == "glow":
        assert p == {}
    else:
        assert "sigma" in p
