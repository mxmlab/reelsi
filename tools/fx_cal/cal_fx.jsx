// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 Maxim Si
//
// Стенд калибровки эффектов в After Effects: один кадр на каждый вариант grid.json.
// Запуск (только архитектором, безголово): AfterFX.exe -noui -r "<путь>\cal_fx.jsx"
// Кадры: <папка скрипта>/out/<имя варианта>_00000.png, журнал: out/log.txt.
//
// Почему так:
// - сетка читается из grid.json рядом (один источник для AE, Chrome и подгонки);
// - app.newProject() НЕ вызывается: в -noui он ломает безголовый запуск, работаем
//   в открытом app.project;
// - журнал открывается и закрывается на каждой строке: при падении видно, докуда дошло;
// - PNG-шаблон ищется по /png/i, а не по фиксированному имени — имена шаблонов
//   зависят от версии AE;
// - имена свойств эффектов пишутся в журнал: сверь их с ожидаемыми до доверия числам.
(function () {
    var HERE = new File($.fileName).parent.fsName;
    var OUT = HERE + "/out";
    new Folder(OUT).create();

    function L(s) {
        var f = new File(OUT + "/log.txt");
        f.open("a");
        f.writeln(s);
        f.close();
    }

    function readGrid() {
        var g = new File(HERE + "/grid.json");
        g.encoding = "UTF-8";
        g.open("r");
        var txt = g.read();
        g.close();
        return JSON.parse(txt);
    }

    // Свойство эффекта по matchName — ТОЙ ЖЕ адресацией, что шаблон сборки (template.py,
    // plan_ae.py): порядковый номер расходился бы с ней (у Gaussian Blur 2 #2 — Blur Dimensions).
    // Имя свойства уходит в журнал для сверки.
    function setProp(eff, matchName, value) {
        var p = eff.property(matchName);
        L("  " + eff.matchName + " " + matchName + " \"" + p.name + "\" = " + value);
        p.setValue(value);
    }

    function addText(c, G) {
        var t = c.layers.addText(G.text.string);
        var src = t.property("Source Text");
        var td = src.value;
        td.font = G.text.font_ps;
        td.fontSize = G.text.size_pt;
        td.fillColor = G.text.color;
        td.justification = ParagraphJustification.CENTER_JUSTIFY;
        src.setValue(td);
        t.property("ADBE Transform Group").property("ADBE Position").setValue(G.text.center);
        return t;
    }

    try {
        app.beginSuppressDialogs();
        var proj = app.project;
        if (!proj) {
            L("ERR: app.project пуст — прогон без открытого проекта невозможен");
            return;
        }
        var G = readGrid();
        var W = G.size[0], H = G.size[1];
        L("start: " + G.variants.length + " вариантов, " + W + "x" + H);

        // Прекомп квадрата: белый 300x300 по центру кадра (как в образце cal.jsx).
        var inner = proj.items.addComp("fx_box", W, H, 1, 1, 30);
        var sq = inner.layers.addSolid(G.square.color, "sq", G.square.size, G.square.size, 1);
        sq.property("ADBE Transform Group").property("ADBE Position").setValue(G.square.center);

        var rqs = [];
        for (var i = 0; i < G.variants.length; i++) {
            var v = G.variants[i];
            var c = proj.items.addComp(v.name, W, H, 1, 1, 30);
            c.duration = 1 / 30;
            c.layers.addSolid([G.bg_gray, G.bg_gray, G.bg_gray], "bg", W, H, 1);
            L("variant " + v.name + " (" + v.kind + ")");

            var layer;
            if (v.layer === "text") {
                layer = addText(c, G);
            } else {
                layer = c.layers.add(inner);
            }

            if (v.kind === "shadow") {
                var ds = layer.property("ADBE Effect Parade").addProperty("ADBE Drop Shadow");
                var sh = G.shadow_defaults;
                setProp(ds, "ADBE Drop Shadow-0001", sh.color);
                setProp(ds, "ADBE Drop Shadow-0002", sh.op255);
                setProp(ds, "ADBE Drop Shadow-0003", v.dir);
                setProp(ds, "ADBE Drop Shadow-0004", v.dist);
                setProp(ds, "ADBE Drop Shadow-0005", v.soft);
                if (v.scale !== 1) {
                    layer.property("ADBE Transform Group").property("ADBE Scale")
                        .setValue([v.scale * 100, v.scale * 100]);
                }
            } else if (v.kind === "glow") {
                var gl = layer.property("ADBE Effect Parade").addProperty("ADBE Glo2");
                setProp(gl, "ADBE Glo2-0002", v.thr);
                setProp(gl, "ADBE Glo2-0003", v.rad);
                setProp(gl, "ADBE Glo2-0004", v.int);
            } else if (v.kind === "gauss") {
                var gb = layer.property("ADBE Effect Parade").addProperty("ADBE Gaussian Blur 2");
                setProp(gb, "ADBE Gaussian Blur 2-0001", v.amt);
                setProp(gb, "ADBE Gaussian Blur 2-0003", 0);
            } else if (v.kind === "box") {
                var bb = layer.property("ADBE Effect Parade").addProperty("ADBE Box Blur2");
                setProp(bb, "ADBE Box Blur2-0001", v.radius);
                setProp(bb, "ADBE Box Blur2-0002", v.iter);
                setProp(bb, "ADBE Box Blur2-0004", 0);
            }

            var rq = proj.renderQueue.items.add(c);
            rq.timeSpanStart = 0;
            rq.timeSpanDuration = 1 / 30;
            var om = rq.outputModule(1);
            var tpl = om.templates, pick = null;
            for (var k = 0; k < tpl.length; k++) {
                if (/png/i.test(tpl[k])) { pick = tpl[k]; break; }
            }
            if (pick) om.applyTemplate(pick);
            om.file = new File(OUT + "/" + v.name + "_[#####].png");
            rqs.push(v.name);
        }
        L("queued " + rqs.length);
        proj.renderQueue.render();
        L("rendered");
    } catch (e) {
        L("ERR " + e.toString() + " line " + e.line);
    }
    try {
        app.project.close(CloseOptions.DO_NOT_SAVE_CHANGES);
        L("closed");
    } catch (e2) {
        L("close ERR " + e2);
    }
    L("quit");
    app.quit();
})();
