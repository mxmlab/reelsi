# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Сборка .jsx для After Effects и раскладка камер.
"""
import os, threading, traceback, urllib.parse
from typing import Any
from flask import request, jsonify, send_file, Response
from core.project_file import write_project
from ._core import (JOB, LOCK, bp, emit, item_done, item_fail, item_set, items_init, job_finish,
                    job_busy_text, job_start, job_thread, journal_touch, set_progress, _never_serve, umsg_err,
                    jstr, sysexit_text, sidecar_path)
from core.umsg import ReelsiError, umsg
from .editor import _ensure_project, _sidecar_yellow, _sidecar_caption
from .inserts import _adopt_inserts, _insert_dest


# ==========================================================================
# Роуты, добавленные в webui (2026-07-13..17): сборка .jsx фоном, жёлтые/правка
# слов в XML, база вставок, раскладка камер. Перенесены сюда 1:1.
# ==========================================================================



def _roto_bottom_safe(st: dict[str, Any]) -> float:
    """roto_bottom хранится долей (0–1). Дефект V1 (rotoSync без обратного
    пересчёта frac_pct_int) мог записать в состояние ПРОЦЕНТЫ (>1). Значение
    >1 считаем процентами и делим на 100, чтобы испорченное состояние не ломило
    маску рото на весь кадр."""
    v = float(st.get("roto_bottom") or 0)
    if v > 1:
        v = v / 100.0
    return v


def _norm_build_jobs(jobs_in: Any) -> list[dict[str, Any]]:
    """Нормализация набора клипов для фонового джоба сборки (/api/build_run)."""
    from core import aicut, styles  # локальный импорт, как в соседних модулях api/
    if jobs_in is None:
        jobs_in = []
    if not isinstance(jobs_in, list):
        raise ValueError(f"Поле jobs должно быть списком, получено: {type(jobs_in).__name__}")
    glitch_glow = aicut.glitch_glow_mode()
    norm = []
    for j in jobs_in:
        if not isinstance(j, dict):
            # {"jobs": [123]}: раньше это был AttributeError и 500 у роута
            raise ValueError(f"Элемент набора должен быть объектом, получено: {j!r}")
        xml = jstr(j, "xml").strip().strip('"')
        if not os.path.isfile(xml):
            raise ValueError(f"Файл не найден: {xml}")
        # Рото и громкость музыки — параметры СТИЛЯ, а не клипа (решение 2026-08-22):
        # клип хранит ИМЯ стиля, стиль живёт отдельно. Клиповые roto/roto_bottom
        # раньше всегда перебивали правку стиля, поэтому стиль резолвим ОДИН раз
        # на клип и из результата берём всё, что стилю принадлежит.
        style = j.get("style")
        if style is not None and not isinstance(style, (str, dict)):
            raise ValueError(f"Поле style должно быть именем стиля или объектом, "
                             f"получено: {style!r}")
        for fld in ("inserts", "intro", "intro_remove", "intro_splits",
                    "hl_breaks", "hl_count", "hl_joins"):
            v = j.get(fld)
            if v is not None and not isinstance(v, list):
                raise ValueError(f"Поле {fld} должно быть списком, получено: {v!r}")
        st = styles.resolve(style)
        norm.append(dict(
            xml_path=xml,
            # Папка для .jsx ИМЕННО этого клипа: тег спикера определяет
            # её у клипа, и каждый собирается в свою. Пусто = глобальное поле.
            outdir=jstr(j, "outdir").strip().strip('"') or None,
            music=jstr(j, "music").strip() or None,
            music_dir=jstr(j, "music_dir").strip().strip('"') or None,
            highlights=(j.get("highlights") or _sidecar_yellow(xml)),
            caption=(j.get("caption") or _sidecar_caption(xml)),
            hl_breaks=j.get("hl_breaks") or [],
            hl_count=j.get("hl_count") or [],
            hl_joins=j.get("hl_joins") or [],
            # Элемент списка вставок не объект — пропускаем: дальше по коду у каждой
            # вставки читаются поля, и на числе это был бы 500.
            inserts=[x for x in (j.get("inserts") or []) if isinstance(x, dict)],
            intro=j.get("intro") or [],
            intro_remove=j.get("intro_remove") or [],
            intro_splits=j.get("intro_splits") or [],
            ncams=j.get("cams") or None,
            intro_mode=jstr(j, "intro_mode") or "word",
            roto=bool(st.get("roto")), roto_bottom=_roto_bottom_safe(st),
            roto_device=jstr(j, "roto_device").strip().lower() or None,
            style=style or None,
            # Тег спикера клипа: громкость голоса берётся из его профиля (scene_plan);
            # ключ едет и в тело рендера (core/render_job → webrender), поэтому он в норме.
            speaker=jstr(j, "speaker").strip() or None,
            music_db=float(st.get("music_db") if st.get("music_db") is not None else -20.0),
            music_random=bool(j.get("music_random")),
            # Цензура — ключ СТИЛЯ (styles.BASE["censor"], дефолт включён): поле клипа
            # (job.censor) больше не читается, у клипов одного стиля цензура одна.
            censor_audio=bool(st.get("censor", True)),
            glitch_glow=glitch_glow,
            include_xml_inserts=False))
    return norm


def _norm_or_error(jobs: Any, code: str) -> list[dict[str, Any]]:
    """Нормализация набора клипов с единой обработкой ошибок для build_run и render_run."""
    try:
        return _norm_build_jobs(jobs)
    except ValueError as e:
        msg = str(e)
        if msg.startswith("Файл не найден: "):
            raise ReelsiError(umsg("file_not_found", msg,
                                  path=msg.split("Файл не найден: ", 1)[-1], err=msg))
        if code == "render_set_invalid":
            raise ReelsiError(umsg("render_set_invalid", msg, err=msg))
        raise ReelsiError(umsg("build_set_invalid", msg, err=msg))
    except (TypeError, AttributeError) as e:
        err = f"{type(e).__name__}: {e}"
        if code == "render_set_invalid":
            raise ReelsiError(umsg("render_set_invalid", f"Некорректный набор: {err}", err=err))
        raise ReelsiError(umsg("build_set_invalid", f"Некорректный набор: {err}", err=err))


# ==========================================================================
# Обработанный голос в итоге сборки
# ==========================================================================
# Подпись строки резолвера итогового голоса (`core.voicefx.final_voice_for_build`):
# по ней сборка понимает, что клип уехал со звуком камеры, и берёт причину из самой
# строки. Резолвер печатает её и сам, но только в лог, а лог читают разве что по
# нужде: итог сборки обязан сказать об этом человеку — молчаливый откат на звук
# камеры и есть тот дефект, из-за которого «на шаге 1 звучало, а в проекте нет».
VOICE_FAIL_MARK = "обработанный голос не подключён"


def _voice_tap(emit: Any, seen: list[str]) -> Any:
    """emit сборки, который ещё и запоминает строку сбоя запекания голоса.

    `emit` доезжает сюда и шаблоном с vars, и уже подставленной строкой: сборка .jsx
    оборачивает его своим `wrap_emit` и собирает `{err}` сама. Поэтому строка
    опознаётся по подписи, а причина берётся из неё как есть — разбирать текст по
    скобкам значило бы потерять причину на первой же чужой скобке.
    """
    def _tap(line: str = "", /, **vars: Any) -> None:
        emit(line, **vars)
        text = str(vars.get("err") or line)
        if VOICE_FAIL_MARK in text:
            seen.append(text.lstrip("! ").strip())
    return _tap


def _voice_warn(xml_path: str, stem: str, seen: list[str]) -> None:
    """Предупреждение в итог сборки: обработка голоса включена, а голос не подключён.

    Клип при этом СОБРАН: это не падение, и в `results` он остаётся. Но проект уедет
    со звуком камеры — и человек обязан узнать это из итога сборки, а не только из
    строки лога. Запись идёт в тот же `JOB["failed"]`, что и падения клипов (этот
    канал уже доезжает до интерфейса через /api/status), и отличается полем `warn`:
    интерфейс показывает её предупреждением, а не «не собрался».

    Причина — из строки резолвера; строки нет (у клипа нет камеры 1 — считать голос
    не по чему) — своя.
    """
    from core import voicefx
    fx = voicefx.clip_final_fx(xml_path)
    if fx is None:
        return                        # обработки нет — голос клипу и не нужен
    cam1 = voicefx.clip_cam1(xml_path)
    if cam1 and voicefx.final_voice_ready(xml_path, cam1, fx):
        return                        # голос подключён: сборка взяла именно его
    if not cam1:
        reason = "у клипа нет камеры 1 — считать голос не по чему"
    elif seen:
        reason = seen[-1]
    else:
        reason = "обработанный голос не подключён — звук идёт с камеры"
    emit("! {stem}: голос без обработки — {why}", stem=stem, why=reason)
    with LOCK:
        JOB["failed"].append({"name": stem, "reason": reason, "warn": True})


def _run_build_job(norm: list[dict[str, Any]], mode: str, outdir: str | None) -> None:
    """Фоновая сборка .jsx со стримом лога в общий JOB (как у нарезки)."""
    try:
        from core import xml2ae  # внутри try: ошибка импорта иначе оставляла JOB running=True навсегда
        emit("=== Сборка .jsx: {count} файл(ов), режим {mode} ===", count=len(norm), mode=mode)
        moved = {}                       # вставки уходят в проект -> прибрать в базу
        for j in norm:
            moved.update(_adopt_inserts(j.get("inserts") or [], j.pop("insdest", None)
                                         or _insert_dest({}), emit=emit))
        if moved:
            with LOCK:
                JOB["insmoved"] = moved  # фронт починит пути у себя, когда джоб добежит
        # Очередь этапов по стемам набора: элементы заводятся по клипам
        # даже в combined-режиме — видно, какие клипы вошли в общий .jsx.
        items_init(JOB, LOCK, [os.path.splitext(os.path.basename(j["xml_path"]))[0] for j in norm])
        stopped = lambda: bool(JOB["cancel"])   # «Стоп» проверяется ВНУТРИ файла (рото), не только между
        # Куда уедет .jsx — В ЛОГ, до начала работы. Раньше папка не печаталась нигде, а
        # НЕПУСТОЕ, но несуществующее значение молча подменялось на папку XML: человек
        # правил поле, жал сборку и искал файл там, где его нет (жалоба 2026-08-11).
        # Сначала это стало честной ошибкой, теперь (жалоба 2026-08-12) папка создаётся
        # сама — молчаливая подмена пути недопустима в любом случае: файл ляжет ровно
        # в указанную папку, а не в соседнюю.
        def ensure_dir(od: str | None) -> bool:
            if od and not os.path.isdir(od):
                try:
                    os.makedirs(od, exist_ok=True)
                    emit("Папка создана: {dir}", dir=od)
                except OSError as e:
                    emit("ОШИБКА: не удалось создать папку для .jsx — {dir}", dir=od)
                    emit("  {err}", err=str(e.strerror or e))
                    emit("Ничего не собрано.")
                    with LOCK:
                        JOB["failed"].append({"name": "сборка", "reason": f"не создать папку: {od}"})
                    return False
            if od:
                emit("Папка для .jsx: {dir}", dir=od)
            else:
                emit("Папка для .jsx не задана — каждый файл ляжет рядом со своим XML")
            return True
        if mode == "combined":
            od = outdir or os.path.dirname(norm[0]["xml_path"])
            if not ensure_dir(od):
                return
            # outdir — параметр СБОРКИ, а не плана сцены: build_combined отдаёт весь
            # словарь в to_ae_full(**kw) -> scene_plan, и лишний ключ ронял общий .jsx
            # (TypeError: scene_plan() got an unexpected keyword argument 'outdir')
            # с тех пор, как у клипа появилась своя папка по тегу спикера.
            # В поштучной ветке и в рендере он снимается так же.
            jobs = [{k: v for k, v in j.items() if k != "outdir"} for j in norm]
            seen_voice: dict[str, list[str]] = {}
            for j in jobs:
                # emit ЭТОГО клипа: build_combined берёт его из задачи
                # (`kw.setdefault`), поэтому строка сбоя голоса остаётся привязанной
                # к своему клипу — общий .jsx собирается один на всех.
                j["emit"] = _voice_tap(emit, seen_voice.setdefault(j["xml_path"], []))
            try:
                path, n = xml2ae.build_combined(jobs, os.path.join(od, "Reelsi_all.jsx"),
                                                emit=emit, cancel=stopped,
                                                progress=set_progress)
                for j in jobs:
                    _voice_warn(j["xml_path"],
                                os.path.splitext(os.path.basename(j["xml_path"]))[0],
                                seen_voice.get(j["xml_path"], []))
                # Результат ОДИН на весь набор, а элементы — по клипам:
                # при успехе все они получают done с путём общего .jsx. Пишем под тем же
                # локом, где появляется result, — threading.Lock нереентерабелен, поэтому
                # помощник item_done (он сам берёт лок и КЛАДЁТ в bucket) тут не зовём:
                # результат-то один, и дублировать его в results по разу на клип нельзя.
                with LOCK:
                    JOB["results"].append(path)
                    for it in JOB.get("items", []):
                        if it.get("stage") == "wait":
                            it.update(stage="done", path=str(path), pct=None)
                # Элементы очереди поменялись мимо item_done (результат-то один на набор,
                # ) — снимок в журнале заданий обновляем здесь же.
                journal_touch(JOB)
                emit("-> {path} ({count} комп.)", path=path, count=n)
            except xml2ae.Cancelled:
                emit("⏹ Остановлено пользователем — общий .jsx не записан "
                     "(готовые маски рото остались в кэше).")
            except ReelsiError: raise
            except Exception:
                emit("ОШИБКА:\n{tb}", tb=traceback.format_exc())
        else:
            printed = set()               # у клипов одного спикера папка одна — в лог один раз
            for i, j in enumerate(norm, 1):
                if JOB["cancel"]:
                    emit("⏹ Остановлено пользователем.")
                    break
                stem = os.path.splitext(os.path.basename(j["xml_path"]))[0]
                emit("[{i}/{n}] {stem} — сборка .jsx…", i=i, n=len(norm), stem=stem)
                set_progress(i, len(norm), stem)
                item_set(JOB, LOCK, stem, stage="jsx")   # очередь этапов
                # Папка клипа — из тега спикера; глобальное поле — запасной
                # путь. Пусто у обоих = рядом со своим XML, как всегда.
                od = j.get("outdir") or outdir or os.path.dirname(j["xml_path"])
                if od not in printed:
                    if not ensure_dir(od):
                        return
                    printed.add(od)
                kw = {k: v for k, v in j.items() if k not in ("xml_path", "outdir")}
                seen: list[str] = []
                try:
                    p, nc, ns = xml2ae.to_ae_full(j["xml_path"], os.path.join(od, stem + ".jsx"),
                                                  emit=_voice_tap(emit, seen), cancel=stopped, **kw)
                    # Одно место записи «готово»: item_done и кладёт путь
                    # в results, и переводит элемент в done — вторым местом их не развести.
                    item_done(JOB, LOCK, stem, p)
                    # Включённая обработка голоса — а голос не подключён: в итог
                    # сборки предупреждением, не только строкой в логе.
                    _voice_warn(j["xml_path"], stem, seen)
                    # Полный путь, а не одно имя: «куда положил» — первый вопрос,
                    # который задают логу, и раньше ответа в нём не было.
                    emit("  -> {path} ({clips} клипов, {subs} субтитров)",
                         path=p, clips=nc, subs=ns)
                except xml2ae.Cancelled:
                    emit("  ⏹ Остановлено пользователем — файл не записан.")
                    break
                except (ReelsiError, SystemExit) as e:
                    # «Рото не посчитано…» и прочие umsg-ошибки xml2ae — SystemExit, не
                    # Exception: без этой ветки они уходили из потока мимо лога и failed,
                    # и человек видел «Сборка завершена» без единого собранного файла
                    # Путь провала тот же, текст — понятный, из umsg.
                    txt = sysexit_text(e)
                    emit("  ОШИБКА: {err}", err=txt)
                    item_fail(JOB, LOCK, stem, txt)
                except ReelsiError: raise
                except Exception:
                    tb = traceback.format_exc()
                    emit("  ОШИБКА:\n{tb}", tb=tb)
                    item_fail(JOB, LOCK, stem, tb.strip().splitlines()[-1])
        emit("\nСборка завершена.")
    except (ReelsiError, SystemExit) as e:
        # Тот же путь, что у Exception ниже: печатаем причину и метим падение задания.
        # «Сборка завершена» при этом не печатается — до неё управление не доходит.
        txt = sysexit_text(e)
        emit("ОШИБКА (сборка прервана): {err}", err=txt)
        with LOCK:
            JOB["failed"].append({"name": "сборка", "reason": txt})
    except ReelsiError: raise
    except Exception:
        tb = traceback.format_exc()
        emit("ОШИБКА (сборка прервана):\n{tb}", tb=tb)
        with LOCK:
            JOB["failed"].append({"name": "сборка", "reason": tb.strip().splitlines()[-1]})
    finally:
        job_finish()


@bp.route("/api/build_run", methods=["POST"])
def api_build_run() -> Response:
    """Асинхронная сборка .jsx (набор или один файл): лог стримится в /api/status,
    результат — пути .jsx в results. Общий JOB с нарезкой (VRAM всё равно один)."""
    d = request.get_json() or {}
    if not isinstance(d, dict):
        # Тело-массив или строка: `d.get` упал бы AttributeError'ом (500). Набор
        # приходит объектом — всё прочее это «набор не передан».
        return jsonify(**umsg_err(ReelsiError(umsg("build_set_invalid",
            "Тело запроса должно быть объектом с полем jobs"))))
    try:
        norm = _norm_or_error(d.get("jobs") or [], "build_set_invalid")
        if not norm:
            raise ReelsiError(umsg("set_empty", "Набор пуст"))
        for j in norm:
            j["insdest"] = _insert_dest(d)     # куда прибирать вставки (снимается в _run_build_job)
        if not job_start(kind="build", label="Сборка .jsx"):
            raise ReelsiError(umsg("busy_wait", job_busy_text("Уже выполняется другая задача — дождись или смотри Логи")))
        try:
            threading.Thread(target=job_thread(_run_build_job),
                             args=(norm, jstr(d, "mode") or "separate",
                                   jstr(d, "outdir").strip().strip('"')),
                             daemon=True).start()
        except ReelsiError: raise
        except Exception:
            # Поток не родился (RuntimeError: can't start new thread) — отпускаем ровно
            # то, что занял job_start: иначе JOB["running"] висел бы до перезапуска
            # сервера, и сборка не запускалась бы вовсе. Образец — api/render.py.
            with LOCK:
                JOB["running"] = False
            raise
        return jsonify(ok=True)
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


@bp.route("/api/cams_load", methods=["POST"])
def api_cams_load() -> Response:
    """Раскладка камер по сегментам для отдельного окна-редактора: сегменты (тайминги +
    длительность на монтажной ленте) и текущая активная камера каждого (ручная из
    project.json['assign'] если валидна, иначе авто assign_cameras). Аудио всегда cam1."""
    from core import align
    d = request.get_json() or {}
    xml = jstr(d, "xml").strip().strip('"')
    try:
        if not os.path.isfile(xml):
            raise ReelsiError(umsg("file_not_found", f"Файл не найден: {xml}",
                                  path=xml))
        try:
            p = _ensure_project(xml)
            cams = p["cams"]; N = len(cams)
            keep = [(float(s), float(e)) for s, e in p.get("keep", [])]
            segs, tl = [], 0.0
            for s, e in keep:
                dur = e - s
                segs.append({"start": round(s, 3), "end": round(e, 3),
                             "dur": round(dur, 3), "tl": round(tl, 3)})
                tl += dur
            stored = None if d.get("auto") else p.get("assign")
            proj_dict = dict(p, assign=None) if d.get("auto") else p
            assign = align.assign_for_project(proj_dict, keep, N) or [0] * len(keep)
            return jsonify(ok=True, n=N, fps=p.get("fps", 60), total=round(tl, 1),
                           names=[os.path.basename(c) for c in cams], segs=segs,
                           assign=[int(x) for x in assign], manual=isinstance(stored, list))
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("cams_load_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


@bp.route("/api/cams_save", methods=["POST"])
def api_cams_save() -> Response:
    """Пересобрать XML с РУЧНОЙ раскладкой камер (список индексов на каждый сегмент) и
    сохранить её в project.json['assign'] (переживёт генерацию субтитров).

    Субтитры и жёлтые СОХРАНЯЮТСЯ (2026-07-22). Раскладка меняет только то, ЧЬЯ картинка
    видна на куске: keep-интервалы, их длины и звук (всегда камера 1) те же, значит слова
    и их тайминги не меняются ни на кадр — стирать разметку было незачем. Делаем как в
    swap_cam: вычитываем субтитр-графику и жёлтые ДО пересборки и вписываем обратно."""
    from core import xmlbuild
    from core import xml2ae
    d = request.get_json() or {}
    xml = jstr(d, "xml").strip().strip('"')
    # Не список (число, строка, объект) — это «ничего не пришло», а не TypeError
    # на len(): до правки `{"assign": 5}` роняло роут в 500.
    raw_assign = d.get("assign")
    assign_in = raw_assign if isinstance(raw_assign, list) else []
    try:
        if not os.path.isfile(xml):
            raise ReelsiError(umsg("file_not_found", f"Файл не найден: {xml}",
                                  path=xml))
        try:
            p = _ensure_project(xml)
            cams = p["cams"]; offsets = p["offsets"]; N = len(cams)
            keep = [(float(s), float(e)) for s, e in p.get("keep", [])]
            if len(assign_in) != len(keep):
                raise ReelsiError(umsg("sync_mismatch",
                    f"Рассинхрон: сегментов {len(keep)}, камер {len(assign_in)} — перезагрузи окно",
                    segs=len(keep), cams=len(assign_in)))
            assign = [max(0, min(N - 1, int(x))) for x in assign_in]
            _meta, _pcams, subs, _ins = xml2ae.parse_full(xml)
            sub_words = ([{"w": w, "start": int(s), "end": int(e)} for (s, e, w) in subs]
                         if subs else None)
            yellow = xml2ae.auto_highlights(xml).get("yellow", [])
            try:
                info = xmlbuild.build(cams, keep, offsets, xml,
                                      assign=(assign if N > 1 else None),
                                      sub_words=sub_words, music_path=None)
            except (ReelsiError, SystemExit) as e:
                # Пустой монтаж: build файл не тронул — текст гарда отдаём как есть.
                raise ReelsiError(umsg("cams_save_failed", str(e), err=str(e)))
            from core import xml2ae
            xml2ae.write_srt_for(xml)
            colored = 0
            if yellow:
                colored = len(xml2ae.write_highlights(xml, yellow).get("colored", []))
            p["assign"] = assign
            write_project(sidecar_path(xml, ".project.json"), p)
            return jsonify(ok=True, segs=len(keep), dur=round(info.get("total_s", 0), 1),
                           subs=(len(sub_words) if sub_words else 0), yellow=colored)
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("cams_save_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


def _int_body_field(d: dict[str, Any], key: str, default: int | None) -> int | None:
    """Целое из тела запроса. Нечисловое и нецелое («abc», 1.5, [], true) — None.

    Нужно там, где раньше битое значение подменялось на «-1» и роут отвечал
    посторонней ошибкой: `/api/swap_cam` с `cam: "abc"` говорил «Камеру 1 менять
    нельзя»."""
    v = d.get(key)
    if v is None:
        return default
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else None
    if isinstance(v, str):
        try:
            return int(v.strip())
        except ValueError:
            return None
    return None


@bp.route("/api/swap_cam", methods=["POST"])
def api_swap_cam() -> Response:
    """Заменить файл камеры (обычно вторую) на другой и заново свести под Камеру 1:
    пересчитываем синхрон, пересобираем XML с ТЕМИ ЖЕ keep/раскладкой/субтитрами/жёлтыми.
    Аудио всегда с cam1 → слова/тайминги/вставки не трогаются, весь дальнейший флоу цел.
    Тело: {xml, cam (индекс 0-based, >=1), path (новый файл камеры)}."""
    import tempfile, shutil
    from core import sync
    from core import xmlbuild
    from core import xml2ae
    from core import align
    d = request.get_json() or {}
    xml = jstr(d, "xml").strip().strip('"')
    k = _int_body_field(d, "cam", 1)     # 0 — валидный индекс (guard ниже отклонит)
    if k is None:
        return jsonify(**umsg_err(ReelsiError(umsg("bad_cam",
                                                  "Номер камеры должен быть целым числом"))))
    new_path = jstr(d, "path").strip().strip('"')
    try:
        if not os.path.isfile(xml):
            raise ReelsiError(umsg("file_not_found", f"Файл не найден: {xml}",
                                  path=xml))
        if not os.path.isfile(new_path):
            raise ReelsiError(umsg("cam_file_not_found", f"Новый файл камеры не найден: {new_path}",
                                  path=new_path))
        try:
            p = _ensure_project(xml)
            cams = list(p["cams"]); offsets = list(p.get("offsets") or [0.0] * len(cams))
            N = len(cams)
            if k < 1 or k >= N:
                raise ReelsiError(umsg("cam1_immutable",
                    f"Камеру 1 (звук) менять нельзя; допустимо 2..{N}" if N > 1
                    else "У клипа одна камера — менять вторую нечего", n=N))
            keep = [(float(s), float(e)) for s, e in p.get("keep", [])]
            # сохранить субтитры и жёлтые ДО пересборки (они с аудио cam1 — не меняются)
            meta, pcams, subs, _ins = xml2ae.parse_full(xml)
            sub_words =([{"w": w, "start": int(s), "end": int(e)} for (s, e, w) in subs]
                         if subs else None)
            yellow = xml2ae.auto_highlights(xml).get("yellow", [])
            # заново свести новую камеру k с cam1 (аудио)
            # temp-папка удаляется: раньше каждая замена камеры оставляла в %TEMP% два
            # несжатых WAV на весь хронометраж, и кнопка 🧹 их не видела (она чистит _tmp)
            work = tempfile.mkdtemp(prefix="swapcam_")
            try:
                wa = os.path.join(work, "a0.wav"); wb = os.path.join(work, f"a{k}.wav")
                sync.extract_audio(cams[0], wa)
                sync.extract_audio(new_path, wb)
                off, conf = sync.find_offset(wa, wb)
            finally:
                shutil.rmtree(work, ignore_errors=True)
            cams[k] = new_path
            offsets[k] = round(float(off), 3)
            # раскладка камер: ручная из проекта (если валидна) иначе авто — та же, что была
            assign = align.assign_for_project(p, keep, N)
            try:
                xmlbuild.build(cams, keep, offsets, xml, assign=assign,
                               sub_words=sub_words, music_path=None)
            except (ReelsiError, SystemExit) as e:
                # Пустой монтаж: build файл не тронул — текст гарда отдаём как есть.
                raise ReelsiError(umsg("swap_cam_failed", str(e), err=str(e)))
            colored = 0
            if yellow:                                       # вернуть жёлтые (в XML) — цвет с аудио cam1
                colored = len(xml2ae.write_highlights(xml, yellow).get("colored", []))
            p["cams"] = cams; p["offsets"] = offsets
            write_project(sidecar_path(xml, ".project.json"), p)
            return jsonify(ok=True, offset=round(float(off), 3), conf=round(float(conf), 2),
                           low_conf=(conf < 0.30), subs=(len(sub_words) if sub_words else 0),
                           yellow=colored, name=os.path.basename(new_path))
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("swap_cam_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


# ==========================================================================
# Скачивание таймлайна: XML с настоящими таймкодами + .drp (DaVinci Resolve).
# ==========================================================================

@bp.route("/api/export_xml", methods=["POST"])
def api_export_xml() -> Response | tuple[str, int]:
    """Скачать таймлайн: на лету проставляем настоящие таймкоды исходников.

    POST, а не GET: роут ПИШЕТ — `sync_xml_voice` правит XML на диске. GET с побочным
    действием чужая страница могла дёрнуть тегом `<img src>`: ответ ей не прочитать,
    но файл уже перезаписан (та же причина, по которой в `_SIDE_EFFECT_GETS` стоят
    `/api/waveform` и `/api/pick*`). Путь приходит в теле: `{"path": "<файл>.xml"}`.

    Файл на диске рабочий, его читают редактор, субтитры и `xml2ae` — поэтому чиним
    только копию на выходе. Нарезки, сделанные до правки `probe()` (2026-08-06),
    содержат `00;00;00;00` вместо настоящего таймкода камеры; Премьеру всё равно,
    а DaVinci Resolve позиционирует клипы по таймкоду и раскладывает нарезку со
    сдвигом в часы. С правильным таймкодом XML открывается одинаково в обоих —
    сверено с экспортом самого Премьера, отличий больше нет ни одного.
    """
    d = request.get_json(silent=True) or {}
    path = (jstr(d, "path") or "").strip().strip('"')
    # Расширение — ДО чтения файла: роут читал ЛЮБОЙ файл по пути
    # (`/proc/self/environ` на Linux), а при сбое разбора отдавал его вложением.
    # Теперь .xml (без учёта регистра) — условие входа, остальное 403 как у /api/media.
    # Расширение должно быть .xml и у присланного пути, и у realpath:
    # симлинк x.xml -> ai_config.json или y.xml -> secret.txt иначе отдаёт секрет вложением.
    if not path:
        return ("not found", 404)
    if os.path.splitext(path)[1].lower() != ".xml":
        return ("forbidden", 403)
    try:
        real_ext = os.path.splitext(os.path.realpath(path))[1].lower()
    except ReelsiError: raise
    # realpath не получился: расширение пустое, файл не пройдёт проверку .xml, то есть отказ, а не пропуск
    except Exception:
        real_ext = ""
    if real_ext != ".xml":
        return ("forbidden", 403)
    if _never_serve(path):
        return ("forbidden", 403)
    if not os.path.isfile(path):
        return ("not found", 404)
    from core import xmlbuild
    # Голос в XML не переключился — файл уйдёт со старой дорожкой звука. Об этом говорит
    # заголовок X-Reelsi-Voice-Sync: фронт показывает строку (скачивание не отменяем).
    voice_ok = False
    try:
        voice_ok = bool(xmlbuild.sync_xml_voice(path))
        text = open(path, encoding="utf-8", newline="").read()
        text, n = xmlbuild.fix_timecodes(text)
    except ReelsiError: raise
    except Exception:                       # не смогли починить — отдаём как есть
        resp = send_file(path, as_attachment=True, download_name=os.path.basename(path))
        resp.headers["X-Reelsi-Voice-Sync"] = "ok" if voice_ok else "failed"
        return resp
    name = urllib.parse.quote(os.path.basename(path))   # кириллица в имени -> RFC 5987
    return Response(text, mimetype="application/xml", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{name}",
        "X-Reelsi-Timecodes-Fixed": str(n),
        "X-Reelsi-Voice-Sync": "ok" if voice_ok else "failed"})


@bp.route("/api/export_drp", methods=["POST"])
def api_export_drp() -> Response | tuple[str, int]:
    """Скачать таймлайн в `.drp` (DaVinci Resolve): камеры, нарезка, синхрон,
    раскладка, субтитры-графика и вставки — всё, что умеет `drp.build()`.

    Вход — тот же XML, что у `/api/export_xml` (+ список вставок с фронта; в
    XML их нет, они живут только в состоянии UI). Данные сборки берём из сайдкара
    `<stem>.project.json`, как при пересборке XML: кто не нарезан там — вставки
    без media в сборку не уйдут.

    Рядом с XML может лежать итоговый голос камеры 1 (`<stem>.voice.<key8>.wav`,
    путь отдаёт резолвер `core.voicefx.final_voice_path`): у записи камеры 1 звук
    берётся из него, видео и клипы таймлайна не меняются. Файла нет — `.drp` прежний.
    """
    d = request.get_json() or {}
    xml = jstr(d, "xml").strip().strip('"')
    try:
        if not os.path.isfile(xml):
            raise ReelsiError(umsg("file_not_found", f"Файл не найден: {xml}",
                                  path=xml))
        if _never_serve(xml):
            return ("forbidden", 403)
        try:
            import tempfile
            from core import drp
            p = _ensure_project(xml)
            cams = p.get("cams") or []
            if not cams:
                raise ReelsiError(umsg("no_cams_sidebar", "В сайдбаре нет камер — нарезку не собрать"))
            # Частота проекта. Раньше стоял int(...): NTSC 29.97 усекался до 29, а
            # шаблон .drp — таймлайн 60 fps (docs/DRP_SPEC.md), и кадры в него уезжали
            # посчитанными в чужой частоте. Молча собирать неверный .drp нельзя.
            fps = float(p.get("fps") or 60)
            if abs(fps - 60) > 1e-6:
                raise ReelsiError(umsg("drp_fps_unsupported",
                                      f"Экспорт в DaVinci Resolve пока только для таймлайна 60 fps (у клипа {fps:g})",
                                      fps=fps))
            keep = [(float(s), float(e)) for s, e in (p.get("keep") or [])]
            offsets = [float(x) for x in (p.get("offsets") or [0.0] * len(cams))]
            if len(cams) != len(offsets):
                offsets = [0.0] * len(cams)
            from core import align
            assign = align.assign_for_project(p, keep, len(cams))

            from core import xml2ae
            _meta, _c, subs, _i = xml2ae.parse_full(xml)
            yellow = _sidecar_yellow(xml)
            inserts = []
            for x in (d.get("inserts") or []):
                if not isinstance(x, dict):     # элемент не объект — пропуск
                    continue
                media = jstr(x, "media").strip().strip('"')
                if not media or not os.path.isfile(media):
                    continue
                st = float(x.get("start_sec") or 0)
                dur = float(x.get("duration_sec") or 2)
                inserts.append(dict(type="photo" if x.get("type") == "photo" else "video",
                                    media=media, start=int(round(st * fps)),
                                    end=int(round((st + dur) * fps))))

            stem = os.path.splitext(os.path.basename(xml))[0]
            # Обработанный голос камеры 1 — тем же правилом, что у XML, черновика и
            # сборки AE (`core/voicefx.clip_voice_wav`): спикер клипа из сайдкара плюс
            # включённая обработка. Второй копии правила быть не должно. Правило не
            # выполнено или файла нет — в сборку уходит пустая строка, и `.drp`
            # остаётся прежним, байт в байт.
            from core import voicefx
            voice: str | None = voicefx.clip_voice_wav(xml) or None
            fd, tmp = tempfile.mkstemp(suffix=".drp"); os.close(fd)
            try:
                drp.build(tmp, cams, keep, offsets, assign=assign, sub_words=subs,
                          yellow=yellow, inserts=inserts, name=stem, fps=fps,
                          seq_w=_meta["w"], seq_h=_meta["h"], voice=voice)
                data = open(tmp, "rb").read()
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass  # временный .drp уже убран (или не создавался)
            if not data:
                raise ReelsiError(umsg("drp_empty", "Сборка .drp вернула пустой файл"))
            fname = urllib.parse.quote(stem + ".drp")
            return Response(data, mimetype="application/octet-stream", headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{fname}"})
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("export_drp_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


# ==========================================================================
# План сцены: вся арифметика сборки без .jsx и рото-масок.
# ==========================================================================

@bp.route("/api/scene", methods=["POST"])
def api_scene() -> Response:
    """План сцены: тайминги вставок/зума, готовые ключи анимаций (ins.anim),
    субтитры, интро, цензор. Быстрый роут без GPU — фронт и предпросмотр зовут
    на лету; это тот же расчёт, что уходит в .jsx, только без записи.
    Вход — те же поля, что у фоновой сборки (/api/build_run), напр. {"xml": ...,
    "inserts": [...]}; «roto» принято, но маски не строятся (это этап to_ae_full)."""
    d = request.get_json() or {}
    xml = jstr(d, "xml").strip().strip('"')
    try:
        if not os.path.isfile(xml):
            raise ReelsiError(umsg("file_not_found", f"Файл не найден: {xml}",
                                  path=xml))
        try:
            jobs = _norm_build_jobs([d])
            from core import xml2ae
            job = jobs[0]
            job.pop("outdir", None)          # папка .jsx — только для сборки, в план не идёт
            # Живое превью шлёт preview=true: фон у фото не ждём, вставка идёт с исходником и
            # помечается nobg_pending (фронт перезапросит план). Черновик (render.html) и прочие
            # вызовы без флага ЖДУТ — иначе кадры черновика ушли бы без вырезанного фона (OQ).
            # Флаг читается из тела явно: _norm_build_jobs его не переносит.
            plan = xml2ae.scene_plan(preview=bool(d.get("preview")), **job)
            plan.pop("_ae", None)          # служебное для сборки .jsx — не контракт плана
            return jsonify(ok=True, plan=plan)
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("scene_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))
