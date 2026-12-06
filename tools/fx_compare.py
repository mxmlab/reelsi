# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Сверка кадров на настоящем клипе: After Effects против встроенного рендера.

Вход: .xml клипа, стиль (имя из styles/), моменты t в секундах.

Шаги:
1. Сборка .jsx клипа тем же `xml2ae.to_ae_full`, что у сборки, в папке --out.
2. AE (ТОЛЬКО с флагом --ae): обёртка открывает собранный .jsx и рендерит кадры t
   главной композиции в PNG. Без --ae шаг печатает команду для архитектора и
   останавливается; AE этим скриптом без флага не запускается никогда.
3. Плеер (--player): те же кадры встроенным рендером `core.webrender.render` на
   webui (--host, по умолчанию 127.0.0.1:5098 — профиль отладки). Нужен поднятый webui.
4. Сравнение по рамкам плана сцены (субтитры, интро, вставки): средняя разница
   по яркости и SSIM. Флаг --noeffects даёт вторую пару кадров с выключенными эффектами:
   по ней видно, сколько расхождения дают именно эффекты, а не камера или шрифт.
5. Отчёт: report.md в --out и PNG «AE | плеер | разница» по каждому t.

Примеры:
    python tools/fx_compare.py --xml clip.xml --style "<стиль>" --t 3.2,7.5 --out D:\\out
        (печатает команду AE и останавливается)
    python tools/fx_compare.py ... --ae          # архитектор: AE рендерит кадры
    python tools/fx_compare.py ... --player --host 127.0.0.1:5007
