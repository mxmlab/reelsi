# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Файлы и папки: список камер, автоподбор камер по звуку, поиск ещё не нарезанных
дублей, нативные диалоги выбора, отдача медиа, ui_state.
"""
import os, re, sys, json, subprocess, threading, hashlib, time
from typing import Any, cast
from flask import request, jsonify, send_file, Response
from core.fileio import atomic_json_dump, json_load_soft, quarantine_unreadable
from core.project_file import read_project
from core.applog import get_logger
from core.app_meta import env
from core.draftrender import src_file_version
from core import paths as repo_paths
from core import cams
from core import clipstore
from core import lutbake
from core import sync
from core import xmlbuild
from core.lut import load_cube
from ._core import (DEFAULT_BASE, UI_STATE_PATH, _never_serve, app_out_dir, bp,
                    is_reelsi_target, jstr, umsg_err, sidecar_path)
from core.umsg import ReelsiError, umsg

log = get_logger("reelsi.files")


def _cams_response(base: str) -> Response:
    """Ответ /api/cams: найденные папки камер (или ошибка «нет папок»).
    Отдельной функцией, чтобы его переиспользовал /api/cams_make — после создания
    папок ответ должен быть ровно тем же, что и при ручном выборе."""
    paths = cams.find_cam_dirs(base)
    if not paths:
        return jsonify(**umsg_err(ReelsiError(umsg("no_cam_folders",
            f"В {base} нет папок камер ('камер*' / 'camera*') — создай или выбери вручную", base=base))))
    dirs = [{"name": os.path.basename(p), "path": p, "files": cams.list_videos(p)}
            for p in paths[:4]]
    return jsonify(base=base, outdir=app_out_dir(base), dirs=dirs)


@bp.route("/api/cams")
def api_cams() -> Response:
    base = request.args.get("base", DEFAULT_BASE)
    try:
        return _cams_response(base)
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("cams_failed", str(e)))))


@bp.route("/api/cams_make", methods=["POST"])
def api_cams_make() -> Response:
    """Создать папки камер 1..N на чистой установке, где их нет вовсе.
    Только по явной кнопке в интерфейсе: молча создавать папки в чужой папке
    нельзя — пользователь мог указать не ту base."""
    d = request.get_json(silent=True) or {}
    base = jstr(d, "base") or DEFAULT_BASE
    n = max(1, min(4, int(d.get("n") or 1)))
    lang = jstr(d, "lang").lower() or "ru"
    prefix = "camera" if lang == "en" else "камера"
    try:
        for k in range(1, n + 1):
            os.makedirs(os.path.join(base, f"{prefix}{k}"), exist_ok=True)
        return _cams_response(base)
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("cams_make_failed", str(e)))))


@bp.route("/api/cammatch", methods=["POST"])
def api_cammatch() -> Response:
    """Автоподбор вторичных камер по звуку: видео камеры 1 (cam1) уже выбрано,
    в каждой папке dirs (камеры 2..N) ищем файл ТОГО ЖЕ дубля — его звук лучше
    всего коррелирует со звуком cam1 (имена файлов у камер могут не совпадать).
    На папку — лучший файл {name, offset, score} или name=null, если ни один не
    дотянул до sync.MATCH_MIN. Камеру 1 не подбираем: она задаёт дубль, с неё
    идёт звук нарезки.

    cam1dir + cam1 (папка и ИМЯ файла) склеиваются здесь, как это делает /api/omnicut_run:
    фронт лепил разделитель сам («…dir» + '\\' + имя) и на Linux/macOS получал
    «/home/u/cam\\file.mp4» — файл не находился, кнопка всегда отвечала «нет видео
    камеры 1» (поймано 2026-08-11). Целый путь в cam1 тоже принимаем — так звали
    роут до этой правки."""
    d = request.get_json(silent=True) or {}
    cam1 = jstr(d, "cam1").strip().strip('"')
    cam1dir = jstr(d, "cam1dir").strip().strip('"')
    if cam1dir and cam1:
        cam1 = os.path.join(cam1dir, os.path.basename(cam1))
    dirs = [x.strip().strip('"') for x in (d.get("dirs") or [])
            if isinstance(x, str) and x.strip()]
    if not cam1 or not os.path.isfile(cam1):
        return jsonify(**umsg_err(ReelsiError(umsg("cam1_not_found", "нет видео камеры 1"))))
    if not dirs:
        return jsonify(**umsg_err(ReelsiError(umsg("no_dirs", "нет папок камер 2..N"))))
    try:
        ea, rate = sync.video_envelope(cam1)
        out = []
        for folder in dirs:
            best = None
            if os.path.isdir(folder):
                for f in cams.list_videos(folder):
                    full = os.path.join(folder, f)
                    if os.path.abspath(full).lower() == os.path.abspath(cam1).lower():
                        continue   # сам себя не подбираем
                    try:
                        eb, _ = sync.video_envelope(full)
                        off, sc = sync.match_score(ea, eb, rate)
                    except ReelsiError: raise
                    except Exception:
                        continue   # без звука/битый — не кандидат
                    if best is None or sc > best["score"]:
                        best = {"name": f, "offset": round(off, 3), "score": round(sc, 3)}
            out.append({"dir": folder,
                        "name": best["name"] if best and best["score"] >= sync.MATCH_MIN else None,
                        "offset": best["offset"] if best else 0.0,
                        "score": best["score"] if best else 0.0})
        return jsonify(ok=True, cam1=os.path.basename(cam1), matches=out)
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("cammatch_failed", f"{type(e).__name__}: {e}"))))


# Префикс очереди в имени результата: nn_<имя исходника>.xml (см. run_omnicut_job)
_QUEUE_PREFIX = re.compile(r"^\d+_")
# <file id="…">…</file> вместе с id: по id отсеиваем не-камеры (итоговый голос камеры 1).
# Кавычки у id бывают и одинарные (XML собирают руками и другие программы — на этом уже
# попадались, tests/test_newtakes.py), поэтому оба вида. Ссылки вида <file id="x"/> —
# самозакрытые: под шаблон они не подходят (там нужен `>` сразу после id) и не мешают.
_FILE_BLOCK = re.compile(r"<file(?:\s+id=(['\"])([^'\"]+)\1)?\s*>(.*?)</file>", re.S)
_PATHURL = re.compile(r"<pathurl>([^<]+)</pathurl>")


def _basename(p: Any) -> str:
    """Имя файла из пути ЛЮБОГО вида. os.path.basename на Linux не режет '\\', а в
    project.json пути лежат так, как их дал Windows ('D:/съёмка\\C1437.MP4')."""
    return str(p).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _clip_cams(xml_path: str) -> list[str]:
    """Список путей исходных камер клипа.

    Сначала пробует `<stem>.project.json`. Если сайдкара нет (XML добавлен
    руками) или cams пустой — читает теги `<pathurl>` из самого XML-файла.
    """
    if not xml_path:
        return []
    proj = read_project(sidecar_path(xml_path, ".project.json")) or {}
    cams = [c for c in (proj.get("cams") or []) if c and str(c).strip()]
    if cams:
        return cams
    if not os.path.isfile(xml_path):
        return []
    try:
        with open(xml_path, encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
    except OSError:
        return []
    # Сюда попадут и вставки с музыкой — своих имён у них с дублями камеры не
    # бывает (C1437.MP4 против имени из «Скаченного»), а у нарезок Reelsi есть
    # сайдкар, и до этой ветки они не доходят вовсе.
    # А вот итоговый обработанный голос камеры 1 (`file-voice`, core/voicefx) — это
    # АУДИО без видео, и камерой он не является: камеры определяются по видео-дорожкам
    # (xml2ae.parse_full). Раньше он уезжал в список камер, и `<стем>.voice.wav`
    # «защищался» от удаления вместе с нарезкой — оставался на диске навсегда.
    out: list[str] = []
    for m in _FILE_BLOCK.finditer(text):
        if m.group(2) == xmlbuild.VOICE_FILE_ID:
            continue
        pu = _PATHURL.search(m.group(3))
        if pu and pu.group(1):
            out.append(xmlbuild.unpathurl(pu.group(1)))
    return out


def _graded_files(xml_path: str, xml_dir: str) -> list[str]:
    """Прожжённые LUT файлы клипа (core/lutbake) — существующие, из его же `_graded`.

    Лежат они в подпапке `_graded`, и обычный обход «<стем>.*» рядом с XML их не
    видит: списком служит `<стем>.graded.json` (его пишет прожиг на сборке).

    Берём ТОЛЬКО файлы внутри `<xml_dir>/_graded`: список — обычный JSON рядом с XML,
    и удалять по нему что-то за пределами своей же папки нельзя. Нет списка (сборки
    без LUT) — пусто: вести себя как раньше.
    """
    if not xml_path:
        return []
    base = os.path.normcase(os.path.abspath(os.path.join(xml_dir, lutbake.GRADED_DIR)))
    out: list[str] = []
    for p in lutbake.graded_paths(xml_path):
        full = os.path.abspath(p)
        if os.path.normcase(os.path.dirname(full)) != base:
            continue                    # чужой путь в сайдкаре — не наше дело
        if os.path.isfile(full):
            out.append(full)
    return out


def _cut_sources(outdir: str) -> tuple[set[str], set[str]]:
    """По каким исходникам в папке результата УЖЕ есть нарезка: (имена, стемы).

    Три источника, от точного к грубому:
      - `<stem>.project.json` — там лежат пути камер прогона, файл крошечный;
      - сам XML (`<pathurl>`) — если сайдкар потеряли (2 МБ на файл, поэтому
        читаем только когда сайдкара нет);
      - имя самого XML со снятым префиксом очереди («03_C1432.xml» -> «C1432») —
        на случай XML, собранного руками или в другой программе.
    Всё в нижнем регистре: на Windows регистр в именах файлов не значит ничего.
    """
    names: set[str]
    stems: set[str]
    names, stems = set(), set()
    for f in sorted(os.listdir(outdir)):
        if not f.lower().endswith(".xml"):
            continue                     # .xml.bak — копия прошлой сборки, не результат
        full = os.path.join(outdir, f)
        stems.add(_QUEUE_PREFIX.sub("", os.path.splitext(f)[0]).lower())
        cams = _clip_cams(full)
        names.update(_basename(c).lower() for c in cams)
    return names, stems


@bp.route("/api/newtakes", methods=["POST"])
def api_newtakes() -> Response:
    """Какие дубли ещё НЕ нарезаны: файлы, для которых в папке результата нет XML.

    Ради этого и делается: папка камеры копится съёмками, а нарезать надо только
    то, что приехало с последней. Автоподбор камер по звуку без такого отсева
    гоняет корреляцию по ВСЕМ файлам и добавляет в очередь давно готовое.

    Вход: {outdir, files:[имена]} или {outdir, dir} (тогда список берём из папки).
    Выход: {new:[…], done:[…]} — исходный порядок сохраняется.
    Нет папки результата (первый прогон) — новые все, это не ошибка.
    """
    d = request.get_json(silent=True) or {}
    outdir = jstr(d, "outdir").strip().strip('"')
    files = [str(x) for x in (d.get("files") or []) if str(x).strip()]
    if not files:
        dir_ = jstr(d, "dir").strip().strip('"')
        if not os.path.isdir(dir_):
            return jsonify(**umsg_err(ReelsiError(umsg("no_folder", f"Нет папки: {dir_}", path=dir_))))
        files = cams.list_videos(dir_)
    if not os.path.isdir(outdir):
        return jsonify(ok=True, new=files, done=[], no_outdir=True)
    try:
        names, stems = _cut_sources(outdir)
        new: list[str]
        done: list[str]
        new, done = [], []
        for f in files:
            base = _basename(f).lower()
            cut = base in names or os.path.splitext(base)[0] in stems
            (done if cut else new).append(f)
        return jsonify(ok=True, new=new, done=done)
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("newtakes_failed", f"{type(e).__name__}: {e}"))))


@bp.route("/api/files")
def api_files() -> Response:
    d = request.args.get("dir", "").strip().strip('"')
    if not os.path.isdir(d):
        # files=[] рядом с ошибкой: фронт рисует пустой список, а не падает
        return jsonify(files=[], **umsg_err(ReelsiError(umsg("no_folder", "нет папки"))))
    return jsonify(files=cams.list_videos(d), name=os.path.basename(d))


# Ревизия состояния UI и замок его файла. Ревизия — целое, лежит в самом файле
# состояния верхним ключом _rev: переживает перезапуск сервера, в отличие от счётчика
# в памяти. Замок один на чтение-изменение-запись: без него два одновременных POST с
# одним base_rev оба увидели бы старую ревизию и оба прошли бы.
_UI_STATE_REV_KEY = "_rev"
_UI_STATE_LOCK = threading.Lock()


def _ui_state_rev(raw: Any) -> int:
    """Ревизия состояния из прочитанного файла. Файла нет/битый/ключа нет — 0."""
    if not isinstance(raw, dict):
        return 0
    rev = raw.get(_UI_STATE_REV_KEY)
    if isinstance(rev, bool) or not isinstance(rev, int):
        return 0
    return max(0, rev)


@bp.route("/api/ui_state", methods=["GET", "POST"])
def api_ui_state() -> Response:
    """Состояние UI на сервере — ГЛАВНОЕ при загрузке страницы, localStorage лишь
    зеркало браузера. Владелец: «состояние должно быть на сервере, а не только в
    Chrome, который может сохранять неверное» — устаревшая вкладка (вторая вкладка,
    старый профиль браузера, другой браузер) при загрузке перекрывала серверное и
    через пару секунд откатывала работу над клипами.

    GET отдаёт текущую ревизию вместе с состоянием. POST принимает `base_rev` —
    ревизию, от которой правка росла; разошлись — НЕ пишем ничего (ни состояние,
    ни снимки клипов) и отвечаем кодом `stale_state`: фронт останавливает запись из
    этой вкладки. Ревизия — верхний ключ `_rev` в самом файле состояния, чтобы она
    переживала перезапуск сервера; наружу она уезжает отдельным полем, в state её нет.

    Всё чтение-изменение-запись — под ОДНИМ замком: два одновременных POST с одним
    и тем же base_rev иначе прошли бы оба и второй затёр первый.
    """
    if request.method == "GET":
        with _UI_STATE_LOCK:
            try:
                if os.path.isfile(UI_STATE_PATH):
                    with open(UI_STATE_PATH, encoding="utf-8") as f:
                        raw = json.load(f)
                    if isinstance(raw, dict):
                        rev = _ui_state_rev(raw)
                        raw = dict(raw)
                        raw.pop(_UI_STATE_REV_KEY, None)
                        return jsonify(ok=True, state=raw, rev=rev)
                    return jsonify(ok=True, state=raw, rev=0)
                return jsonify(ok=True, state=None, rev=0)
            except ReelsiError: raise
            # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
            except Exception as e:
                return jsonify(**umsg_err(ReelsiError(umsg("ui_state_load_failed", f"{type(e).__name__}: {e}"))))

    d = request.get_json(silent=True) or {}
    # тело без JSON давало d.get("state") is None, и зеркало перезаписывалось
    # значением null — состояние пользователя пропадало молча
    if not isinstance(d, dict) or d.get("state") is None:
        return jsonify(**umsg_err(ReelsiError(umsg("ui_state_empty",
            "пустое или повреждённое тело запроса — состояние не перезаписано"))))
    state = d.get("state")
    with _UI_STATE_LOCK:
        try:
            # Запрос без base_rev (старый клиент) — принимается как раньше: совместимость
            # важнее строгости, иначе обновлённый сервер отказывал бы старой странице.
            base_rev = d.get("base_rev")
            rev = _ui_state_rev(json_load_soft(UI_STATE_PATH))
            if isinstance(base_rev, int) and not isinstance(base_rev, bool) and base_rev != rev:
                return jsonify(**umsg_err(ReelsiError(umsg("stale_state",
                    "Состояние изменено в другой вкладке или браузере — эта вкладка устарела"))),
                    rev=rev, stale=True)
            next_rev = rev + 1
            # Общий tmp на два одновременных запроса (два таба) перемешивал половины:
            # каждый open(tmp,"w") усекал файл другого. mkstemp — свой tmp на запись.
            payload: Any = state
            if isinstance(state, dict):
                payload = dict(state)
                payload[_UI_STATE_REV_KEY] = next_rev
            # Битое состояние (json_load_soft выше дал ревизию 0) откладываем, а не затираем:
            # в нём то, что пользователь сделал в интерфейсе, и новое состояние его не вернёт.
            bad = quarantine_unreadable(UI_STATE_PATH, valid=lambda d: isinstance(d, dict))
            if bad:
                log.warning("состояние интерфейса не прочитано — отложено в %s", bad)
            atomic_json_dump(UI_STATE_PATH, payload)
            if isinstance(state, dict):
                try:
                    clipstore.save_clips(state)
                except Exception as e:
                    log.warning("Не удалось сохранить снимки клипов clipstore: %s", e)
            return jsonify(ok=True, rev=next_rev)
        except ReelsiError: raise
        # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
        except Exception as e:
            return jsonify(**umsg_err(ReelsiError(umsg("ui_state_save_failed", f"{type(e).__name__}: {e}"))))


def _native_pick(dialog_call: str) -> str:
    """Run a Tk dialog in a subprocess (never touches the Flask thread) and return
    the chosen path. The app is local, so the dialog opens on the user's screen."""
    code = (
        "import sys, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "r=tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
        f"p={dialog_call}\n"
        "sys.stdout.buffer.write((p or '').encode('utf-8'))\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=300)
    return r.stdout.decode("utf-8").strip()


@bp.route("/api/pickmedia")
def api_pickmedia() -> Response:
    try:
        return jsonify(path=_native_pick(
            "filedialog.askopenfilename(title='Выбери фото/видео', "
            # webp/avif показываем: их полно в «Скаченном». After Effects их не читает,
            # поэтому на сборке они молча перекодируются в PNG (insertlib.to_ae_image)
            "filetypes=[('Медиа','*.png *.jpg *.jpeg *.webp *.avif *.gif "
            "*.mp4 *.mov *.m4v *.webm'),('Все файлы','*.*')])"))
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("pickmedia_failed", str(e)))))


