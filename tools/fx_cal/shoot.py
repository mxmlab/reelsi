# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Съёмка сетки калибровки в Chrome — той же сетки, что у AE-стенда (grid.json).

Страница `cal_page.html` получает НАСТОЯЩИЕ `aeShadowCss`, `aeGlowCss` и `ipvSpanFilter`
из `static/app/85-inserts-view.js` (вырезаются тем же приёмом, что в
`tests/test_shadow_css.py`), а числа блюра — из `core/xml2ae/layout.py`
(`css_blur_px`, `box_blur_css_px`). Копий формул здесь нет.

Кадр — отдельный запуск Chrome с `--screenshot` на вариант. Свой Chrome гасится ПО PID
(дерево `taskkill /T /PID`), по имени не трогаем: на машине открыт браузер владельца.

Запуск:
    python tools/fx_cal/shoot.py --out <папка для PNG>
        [--chrome <путь к chrome.exe>] [--only <имя варианта>] [--timeout 90]
"""
import argparse
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

from core.xml2ae.layout import box_blur_css_px, css_blur_px  # noqa: E402

JS85 = os.path.join(ROOT, "static", "app", "85-inserts-view.js")
PAGE = os.path.join(HERE, "cal_page.html")
GRID = os.path.join(HERE, "grid.json")
W, H = 1080, 1920
CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)
# Функции, которые страница берёт из боевого файла превью.
PAGE_FUNCS = ("aeShadowCss", "aeGlowCss", "ipvSpanFilter")


def extract_func(src, name):
    """Тело функции `name` из исходника — тот же приём, что у tests/test_shadow_css.py."""
    m = re.search(r"(?:async\s+)?function\s+%s\s*\(" % re.escape(name), src)
    if not m:
        raise RuntimeError("в %s не нашлась функция %s" % (JS85, name))
    i = src.index("{", m.end() - 1)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():j + 1]
    raise RuntimeError("не сошлись скобки у %s" % name)


def load_grid():
    with open(GRID, encoding="utf-8") as f:
        return json.load(f)


def variant_params(v):
    """Параметры варианта для страницы: слой, масштаб, тень, блюр, свечение.

    Числа — из grid.json; перевод блюра — из layout.py (Python), тени и свечения —
    из страницы (aeShadowCss / aeGlowCss), то есть через боевые двери превью.
    """
    kind = v["kind"]
    p = {"layer": "square" if v["layer"] == "square" else "text", "k": v.get("scale", 1),
         "shadow": None, "blur_css": "", "glow": None}
    if kind == "shadow":
        p["shadow"] = {"op255": 255, "dir": v["dir"], "dist": v["dist"], "soft": v["soft"],
                       "color": [0, 0, 0]}
    elif kind == "glow":
        p["glow"] = {"thr": v["thr"], "rad": v["rad"], "int": v["int"]}
    elif kind == "gauss":
        p["blur_css"] = "blur(%.2fpx)" % css_blur_px(v["amt"])
    elif kind == "box":
        p["blur_css"] = "blur(%.2fpx)" % box_blur_css_px(v["radius"], v["iter"])
    return p


def build_page(params, funcs_src):
    """HTML варианта: шаблон + вырезанные функции + параметры. Текст шаблона не правим."""
    with open(PAGE, encoding="utf-8") as f:
        html = f.read()
    html = html.replace("/*@FUNCS@*/", funcs_src, 1)
    html = html.replace("/*@VARIANT@*/null", json.dumps(params, ensure_ascii=False), 1)
    return html


def find_chrome(explicit):
    for c in ([explicit] if explicit else []) + list(CHROME_CANDIDATES):
        if c and os.path.isfile(c):
            return c
    raise SystemExit("Chrome не найден — укажи --chrome")


def kill_tree(pid):
    """Гасим СВОЁ дерево по PID; по имени процессов не трогаем."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, check=False)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def shoot_one(chrome, page_path, png_path, profile, timeout):
    """Один кадр: запуск Chrome с --screenshot, ожидание и гашение по PID."""
    url = "file:///" + page_path.replace("\\", "/")
    cmd = [chrome, "--headless=new", "--disable-gpu", "--no-first-run",
           "--no-default-browser-check", "--disable-extensions", "--hide-scrollbars",
           "--mute-audio", "--force-device-scale-factor=1", "--force-color-profile=srgb",
           "--font-render-hinting=none", "--disable-lcd-text", "--allow-file-access-from-files",
           "--virtual-time-budget=1500", "--window-size=%d,%d" % (W, H),
           "--user-data-dir=" + profile, "--screenshot=" + png_path, url]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        proc.wait()
        raise RuntimeError("Chrome не ответил за %d с — свой процесс погашен" % timeout)
    finally:
        if proc.poll() is None:
            kill_tree(proc.pid)
    if not os.path.isfile(png_path):
        raise RuntimeError("Chrome не записал кадр: " + png_path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--out", required=True, help="папка для PNG (создаётся)")
    ap.add_argument("--chrome", default=None, help="путь к chrome.exe")
    ap.add_argument("--only", default=None, help="снять один вариант по имени")
    ap.add_argument("--timeout", type=int, default=90, help="секунд на кадр")
    a = ap.parse_args(argv)

    grid = load_grid()
    variants = [v for v in grid["variants"] if not a.only or v["name"] == a.only]
    if not variants:
        raise SystemExit("нет варианта: " + str(a.only))
    with open(JS85, encoding="utf-8") as f:
        js = f.read()
    funcs_src = "\n".join(extract_func(js, n) for n in PAGE_FUNCS)

    chrome = find_chrome(a.chrome)
    out = os.path.abspath(a.out)
    pages = os.path.join(out, "pages")
    os.makedirs(pages, exist_ok=True)
    profile = os.path.join(out, "profile")
    os.makedirs(profile, exist_ok=True)

    for v in variants:
        page = os.path.join(pages, v["name"] + ".html")
        with open(page, "w", encoding="utf-8", newline="\n") as f:
            f.write(build_page(variant_params(v), funcs_src))
        png = os.path.join(out, v["name"] + ".png")
        shoot_one(chrome, page, png, profile, a.timeout)
        from PIL import Image
        with Image.open(png) as im:
            if im.size != (W, H):
                raise SystemExit("кадр %s: размер %s, нужен %dx%d" % (v["name"], im.size, W, H))
        print("OK", v["name"])
    print("снято:", len(variants), "в", out)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
