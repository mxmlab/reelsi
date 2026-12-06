# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Подгонка по парам кадров: AE (стенд cal_fx.jsx) и Chrome (shoot.py).

Что измеряется по каждому варианту сетки (grid.json):

- тень (`shadow`): модель «квадрат 300·k со сдвигом (x0, y0), размытый гауссом σ,
  непрозрачность A» подгоняется МНК по пикселям вне квадрата. Это erf-профиль края:
  σ — ширина перехода, (x0−540, y0−960) — сдвиг тени. Тень CSS (drop-shadow r) даёт
  σ = r/2, поэтому сравнение с AE идёт по одной величине;
- свечение (`glow`): разность кадров «с эффектом минус без» от края текста
  (расстояние до букв), ширина на уровне 50 % и 10 % пика, интеграл;
- блюр (`gauss`, `box`): σ по профилю края через момент производной (LSF); из σ
  базового квадрата вычитается квадратура (дискретизация дают обе стороны).

Константы (МНК по сетке):
- Gaussian Blur: K в σ = Blurriness / K (сейчас AE_BLUR_PER_SIGMA);
- Box Blur: множитель c к формуле σ = sqrt(n·r·(r+1)/3) и эффективное n по вариантам;
- свечение: степени ширины по (rad, int, 255−thr) и множитель C к ширине превью;
- тень: отношение σ / Softness (ожидается 0.187).

Режимы:
    python tools/fx_cal/fit.py --ae <папка AE> --chrome <папка Chrome> [--report report.md]
    python tools/fx_cal/fit.py --measure <папка Chrome>   # проверка метода на CSS