@bp.route("/api/pickcube")
def api_pickcube() -> Response:
    """Выбор таблицы LUT (.cube) для камеры спикера. Фильтр — только .cube:
    таблицу кладут рядом с исходниками, и в общей папке её иначе не найти."""
    try:
        return jsonify(path=_native_pick(
            "filedialog.askopenfilename(title='Выбери LUT', "
            "filetypes=[('Таблица LUT','*.cube'),('Все файлы','*.*')])"))
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("pickcube_failed", str(e)))))


@bp.route("/api/fonts")
def api_fonts() -> Response:
    """Установленные шрифты (PostScript-имя + семья) для автоподстановки в стиле."""
    try:
        from core import fonts
        return jsonify(ok=True, fonts=fonts.list_fonts())
    except ReelsiError: raise
    except Exception as e:
        return jsonify(ok=True, fonts=[], note=str(e))   # деградируем до свободного ввода


@bp.route("/api/fontfile/<path:ps_name>")
def api_fontfile(ps_name: str) -> Response | tuple[Response, int]:
    """Отдать файл шрифта по PostScript-имени из таблицы шрифтов.

    Только чтение, только файлы из list_fonts() — прямой путь из запроса не
    принимается (защита от чтения произвольных файлов).
    """
    try:
        from core import fonts
        rec = next((r for r in fonts.list_fonts() if r.get("ps") == ps_name), None)
        if not rec or not rec.get("file"):
            return jsonify(ok=False, error="font_not_found"), 404
        file_path = rec["file"]
        if _never_serve(file_path):
            return jsonify(ok=False, error="forbidden"), 403
        if not os.path.isfile(file_path):
            return jsonify(ok=False, error="file_not_found"), 404

        ext = os.path.splitext(file_path)[1].lower()
        mime = {
            ".ttf": "font/ttf",
            ".otf": "font/otf",
            ".woff": "font/woff",
            ".woff2": "font/woff2",
            ".ttc": "font/collection",
        }.get(ext, "application/octet-stream")

        return send_file(file_path, mimetype=mime, conditional=True)
    except ReelsiError: raise
    # ошибка уходит в ответ (500 с текстом) и видна пользователю
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500