"""
import argparse
import copy
import os
import shutil
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

DEFAULT_HOST = "127.0.0.1:5098"
# Выключенные эффекты для кадра «без эффектов»: ключи стиля, которые гасят тени,
# свечение и тени интро. Значения — те, что стиль принимает (проверено по стилю клипа).
NOEFFECTS = {"sub_shadow": False, "sub_glow_on": False, "intro_glow": 0,
             "intro_shadow": False, "intro_fx_glow": False}


def _style(name):
    from core import styles
    return styles.resolve(name)


def _with(style, overrides):
    st = copy.deepcopy(style)
    st.update(overrides)
    return st


def build_jsx(xml, style, jsx_path):
    """Сборка .jsx клипа тем же входом, что у тестов сборки (to_ae_full)."""
    from core import xml2ae
    names = []
    path, _n, _s = xml2ae.to_ae_full(xml, jsx_path=jsx_path, style=style, inserts=[],
                                     disclaimer="", intro=None, roto=False, intro_riser=False,
                                     comp_name_out=names, emit=lambda *a, **k: None)
    return path, (names[0] if names else None)


def plan_of(xml, style):
    from core import xml2ae
    return xml2ae.scene_plan(xml, style=style, emit=lambda *a, **k: None)


def regions_at(plan, t, w, h):
    """Рамки областей плана в момент t: [(имя, (x0, y0, x1, y1))].

    Субтитры — полоса по posy ± fsize/2 на всю ширину, пока идёт их показ. Интро — полоса
    по полю y (в процентах высоты) ± половина intro_fsize. Вставки — поле x/y/w/h записи
    плана, если оно есть; иначе рамка не выводится (в отчёт попадает пометка).
    """
    out = []
    fsize = float(plan.get("fsize") or 140)
    posy = float(plan.get("posy") or h * 0.6)
    for s in plan.get("subs") or []:
        if float(s.get("s", 0)) <= t < float(s.get("e", 0)):
            out.append(("субтитры", (0, int(posy - fsize / 2), w, int(posy + fsize / 2))))
            break
    for g in plan.get("intro") or []:
        if float(g.get("ts", 0)) <= t < float(g.get("te", 0)):
            yc = float(g.get("y", 50)) / 100.0 * h
            half = float(plan.get("intro_fsize") or fsize) / 2.0
            out.append(("интро", (0, int(yc - half), w, int(yc + half))))
            break
    for ins in plan.get("inserts") or []:
        if all(k in ins for k in ("x", "y", "w", "h")) and \
                float(ins.get("s", 0)) <= t < float(ins.get("e", 0)):
            x, y = float(ins["x"]), float(ins["y"])
            out.append(("вставки", (int(x), int(y), int(x + ins["w"]), int(y + ins["h"]))))
            break
    return out


def compare_pair(ae_png, pl_png, rects):
    """Средняя разница по яркости и SSIM: весь кадр и каждая рамка отдельно."""
    from PIL import Image
    from skimage.metrics import structural_similarity
    a = np.asarray(Image.open(ae_png).convert("RGB"), dtype=float)
    b = np.asarray(Image.open(pl_png).convert("RGB"), dtype=float)
    res = {}
    for name, rect in [("кадр", None)] + list(rects):
        x0, y0, x1, y1 = (0, 0, a.shape[1], a.shape[0]) if rect is None else rect
        pa = a[y0:y1, x0:x1]
        pb = b[y0:y1, x0:x1]
        mad = float(np.abs(pa - pb).mean())
        ga = pa.mean(axis=2)
        gb = pb.mean(axis=2)
        ssim = float(structural_similarity(ga, gb, data_range=255.0))
        res[name] = {"mad": mad, "ssim": ssim}
    return res


def side_by_side(ae_png, pl_png, dst):
    """Панели «AE | плеер | разница» в один PNG (уменьшено вдвое, чтобы влезло)."""
    from PIL import Image
    a = Image.open(ae_png).convert("RGB")
    b = Image.open(pl_png).convert("RGB")
    diff = np.abs(np.asarray(a, dtype=float) - np.asarray(b, dtype=float))
    d = Image.fromarray(np.clip(diff * 4.0, 0, 255).astype("uint8"))
    w, h = a.size
    out = Image.new("RGB", (w * 3 // 2, h // 2))
    for i, im in enumerate((a, b, d)):
        out.paste(im.resize((w // 2, h // 2)), (i * (w // 2), 0))
    out.save(dst)


def ae_command(afterfx, wrapper):
    return [afterfx, "-noui", "-r", wrapper]


def write_ae_wrapper(jsx_path, comp_name, times, fps, out_dir):
    """Обёртка для AE: открывает собранный .jsx, ставит кадры t в очередь рендера."""
    lines = [
        "(function () {",
        "    var OUT = \"%s\";" % out_dir.replace("\\", "/"),
        "    function L(s) { var f = new File(OUT + \"/log.txt\"); f.open(\"a\"); f.writeln(s); f.close(); }",
        "    try {",
        "        app.beginSuppressDialogs();",
        "        $.evalFile(\"%s\");" % jsx_path.replace("\\", "/"),
        "        var comp = null;",
        "        for (var i = 1; i <= app.project.numItems; i++) {",
        "            var it = app.project.item(i);",
        "            if (it instanceof CompItem && it.name === \"%s\") { comp = it; }" % comp_name,
        "        }",
        "        if (!comp) { L(\"ERR: нет композиции %s\"); return; }" % comp_name,
    ]
    for i, t in enumerate(times):
        lines += [
            "        var rq%d = app.project.renderQueue.items.add(comp);" % i,
            "        rq%d.timeSpanStart = %.6f;" % (i, t),
            "        rq%d.timeSpanDuration = %.6f;" % (i, 1.0 / fps),
            "        var om%d = rq%d.outputModule(1);" % (i, i),
            "        var tpl%d = om%d.templates, pk%d = null;" % (i, i, i),
            "        for (var k%d = 0; k%d < tpl%d.length; k%d++) {" % (i, i, i, i),
            "            if (/png/i.test(tpl%d[k%d])) { pk%d = tpl%d[k%d]; break; }" % (i, i, i, i, i),
            "        }",
            "        if (pk%d) om%d.applyTemplate(pk%d);" % (i, i, i),
            "        om%d.file = new File(OUT + \"/ae_%d_[#####].png\");" % (i, i),
        ]
    lines += [
        "        app.project.renderQueue.render();",
        "        L(\"rendered %d\");" % len(times),
        "    } catch (e) { L(\"ERR \" + e.toString() + \" line \" + e.line); }",
        "    app.quit();",
        "})();",
        "",
    ]
    return "\n".join(lines)


def player_frames(xml, body, times, fps, host, out_dir):
    """Кадры встроенного рендера: по одному однокадровому куску, затем кадр через ffmpeg."""
    from core import webrender
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg не найден в PATH")
    paths = []
    for i, t in enumerate(times):
        seg = os.path.join(out_dir, "player_%d.mp4" % i)
        webrender.render(xml, seg, start=t, dur=1.0 / fps, body=body, host=host,
                         audio=False, emit=lambda *a, **k: None)
        png = os.path.join(out_dir, "player_%d.png" % i)
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", seg, "-frames:v", "1", png],
                       check=True)
        paths.append(png)
    return paths


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--xml", required=True, help="клип (.xml)")
    ap.add_argument("--style", required=True, help="имя стиля из styles/")
    ap.add_argument("--t", required=True, help="моменты в секундах через запятую")
    ap.add_argument("--out", required=True, help="папка результатов (создаётся)")
    ap.add_argument("--ae", action="store_true", help="рендерить кадры в After Effects")
    ap.add_argument("--player", action="store_true", help="рендерить кадры встроенным рендером")
    ap.add_argument("--noeffects", action="store_true", help="вторая пара без эффектов")
    ap.add_argument("--host", default=DEFAULT_HOST, help="webui для плеера")
    ap.add_argument("--afterfx", default=None, help="AfterFX.exe (иначе найдётся сам)")
    a = ap.parse_args(argv)

    times = [float(x) for x in a.t.split(",") if x.strip()]
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    xml = os.path.abspath(a.xml)
    stem = os.path.splitext(os.path.basename(xml))[0]

    style = _style(a.style)
    plan = plan_of(xml, style)
    fps = float(plan.get("fps") or 30)
    w, h = int(plan.get("w") or 1080), int(plan.get("h") or 1920)

    sets = [("normal", style)]
    if a.noeffects:
        sets.append(("noeffects", _with(style, NOEFFECTS)))

    jsx_paths = {}
    comp_names = {}
    for label, st in sets:
        jsx = os.path.join(out, "%s_%s.jsx" % (stem, label))
        jsx_paths[label], comp_names[label] = build_jsx(xml, st, jsx)
        print("собран .jsx (%s): %s" % (label, jsx_paths[label]))

    if not a.ae:
        afx = a.afterfx
        if not afx:
            from core.aerender import find_ae
            found = find_ae()
            afx = found[0] if found else "<путь к AfterFX.exe>"
        for label, _st in sets:
            wrap = os.path.join(out, "fx_wrap_%s.jsx" % label)
            with open(wrap, "w", encoding="utf-8", newline="\n") as f:
                f.write(write_ae_wrapper(jsx_paths[label], comp_names[label], times, fps, out))
            print("обёртка AE (%s): %s" % (label, wrap))
        print("команда для архитектора (AE рендерит кадры):")
        for label, _st in sets:
            wrap = os.path.join(out, "fx_wrap_%s.jsx" % label)
            print("  " + " ".join('"%s"' % c if " " in c else c for c in ae_command(afx, wrap)))
        print("кадры t=%s, fps=%g, сцена %dx%d; без --ae дальше не идём" % (times, fps, w, h))
        return 0

    afx = a.afterfx
    if a.ae and not afx:
        from core.aerender import find_ae
        found = find_ae()
        if not found:
            raise SystemExit("AfterFX.exe не найден — укажи --afterfx")
        afx = found[0]
    styles_of = {label: st for label, st in sets}
    ae_dirs, pl_dirs = {}, {}
    for label, _st in sets:
        ae_dir = os.path.join(out, "ae_" + label)
        pl_dir = os.path.join(out, "player_" + label)
        os.makedirs(ae_dir, exist_ok=True)
        os.makedirs(pl_dir, exist_ok=True)
        ae_dirs[label], pl_dirs[label] = ae_dir, pl_dir
        if a.ae:
            wrap = os.path.join(out, "fx_wrap_%s.jsx" % label)
            with open(wrap, "w", encoding="utf-8", newline="\n") as f:
                f.write(write_ae_wrapper(jsx_paths[label], comp_names[label], times, fps, ae_dir))
            # AE сам закрывает себя в обёртке; код возврата и журнал проверяем по кадрам.
            subprocess.run(ae_command(afx, wrap), check=False, timeout=3600)
            missing = [i for i in range(len(times))
                       if not any(n.startswith("ae_%d_" % i) for n in os.listdir(ae_dir))]
            if missing:
                raise SystemExit("AE не отдал кадры %s — см. %s" % (missing,
                                                                   os.path.join(ae_dir, "log.txt")))
        if a.player:
            body = {"xml": xml, "style": styles_of[label]}
            player_frames(xml, body, times, fps, a.host, pl_dir)

    if not (a.ae and a.player):
        print("кадры готовы не полностью: нужны --ae и --player для сравнения")
        return 0

    lines = ["# Сверка: AE против встроенного рендера", "",
             "Клип: %s, стиль: %s, fps %g, сцена %dx%d." % (stem, a.style, fps, w, h), ""]
    for label, _st in sets:
        lines += ["## %s" % label, "", "| t, с | область | средняя разница | SSIM |",
                  "|---|---|---|---|"]
        for i, t in enumerate(times):
            ae_png = os.path.join(ae_dirs[label], "ae_%d_00000.png" % i)
            if not os.path.isfile(ae_png):
                cand = [n for n in os.listdir(ae_dirs[label]) if n.startswith("ae_%d_" % i)]
                ae_png = os.path.join(ae_dirs[label], cand[0])
            pl_png = os.path.join(pl_dirs[label], "player_%d.png" % i)
            rects = regions_at(plan, t, w, h)
            res = compare_pair(ae_png, pl_png, rects)
            for name, m in res.items():
                lines.append("| %.2f | %s | %.2f | %.4f |" % (t, name, m["mad"], m["ssim"]))
            side_by_side(ae_png, pl_png, os.path.join(out, "cmp_%s_%d.png" % (label, i)))
        lines.append("")
    rep = os.path.join(out, "report.md")
    with open(rep, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print("записано:", rep)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