"""
import argparse
import json
import math
import os
import sys

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

from core.xml2ae.layout import AE_BLUR_PER_SIGMA, box_blur_css_px, css_blur_px  # noqa: E402

GRID = os.path.join(HERE, "grid.json")
BG = 128.0            # серый 0.5 в 8 битах (AE и Chrome)
SQ = 150.0            # полусторона квадрата при масштабе 1
CX, CY = 540.0, 960.0
SHADOW_SIGMA_PER_SOFT = 0.182   # σ_AE = 0.182·Softness: замер AE 06.10, 3 точки
R_K_CSS = 0.192                 # радиус CSS = 0.192·Softness: константа aeShadowCss


def load_gray(path):
    """Яркость кадра (канал L), float; серые и белые кадры — без потерь."""
    with Image.open(path) as im:
        return np.asarray(im.convert("L"), dtype=float)


def frame_path(d, name):
    """PNG варианта: `name.png` (Chrome) или `name_00000.png` (AE с маской кадров)."""
    for cand in (name + ".png", name + "_00000.png"):
        p = os.path.join(d, cand)
        if os.path.isfile(p):
            return p
    raise FileNotFoundError("нет кадра %s в %s" % (name, d))


# erf из math (точный), векторно через np.vectorize: без внешних научных библиотек — его нативные
# библиотеки роняли воркеры тестов (access violation при сборе).
_ERF = np.vectorize(math.erf, otypes=[float])


def _phi(z):
    return 0.5 * (1.0 + _ERF(z / np.sqrt(2.0)))


def shadow_model(x, y, p, half):
    """Тень: квадрат полусторонней `half` с центром (x0, y0), размытый гауссом σ, ×A."""
    x0, y0, sig, a = p
    fx = _phi((x0 + half - x) / sig) - _phi((x0 - half - x) / sig)
    fy = _phi((y0 + half - y) / sig) - _phi((y0 - half - y) / sig)
    return a * fx * fy


def fit_shadow(frame, base, half=SQ, step=2):
    """Сдвиг, σ и непрозрачность тени по кадру и базовому кадру без тени.

    Квадрат берётся из САМОГО кадра (светлее 200): у масштабированных вариантов он
    150 или 600 px, а базовый кадр — всегда 300 px. Тень — всё, что темнее фона; под
    квадратом она не видна и в подгонку не входит. Сдвиг считается от центроида
    квадрата в кадре (по полному разрешению), а не от идеального (540, 960).

    Подгонка — перебор сетки (σ, x0, y0) с амплитудой МНК в каждой точке; без внешних научных библиотек.
    Модель разделима: тень = A·fy(y)·fx(x), поэтому сумма по пикселям — два матричных
    умножения на всю сетку. Грубо: σ шагом 2 px, сдвиг шагом 1 px; потом точно: σ и
    сдвиг шагом 0.05 px.
    """
    h, w = frame.shape
    bg = float(np.median(base[base < 200]))
    margin = 260
    y0 = max(0, int(CY - half - margin))
    y1 = min(h, int(CY + half + margin))
    x0 = max(0, int(CX - half - margin))
    x1 = min(w, int(CX + half + margin))
    yf, xf = np.mgrid[y0:y1, x0:x1].astype(float)
    sq_full = frame[y0:y1, x0:x1] > 200
    ox = float(xf[sq_full].mean())
    oy = float(yf[sq_full].mean())
    fr = frame[y0:y1:step, x0:x1:step]
    xs = np.arange(x0, x1, step, dtype=float)
    ys = np.arange(y0, y1, step, dtype=float)
    wt = (fr <= 200).astype(float)
    alpha = np.clip(1.0 - fr / bg, -0.2, 1.5)
    wa = wt * alpha
    rng = max(60.0, 0.4 * half)

    def factor(centers, sig, coords):
        """Строки: Φ((c+half−x)/σ) − Φ((c−half−x)/σ) для каждого центра c."""
        c = np.asarray(centers, dtype=float)[:, None]
        z1 = (c + half - coords[None, :]) / sig
        z2 = (c - half - coords[None, :]) / sig
        return 0.5 * (_ERF(z1 / np.sqrt(2.0)) - _ERF(z2 / np.sqrt(2.0)))

    def grid(sig, cxs, cys):
        fxm = factor(cxs, sig, xs)                  # (nx, Wd)
        fym = factor(cys, sig, ys)                  # (ny, Hd)
        num = fym @ wa @ fxm.T                      # Σ w·α·fx·fy
        den = (fym * fym) @ wt @ (fxm * fxm).T      # Σ w·fx²·fy²
        with np.errstate(divide="ignore", invalid="ignore"):
            sc = np.where((num > 0) & (den > 0), num * num / den, -np.inf)
        return sc, num, den

    best = (-np.inf, 20.0, ox, oy)
    cxs = ox + np.arange(-rng, rng + 1e-9, 1.0)
    cys = oy + np.arange(-rng, rng + 1e-9, 1.0)
    for sig in np.arange(0.3, 120.0, 2.0):
        sc, _, _ = grid(sig, cxs, cys)
        i, k = np.unravel_index(int(np.argmax(sc)), sc.shape)
        if sc[i, k] > best[0]:
            best = (float(sc[i, k]), float(sig), float(cxs[k]), float(cys[i]))
    _, sig0, cx0, cy0 = best
    sigs = np.arange(max(0.3, sig0 - 2.0), sig0 + 2.0 + 1e-9, 0.05)
    cxf = cx0 + np.arange(-1.0, 1.0 + 1e-9, 0.05)
    cyf = cy0 + np.arange(-1.0, 1.0 + 1e-9, 0.05)
    best = (-np.inf, sig0, cx0, cy0)
    for sig in sigs:
        sc, _, _ = grid(sig, cxf, cyf)
        i, k = np.unravel_index(int(np.argmax(sc)), sc.shape)
        if sc[i, k] > best[0]:
            best = (float(sc[i, k]), float(sig), float(cxf[k]), float(cyf[i]))
    _, sig, cx, cy = best
    _, num, den = grid(sig, np.array([cx]), np.array([cy]))
    amp = float(num[0, 0] / den[0, 0])
    return {"dx": cx - ox, "dy": cy - oy, "sigma": sig, "A": amp,
            "square_x": ox, "square_y": oy, "bg": bg}


def edge_sigma(frame, half=SQ, span=110):
    """σ края по LSF: левая граница квадрата на строке y=960, без вычета базы."""
    xe = int(round(CX - half))
    xs = np.arange(xe - span, xe + span + 1)
    prof = np.clip((frame[int(CY), xs] - BG) / (255.0 - BG), -0.2, 1.2)
    lsf = np.clip(np.gradient(prof), 0.0, None)
    s = lsf.sum()
    if s <= 0:
        return 0.0
    mu = (lsf * xs).sum() / s
    return float(math.sqrt(max(0.0, (lsf * (xs - mu) ** 2).sum() / s)))


def blur_sigma(frame, base_square, half=SQ):
    """σ блюра квадрата: σ(кадр)² − σ(база)² — дискретизация у обоих одна."""
    s_frame = edge_sigma(frame, half)
    s_base = edge_sigma(base_square, half)
    return float(math.sqrt(max(0.0, s_frame ** 2 - s_base ** 2)))


def _edt_bounded(mask, rmax):
    """Евклидово расстояние до ближайшего True, точно до rmax (дальше — inf). Без внешних научных библиотек.

    По строкам — расстояние по x до ближайшего True; затем D²(y, x) = min_s [f(y+s, x) + s²]
    по сдвигам |s| ≤ rmax. Это точный EDT, пока ближайшая точка ближе rmax.
    """
    hh, ww = mask.shape
    ar = np.arange(ww, dtype=float)
    big = 1e9
    left = np.maximum.accumulate(np.where(mask, ar, -big), axis=1)
    right = np.minimum.accumulate(np.where(mask, ar, big)[:, ::-1], axis=1)[:, ::-1]
    dx = np.minimum(ar - left, right - ar)
    f = dx * dx
    out = np.full((hh, ww), np.inf)
    for s in range(-rmax, rmax + 1):
        if abs(s) >= hh:
            continue
        g = np.full((hh, ww), np.inf)
        if s >= 0:
            g[:hh - s] = f[s:]
        else:
            g[-s:] = f[:hh + s]
        np.minimum(out, g + s * s, out=out)
    return np.sqrt(out)


RMAX_GLOW = 160


def _dist_to_mask(mask):
    """Расстояние каждого пикселя кадра до букв; дальше RMAX_GLOW — inf (вне окна)."""
    hh, ww = mask.shape
    dist = np.full(mask.shape, np.inf)
    ys, xs = np.nonzero(mask)
    y0 = max(0, int(ys.min()) - RMAX_GLOW)
    y1 = min(hh, int(ys.max()) + 1 + RMAX_GLOW)
    x0 = max(0, int(xs.min()) - RMAX_GLOW)
    x1 = min(ww, int(xs.max()) + 1 + RMAX_GLOW)
    dist[y0:y1, x0:x1] = _edt_bounded(mask[y0:y1, x0:x1], RMAX_GLOW)
    return dist


def glow_widths(frame, base_text):
    """Свечение вокруг букв: пик и ширины на 50 % и 10 % по расстоянию от букв.

    base_text — тот же текст без эффекта: его разность даёт только свечение.
    Ширина — расстояние от края букв, где профиль падает до уровня (линейная
    интерполяция между пикселями).
    """
    mask = base_text > 190.0
    glow = frame - base_text
    dist = _dist_to_mask(mask)
    sel = (~mask) & (dist >= 1.0) & np.isfinite(dist)
    d = np.rint(dist[sel]).astype(int)
    g = glow[sel]
    cnt = np.bincount(d)
    sm = np.bincount(d, weights=g)
    nz = cnt > 0
    prof = np.where(nz, sm / np.maximum(cnt, 1), 0.0)[1:]
    dd = np.arange(1, len(prof) + 1, dtype=float)
    peak = float(prof[:3].max())

    def cross(level):
        below = np.nonzero(prof < level)[0]
        if len(below) == 0:
            return float(len(prof))
        i = int(below[0])
        if i == 0:
            return 1.0
        y0, y1 = prof[i - 1], prof[i]
        x0, x1 = dd[i - 1], dd[i]
        return float(x0 + (level - y0) * (x1 - x0) / (y1 - y0)) if y1 != y0 else float(x1)

    return {"peak": peak, "w50": cross(0.5 * peak), "w10": cross(0.1 * peak),
            "integral": float(g.sum())}


def box_sigma_pred(r, n):
    """σ по формуле превью (layout.box_blur_css_px)."""
    return float(box_blur_css_px(r, n))


def load_grid():
    with open(GRID, encoding="utf-8") as f:
        return json.load(f)


def measure_set(d, grid):
    """Все измерения одного набора кадров (AE или Chrome) по сетке."""
    base_sq = load_gray(frame_path(d, "base_square"))
    base_tx = load_gray(frame_path(d, "base_text"))
    out = {}
    for v in grid["variants"]:
        if v["kind"] == "base":
            continue
        fr = load_gray(frame_path(d, v["name"]))
        half = SQ * v.get("scale", 1)
        if v["kind"] == "shadow":
            out[v["name"]] = fit_shadow(fr, base_sq, half=half)
        elif v["kind"] == "glow":
            out[v["name"]] = glow_widths(fr, base_tx)
        else:
            out[v["name"]] = {"sigma": blur_sigma(fr, base_sq)}
    return out


def method_bias(ch, grid):
    """Систематика метода σ-по-краю: отношение измеренного к точному на Chrome.

    У CSS blur(px) σ равна px точно, поэтому по блюрам Chrome видно, сколько метод
    занижает (хвосты профиля обрезает окно). Делим на эту долю и измерения AE, и
    сравнение с формулой идёт без смещения.
    """
    num = den = 0.0
    for v in grid["variants"]:
        if v["kind"] == "gauss":
            s_css = css_blur_px(v["amt"])
        elif v["kind"] == "box":
            s_css = box_sigma_pred(v["radius"], v["iter"])
        else:
            continue
        s_m = ch[v["name"]]["sigma"]
        num += s_m * s_css
        den += s_css * s_css
    return num / den if den > 0 else 1.0


def fit_k_gauss(pairs):
    """K в σ = amt/K по измеренным σ AE (МНК по сетке, 1D)."""
    amts = np.array([a for a, _ in pairs], float)
    sig = np.array([s for _, s in pairs], float)

    # σ = amt·t, t = 1/K: МНК по одному коэффициенту — lstsq с одним столбцом.
    t_ = np.linalg.lstsq(amts[:, None], sig, rcond=None)[0][0]
    return float(1.0 / t_)


def fit_glow_exponents(rows):
    """log(w50) = c0 + b·log(rad) + c·log(int) + d·log(255−thr): ожидаются 1 при каждом."""
    X, y = [], []
    for thr, rad, it, w in rows:
        if w <= 0:
            continue
        X.append([1.0, math.log(rad), math.log(it), math.log(max(255.0 - thr, 1.0))])
        y.append(math.log(w))
    if len(y) < 4:
        return None
    coef, *_ = np.linalg.lstsq(np.array(X), np.array(y), rcond=None)
    return [float(c) for c in coef]


def build_report(ae, ch, grid):
    """Таблица «вариант → AE / превью / расхождение» и константы; возвращает текст."""
    lines = ["# Калибровка эффектов: AE против превью", "",
             "Расхождение: для тени — в пикселях (сдвиг) и % (σ), для свечения и блюра — %.",
             "", "| вариант | вид | AE | превью | расхождение |", "|---|---|---|---|---|"]
    gauss_pairs, box_rows, glow_rows, glow_ae, glow_ch = [], [], [], [], []
    shadow_soft = []
    bias = method_bias(ch, grid)
    for v in grid["variants"]:
        n = v["name"]
        if v["kind"] == "base" or n not in ae:
            continue
        a, c = ae[n], ch[n]
        if v["kind"] == "shadow":
            ddx = a["dx"] - c["dx"]
            ddy = a["dy"] - c["dy"]
            dsig = 100.0 * (a["sigma"] - c["sigma"]) / max(c["sigma"], 1e-6)
            lines.append("| %s | тень | dx %.1f dy %.1f σ %.2f | dx %.1f dy %.1f σ %.2f | "
                         "Δdx %.1f, Δdy %.1f px, Δσ %.1f %% |"
                         % (n, a["dx"], a["dy"], a["sigma"], c["dx"], c["dy"],
                            c["sigma"], ddx, ddy, dsig))
            if v.get("scale", 1) == 1 and v["soft"] > 0:
                shadow_soft.append((v["soft"], a["sigma"]))
        elif v["kind"] == "glow":
            dw = 100.0 * (a["w50"] - c["w50"]) / max(c["w50"], 1e-6)
            lines.append("| %s | свечение | w50 %.1f w10 %.1f | w50 %.1f w10 %.1f | Δw50 %.1f %% |"
                         % (n, a["w50"], a["w10"], c["w50"], c["w10"], dw))
            glow_rows.append((v["thr"], v["rad"], v["int"], a["w50"]))
            glow_ae.append(a["w50"])
            glow_ch.append(c["w50"])
        else:
            dsig = 100.0 * (a["sigma"] - c["sigma"]) / max(c["sigma"], 1e-6)
            lines.append("| %s | блюр | σ %.2f | σ %.2f | Δσ %.1f %% |"
                         % (n, a["sigma"], c["sigma"], dsig))
            if v["kind"] == "gauss":
                gauss_pairs.append((v["amt"], a["sigma"] / bias))
            else:
                box_rows.append((v["radius"], v["iter"], a["sigma"] / bias))

    lines += ["", "## Константы (МНК по сетке)", "",
              "- Систематика метода σ по краю (Chrome, CSS blur точен): %.3f — "
              "измерения AE делятся на неё" % bias]
    if gauss_pairs:
        k = fit_k_gauss(gauss_pairs)
        lines.append("- Gaussian Blur: K = %.3f (в коде AE_BLUR_PER_SIGMA = %.2f)"
                     % (k, AE_BLUR_PER_SIGMA))
    if box_rows:
        num = sum(s * box_sigma_pred(r, n) for r, n, s in box_rows)
        den = sum(box_sigma_pred(r, n) ** 2 for r, n, _ in box_rows)
        c_box = num / den if den > 0 else float("nan")
        lines.append("- Box Blur: множитель c к формуле σ = sqrt(n·r·(r+1)/3) = %.3f" % c_box)
        for n_it in sorted({n for _, n, _ in box_rows}):
            ne = [3.0 * s * s / (r * (r + 1)) for r, n, s in box_rows if n == n_it and r > 0]
            if ne:
                lines.append("  - при iterations %d: эффективное n = %.2f"
                             % (n_it, float(np.mean(ne))))
    if shadow_soft:
        ratio = [s / soft for soft, s in shadow_soft]
        ch_ratio = [ch[n]["sigma"] / v["soft"] for v in grid["variants"]
                    if v["kind"] == "shadow" and v.get("scale", 1) == 1 and v["soft"] > 0
                    for n in [v["name"]]]
        lines.append("- Тень: σ / Softness: AE %.4f, Chrome %.4f; ожидание AE — %.3f, "
                     "R_K превью — %.3f (σ у Chrome ≈ 0.95·r)"
                     % (float(np.mean(ratio)), float(np.mean(ch_ratio)),
                        SHADOW_SIGMA_PER_SOFT, R_K_CSS))
    if glow_rows:
        coef = fit_glow_exponents(glow_rows)
        if coef:
            lines.append("- Свечение: степени log(w50) по (rad, int, 255−thr) = "
                         "%.3f, %.3f, %.3f (модель: 1, 1, 1)" % (coef[1], coef[2], coef[3]))
        ae_w = np.array(glow_ae)
        ch_w = np.array(glow_ch)
        if np.all(ch_w > 0):
            cg = float((ae_w * ch_w).sum() / (ch_w ** 2).sum())
            rms = 100.0 * float(np.sqrt(((ae_w - cg * ch_w) ** 2).mean()) / ae_w.mean())
            lines.append("- Свечение: множитель к ширине превью C = %.3f (остаток %.1f %%); "
                         "в aeGlowCss умножить 12 и 24 px на C" % (cg, rms))
    return "\n".join(lines) + "\n"


def predicted(v):
    """Что CSS должен дать на этом варианте.

    Тень: сдвиг — по формуле aeShadowCss; σ — гауссова σ filter drop-shadow в Chrome ≈ 0.95·r
    (замер по кадрам Chrome). Сверка с AE — в compare, а не здесь.
    """
    k = v.get("scale", 1)
    if v["kind"] == "shadow":
        rad = math.radians(v["dir"])
        r = R_K_CSS * v["soft"] * k
        return {"dx": v["dist"] * k * math.sin(rad), "dy": -v["dist"] * k * math.cos(rad),
                "sigma_css": 0.95 * r}
    if v["kind"] == "gauss":
        return {"sigma": css_blur_px(v["amt"])}
    if v["kind"] == "box":
        return {"sigma": box_sigma_pred(v["radius"], v["iter"])}
    return {}


def measure_only(d, grid):
    """Печать измерений набора и предсказаний CSS: метод верен, если сходится."""
    ms = measure_set(d, grid)
    lines = ["| вариант | измерено | CSS |", "|---|---|---|"]
    for v in grid["variants"]:
        if v["name"] not in ms:
            continue
        m = ms[v["name"]]
        p = predicted(v)
        mm = ", ".join("%s %.2f" % (k, m[k]) for k in sorted(m) if k in ("dx", "dy", "sigma", "w50"))
        pp = ", ".join("%s %.2f" % (k, p[k]) for k in sorted(p))
        lines.append("| %s | %s | %s |" % (v["name"], mm, pp))
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--ae", help="папка кадров AE")
    ap.add_argument("--chrome", help="папка кадров Chrome")
    ap.add_argument("--measure", help="папка кадров Chrome: проверка метода на CSS")
    ap.add_argument("--report", default=os.path.join(HERE, "report.md"))
    a = ap.parse_args(argv)
    grid = load_grid()
    if a.measure:
        print(measure_only(a.measure, grid))
        return 0
    if not (a.ae and a.chrome):
        ap.error("нужны --ae и --chrome (или --measure)")
    ae = measure_set(a.ae, grid)
    ch = measure_set(a.chrome, grid)
    text = build_report(ae, ch, grid)
    with open(a.report, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(text)
    print("записано:", a.report)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