@bp.route("/api/pickfiles")
def api_pickfiles() -> Response:
    """Multi-select XML files (returns a list of paths)."""
    try:
        raw = _native_pick("'|'.join(filedialog.askopenfilenames(title='Выбери XML', "
                           "filetypes=[('XML','*.xml'),('Все файлы','*.*')]))")
        return jsonify(paths=[p for p in raw.split("|") if p.strip()])
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("pickfiles_failed", str(e)))))


@bp.route("/api/pickone")
def api_pickone() -> Response:
    """Один файл любого типа (для видео-перехода/звука/попа в кастом-стиле)."""
    try:
        p = _native_pick("filedialog.askopenfilename(title='Выбери файл')")
        return jsonify(path=p)
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("pickone_failed", str(e)))))


@bp.route("/api/pickaudio")
def api_pickaudio() -> Response:
    try:
        return jsonify(path=_native_pick(
            "filedialog.askopenfilename(title='Выбери аудио', "
            "filetypes=[('Аудио','*.m4a *.mp3 *.wav *.aac *.opus *.flac *.ogg'),('Все файлы','*.*')])"))
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("pickaudio_failed", str(e)))))


@bp.route("/api/pickdir")
def api_pickdir() -> Response:
    try:
        return jsonify(path=_native_pick("filedialog.askdirectory(title='Выбери папку')"))
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("pickdir_failed", str(e)))))


# Allowlist расширений для /api/media: видео, картинки, звук.
# Фронт использует /api/media для стриминга видео (в т.ч. прокси pv_*.mp4),
# показа картинок-вставок и воспроизведения музыки/SFX.
ALLOWED_MEDIA_EXTS = {
    # Видео (mpg/mpeg — проект считает их видео, см. core/verify_jsx.py VIDEO_EXT)
    "mp4", "mov", "m4v", "mkv", "webm", "avi", "mxf", "mts", "m2ts", "mpg", "mpeg",
    # Картинки
    "png", "jpg", "jpeg", "gif", "webp", "avif", "bmp", "tif", "tiff", "heic",
    # Звук
    "wav", "mp3", "m4a", "aac", "flac", "ogg", "opus", "aif", "aiff",
}

# Allowlist /api/waveform: только звук и видео — то, откуда волна
# вообще берётся. Картинки из списка выше исключены нарочно: волны из них не
# выйдет, а кэш роут пишет РЯДОМ С ЦЕЛЬЮ (<путь>.peaks<pps>.json) — по просьбе
# страницы он создавал файл рядом с любым файлом на диске.
ALLOWED_WAVE_EXTS = {
    # Видео
    "mp4", "mov", "m4v", "mkv", "webm", "avi", "mxf", "mts", "m2ts", "mpg", "mpeg",
    # Звук
    "wav", "mp3", "m4a", "aac", "flac", "ogg", "opus", "aif", "aiff",
}


# Браузер держит не больше 6 соединений на хост, а <video>/<audio> просят
# `Range: bytes=0-`, дочитывают до заполнения буфера и замолкают, НЕ закрывая
# соединение. Превью открывает камеры, их дублёры, музыку, SFX и видеовставки —
# шесть таких элементов съедали все соединения, и обычный fetch (/api/style_schema)
# ждал 5.3 с вместо 0.3 с: «сервер встаёт при открытии превью».
# Поэтому открытый (или заведомо длинный) диапазон режем до MEDIA_CHUNK: браузер
# получает конец диапазона, дочитывает остаток сам и отпускает соединение.
MEDIA_CHUNK = 4 * 1024 * 1024

# Range на ОДИН диапазон: `bytes=S-` или `bytes=S-E`. Пробелы и регистр по RFC
# не значимы. Суффиксный (`bytes=-N`), список диапазонов и мусор сюда не попадают.
_RANGE_ONE_RE = re.compile(r"^\s*bytes\s*=\s*(\d+)\s*-\s*(\d*)\s*$", re.IGNORECASE)


def _narrow_media_range(header: str | None, size: int) -> str | None:
    """Сузить открытый/слишком длинный Range до MEDIA_CHUNK байт.

    Возвращает новый заголовок Range либо None — «трогать нечего»: суффиксный
    диапазон, несколько диапазонов, битый заголовок, файл не больше куска,
    заявленный диапазон и так короче куска, начало за концом файла (там 416
    отдаёт сам werkzeug, как и раньше)."""
    m = _RANGE_ONE_RE.match(header or "")
    if not m:
        return None
    if not size or size <= MEDIA_CHUNK:
        return None
    start = int(m.group(1))
    if start >= size:
        return None
    end_raw = m.group(2)
    if end_raw and int(end_raw) - start + 1 <= MEDIA_CHUNK:
        return None
    return f"bytes={start}-{min(start + MEDIA_CHUNK, size) - 1}"


def _media_path_ok(path: str, exts: set[str]) -> bool:
    """Годится ли путь к отдаче: расширение (и у присланного пути, и у realpath) +
    денилист секретов (`_never_serve`).

    Один набор проверок на все места, где путь к файлу формируется внутри роута:
    иначе копия проверок рядом с подменой рано или поздно
    разъедется с основной.
    """
    if os.path.splitext(path)[1].lower().lstrip(".") not in exts:
        return False
    try:
        real_ext = os.path.splitext(os.path.realpath(path))[1].lower().lstrip(".")
    except ReelsiError: raise
    # realpath не получился: расширение не подтвердить, отказываем (False), а не пропускаем
    except Exception:
        real_ext = ""
    if real_ext not in exts:
        return False
    return not _never_serve(path)


@bp.route("/api/media")
def api_media() -> Response | tuple[str, int]:
    """Serve a local media file with HTTP Range support so the browser <video> in
    the AI-cut preview can seek/stream. Local app — only serves existing files."""
    path = (request.args.get("path") or "").strip().strip('"')
    if not path:
        return ("not found", 404)
    # Порядок проверок — расширение, секрет, существование.
    # Раньше `isfile` стоял ПЕРВЫМ и отвечал 404/403 в зависимости от того, есть ли
    # файл на диске: посторонний клиент узнавал про существование любого файла, а
    # `_never_serve` для СВОИХ имён (`ai_config.json` без расширения из allowlist)
    # был недостижим — до него просто не доходили.
    # Расширение должно быть допустимым и у присланного пути, и у realpath:
    # иначе симлинк clip.mp4 -> notes.txt позволяет читать немедийные файлы.
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if not _media_path_ok(path, ALLOWED_MEDIA_EXTS):
        return ("forbidden", 403)
    # «без фона»: предпросмотр фото-вставки просит nobg=1 — отдаём тот же
    # кэш, что уедет в сборку (insertlib.nobg_path), а не исходник с фоном. Только картинки:
    # видео не трогаем. Фон снять не удалось — nobg_path вернёт исходный путь.
    if (request.args.get("nobg") or "").strip() not in ("", "0"):
        from core.insertlib import IMG_EXT, nobg_path
        if ("." + ext) in IMG_EXT:
            try:
                path = nobg_path(path)
            except ReelsiError: raise
            except Exception:
                pass                                     # нет rembg/модели — отдаём исходник
    # Подмена nobg идёт ПОСЛЕ проверок, а путь берётся не из запроса, а из кэша рядом
    # с исходником, — поэтому итоговый путь проходит ТЕ ЖЕ проверки ещё раз (задание
    # MZ, п. 4): до этой правки расширение, realpath и `_never_serve` относились только
    # к присланному пути, и вернувшаяся из nobg_path подмена отдавалась без проверок.
    if not _media_path_ok(path, ALLOWED_MEDIA_EXTS):
        return ("forbidden", 403)
    if not os.path.isfile(path):
        return ("not found", 404)
    if request.args.get("dl"):
        return send_file(path, as_attachment=True, download_name=os.path.basename(path))
    # Сужение — только для отдачи на месте и ПОСЛЕ проверок безопасности (расширение,
    # realpath, _never_serve): подменяем заголовок в environ, чтобы 206 / Content-Range /
    # Content-Length посчитал сам werkzeug. dl=1 отдаёт файл целиком, как раньше.
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0                    # файла уже нет — сужать нечего
    narrowed = _narrow_media_range(request.environ.get("HTTP_RANGE"), size)
    if narrowed:
        request.environ["HTTP_RANGE"] = narrowed
    return send_file(path, conditional=True)


# Allowlist расширений для /api/lut: только таблицы .cube. В ALLOWED_MEDIA_EXTS
# его нет нарочно — .cube не медиа, а данные для шейдера превью (и для прожига в
# видео на сборке), и мешать его с видео/картинками в одном списке незачем.
ALLOWED_LUT_EXTS = {"cube"}


@bp.route("/api/lut")
def api_lut() -> Response | tuple[str, int]:
    """Таблица LUT камеры (.cube) для превью: браузер накладывает её шейдером.

    Защита и ПОРЯДОК проверок — как у /api/media: расширение (и у присланного
    пути, и у realpath), денилист секретов (`_media_path_ok`), существование.
    Раньше `isfile` стоял бы первым, и посторонний клиент узнавал бы про
    существование любого файла на диске по коду ответа.
    """
    path = (request.args.get("path") or "").strip().strip('"')
    if not _media_path_ok(path, ALLOWED_LUT_EXTS):
        return ("forbidden", 403)
    if not os.path.isfile(path):
        return ("not found", 404)
    return jsonify(ok=True, **load_cube(path))


@bp.route("/api/music_random", methods=["POST"])
def api_music_random() -> Response:
    """Случайный аудиофайл из папки музыки — ТОТ ЖЕ выбор, что на сборке
    (ytmusic.random_track в xml2ae/build.py). Превью так слушает ползунок «Музыка»
    в режиме «случайно»; сборка выбирает трек тем же сидом (путь XML), поэтому
    превью и .jsx играют один файл.

    `exclude` — что выбирать нельзя (кнопка «Другой трек» у клипа): без него
    детерминированный выбор вернул бы тот же трек, и кнопка выглядела бы сломанной.
    """
    d = request.get_json(silent=True) or {}
    dir_ = jstr(d, "dir")
    seed = d.get("seed")
    exclude = d.get("exclude")
    try:
        from core import ytmusic
        return jsonify(path=ytmusic.random_track(dir_, seed=seed, exclude=exclude) or "")
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(path="", **umsg_err(ReelsiError(umsg("music_random_failed", f"{type(e).__name__}: {e}"))))


@bp.route("/api/music_fetch", methods=["POST"])
def api_music_fetch() -> Response:
    """Скачать трек по ссылке YouTube в папку музыки и вернуть путь к файлу.

    Кнопка «Скачать» у поля ссылки: до неё ссылка скачивалась ТОЛЬКО на сборке, и
    проверить, что по ней вообще что-то есть, было нечем. Скачанный файл ложится в ту
    же папку, из которой берёт треки режим «случайно», и сразу может быть выбран им.

    Папка по умолчанию — `music` рядом с репозиторием (`DEFAULT_BASE`), ровно та же,
    что подставляется полю «Папка для музыки» при первом запуске: второй копии этого
    правила на сервере не заводится.
    """
    d = request.get_json(silent=True) or {}
    url = jstr(d, "url").strip().strip('"')
    dir_ = jstr(d, "dir").strip().strip('"') or os.path.join(DEFAULT_BASE, "music")
    if not url:
        return jsonify(**umsg_err(ReelsiError(umsg("music_url_empty", "Не задана ссылка на трек"))))
    try:
        from core import ytmusic

        def _emit(line: str = "", /, **vars: Any) -> None:
            # Строки yt-dlp приходят с подстановками ({name}/{dir}) и в формате строки
            # лога: в файловый лог кладём готовый текст, а не формат и kwargs — logging
            # на посторонние kwargs ругается.
            try:
                log.info(str(line).format(**vars) if vars else str(line))
            except (KeyError, IndexError, ValueError):
                log.info("%s %s", line, vars)

        return jsonify(ok=True, path=ytmusic.resolve(url, dir_, emit=_emit) or "")
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("music_fetch_failed", f"Не скачалось: {e}", err=str(e)))))


# Кэш пиков волны живёт в СЛУЖЕБНОЙ папке, а не рядом с медиа. Раньше писался
# `<файл>.peaks<pps>.json` в папку камеры: мусор в исходниках владельца, и файл
# оставался после удаления клипа. И ключа версии не было: изменил исходник —
# волна рисовалась по старым пикам (прокси при этом перестраивался по mtime/size).
# Теперь ключ — та же версия исходника, что у прокси (draftrender.src_file_version).
PEAKS_CACHE_MAX_AGE_S = 60 * 86400   # записи старше 60 дней уходят при записи новой
_PEAKS_NAME_RE = re.compile(r"peaks_[0-9a-f]{16}\.json")


def _peaks_dir() -> str:
    """Папка кэша пиков. Читается на каждый вызов: тестовый профиль переключает её
    переменной REELSI_PEAKS_CACHE, как и другие файлы состояния."""
    return env("PEAKS_CACHE") or repo_paths.root("_peaks")


def peaks_cache_path(path: str, pps: int) -> str:
    """Файл кэша пиков для исходника `path` при данном `pps`.

    Ключ — версия исходника + pps: изменился файл → другой ключ → пики пересчитаются,
    разные pps живут раздельно."""
    h = hashlib.sha1(f"{src_file_version(path)}|pps{pps}".encode("utf-8")).hexdigest()[:16]
    return os.path.join(_peaks_dir(), f"peaks_{h}.json")


def _drop_legacy_peaks(path: str) -> None:
    """Удаляет старые кэши `<имя>.peaks<pps>.json`, которые раньше лежали рядом с
    исходником. Шаблон — точно этот и только для этого имени: соседние файлы не трогаем."""
    d, name = os.path.split(os.path.abspath(path))
    pat = re.compile(re.escape(name) + r"\.peaks\d+\.json")
    try:
        with os.scandir(d) as it:
            for e in it:
                if pat.fullmatch(e.name) and e.is_file(follow_symlinks=False):
                    try:
                        os.remove(e.path)
                    except OSError:
                        pass          # не удалился — не беда, кэш он и есть кэш
    except OSError:
        pass                          # папку не прочли — старый кэш просто остаётся


def _prune_peaks_cache(d: str) -> None:
    """Записи кэша старше PEAKS_CACHE_MAX_AGE_S удаляются при записи новой.
    Без отдельного потока: уборка идёт на записи, редко и дёшево."""
    cutoff = time.time() - PEAKS_CACHE_MAX_AGE_S
    try:
        with os.scandir(d) as it:
            for e in it:
                if not _PEAKS_NAME_RE.fullmatch(e.name) or not e.is_file(follow_symlinks=False):
                    continue
                try:
                    if e.stat(follow_symlinks=False).st_mtime < cutoff:
                        os.remove(e.path)
                except OSError:
                    pass                  # запись не удалилась (занята) — уберём при следующей записи
    except OSError:
        pass                              # папку кэша не прочли — уборка необязательна, кэш остаётся


@bp.route("/api/waveform")
def api_waveform() -> Response | tuple[str, int]:
    """Пики амплитуды исходника (для рисования волны на блоках). Кэш в служебной папке
    (`peaks_cache_path`), по версии файла: изменился исходник — пики пересчитаются."""
    path = (request.args.get("path") or "").strip().strip('"')
    try:
        pps = int(request.args.get("pps") or 80)
    except (TypeError, ValueError):
        pps = 80                     # ?pps=abc роняло роут в HTML-500
    pps = max(10, min(1000, pps))    # ограничение [10, 1000] от раздувания кэша
    # Те же проверки, что у /api/media. Это был единственный файловый
    # маршрут без них, а он не только читает файл, но и пишет кэш РЯДОМ с ним —
    # то есть по просьбе страницы создавал файл рядом с любым файлом на диске.
    # Расширение должно быть допустимым и у присланного пути, и у realpath: иначе
    # симлинк clip.wav -> notes.txt обходит allowlist.
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if ext not in ALLOWED_WAVE_EXTS:
        return ("forbidden", 403)
    try:
        real_ext = os.path.splitext(os.path.realpath(path))[1].lower().lstrip(".")
    except ReelsiError: raise
    # realpath не получился: расширение не подтвердить, отвечаем 403, а не отдаём файл
    except Exception:
        real_ext = ""
    if real_ext not in ALLOWED_WAVE_EXTS:
        return ("forbidden", 403)
    if _never_serve(path):
        return ("forbidden", 403)
    if not os.path.isfile(path):
        return jsonify(**umsg_err(ReelsiError(umsg("no_file", "нет файла"))))
    _drop_legacy_peaks(path)          # старый кэш рядом с файлом — убираем, он больше не читается
    cache = peaks_cache_path(path, pps)
    if os.path.isfile(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                return jsonify(json.load(f))
        except ReelsiError: raise
        except Exception:
            pass  # кэш пиков битый — пересчитаем ниже
    try:
        import numpy as np, librosa
        y, sr = librosa.load(path, sr=16000, mono=True)
        step = max(1, cast(int, sr // pps))
        peaks = [round(float(np.abs(y[i:i+step]).max()), 3) for i in range(0, len(y), step)]
        res = {"ok": True, "dur": round(len(y)/sr, 3), "pps": pps, "peaks": peaks}
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            atomic_json_dump(cache, res)
            _prune_peaks_cache(os.path.dirname(cache))
        except ReelsiError: raise
        except Exception:
            pass  # кэш пиков не записался — в следующий раз просто пересчитаем
        return jsonify(res)
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("waveform_failed", f"{type(e).__name__}: {e}"))))


def _rp(p: str) -> str:
    """Путь для сравнения: realpath в нижнем регистре (на Windows регистр и разделители не значат)."""
    return os.path.realpath(p).lower()


def _flag(d: dict[str, Any], key: str) -> bool:
    """Булев флаг из тела запроса: true / "true" / "1" — да, всё прочее (и отсутствие) — нет."""
    v = d.get(key)
    return v is True or str(v).lower() in ("true", "1")


def _reel_sidecars(src: str) -> list[str]:
    """Соседи рилса-исходника: `<стем>.reframe.json` и `.<стем>.crop.txt` (пишет
    core/podcast_reframe.convert_segment рядом с mp4).

    Рилс нарезки — это камера клипа. Если унести только mp4, в папке остаются план рамки и
    sendcmd-файл без рилса (баг 2026-10-12): вернуть рилс из корзины можно, а рамка уже
    не привязана к нему. Берём только существующие файлы.
    """
    folder, name = os.path.split(src)
    stem = os.path.splitext(name)[0]
    cands = [os.path.join(folder, stem + ".reframe.json"),
             os.path.join(folder, "." + stem + ".crop.txt")]
    return [p for p in cands if os.path.isfile(p)]


def _clip_sharers(xml_dir: str, cam_rp: str, exclude_rp: set[str]) -> list[str]:
    """Имена (stem) ДРУГИХ клипов Reelsi из папки XML, которые ссылаются на тот же файл камеры.

    Клипы из пачки удаления (exclude_rp) не считаются: их исходник уйдёт вместе с ними.
    Из-за этого исходник, общий с соседним клипом, в корзину не уносим.
    """
    names: list[str] = []
    try:
        entries = sorted(os.listdir(xml_dir))
    except OSError:
        return names  # папку не прочли — общих клипов не видно, но и переносить тогда не из-за чего
    for fname in entries:
        if not fname.lower().endswith(".xml"):
            continue
        p = os.path.join(xml_dir, fname)
        if not os.path.isfile(p) or _rp(p) in exclude_rp:
            continue
        if not is_reelsi_target(p, "cut"):
            continue
        if any(c and _rp(str(c).strip().strip('"')) == cam_rp for c in _clip_cams(p)):
            names.append(os.path.splitext(fname)[0])
    return names


@bp.route("/api/clip_delete", methods=["POST"])
def api_clip_delete() -> Response:
    """Удалить нарезку клипа в корзину: XML и все его сайдкары.

    Исходные камеры по умолчанию не трогаем. sources: true — уносим и их, кроме тех, что нужны
    другим клипам папки (в ответе sources[].shared_with, в skipped — причина). batch — все XML,
    которые удаляются этой пачкой (по умолчанию только xml): их исходники не считаются общими.
    dry: true (по умолчанию) — только список, без переноса.
    """
    d = request.get_json(silent=True) or {}
    xml = jstr(d, "xml").strip().strip('"')
    if not xml:
        return jsonify(**umsg_err(ReelsiError(umsg("no_xml", "не указан путь к XML"))))

    xml_dir = os.path.dirname(os.path.abspath(xml))
    xml_name = _basename(xml)
    stem = os.path.splitext(xml_name)[0]
    if not stem or not xml_dir:
        return jsonify(**umsg_err(ReelsiError(umsg("bad_xml_path", f"Некорректный путь к XML: {xml}", path=xml))))
    if not os.path.isdir(xml_dir):
        return jsonify(**umsg_err(ReelsiError(umsg("no_folder", f"Нет папки: {xml_dir}", path=xml_dir))))

    # Цель обязана быть нарезкой Reelsi. До этой проверки тело
    # {"xml": ".../Documents/notes.txt"} уносило из папки все notes.* — роут не
    # смотрел ни на расширение, ни на существование файла, ни на признаки нарезки.
    # Отбиваем и сухой прогон: список «что было бы удалено» по чужому пути и сам
    # по себе врёт про намерение и уходит в интерфейс как готовый ответ.
    if not is_reelsi_target(xml, "cut"):
        return jsonify(**umsg_err(ReelsiError(umsg("not_a_cut",
            f"Это не нарезка Reelsi: {xml}", path=xml))))

    jsxdir = jstr(d, "jsxdir").strip().strip('"')
    # dry по умолчанию True: удаление — ТОЛЬКО при явном dry: false.
    # Раньше отсутствие параметра означало «удалить», и вызов без dry (старый клиент,
    # чужой скрипт, опечатка в теле) молча сносил файлы нарезки. Интерфейс передаёт dry
    # явно в обоих вызовах (static/app/40-queue.js: {dry:true} — сухой прогон и список,
    # {dry:false} — удаление), поэтому поведение UI не меняется.
    dry = not (d.get("dry") is False or str(d.get("dry")).lower() in ("false", "0"))

    # Читаем project.json или сам XML, чтобы узнать исходные камеры
    xml_path = os.path.join(xml_dir, xml_name)
    cams = _clip_cams(xml_path)
    cam_basenames = set()
    cam_realpaths = set()
    for c in cams:
        if c and str(c).strip():
            c_str = str(c).strip().strip('"')
            cam_basenames.add(_basename(c_str).lower())
            try:
                cam_realpaths.add(os.path.realpath(c_str).lower())
            except ReelsiError: raise
            except Exception:
                pass  # realpath не разрешился — базовое имя камеры уже в наборе защищённых

    # Исходники камер клипа: только те, что есть на диске, без дублей. shared_with — кто ещё
    # на них ссылается (клипы папки вне пачки удаления). Список отдаётся в ответе всегда,
    # а переносится только при sources: true и пустом shared_with.
    sources_on = _flag(d, "sources")
    batch_rp = {_rp(xml_path)}
    batch_in = d.get("batch")
    if isinstance(batch_in, list):
        for x in batch_in:
            if isinstance(x, str) and x.strip():
                batch_rp.add(_rp(x.strip().strip('"')))
    src_items: list[dict[str, Any]] = []
    seen_src: set[str] = set()
    for c in cams:
        c_str = str(c).strip().strip('"') if c and str(c).strip() else ""
        if not c_str or not os.path.isfile(c_str):
            continue
        rp = _rp(c_str)
        if rp in seen_src:
            continue
        seen_src.add(rp)
        try:
            sz = os.path.getsize(c_str)
        except OSError:
            sz = 0  # камеру видно, а размер не прочитали — в объём не попадёт
        src_items.append({"path": c_str, "size": sz,
                          "shared_with": _clip_sharers(xml_dir, rp, batch_rp)})
    src_rps = {_rp(s["path"]) for s in src_items}

    prefix = stem.lower() + "."
    files_to_delete: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    seen_paths: set[str] = set()

    # 1. Сканируем папку XML (только файлы первого уровня, без рекурсии)
    try:
        entries = sorted(os.listdir(xml_dir))
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("list_dir_failed", f"Не удалось прочитать папку: {e}", err=str(e)))))

    for fname in entries:
        if not fname.lower().startswith(prefix):
            continue
        fpath = os.path.join(xml_dir, fname)
        rp = os.path.realpath(fpath).lower()
        base = _basename(fname).lower()

        if os.path.isdir(fpath):
            skipped.append({"path": fpath, "why": "каталог"})
            continue
        if not os.path.isfile(fpath):
            continue
        if _never_serve(fpath):
            skipped.append({"path": fpath, "why": "защищённый системный файл"})
            continue
        if base in cam_basenames or rp in cam_realpaths:
            if sources_on and rp in src_rps:
                continue  # исходник камеры: решает блок sources ниже (унести или оставить с причиной)
            skipped.append({"path": fpath, "why": "исходник камеры"})
            continue

        seen_paths.add(rp)
        try:
            sz = os.path.getsize(fpath)
        except OSError:
            sz = 0
        files_to_delete.append({"path": fpath, "size": sz})

    # 2. Проверяем <stem>.jsx в jsxdir, если папка задана и отличается
    if jsxdir and os.path.isdir(jsxdir):
        try:
            same_dir = os.path.realpath(jsxdir).lower() == os.path.realpath(xml_dir).lower()
        except ReelsiError: raise
        # realpath не получился: считаем папки разными; дубль, если папка та же, отсекает seen_paths ниже
        except Exception:
            same_dir = False
        if not same_dir:
            jsx_file = os.path.join(jsxdir, stem + ".jsx")
            if os.path.exists(jsx_file):
                rp = os.path.realpath(jsx_file).lower()
                base = _basename(jsx_file).lower()
                if rp not in seen_paths:
                    if os.path.isdir(jsx_file):
                        skipped.append({"path": jsx_file, "why": "каталог"})
                    elif not os.path.isfile(jsx_file):
                        pass
                    elif _never_serve(jsx_file):
                        skipped.append({"path": jsx_file, "why": "защищённый системный файл"})
                    elif base in cam_basenames or rp in cam_realpaths:
                        skipped.append({"path": jsx_file, "why": "исходник камеры"})
                    else:
                        seen_paths.add(rp)
                        try:
                            sz = os.path.getsize(jsx_file)
                        except OSError:
                            sz = 0
                        files_to_delete.append({"path": jsx_file, "size": sz})

    # 3. Прожжённые LUT файлы клипа (core/lutbake): папка `_graded` — подпапка, и
    # обход по префиксу стема выше их не видит. Список — `<стем>.graded.json` рядом
    # с XML. В сухом прогоне они тоже показываются: «что уйдёт» — вопрос, на который
    # человек смотрит глазами до удаления.
    for fpath in _graded_files(xml_path, xml_dir):
        rp = os.path.realpath(fpath).lower()
        if rp in seen_paths:
            continue
        seen_paths.add(rp)
        try:
            sz = os.path.getsize(fpath)
        except OSError:
            sz = 0
        files_to_delete.append({"path": fpath, "size": sz})

    # Исходники, которые уйдут с клипом: sources: true и их никто больше не держит
    source_files: list[dict[str, Any]] = []
    if sources_on:
        for s in src_items:
            if s["shared_with"]:
                skipped.append({"path": s["path"],
                                "why": "нужен ещё клипам: " + ", ".join(s["shared_with"])})
            else:
                source_files.append({"path": s["path"], "size": s["size"]})
                # Соседи уходят с исходником, только если уходит он сам: общий исходник
                # остаётся, и его рамка остаётся с ним. Общий путь — один раз (два исходника
                # одного стема в одной папке дали бы одного соседа дважды).
                for side in _reel_sidecars(s["path"]):
                    rp = _rp(side)
                    if rp in seen_paths:
                        continue
                    seen_paths.add(rp)
                    try:
                        sz = os.path.getsize(side)
                    except OSError:
                        sz = 0  # увидели, а размер не прочли — в объём не попадёт
                    source_files.append({"path": side, "size": sz})
    if dry:
        files_to_delete = files_to_delete + source_files  # сухой прогон: показываем, что уйдёт
    total_bytes = sum(f["size"] for f in files_to_delete)
    trash_id = ""

    if not dry:
        paths_to_move = [f["path"] for f in files_to_delete]
        src_paths = [f["path"] for f in source_files]
        try:
            trash_id, moved, failed = clipstore.move_to_trash(xml_path, paths_to_move, sources=src_paths)
            moved_set = {os.path.realpath(p).lower() for p in moved}
            # deleted — только фактически перенесённое: занятый файл остался на диске,
            # в «удалённые» он не попадает, а уходит в skipped с причиной от clipstore.
            deleted = [f for f in files_to_delete + source_files
                       if os.path.realpath(f["path"]).lower() in moved_set]
            for rec in failed:
                skipped.append({"path": rec["path"], "why": f"не перенесён: {rec['why']}"})
            files_to_delete = deleted
            total_bytes = sum(f["size"] for f in files_to_delete)
        # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
        except Exception as e:
            return jsonify(**umsg_err(ReelsiError(umsg("trash_move_failed", f"Ошибка переноса в корзину: {e}", err=str(e)))))
        try:
            # Пустая `_graded` после уборки не нужна; непустая (файлы других нарезок)
            # остаётся — os.rmdir на ней и падает, а падать тут не из-за чего.
            os.rmdir(os.path.join(xml_dir, lutbake.GRADED_DIR))
        except OSError:
            pass  # папки нет или она не опустела — оставляем как есть

    seen_cams = set()
    cam_names = []
    for c in cams:
        if c and str(c).strip():
            b = _basename(c)
            if b.lower() not in seen_cams:
                seen_cams.add(b.lower())
                cam_names.append(b)
    resp: dict[str, Any] = {
        "ok": True,
        "files": files_to_delete,
        "bytes": total_bytes,
        "skipped": skipped,
        "cams": cam_names,
        "sources": [{"path": s["path"], "size": s["size"], "shared_with": s["shared_with"]}
                    for s in src_items],
    }
    if not dry:
        resp["trash"] = trash_id
    return jsonify(**resp)


def _trash_roots(d: dict[str, Any]) -> list[str]:
    """Папки корзин из тела запроса: `dir`, `podcast_root` и список `dirs` — без дублей.

    Клип корзину держит в папке СВОЕГО XML (`<папка xml>/_reelsi_trash`), поэтому папок
    может быть много: `dirs` — все, куда удаляли. Дубль — тот же каталог по realpath.
    """
    cands = [jstr(d, "dir"), jstr(d, "podcast_root")]
    extra = d.get("dirs")
    if isinstance(extra, list):
        cands += [x for x in extra if isinstance(x, str)]
    out: list[str] = []
    seen: set[str] = set()
    for c in cands:
        p = c.strip().strip('"')
        if not p:
            continue
        key = os.path.normcase(os.path.realpath(p))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


@bp.route("/api/trash_list", methods=["POST"])
def api_trash_list() -> Response:
    """Удалённое: клипы и подкасты всех папок корзин — одним списком.

    Папки: `dir` (результат), `podcast_root` (подкасты) и `dirs` (все папки, куда удаляли).
    У каждой записи `root` — папка, где лежит её `_reelsi_trash` (по ней возвращают запись).
    """
    d = request.get_json(silent=True) or {}
    roots = _trash_roots(d)
    if not roots:
        return jsonify(**umsg_err(ReelsiError(umsg("no_folder", "не указана папка"))))
    # Несуществующая папка (подкасты ещё не заведены) — пропускается: в ней нет записей,
    # и клипы из второй папки это не должно ронять.
    try:
        items = clipstore.list_trash_many(roots)
        return jsonify(ok=True, items=items)
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("trash_list_failed", f"Не удалось получить список корзины: {e}", err=str(e)))))


@bp.route("/api/trash_restore", methods=["POST"])
def api_trash_restore() -> Response:
    """Вернуть запись корзины (клип или подкаст) на старые места.

    root — папка, где лежит `_reelsi_trash` записи (старое поле dir тоже принимаем).
    """
    d = request.get_json(silent=True) or {}
    dir_ = (jstr(d, "root") or jstr(d, "dir")).strip().strip('"')
    id_ = jstr(d, "id").strip().strip('"')
    if not dir_:
        return jsonify(**umsg_err(ReelsiError(umsg("no_folder", "не указана папка"))))
    if not id_:
        return jsonify(**umsg_err(ReelsiError(umsg("bad_trash_id", "не указан id записи в корзине"))))
    if not os.path.isdir(dir_):
        return jsonify(**umsg_err(ReelsiError(umsg("no_folder", f"Нет папки: {dir_}", path=dir_))))

    try:
        res = clipstore.restore_trash(dir_, id_)
        return jsonify(**res)
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("trash_restore_failed", f"Ошибка восстановления из корзины: {e}", err=str(e)))))


@bp.route("/api/trash_empty", methods=["POST"])
def api_trash_empty() -> Response:
    """Очистить корзину насовсем: все папки корзин (`dir`, `podcast_root`, `dirs`).

    dry: true (по умолчанию) — только сколько записей и байт; false — стереть. Сам стирает
    clipstore.empty_trash, здесь только разбор тела и проверка папок.
    """
    d = request.get_json(silent=True) or {}
    dry = not (d.get("dry") is False or str(d.get("dry")).lower() in ("false", "0"))
    roots = _trash_roots(d)
    if not roots:
        return jsonify(**umsg_err(ReelsiError(umsg("no_folder", "не указана папка"))))
    # несуществующая папка пропускается (см. api_trash_list): очистке там нечего стирать

    try:
        return jsonify(**clipstore.empty_trash(roots, dry=dry))
    except ReelsiError: raise
    # ошибка уходит в ответ (umsg_err) и видна пользователю, журнал не дублируем
    except Exception as e:
        # код из уже переведённых (ERR_del_failed): новый код потребовал бы ключ в static/i18n
        return jsonify(**umsg_err(ReelsiError(umsg("del_failed", f"Ошибка очистки корзины: {e}", err=str(e)))))


