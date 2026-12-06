# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Оркестрация безголового рендера и состояние его задания — без Flask.

Почему отдельным модулем. Раньше всё это лежало в `api/render.py` — HTTP-модуле на
1500 строк: движок рендера оттуда уже вынесли (`core/aerender.py`), а запуск AfterFX
и aerender, сторожа простоя, разбор очереди, мастер-проект и ETA по ходу оставались
рядом с роутами. Ни CLI, ни тесты не могли позвать оркестрацию, не подняв Flask.

Что здесь. Держатель состояния `RenderJob` (словарь состояния той же формы, что
прежний RJOB, замок, текущий процесс, вывод в лог) и вся оркестрация: запуск
процессов со сторожем простоя, разбор их вывода, живой прогресс, «Стоп». Имена —
БЕЗ ведущего подчёркивания: это интерфейс модуля, а не внутренности файла. `job`
передаётся первым аргументом: состояние у джоба одно, а экземпляр его живёт у
владельца (`api/render.py`).

Очередь этапов (`items_init`/`item_set`/`item_done`/`item_fail`) и журнал заданий берутся
из `core/jobstate.py` — то же, чем пользуются нарезка и сборка. Межпроцессного лока задач
нет (SV7b): рендер не ждёт нарезку и наоборот, видеокарту делят аренды сервиса ресурсов.

Разбор тела запроса рендера тоже здесь — `prepare_render_task` (выбор движка, папка
вывода, адрес сервера, заголовок задания): роут принимает запрос и отдаёт ответ, а
«чем рендерить и куда» — знание о рендере, а не о HTTP.

Лог рендера пишется функцией держателя (`job.emit`). В бою её подставляет
`api/render.py` своим `remit`: `core.app_meta.wrap_emit` пропускает колбэк как есть
ТОЛЬКО если его модуль начинается на «api.» — с writer'ом из ядра структурная
запись {"t", "v"} потерялась бы, а по ней фронт переводит строку.
"""
from __future__ import annotations
import copy, math, os, queue, re, shutil, subprocess, threading, uuid
import time as _time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from core.aerender import (AE_FAST_EXIT_SEC, AE_STALL_KILL_SEC, AE_STALL_WARN_SEC, AE_STALLED,
                           AERENDER_MEM_USAGE,
                           DEFAULT_RENDER_SEC, ETA_WINDOW, PHASE_AEP_END,
                           TC_DUR, TC_END, TC_START, aep_call_path,
                           aep_updated_by_run, ae_running, calc_phase_bounds, comp_frames,
                           comp_to_stem, default_render_dir, eta_secs, find_ae,
                           finished_comp_name, get_baseline_phase_durations, jsx_call_path,
                           parse_frame_rate, parse_output_to, parse_progress, parse_timecode,
                           remove_stale_aelog, rendered_ok, save_render_stats)
from core.jobstate import (item_done, item_fail, item_set, items_init, journal_finish,
                           kill_tree, log_entry, pump_stdout, sysexit_text,
                           task_popen_kwargs)
from core import headtrack, model_service
from core.fileio import atomic_text_write
from core.umsg import ReelsiError, umsg
from core.applog import get_logger

# Имя логгера оставлено прежним (reelsi.render): оркестрация переехала, а строки
# файла-лога менять незачем — по ним ищут причину сбоя рендера.
log = get_logger("reelsi.render")


def _no_convert(inserts: Any, emit: Any = None) -> dict[str, Any]:
    """Заглушка перекодировки вставок у держателя без владельца (тесты, CLI).

    В бою её подставляет `api/render.py` (см. `RenderJob.convert_inserts`): без
    перекодировки webp/avif-вставка дойдёт до AE и уронит предполёт."""
    return {}


class RenderJob(dict):
    """Состояние рендера и всё, чем оно управляется: словарь, замок, процесс, лог.

    Словарь — ТОЙ ЖЕ формы, что прежний RJOB: его читают /api/render_status, журнал
    заданий и интерфейс. Наследование от dict выбрано намеренно — владелец состояния
    (`api/render.py`) отдаёт наружу ровно те объекты, что и раньше (RJOB/RLOCK читают
    conftest.py и тесты), а оркестрация получает ОДИН объект, а не три глобальных
    имени, которые надо не забыть передать.

    emit — функция вывода в лог: подставляется владельцем (см. шапку модуля), по
    умолчанию пишет структурную запись сама. on_proc — хук смены текущего процесса:
    им `api/render.py` держит живым модульный `RPROC`, который читает
    `webui._cleanup_on_exit` (webui.py этим заданием не правится). convert_inserts —
    перекодировка вставок перед сборкой .jsx: её место в `api/inserts.py` (она зовёт
    разбор тела запроса из HTTP-слоя), а ядро api не импортирует — значит, функцию
    даёт владелец состояния, как и emit.
    """

    def __init__(self, state: dict[str, Any] | None = None,
                 emit: Callable[..., Any] | None = None,
                 lock: Any = None,
                 on_proc: Callable[[Any], None] | None = None,
                 convert_inserts: Callable[..., Any] | None = None) -> None:
        super().__init__(state or {})
        self.lock = lock if lock is not None else threading.Lock()
        self.proc: Any = None
        self.procs: list[Any] = []
        # Метка задания (`job_scope`) и открытые аренды: «Стоп» снимает их через render_kill.
        self.tag: str = ""
        self.leases: list[Any] = []
        self.on_proc = on_proc
        self.emit = emit if emit is not None else self._log_line
        self.convert_inserts = convert_inserts if convert_inserts is not None else _no_convert

    def _log_line(self, line: str = "", **vars: Any) -> None:
        """Строка в лог рендера (свой лог, не общий JOB) — запись по умолчанию."""
        with self.lock:
            entry = log_entry(line, vars)
            self["log"].append(entry)
            if len(self["log"]) > 2000:
                del self["log"][:len(self["log"]) - 2000]

    def set_proc(self, p: Any) -> None:
        """Запомнить текущий процесс (None — кончился) и сказать об этом наружу."""
        self.proc = p
        if self.on_proc is not None:
            self.on_proc(p)

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, Any]:
        """Копия — ПЛОСКИЙ словарь состояния.

        Замок и процесс копировать нельзя (да и незачем): снимок берут, чтобы вернуть
        СОСТОЯНИЕ джоба между тестами (tests/conftest.py)."""
        return copy.deepcopy(dict(self), memo)


def kill_proc(p: Any) -> None:
    """taskkill /T /F — дерево: aerender сам по себе не всегда держит детей,
    но после убийства не должен остаться ни один процесс рендера.

    Реализация одна на весь пакет — `core.jobstate.kill_tree`. Короткое имя
    `_kill_proc` осталось в `api/render.py` ради `webui._cleanup_on_exit`."""
    kill_tree(p)


def render_kill(job: RenderJob) -> None:
    """«Стоп» из интерфейса (/api/cancel зовёт): флаг джобу, процессы рендера по дереву,
    задание — снять в сервисе моделей, аренды — закрыть.

    Это И текущий процесс (AfterFX или aerender — одиночный путь), И весь список
    `job.procs`: у встроенного рендера без AE детей несколько (node-съёмщик со своим
    Chrome, ffmpeg куска, склейка), и регистрирует их он сам (`_child_registrar`).
    Гасим СВОИ процессы по PID — по имени убивать нельзя: на машине открыт браузер
    человека и может идти чужая сборка.

    Аренды и задание: сервис держит ждущие вызовы джоба по метке (`job.tag`), и без
    `cancel_job` вызов, стоящий в очереди, ждал бы до истечения срока. Ошибка сервиса
    глушится: процессы уже погашены, а аренды закрываются ниже в любом случае.
    """
    with job.lock:
        job["cancel"] = True
        p = job.proc
        procs = list(getattr(job, "procs", []))
        leases = list(getattr(job, "leases", []))
        tag = getattr(job, "tag", "")
    if p and p.poll() is None:
        kill_proc(p)
    for pr in procs:
        if pr and pr.poll() is None:
            kill_proc(pr)
    if tag:
        try:
            model_service.cancel_job(tag)
        except Exception:
            pass  # сервис недоступен — задание сам снимет истечение аренды
    for lease in leases:
        lease.close()

# Общие помощники запуска процессов
# --------------------------------------------------------------------------- #
# Четыре прогона (одиночный aerender, AfterFX -noui, мастер, набор) делают одно и
# то же: запускают процесс с той же трубой, следят за простоем, дочитывают хвост
# вывода и снимают с джоба текущий процесс. ЦИКЛЫ при этом НЕ слиты: у каждого свой
# порядок шагов (мастер сперва читает журнал и считает ETA, набор ждёт очередь с
# timeout=0.5, одиночный спит и потом дочитывает) — общими стали только куски.
def spawn_piped(job: RenderJob, cmd: Sequence[str] | list[str]) -> subprocess.Popen[str] | None:
    """Запустить процесс с объединённым выводом в трубу или вернуть None.

    None — исполняемого файла нет (FileNotFoundError): причина уже в логе, звать
    дальше нечего, вызывающий отдаёт -1. Аргументы Popen одни на все четыре прогона:
    utf-8 с replace (AE печатает в системной кодировке, падать на байтах незачем),
    CREATE_NO_WINDOW (безголовый запуск не должен мигать окном консоли) и
    task_popen_kwargs (на POSIX — своя группа процессов, её гасит «Стоп»)."""
    try:
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                **task_popen_kwargs())
    except FileNotFoundError as e:
        job.emit("не найден исполняемый файл: {err}", err=str(e))
        return None


# Тексты сторожа простоя — ЛИТЕРАЛЬНЫЕ шаблоны: строка целиком служит ключом
# перевода в static/i18n/en.json, поэтому из кусков она НЕ собирается (сборка
# развалила бы поиск ключа), а кто именно молчит — выбирается по `who`.
_STALL_NOT_RESPONDING: dict[str, str] = {
    "aerender": "⚠ aerender не отвечает {min} минут — прогон снят (сторож простоя)",
    "afx": "⚠ After Effects не отвечает {min} минут — прогон снят (сторож простоя)",
}
_STALL_SILENT: dict[str, str] = {
    "aerender": "⚠ aerender молчит {min} минут — обычно рендер столько не длится; сниму процесс через {kill} минут простоя",
    "afx": "⚠ After Effects молчит {min} минут — обычно сборка проекта столько не длится; сниму процесс через {kill} минут простоя",
}


class StallWatch:
    """Сторож простоя процесса рендера/сборки: политика в одном месте.

    Раньше три `if` (снятие по простою, предупреждение, «Стоп») были скопированы в
    каждом из четырёх циклов и могли разъехаться. Порядок проверок прежний и важен:
    сначала снятие (kill), потом предупреждение, потом отмена — предупреждение про
    молчание не должно подменять собой снятие. Тексты — из _STALL_* карт (who:
    "aerender" | "afx"), константы и kill_proc берутся из модуля на каждом вызове:
    их подменяют тесты.

    Отсчёт простоя — от последней НОВОЙ строки вывода (`touch`), а не от старта:
    тяжёлый ролик собирается и рендерится минутами."""

    def __init__(self, job: RenderJob, p: Any, who: str) -> None:
        self.job = job
        self.p = p
        self.who = who
        self.stalled = False
        self.warned = False
        self.last_activity = _time.time()

    def touch(self, now: float | None = None) -> None:
        """Была активность: строка вывода или новая строка журнала мастера."""
        self.last_activity = _time.time() if now is None else now

    def check(self, now: float) -> bool:
        """Проверить простой, предупреждение и «Стоп». True — выйти из цикла."""
        if now - self.last_activity >= AE_STALL_KILL_SEC:
            self.job.emit(_STALL_NOT_RESPONDING[self.who], min=int(AE_STALL_KILL_SEC // 60))
            kill_proc(self.p)
            self.stalled = True
            return True
        if not self.warned and now - self.last_activity >= AE_STALL_WARN_SEC:
            self.warned = True
            self.job.emit(_STALL_SILENT[self.who],
                          min=int(AE_STALL_WARN_SEC // 60), kill=int(AE_STALL_KILL_SEC // 60))
        if self.job["cancel"]:
            kill_proc(self.p)
            return True
        return False


def release_proc(job: RenderJob, p: Any) -> None:
    """Снять с джоба текущий процесс, если он всё ещё тот самый.

    Под замком и со сверкой `job.proc is p`: за время прогона процесс могли уже
    заменить («Стоп» + новый запуск), и затирать чужой хэндл нельзя."""
    with job.lock:
        if job.proc is p:
            job.set_proc(None)


def drain_emit(job: RenderJob, q: queue.Queue[str | None]) -> None:
    """Дочитать остаток очереди вывода и отдать непустые строки в лог.

    Хвост после выхода процесса: строки уже лежат в очереди насоса
    (`pump_stdout`), ждать их не нужно — берём до первой пустоты. None (EOF stdout)
    пропускаем молча."""
    while True:
        try:
            ln = q.get_nowait()
        except queue.Empty:
            break
        if ln is not None and ln.strip():
            job.emit(ln.rstrip("\r\n"))


def run_proc(job: RenderJob, cmd: Sequence[str] | list[str], total_frames: int | None = None, item_name: str | None = None, pct_base: float = 0.0, pct_span: float = 1.0) -> int:
    """Запустить процесс (aerender), стримить вывод в лог рендера со сторожем простоя.
    Возвращает код выхода или AE_STALLED. item_name — элемент очереди, которому
    дублируется доля рендера (aerender — единственный этап с честным процентом).
    pct_base и pct_span задают долю шкалы (например 0.35..1.0 на фазе рендера).
    Сторож простоя aerender: молчание AE_STALL_WARN_SEC — предупреждение,
    AE_STALL_KILL_SEC — снятие. Константы те же, что у AfterFX (5 и 20 мин): рендер даже
    тяжёлых кадров даёт строки прогресса чаще, а молчание означает зависание или окно ошибки."""
    p = spawn_piped(job, cmd)
    if p is None:
        return -1
    with job.lock:
        job.set_proc(p)
    if job["cancel"]:
        kill_proc(p)
    q = pump_stdout(p)
    watch = StallWatch(job, p, "aerender")
    hdr_dur, hdr_fps, hdr_start, hdr_end = None, None, None, None

    def _handle(raw: str) -> None:
        """Разбор одной строки aerender: лог, заголовок AE, прогресс,
        Output To. Обработчик ОДИН и на живой цикл, и на добирание хвоста после выхода
        процесса: во второй копии (только запись строк) у конца прогона терялся разбор
        «Finished composition» и «Total Time Elapsed», а по ним ставится 100% шкалы."""
        nonlocal total_frames, hdr_dur, hdr_fps, hdr_start, hdr_end
        line = raw.rstrip("\r\n")
        if not line.strip():
            return
        watch.touch()
        job.emit(line)

        # Заголовок AE: кадры композиции и имя из Output To:
        m_dur = TC_DUR.search(line)
        if m_dur:
            hdr_dur = m_dur.group(1)
        fps_val = parse_frame_rate(line)
        if fps_val is not None:
            hdr_fps = fps_val
        m_start = TC_START.search(line)
        if m_start:
            hdr_start = m_start.group(1)
        m_end = TC_END.search(line)
        if m_end:
            hdr_end = m_end.group(1)

        if hdr_dur and hdr_fps:
            ae_fr = parse_timecode(hdr_dur, hdr_fps)
            if ae_fr:
                total_frames = ae_fr
        elif hdr_start and hdr_end and hdr_fps:
            sf = parse_timecode(hdr_start, hdr_fps)
            ef = parse_timecode(hdr_end, hdr_fps)
            if sf is not None and ef is not None and ef >= sf:
                total_frames = ef - sf + 1

        out_to = parse_output_to(line)
        if out_to:
            with job.lock:
                job["cur"] = out_to

        pr = parse_progress(line, total_frames) if total_frames else None
        if pr is not None:
            with job.lock:
                pct_calc = min(1.0, pct_base + pr * pct_span)
                job["pct"] = max(job.get("pct") or 0.0, pct_calc)
                if item_name:
                    for it in job.get("items", []):
                        if it.get("name") == item_name:
                            it["pct"] = pr          # доля и в очередь
                            break
        if "Finished composition" in line or "Total Time Elapsed" in line:
            with job.lock:
                pct_calc = min(1.0, pct_base + pct_span)
                job["pct"] = max(job.get("pct") or 0.0, pct_calc)

    def _drain(tail: bool = False) -> None:
        """Дочитать то, что насос уже положил в очередь. tail=True — после выхода
        процесса подождать метку конца stdout (хвост ещё в трубе), но не дольше двух
        секунд: застрявший на закрытии трубы насос-демон не должен держать джоб."""
        deadline = _time.time() + 2.0
        while True:
            try:
                ln = q.get(timeout=0.1) if tail and _time.time() < deadline else q.get_nowait()
            except queue.Empty:
                return
            if ln is None:
                tail = False            # stdout закрыт — дальше только остатки очереди
                continue
            _handle(ln)

    try:
        while True:
            if p.poll() is not None:
                break
            now = _time.time()
            if watch.check(now):
                break
            _time.sleep(0.5)
            _drain()
    finally:
        rc = p.wait()
        _drain(tail=True)          # процесс умер — добираем и РАЗБИРАЕМ остаток stdout
        release_proc(job, p)
    if watch.stalled and item_name:
        # Причина снятия — и в логе, и в failed, ровно там, где сработал сторож: элемент
        # очереди этому вызову уже передан (item_name), второй копии текста не заводим.
        item_fail(job, job.lock, item_name,
                  "aerender не отвечает %d минут — прогон снят" % (AE_STALL_KILL_SEC // 60),
                  bucket="failed")
    return AE_STALLED if watch.stalled else rc


def run_proc_afx(job: RenderJob, cmd: Sequence[str] | list[str]) -> int:
    """AfterFX -noui -r одиночного ролика со сторожем простоя.
    Раньше здесь был `run_proc` с блокирующим чтением stdout: молчащий AfterFX вешал
    джоб навсегда. Теперь stdout читается фоном, а основной поток ждёт процесс и
    следит за активностью: процесс жив, но за AE_STALL_WARN_SEC не появилось ни одной
    новой строки stdout — предупреждение в лог; за AE_STALL_KILL_SEC — процесс снимается
    (`kill_proc`) и возвращается AE_STALLED (сообщение уже в логе). Отсчёт простоя —
    от последней НОВОЙ строки, не от старта."""
    p = spawn_piped(job, cmd)
    if p is None:
        return -1
    with job.lock:
        job.set_proc(p)
    if job["cancel"]:
        kill_proc(p)
    # Построчное чтение в фон: readline() блокирует навсегда, а сторожу нужен таймаут.
    q = pump_stdout(p)
    watch = StallWatch(job, p, "afx")
    try:
        while True:
            if p.poll() is not None:
                break
            now = _time.time()
            if watch.check(now):
                break
            _time.sleep(0.5)
            # дочитать всё, что появилось в stdout с прошлого тика
            while True:
                try:
                    line = q.get_nowait()
                except queue.Empty:
                    break
                if line is None:
                    break        # stdout закрыт — дальше ждём только выхода процесса
                line = line.rstrip("\r\n")
                if line.strip():
                    watch.touch()
                    job.emit(line)
    finally:
        rc = p.wait()
        # процесс умер — добираем остаток stdout (pump уже дошёл до EOF)
        drain_emit(job, q)
        release_proc(job, p)
    return AE_STALLED if watch.stalled else rc


def mark_stopped_waits(job: RenderJob) -> None:
    """«Стоп» по job["cancel"]: файлам, до которых работа не дошла (stage="wait"),
    проставить stage="stopped", чтобы очередь показывала их «остановлено», а не «в очереди».
    Своя копия, как `_mark_stopped_waits` в api/jobs.py, но под замком и джобом рендера."""
    with job.lock:
        for it in job.get("items", []):
            if it.get("stage") == "wait":
                it["stage"] = "stopped"


def run_render_single(job: RenderJob, norm: Sequence[dict[str, Any]], outdir: str | None, render_dir: str) -> None:
    """Одиночный рендер: безголовый .jsx (очередь+save+quit) -> verify_jsx ->
    AfterFX -noui -r (собрать .aep) -> aerender -project (рендер). Это же путь остаётся
    для набора из ОДНОГО ролика: поведение и .jsx ровно сегодняшние."""
    try:
        from core import verify_jsx
        from core import xml2ae
        job.emit("=== Рендер AE: {count} файл(ов), папка вывода: {dir} ===",
              count=len(norm), dir=render_dir)
        total_n = len(norm)
        t_jsx_base, t_aep_base, t_rnd_base, has_stats = get_baseline_phase_durations(total_n)
        p_jsx_end, p_aep_end = calc_phase_bounds(t_jsx_base, t_aep_base, t_rnd_base)
        t_jsx_start = _time.time()
        with job.lock:
            job["stage_label"] = "сборка таймлайнов"
            job["stage_done"] = 0
            job["stage_total"] = total_n
            job["pct"] = 0.0
            if has_stats:
                job["eta"] = t_jsx_base
                job["eta_phase"] = t_jsx_base
                job["eta_total"] = t_jsx_base + t_aep_base + t_rnd_base
                job["eta_preliminary"] = True
            else:
                job["eta"] = None
                job["eta_phase"] = None
                job["eta_total"] = None
                job["eta_preliminary"] = False
        # 1) построить БЕЗГОЛОВЫЙ .jsx (с render_dir): обычная сборка даёт ручной
        #    вариант без очереди/save/quit — его в -noui прогонять нечего
        jsx_list = []
        comp_names = {}   # стем .jsx -> имя главной композиции (.mov по нему)
        for i, j in enumerate(norm):
            if job["cancel"]:
                job.emit("⏹ Остановлено")
                mark_stopped_waits(job)
                return
            stem = os.path.splitext(os.path.basename(j["xml_path"]))[0]
            with job.lock:
                job["cur"] = stem
                job["stage_done"] = i
                pct_step = (i / total_n) * p_jsx_end
                job["pct"] = max(job.get("pct") or 0.0, min(p_jsx_end, pct_step))
            item_set(job, job.lock, stem, stage="jsx")   # этап 1: сборка безголового .jsx
            od = j.get("outdir") or outdir or os.path.dirname(j["xml_path"])
            os.makedirs(od, exist_ok=True)
            # ТОЛЬКО абсолютный: путь .aep и путь своего лога Python вписывает в .jsx
            # константами, а ExtendScript разрешает относительный File() от папки AE,
            # а не от нашей — проект тогда сохраняется неизвестно куда (поймано на
            # приёмке CD).
            jp = os.path.abspath(os.path.join(od, stem + ".jsx"))
            # Вставки готовим ДО сборки, как это делает _run_build_job через
            # _adopt_inserts: .jsx строится напрямую через to_ae_full, и без этой
            # строки webp-вставка дошла бы до AE и уронила предполёт.
            # Переезд в базу (adopt) тут НЕ делаем намеренно: он перемещает файлы,
            # а фронт узнаёт об этом через JOB["insmoved"], которого у job нет.
            job.convert_inserts(j.get("inserts") or [], emit=job.emit)
            kw = {k: v for k, v in j.items() if k not in ("xml_path", "outdir")}
            job.emit("  {stem}: сборка безголового .jsx…", stem=stem)
            try:
                comp_name_out: list[str] = []
                # Трек головы идёт внутри сборки (`to_ae_full`): ход счёта — в очередь этого клипа.
                with headtrack.step_scope(_head_step_sink(job, stem)):
                    xml2ae.to_ae_full(j["xml_path"], jp, render_dir=render_dir,
                                      emit=job.emit, cancel=lambda: job["cancel"],
                                      comp_name_out=comp_name_out, **kw)
                # .mov пишется по ИМЕНИ КОМПОЗИЦИИ (om.file = main.name), а не по стему
                # .jsx — файл 01_C0233.xml может дать композицию C0233
                comp_name = comp_name_out[0] if comp_name_out else stem
                jsx_list.append(jp)
                comp_names[stem] = comp_name
                with job.lock:
                    job["stage_done"] = i + 1
                    pct_step = ((i + 1) / total_n) * p_jsx_end
                    job["pct"] = max(job.get("pct") or 0.0, min(p_jsx_end, pct_step))
                job.emit("  -> {path}", path=jp)
            except xml2ae.Cancelled:
                job.emit("⏹ Остановлено — рендер не запускался")
                return
            except (ReelsiError, SystemExit) as e:
                # Ошибка вида «рото не посчитано…» — это SystemExit (BaseException), и
                # раньше она проскакивала мимо обоих except Exception: ролик не попадал
                # ни в failed, ни в лог, а рендер продолжался с пустым набором.
                txt = sysexit_text(e)
                job.emit("  ОШИБКА сборки: {err}", err=txt)
                item_fail(job, job.lock, stem, txt, bucket="failed")
            except ReelsiError: raise
            except Exception as e:
                job.emit("  ОШИБКА сборки: {err}", err=str(e))
                # клип, у которого не собрался даже безголовый .jsx — item_fail
                item_fail(job, job.lock, stem, str(e), bucket="failed")
        if not jsx_list:
            job.emit("Ничего не собралось — рендер не запускался")
            return
        jsx_dur = _time.time() - t_jsx_start
        # 2) предполётная проверка — ДО AE. Пропажи: не рендерим вовсе.
        with job.lock:
            job["stage_label"] = "проверка файлов"
            job["pct"] = max(job.get("pct") or 0.0, p_jsx_end)
        bad = []
        for jp in jsx_list:
            stem = os.path.splitext(os.path.basename(jp))[0]
            item_set(job, job.lock, stem, stage="check")   # этап 2: предполётная проверка
            rep = verify_jsx.verify(jp)
            for e in rep.errors:  # type: ignore[misc]  # variable e reused outside except block
                bad.append((stem, e))
        if bad:
            job.emit("Предполётная проверка НЕ пройдена — рендер не запущен:")
            for name, e in bad:  # type: ignore[misc]  # variable e reused outside except block
                job.emit("  ✗ {name}: {err}", name=name, err=str(e))  # type: ignore[misc]  # variable e reused outside except block
            # это ПОКЛИПОВЫЕ падения (конкретные .jsx), не глобальные — item_fail
            for name, e in bad:  # type: ignore[misc]  # variable e reused outside except block
                item_fail(job, job.lock, name, e, bucket="failed")  # type: ignore[misc]  # variable e reused outside except block
            return
        job.emit("Проверка .jsx пройдена — файлов на диске хватает, запускаю AE")
        # 3) найти AE (самый свежий)
        ae = find_ae()
        if not ae:
            job.emit("After Effects не найден (искал в «C:\\Program Files\\Adobe\\Adobe After Effects *»). "
                  "Проверь установку и запусти снова.")
            # ГЛОБАЛЬНОЕ падение БЕЗ конкретного клипа (AE не найден для всего набора) —
            # прямой записью в failed, а не item_fail: в items писать нечего.
            with job.lock:
                job["failed"].append({"name": "AE", "reason": "After Effects не найден"})
            return
        afx, aer, aename = ae
        with job.lock:
            job["ae"] = aename
            job["out_dir"] = render_dir
            job["stage_label"] = "сборка проекта"
            job["stage_done"] = 0
            job["stage_total"] = len(jsx_list)
            job["pct"] = max(job.get("pct") or 0.0, p_jsx_end)
            if has_stats:
                job["eta"] = t_aep_base
                job["eta_phase"] = t_aep_base
                job["eta_total"] = t_aep_base + t_rnd_base
                job["eta_preliminary"] = True
            else:
                job["eta"] = None
                job["eta_phase"] = None
                job["eta_total"] = None
                job["eta_preliminary"] = False
        job.emit("AE: {name}", name=aename)
        job.emit("  AfterFX: {path}", path=afx)
        job.emit("  aerender: {path}", path=aer)
        t_aep_start = _time.time()
        aep_dur = 0.0
        render_dur = 0.0
        # 4) цепочка на каждый .jsx
        for i, jp in enumerate(jsx_list):
            if job["cancel"]:
                job.emit("⏹ Остановлено")
                mark_stopped_waits(job)
                break
            stem = os.path.splitext(os.path.basename(jp))[0]
            aep = re.sub(r"\.jsx$", ".aep", jp, flags=re.I)
            aelog = re.sub(r"\.aep$", ".aelog.txt", aep)
            jsx_call, why = jsx_call_path(jp)     # короткое имя: пробел рвёт -r
            if why:
                job.emit("  короткое имя для {name} не вышло (том без 8.3-имён) — выполняю копию {alt_name}",
                      name=os.path.basename(jp), alt_name=os.path.basename(jsx_call))
            job.emit("--- {stem}: сборка проекта (AfterFX -noui) ---", stem=stem)
            with job.lock:
                job["cur"] = stem
                job["stage_done"] = i
                pct_step = p_jsx_end + (i / len(jsx_list)) * (p_aep_end - p_jsx_end)
                job["pct"] = max(job.get("pct") or 0.0, min(p_aep_end, pct_step))
            item_set(job, job.lock, stem, stage="aep")      # этап 3: AfterFX -noui собирает .aep
            # Открытая копия AE перехватывает наш AfterFX -noui: он
            # возвращает код 0 за 0 секунд, а скрипт уезжает в НЕЁ — переписывает её
            # проект и закрывает без вопроса о сохранении. Такой запуск — стоп ДО старта.
            if ae_running():
                job.emit("  After Effects ОТКРЫТ — прогон этого ролика не начинаю. Закрой "
                      "After Effects и запусти рендер снова: иначе скрипт уйдёт в открытую "
                      "копию, перепишет её проект и закроет её.")
                item_fail(job, job.lock, stem,
                          "After Effects открыт — закрой его и запусти рендер снова",
                          bucket="failed")
                continue
            # Гигиена журнала: .aelog.txt прошлого прогона удаляем
            # ДО запуска AfterFX, иначе «нет файла = скрипт не запустился» снова врёт.
            # Не смогли удалить (файл занят) — ошибка прогона с текстом, не продолжение.
            rm_err = remove_stale_aelog(aelog)
            if rm_err:
                job.emit("  не удалить старый журнал {log}: {err} — файл занят? Рендер пропущен.",
                      log=aelog, err=rm_err)
                item_fail(job, job.lock, stem,
                          "не удалить старый .aelog.txt (файл занят?)", bucket="failed")
                continue
            # .aep НЕ стираем (человек мог доработать его руками) — запоминаем время
            # изменения ДО запуска, после прогона проверяем «обновлён этим прогоном»,
            # а не «существует».
            aep_mtime = os.path.getmtime(aep) if os.path.isfile(aep) else None
            t_afx = _time.time()
            lease = _lease_acquire(job, "ae_build", 1.0, on_wait=_wait_note(job, "сборку проекта"))
            if lease is None:
                job.emit("⏹ Остановлено")
                _mark_stopped(job)
                break
            try:
                rc = run_proc_afx(job, [afx, "-noui", "-r", jsx_call])
            finally:
                _lease_drop(job, lease)
            afx_sec = _time.time() - t_afx
            if job["cancel"]:
                break
            if rc == AE_STALLED:
                # сторож снял зависший AfterFX — сообщение уже в логе, ролик помечаем здесь
                item_fail(job, job.lock, stem,
                          "After Effects не отвечает %d минут — прогон снят"
                          % (AE_STALL_KILL_SEC // 60), bucket="failed")
                continue
            if rc != 0:
                job.emit("  AfterFX завершился с кодом {code} — смотри вывод выше", code=rc)
            # Признаков два: нет .aelog.txt -> скрипт НЕ запустился (путь,
            # пробелы); лог есть, но .aep не обновлён этим прогоном -> скрипт шёл и
            # споткнулся, в логе видно где. Один признак (наличие .aep) путал «не
            # запустился» с «упал на середине».
            if not os.path.isfile(aelog):
                if afx_sec < AE_FAST_EXIT_SEC:
                    job.emit("  AfterFX вышел мгновенно (за {sec:.1f} с) — обычно это значит, "
                          "что скрипт ушёл в УЖЕ ОТКРЫТУЮ копию After Effects, а не поднял "
                          "свой экземпляр.", sec=afx_sec)
                job.emit("  НЕТ {log} — AE не выполнил скрипт. Проверь путь к .jsx: пробел "
                      "в имени рвёт аргумент -r, и скрипт не запускается вовсе. Рендер пропущен.",
                      log=aelog)
                item_fail(job, job.lock, stem,
                          "AE не выполнил скрипт (.aelog.txt не появился)", bucket="failed")
                continue
            with open(aelog, encoding="utf-8-sig", errors="replace") as fh:
                for line in fh:
                    line = line.rstrip("\r\n")
                    if line:
                        job.emit("  [aelog] " + line)
            if not aep_updated_by_run(aep, aep_mtime):
                if os.path.isfile(aep):
                    job.emit("  {path} остался от прошлого прогона — AfterFX не пересохранил "
                          "проект этим прогоном (см. строки [aelog] выше).", path=aep)
                job.emit("  НЕТ {path} — скрипт шёл, но споткнулся (см. строки [aelog] выше). "
                      "Рендер пропущен.", path=aep)
                item_fail(job, job.lock, stem,
                          "AfterFX не сохранил .aep (смотри .aelog.txt)", bucket="failed")
                continue
            with job.lock:
                job["stage_done"] = i + 1
                pct_step = p_jsx_end + ((i + 1) / len(jsx_list)) * (p_aep_end - p_jsx_end)
                job["pct"] = max(job.get("pct") or 0.0, min(p_aep_end, pct_step))
            aep_dur = _time.time() - t_aep_start
            total = comp_frames(open(jp, encoding="utf-8-sig").read())
            with job.lock:
                job["stage_label"] = "рендер"
                job["stage_done"] = 0
                job["stage_total"] = len(jsx_list)
                job["cur"] = os.path.basename(aep)
                job["pct"] = max(job.get("pct") or 0.0, p_aep_end)
                if has_stats:
                    job["eta"] = t_rnd_base
                    job["eta_phase"] = t_rnd_base
                    job["eta_total"] = t_rnd_base
                    job["eta_preliminary"] = True
                else:
                    job["eta"] = None
                    job["eta_phase"] = None
                    job["eta_total"] = None
                    job["eta_preliminary"] = False
            job.emit("--- {stem}: рендер (aerender), кадров: {frames} ---",
                  stem=stem, frames=total)
            item_set(job, job.lock, stem, stage="render")   # этап 4: aerender рендерит
            aep_call, aep_why = aep_call_path(aep)   # кириллица в -project рвёт aerender
            if aep_why:
                job.emit("  короткое имя для {name} не вышло (том без 8.3-имён) — рендерю копию {alt_name}",
                      name=os.path.basename(aep), alt_name=os.path.basename(aep_call))
            t_rnd_start = _time.time()
            lease = _lease_acquire(job, "ae_render", 1.0, on_wait=_wait_note(job, "рендер"))
            if lease is None:
                job.emit("⏹ Остановлено")
                _mark_stopped(job)
                break
            try:
                rc = run_proc(job, [aer, "-project", aep_call,
                                    "-mem_usage", str(AERENDER_MEM_USAGE[0]), str(AERENDER_MEM_USAGE[1])],
                              total_frames=total, item_name=stem,
                              pct_base=p_aep_end, pct_span=(1.0 - p_aep_end))
            finally:
                _lease_drop(job, lease)
            render_dur = _time.time() - t_rnd_start
            if aep_why:
                try:
                    os.remove(aep_call)   # копия служебная — мусор в рабочей папке не оставляем
                except OSError:
                    pass  # служебную копию .aep уже убрали
            if job["cancel"]:
                break
            if rc != 0:
                if rc == AE_STALLED:
                    # снял сторож простоя: сообщение в логе и пометка ролика — внутри
                    # run_proc, второй раз то же самое не пишем
                    continue
                job.emit("  aerender завершился с кодом {code} — смотри вывод выше", code=rc)
                item_fail(job, job.lock, stem, f"aerender rc={rc}", bucket="failed")
                continue
            mov = os.path.join(render_dir, comp_names.get(stem, stem) + ".mov")
            if not rendered_ok(mov):
                # aerender на «Path is not valid» вернул 0 — коду возврата не верим, «Готово»
                # только по факту файла
                job.emit("  aerender вернул 0, но файла нет — смотри вывод aerender выше")
                item_fail(job, job.lock, stem,
                          "aerender вернул 0, но файла нет — смотри вывод aerender выше",
                          bucket="failed")
                continue
            # Одно место записи «готово»: item_done и кладёт путь в result,
            # и переводит элемент в done — вторым местом их не развести (живёт
            # здесь же: набор копит список, а не перезаписывает последний).
            item_done(job, job.lock, stem, mov, bucket="result")
            with job.lock:
                job["stage_done"] = 1
                job["pct"] = 1.0
                job["eta"] = None
                job["eta_phase"] = None
                job["eta_total"] = None
            job.emit("Готово: {path}", path=mov)
            save_render_stats(1, jsx_dur, aep_dur, render_dur)
    except (ReelsiError, SystemExit) as e:
        # Глобальное падение того же рода, что Exception ниже, но текст — из umsg:
        # traceback от «сними галку рото в стиле» человеку ничего не объясняет.
        txt = sysexit_text(e)
        log.error("Рендер прерван: %s", txt)
        job.emit("ОШИБКА: {err}", err=txt)
        with job.lock:
            job["failed"].append({"name": "рендер", "reason": txt})
    except ReelsiError: raise
    except Exception:
        log.exception("Сбой процесса рендера")
        import traceback
        job.emit("ОШИБКА:\n{tb}", tb=traceback.format_exc().strip().splitlines()[-1])
        # ГЛОБАЛЬНОЕ падение (внутренняя ошибка рендера) БЕЗ конкретного клипа — прямой
        # записью в failed, а не item_fail: связано ни с одним файлом набора.
        with job.lock:
            job["failed"].append({"name": "рендер", "reason": "внутренняя ошибка"})
    finally:
        with job.lock:
            job.update(running=False, done=True, cur="",
                        pct=(1.0 if job["result"] and not job["failed"] else (job["pct"] or 0)))


# Потолок частей сборки AE при «auto»: число задаёт сервис аренды (по памяти и простаивающим
# моделям), а не эта константа. Она — защита от десятков процессов AfterFX, если учёта нет.
AE_BUILD_AUTO_CEIL = 8
# Такт опроса конвейера: сборка таймлайнов, части и аренды. Тесты сокращают его.
PIPELINE_TICK_S = 0.5
# Разделитель исходников в файле части — тот же, что у общего .jsx (build_combined).
TIMELINE_SEP = "\n\n// ===== следующий таймлайн =====\n\n"


def _ae_build_cfg() -> str:
    """Настройка ae_build_workers: число или «auto». Сбой чтения конфига — «auto», как по умолчанию."""
    try:
        from core.aicut.config import ae_build_workers_cfg
        return str(ae_build_workers_cfg())
    # Сбой чтения настройки не должен ронять сборку: берём «auto», как без настройки.
    except Exception:
        return "auto"


def _wait_note(job: RenderJob, what: str) -> Callable[[], None]:
    """Колбэк ожидания аренды: этап «ждёт ресурсы» и одна строка журнала на всё ожидание."""
    def note() -> None:
        with job.lock:
            job["stage_label"] = "ждёт ресурсы"
        job.emit("жду ресурсы под {what} (сервис доделывает вычисления)", what=what)
    return note


def _lease_drop(job: RenderJob, lease: Any) -> None:
    """Снять аренду с джоба и отпустить её. Сетевые ошибки аренда глушит сама."""
    with job.lock:
        if lease in job.leases:
            job.leases.remove(lease)
    lease.close()


def _lease_acquire(job: RenderJob, consumer: str, units: float,
                   on_wait: Callable[[], None] | None = None) -> Any:
    """Открыть аренду и дождаться допуска. Аренда — или None, если «Стоп» пришёл в ожидании.

    Аренду, снятую до допуска (сторожем или сервисом: `cancelled`/`closed`), заводим заново:
    ожидание в очереди не должно обрываться оттого, что держатель ненадолго пропал.
    `on_wait` зовётся один раз — когда допуска пришлось ждать."""
    warned = False
    while True:
        if job["cancel"]:
            return None
        lease = model_service.Lease(consumer, job=job.tag, units=units).open()
        with job.lock:
            job.leases.append(lease)
        if lease.state == "granted":
            return lease
        if on_wait is not None and not warned:
            warned = True
            on_wait()
        if lease.wait(cancel=lambda: job["cancel"]):
            return lease
        _lease_drop(job, lease)
        if job["cancel"]:
            return None
        _time.sleep(PIPELINE_TICK_S)


def _head_step_sink(job: RenderJob, stem: str) -> Callable[[str], None]:
    """Приёмник хода трека головы: строка клипа пишет «считаю трекинг», пока счёт идёт.

    Подпись этапа («собираю скрипт») не трогаем: шаг заменяет её на время счёта и снимается
    сразу после (`item_set`, как прочие шаги очереди). Из кэша трек ничего не сообщает.
    """
    def on_step(code: str) -> None:
        item_set(job, job.lock, stem, step=code)
    return on_step


def _stem_emit(job: RenderJob, stem: str) -> Callable[..., Any]:
    """Журнал сборки одного таймлайна: каждая строка с приставкой «[стем] ».

    Таймлайны собираются параллельно: без приставки строки разных роликов слиплись бы в
    журнале в одну кашу. Подстановку {переменных} делаем здесь, приставка идёт целой строкой."""
    def emit(line: str = "", /, **vars: Any) -> None:
        text = line
        if vars:
            try:
                text = line.format(**vars)
            # Битая подстановка (скобка в тексте строки) не должна ронять журнал набора:
            # строка печатается с ручной заменой переменных.
            except Exception:
                text = line
                for k, v in vars.items():
                    text = text.replace("{" + str(k) + "}", str(v))
        job.emit("[" + stem + "] " + text)
    return emit


def _mark_stopped(job: RenderJob) -> None:
    """«Стоп»: всё, что не доделано (ждёт, собирается, в части), — «остановлено».

    Шире `mark_stopped_waits`: в конвейере ролик может стоять и в стадии `jsx`/`check`/`built`,
    а очередь должна показать ему честную причину, а не застрявшую стадию."""
    with job.lock:
        for it in job.get("items", []):
            if it.get("stage") not in ("done", "error", "stopped"):
                it["stage"] = "stopped"


def _sync_procs(job: RenderJob, parts: Sequence[dict[str, Any]]) -> None:
    """Список процессов джоба — по бегущим частям: «Стоп» из интерфейса гасит их по дереву."""
    with job.lock:
        job.procs = [p["proc"] for p in parts if p.get("proc") is not None]


def _timeline_job(job: RenderJob, tag: str, i: int, j: dict[str, Any], total_n: int,
                  stem: str, parts_dir: str) -> dict[str, Any]:
    """Сборка ОДНОГО таймлайна набора в рабочем потоке: исходник на диск и предполёт по нему.

    Поток ошибок не бросает, а возвращает результат: решение «этот ролик выпал» принимает
    основной цикл — один плохой ролик не должен останавливать набор. Метка задания ставится
    здесь же: контекстная переменная в новый поток сама не переходит."""
    from core import verify_jsx
    from core import xml2ae
    from core.xml2ae import build as xbuild   # timeline_source — в модуле сборки, не в пакете
    res: dict[str, Any] = {"i": i, "stem": stem, "comp": stem, "src": "", "frames": None,
                           "error": "", "cancelled": False}
    own: list[str] = []
    path = os.path.join(parts_dir, "tl_%d.jsx" % i)
    try:
        with model_service.job_scope(tag):
            item_set(job, job.lock, stem, stage="jsx")
            with headtrack.step_scope(_head_step_sink(job, stem)):
                src, _nc, _ns = xbuild.timeline_source(
                    j, i, total_n, emit=_stem_emit(job, stem), cancel=lambda: job["cancel"],
                    comps_global=True, comp_names_out=own, timeline_filter=None)
            atomic_text_write(path, src, encoding="utf-8-sig")
            item_set(job, job.lock, stem, stage="check")
            rep = verify_jsx.verify(path)
    except xml2ae.Cancelled:
        res["cancelled"] = True
        return res
    except (ReelsiError, SystemExit) as e:
        res["error"] = sysexit_text(e)
        return res
    # Прочая ошибка сборки ролика — его результат (в res["error"], строкой «ОШИБКА»),
    # а не падение набора: остальные таймлайны собираются дальше.
    except Exception as e:
        res["error"] = str(e)
        return res
    errs = [str(e) for e in rep.errors]
    if errs:
        res["error"] = "предполётная проверка: " + errs[0]
        return res
    res.update(comp=own[0] if own else stem, src=path, frames=comp_frames(src))
    return res


def _live_part_pids(parts: Sequence[dict[str, Any]]) -> set[int]:
    """PID-ы живых частей конвейера: AfterFX, которые этот набор запустил сам.

    Отсюда `ae_running` отличает свою копию от чужой. Процесс части — это сам AfterFX.exe
    (Popen без обёртки), так что его pid совпадает с тем, что видит tasklist."""
    return {p["proc"].pid for p in parts if p.get("proc") is not None and p["proc"].poll() is None}


def _start_ae_part(job: RenderJob, afx: str, parts_dir: str, k: int,
                   clips: Sequence[tuple[Any, ...]], lease: Any,
                   running_parts: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """Запустить часть набора: склеить исходники её роликов, написать мастер, стартовать AfterFX.

    clips — [(индекс, стем, имя_композиции, путь_исходника, кадры)]. У каждой части свои файлы
    (`part<k>`): части не делят ни журнал, ни проект. running_parts — части, что уже бегут
    в этом конвейере: их AfterFX не считаются «открытым After Effects» (SV4g). None — часть
    не пошла: открыт чужой After Effects, и её ролики уже помечены в failed (лог — тоже)."""
    from core.xml2ae.build import _write_part_master
    clips = sorted(clips, key=lambda c: c[0])
    # Открытая копия AE перехватила бы наш AfterFX -noui (см. run_render_single): стоп ДО старта.
    # Свои бегущие части исключаем: без этого вторая часть видела бы первую как «открытый AE»
    # и не шла — на живом прогоне 28.10 из 6 роликов упали 3 именно так.
    if ae_running(exclude_pids=_live_part_pids(running_parts)):
        job.emit("After Effects ОТКРЫТ — прогон этой части не начинаю. Закрой After Effects и "
                 "запусти рендер снова: иначе скрипт уйдёт в открытую копию, перепишет её "
                 "проект и закроет её.")
        for c in clips:
            item_fail(job, job.lock, c[1], "After Effects открыт — закрой его и запусти рендер снова",
                      bucket="failed")
        return None
    src_path = os.path.join(parts_dir, "part%d.src.jsx" % k)
    texts = []
    for c in clips:
        with open(c[3], encoding="utf-8-sig") as fh:
            texts.append(fh.read())
    atomic_text_write(src_path, TIMELINE_SEP.join(texts), encoding="utf-8-sig")
    part_master = os.path.join(parts_dir, "render_master.part%d.jsx" % k)
    part_aep = os.path.join(parts_dir, "reelsi_batch.part%d.aep" % k)
    part_aelog = os.path.join(parts_dir, "reelsi_batch.part%d.aelog.txt" % k)
    # Старый журнал части удаляем ДО запуска: «журнал есть» должно значить «этот прогон шёл».
    rm_err = remove_stale_aelog(part_aelog)
    if rm_err:
        job.emit("  не удалить старый журнал {log}: {err} — файл занят? Часть пропущена.",
                 log=part_aelog, err=rm_err)
        for c in clips:
            item_fail(job, job.lock, c[1], "не удалить старый .aelog.txt (файл занят?)", bucket="failed")
        return None
    part_mtime = os.path.getmtime(part_aep) if os.path.isfile(part_aep) else None
    _write_part_master(src_path, part_master, part_aep, part_aelog, [c[0] for c in clips])
    master_call, why = jsx_call_path(part_master)
    if why:
        job.emit("  короткое имя для {name} не вышло (том без 8.3-имён) — выполняю копию {alt_name}",
                 name=os.path.basename(part_master), alt_name=os.path.basename(master_call))
    part: dict[str, Any] = {"k": k, "master_call": master_call, "aep_path": part_aep,
                            "aelog_path": part_aelog, "aep_mtime": part_mtime,
                            "clips": clips, "lease": lease}
    for n, c in enumerate(clips):
        item_set(job, job.lock, c[1], stage="aep" if n == 0 else "wait")
    job.emit("--- часть {k}: роликов {n} (AfterFX -m -noui) ---", k=k, n=len(clips))
    start_part(job, afx, part)
    return part


def _finish_ae_part(job: RenderJob, part: dict[str, Any]) -> bool:
    """Часть закончилась: дочитать журнал и проверить признаки успеха. True — собрана.

    Признаков четыре, и все нужны: процесс вышел с 0, журнал есть, проект пересохранён ЭТИМ
    прогоном и каждый ролик части отмечен «таймлайн ok». Иначе ролики части — в failed, а
    причина пишется в журнал по-русски, как у одиночного пути."""
    p = part.get("proc")
    rc = p.wait() if p is not None else -1
    if p is not None and part.get("q"):
        drain_emit(job, part["q"])
    tail_master_log(job, part["aelog_path"], part["seen"], {}, timelines=part["timelines"])
    k, clips, n = part["k"], part["clips"], len(part["clips"])
    built = part["timelines"]["built"]
    aelog_ok = os.path.isfile(part["aelog_path"])
    aep_ok = aep_updated_by_run(part["aep_path"], part["aep_mtime"])
    if p is not None and rc == 0 and aelog_ok and aep_ok and built >= n:
        job.emit("  часть {k} готова ({n} роликов)", k=k, n=n)
        return True
    watch = part.get("watch")
    if watch is not None and watch.stalled:
        reason = "After Effects не отвечает %d минут — прогон снят" % (AE_STALL_KILL_SEC // 60)
    elif not aelog_ok:
        job.emit("  НЕТ {log} — AE не выполнил мастер части {k}. Пробел в имени рвёт аргумент -r, "
                 "и скрипт не запускается вовсе.", log=part["aelog_path"], k=k)
        reason = "AE не выполнил мастер-скрипт (.aelog.txt не появился)"
    elif not aep_ok:
        if os.path.isfile(part["aep_path"]):
            job.emit("  {path} остался от прошлого прогона — AfterFX не пересохранил проект этим "
                     "прогоном (см. строки [aelog] выше).", path=part["aep_path"])
        job.emit("  НЕТ {path} — часть {k} споткнулась (см. строки [aelog] выше).",
                 path=part["aep_path"], k=k)
        reason = "AfterFX не сохранил .aep (смотри .aelog.txt)"
    elif built < n:
        reason = "мастер не собрал ролик (см. лог мастера)"
    else:
        reason = "часть %d не собралась (AfterFX rc=%s)" % (k, rc)
    job.emit("  ⚠ часть {k} не собралась (rc={rc}, aep={aep})",
             k=k, rc=rc, aep=os.path.isfile(part["aep_path"]))
    for c in clips:
        item_fail(job, job.lock, c[1], reason, bucket="failed")
    return False


def _abort_pipeline(job: RenderJob, tag: str, parts: Sequence[dict[str, Any]]) -> None:
    """«Стоп» или сбой посреди конвейера: процессы частей — по дереву, аренды — закрыть,
    задание — снять в сервисе. Вызывается и при «Стопе», и при исключении, поэтому
    ни один AfterFX не переживает джоб."""
    for part in parts:
        p = part.get("proc")
        if p is not None and p.poll() is None:
            kill_proc(p)
    for lease in list(job.leases):
        _lease_drop(job, lease)
    if tag:
        try:
            model_service.cancel_job(tag)
        except Exception as e:
            # Сервис снимает задание сам по аренде, если это не вышло; сбой «Стопа» — строка журнала.
            job.emit("сервис ресурсов не снял задание ({err}) — аренды закрыты здесь", err=str(e))
    with job.lock:
        job.procs = []


def _stop_tail(job: RenderJob, parts_dir: str) -> None:
    """Конец «Стопа»: журнал, очередь «остановлено», временная папка набора — долой."""
    job.emit("⏹ Остановлено")
    _mark_stopped(job)
    shutil.rmtree(parts_dir, ignore_errors=True)


def run_render_combined(job: RenderJob, batch: Sequence[dict[str, Any]], outdir: str | None, render_dir: str) -> None:
    """Рендер набора «Один на всё» конвейером (SV4).

    Раньше набор шёл стенами: все таймлайны по одному, потом один мастер на весь набор,
    потом aerender. Теперь:
    1) таймлайны роликов собираются параллельно (`_timeline_job`); ролик, который не прошёл
       предполёт или сборку, выпадает ОДИН — остальные идут дальше;
    2) готовый ролик уходит в часть AE сразу, части идут параллельными копиями AfterFX;
       потолок — настройка ae_build_workers, при «auto» число решает сервис аренды;
    3) слияние удачных частей — как раньше, порядок композиций — по порядку роликов;
    4) aerender стартует, когда сервис выдаст аренду `ae_render`.
    «Стоп» снимает всё сразу: процессы, аренды, задание в сервисе, ожидание пула."""
    total_n = len(batch)
    t_jsx_base, t_aep_base, t_rnd_base, has_stats = get_baseline_phase_durations(total_n)
    p_jsx_end, p_aep_end = calc_phase_bounds(t_jsx_base, t_aep_base, t_rnd_base)
    with job.lock:
        job["stage_label"] = "сборка таймлайнов"
        job["stage_done"] = 0
        job["stage_total"] = total_n
        job["pct"] = 0.0
        if has_stats:
            job["eta"] = t_jsx_base
            job["eta_phase"] = t_jsx_base
            job["eta_total"] = t_jsx_base + t_aep_base + t_rnd_base
            job["eta_preliminary"] = True
        else:
            job["eta"] = None
            job["eta_phase"] = None
            job["eta_total"] = None
            job["eta_preliminary"] = False
    # Вставки конвертим ДО сборки (как _run_build_job): webp-вставка уронила бы предполёт.
    for j in batch:
        job.convert_inserts(j.get("inserts") or [], emit=job.emit)
    stems = [os.path.splitext(os.path.basename(j["xml_path"]))[0] for j in batch]
    od = outdir or os.path.dirname(batch[0]["xml_path"])
    os.makedirs(od, exist_ok=True)
    combined_jp = os.path.abspath(os.path.join(od, "Reelsi_all.jsx"))
    parts_dir = os.path.join(od, "_parts")
    os.makedirs(parts_dir, exist_ok=True)
    jobs = [{k: v for k, v in j.items() if k != "outdir"} for j in batch]
    aep_path = os.path.join(od, "reelsi_batch.aep")
    aep_mtime = os.path.getmtime(aep_path) if os.path.isfile(aep_path) else None
    ae = find_ae()
    if not ae:
        job.emit("After Effects не найден (искал в «C:\\Program Files\\Adobe\\Adobe After Effects *»). "
                 "Проверь установку и запусти снова.")
        with job.lock:
            job["failed"].append({"name": "AE", "reason": "After Effects не найден"})
        return
    afx, aer, aename = ae
    with job.lock:
        job["ae"] = aename
        job["out_dir"] = render_dir
    job.emit("AE: {name}", name=aename)
    cfg = _ae_build_cfg()
    auto = cfg.strip().lower() == "auto"
    # Потолок частей: «auto» — широкий, дальше решает аренда; число — жёсткий потолок.
    ceiling = min(AE_BUILD_AUTO_CEIL if auto else resolve_ae_build_workers(total_n, cfg), total_n)
    tag = job.tag
    t_jsx_start = _time.time()
    pool = ThreadPoolExecutor(max_workers=max(2, min(total_n, (os.cpu_count() or 4) // 4)),
                              thread_name_prefix="reelsi-tl")
    pending: dict[Any, int] = {}
    for i, j in enumerate(jobs):
        pending[pool.submit(_timeline_job, job, tag, i, j, total_n, stems[i], parts_dir)] = i
    ready: list[dict[str, Any]] = []     # готовые ролики: исходник проверен, в часть ещё не ушли
    tl: dict[int, dict[str, Any]] = {}   # результат сборки каждого ролика по индексу
    parts_run: list[dict[str, Any]] = []
    parts_ok: list[dict[str, Any]] = []
    waiting: Any = None                  # аренда ae_build, ждущая допуска
    part_seq = 0
    jsx_done = 0
    label_ae = False
    t_build_end = t_jsx_start
    finished = False
    try:
        while True:
            if job["cancel"]:
                break
            # 1) Сборки таймлайнов: закончившийся ролик — в готовые или в failed.
            for fut in [f for f in pending if f.done()]:
                i = pending.pop(fut)
                try:
                    res = fut.result()
                # Сбой одного таймлайна — это его результат, а не падение набора: ошибка уходит
                # в res и строкой «ОШИБКА» в журнал, остальные ролики собираются дальше.
                except Exception as e:
                    res = {"i": i, "stem": stems[i], "error": str(e), "cancelled": False, "src": ""}
                tl[i] = res
                jsx_done += 1
                with job.lock:
                    job["stage_done"] = jsx_done
                    frac = (jsx_done / float(total_n)) * p_jsx_end
                    job["pct"] = max(job.get("pct") or 0.0, min(p_jsx_end, frac))
                if res.get("cancelled") and job["cancel"]:
                    continue                     # «Стоп» — обработает общий выход
                if res.get("error") or res.get("cancelled"):
                    txt = res.get("error") or "сборка таймлайна снята"
                    job.emit("  ОШИБКА {stem}: {err}", stem=res["stem"], err=txt)
                    item_fail(job, job.lock, res["stem"], txt, bucket="failed")
                else:
                    item_set(job, job.lock, res["stem"], stage="wait")
                    ready.append(res)
            if not pending and not label_ae:
                # Таймлайны собраны: дальше — этап «сборка проекта» (частями AE).
                label_ae = True
                t_build_end = _time.time()
                with job.lock:
                    job["stage_label"] = "сборка проекта"
                    job["stage_done"] = 0
                    job["stage_total"] = total_n
                    job["cur"] = ""
                    if has_stats:
                        job["eta"] = t_aep_base
                        job["eta_phase"] = t_aep_base
                        job["eta_total"] = t_aep_base + t_rnd_base
                        job["eta_preliminary"] = True
                    else:
                        job["eta"] = None
                        job["eta_phase"] = None
                        job["eta_total"] = None
                        job["eta_preliminary"] = False
                ok_n = sum(1 for r in tl.values() if r.get("src"))
                job.emit("Сборка таймлайнов окончена: годных {ok} из {n}", ok=ok_n, n=total_n)
            # 2) Части: тик слежения; закончившаяся — в удачные или в failed.
            now = _time.time()
            for part in list(parts_run):
                poll_part(job, part, {}, now)
                part["lease"].poll()                 # «я жив» для сервиса на каждом такте
                if part.get("proc") is None or part["proc"].poll() is not None:
                    parts_run.remove(part)
                    if _finish_ae_part(job, part):
                        parts_ok.append(part)
                    _lease_drop(job, part["lease"])
                    _sync_procs(job, parts_run)
            if label_ae:
                built_n = (sum(min(p["timelines"]["built"], len(p["clips"])) for p in parts_run)
                           + sum(len(p["clips"]) for p in parts_ok))
                with job.lock:
                    job["stage_done"] = built_n
                    pct_calc = p_jsx_end + (built_n / float(total_n)) * (p_aep_end - p_jsx_end)
                    job["pct"] = max(job.get("pct") or 0.0, min(p_aep_end, pct_calc))
            # 3) Аренда ae_build: допущена — берём пачку готовых; снята — заводим заново.
            if waiting is not None:
                st = waiting.poll()
                if st == "granted":
                    lease, waiting = waiting, None
                    if lease.offline and auto:
                        # Сервиса нет — учёта нет: потолок по памяти, как до конвейера.
                        ceiling = min(resolve_ae_build_workers(total_n, "auto"), total_n)
                    if ready:
                        remaining = len(ready) + len(pending)
                        k = min(len(ready), max(1, math.ceil(remaining / float(ceiling))))
                        take = sorted(ready[:k], key=lambda r: r["i"])
                        del ready[:k]
                        clips = [(r["i"], r["stem"], r["comp"], r["src"], r["frames"]) for r in take]
                        started = _start_ae_part(job, afx, parts_dir, part_seq, clips, lease,
                                                 parts_run)
                        part_seq += 1
                        if started is None:
                            _lease_drop(job, lease)
                        else:
                            parts_run.append(started)
                            _sync_procs(job, parts_run)
                    else:
                        _lease_drop(job, lease)
                elif st in ("cancelled", "closed"):
                    _lease_drop(job, waiting)
                    waiting = None
            # 4) Новая аренда: есть готовые, частей меньше потолка, ждущей аренды нет.
            if waiting is None and ready and len(parts_run) < ceiling:
                remaining = len(ready) + len(pending)
                units = min(len(ready), max(1, math.ceil(remaining / float(ceiling))))
                waiting = model_service.Lease("ae_build", job=tag, units=float(units)).open()
                with job.lock:
                    job.leases.append(waiting)
            # 5) Конец: все ролики либо в частях, либо упали; ни одной части и аренды не идёт.
            if not pending and not ready and waiting is None and not parts_run:
                finished = True
                break
            _time.sleep(PIPELINE_TICK_S)
    finally:
        if not finished:
            _abort_pipeline(job, tag, parts_run)
        pool.shutdown(wait=True, cancel_futures=True)
    if job["cancel"]:
        _stop_tail(job, parts_dir)
        return
    # Файл для человека: все удачные исходники по порядку роликов (как раньше).
    ok_tl = [tl[i] for i in sorted(tl) if tl[i].get("src")]
    if not ok_tl:
        # Ни один ролик не собрался — пустой общий .jsx не пишем: он ввёл бы в заблуждение.
        job.emit("Ничего не собралось — рендер не запускался")
        return
    texts = []
    for r in ok_tl:
        with open(r["src"], encoding="utf-8-sig") as fh:
            texts.append(fh.read())
    atomic_text_write(combined_jp, TIMELINE_SEP.join(texts), encoding="utf-8-sig")
    job.emit("  -> {path}", path=combined_jp)
    jsx_dur = t_build_end - t_jsx_start
    if not parts_ok:
        job.emit("Ни одна часть проекта не собралась — рендер остановлен.")
        return
    # Порядок: части — по первому ролику, композиции — по порядку роликов набора.
    parts_ok.sort(key=lambda p: min(c[0] for c in p["clips"]))
    good_all = sorted((c for p in parts_ok for c in p["clips"]), key=lambda c: c[0])
    good = [(c[1], c[2], c[3], c[4]) for c in good_all]
    # Слияние удачных частей — существующий мастер слияния.
    from core.xml2ae.build import _write_merge_master
    job.emit("--- слияние частей проекта ({n} частей) ---", n=len(parts_ok))
    merge_jsx = os.path.join(od, "render_merge.jsx")
    merge_aelog = os.path.join(od, "reelsi_batch.merge.aelog.txt")
    remove_stale_aelog(merge_aelog)
    _write_merge_master(merge_jsx, aep_path, merge_aelog, [p["aep_path"] for p in parts_ok],
                        [g[1] for g in good], render_dir)
    merge_rc = run_proc_merge(job, afx, merge_jsx, merge_aelog, aep_path)
    if job["cancel"]:
        _stop_tail(job, parts_dir)
        return
    if merge_rc != 0 or not aep_updated_by_run(aep_path, aep_mtime):
        if os.path.isfile(aep_path) and not aep_updated_by_run(aep_path, aep_mtime):
            job.emit("  {path} остался от прошлого прогона — слияние не пересохранило проект "
                     "этим прогоном (см. reelsi_batch.merge.aelog.txt).", path=aep_path)
        job.emit("  НЕТ {path} — слияние завершилось с ошибкой (rc={rc}). Рендер пропущен.",
                 path=aep_path, rc=merge_rc)
        for c in good_all:
            item_fail(job, job.lock, c[1],
                      "слияние проектов не выполнилось (см. reelsi_batch.merge.aelog.txt)",
                      bucket="failed")
        return
    shutil.rmtree(parts_dir, ignore_errors=True)
    aep_dur = _time.time() - t_build_end
    # aerender — под арендой ae_render: сервис выдаст её, когда рендер влезет в память.
    with job.lock:
        for it in job.get("items", []):
            if it.get("stage") != "error":
                it["stage"] = "wait"
        job["cur"] = ""
    lease = _lease_acquire(job, "ae_render", float(len(good)), on_wait=_wait_note(job, "рендер"))
    if lease is None:
        _stop_tail(job, parts_dir)
        return
    try:
        with job.lock:
            job["stage_label"] = "рендер"
            job["stage_done"] = 0
            job["stage_total"] = len(good)
            job["pct"] = max(job.get("pct") or 0.0, p_aep_end)
        job.emit("--- рендер набора (aerender -project), композиций: {n} ---", n=len(good))
        aep_call, aep_why = aep_call_path(aep_path)
        if aep_why:
            job.emit("  короткое имя для {name} не вышло (том без 8.3-имён) — рендерю копию {alt_name}",
                     name=os.path.basename(aep_path), alt_name=os.path.basename(aep_call))
        t_rnd_start = _time.time()
        # Код aerender не нужен: успех каждой композиции — по файлу .mov (rendered_ok), ниже.
        run_proc_batch(job, aer, aep_call, [(s, cn, fr) for s, cn, _j, fr in good], render_dir,
                       p_aep_end=p_aep_end, t_render_base=t_rnd_base, has_stats=has_stats)
        render_dur = _time.time() - t_rnd_start
    finally:
        _lease_drop(job, lease)
    if aep_why:
        try:
            os.remove(aep_call)
        except OSError:
            pass  # служебную копию .aep уже убрали
    if job["cancel"]:
        _stop_tail(job, parts_dir)
        return
    if job["result"] and not job["failed"]:
        save_render_stats(len(good), jsx_dur, aep_dur, render_dur)


def get_free_ram_gb() -> float:
    """Свободная оперативная память машины в гигабайтах."""
    try:
        import psutil
        return float(psutil.virtual_memory().available) / (1024 ** 3)
    except Exception:
        pass  # psutil не установлен или недоступен — пробуем ctypes
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        windll = getattr(ctypes, "windll", None)
        if windll is not None and windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return float(stat.ullAvailPhys) / (1024 ** 3)
    except Exception:
        pass  # не-Windows или ошибка ctypes — откат на дефолтные 16 ГБ
    return 16.0


def resolve_ae_build_workers(n_clips: int, cfg_val: Any = None) -> int:
    """Определить число воркеров параллельной сборки AE (1..16).

    auto = min(3, n_clips, max(1, свободная RAM // 10 ГБ)).
    1 = прежний путь (один мастер-скрипт).
    """
    if n_clips <= 0:
        return 1
    if cfg_val is None:
        try:
            from core.aicut.config import ae_build_workers_cfg
            cfg_val = ae_build_workers_cfg()
        except Exception:  # конфиг не прочитан — «авто», как по умолчанию; число воркеров всё равно считается по RAM
            cfg_val = "auto"
    val_str = str(cfg_val).strip().lower()
    if val_str == "auto":
        ram_gb = get_free_ram_gb()
        ram_workers = max(1, int(ram_gb // 10))
        return max(1, min(3, n_clips, ram_workers))
    try:
        w = int(val_str)
        return max(1, min(w, n_clips))
    except (ValueError, TypeError):
        return 1


def start_part(job: RenderJob, afx: str, part: dict[str, Any]) -> None:
    """Запустить AfterFX -m -noui -r для одной части; поля proc/q/watch/seen/timelines — в part.

    Состояние процесса кладём в сам словарь части, а не в локальные переменные: слежение
    (poll_part) читает его по частям, и так одну часть можно вести отдельно от остальных.
    """
    p = spawn_piped(job, [afx, "-m", "-noui", "-r", part["master_call"]])
    part["proc"] = p
    part["q"] = pump_stdout(p) if p else None
    part["watch"] = StallWatch(job, p, "afx") if p else None
    part["seen"] = set()
    part["timelines"] = {"stems": [c[1] for c in part["clips"]], "built": 0}


def poll_part(job: RenderJob, part: dict[str, Any], by_jsx: dict[str, str], now: float) -> int:
    """Один такт слежения за частью: журнал мастера, stdout, сторож. Вернуть число НОВЫХ собранных таймлайнов.

    Порядок прежний: журнал → stdout → сторож. touch сбрасывает таймер простоя сторожа,
    поэтому и новая строка журнала, и строка stdout считаются признаком жизни процесса.
    """
    p = part.get("proc")
    if not p:
        return 0
    q = part.get("q")
    watch = part.get("watch")
    seen = part["seen"]
    timelines = part["timelines"]
    aelog = part["aelog_path"]

    seen_n = len(seen)
    new_n = tail_master_log(job, aelog, seen, by_jsx, timelines=timelines)
    if len(seen) != seen_n or new_n:
        if watch:
            watch.touch(now)

    if q:
        while True:
            try:
                line = q.get_nowait()
            except queue.Empty:
                break
            if line is None:
                break
            line = line.rstrip("\r\n")
            if line.strip():
                if watch:
                    watch.touch(now)
                job.emit(line)

    if watch:
        watch.check(now)
    return new_n


def run_proc_merge(job: RenderJob, afx: str, merge_jsx: str, merge_aelog: str, aep_path: str) -> int:
    """Запуск AfterFX -m -noui -r render_merge.jsx со сторожем простоя и разбором лога."""
    merge_call, _ = jsx_call_path(merge_jsx)
    p = spawn_piped(job, [afx, "-m", "-noui", "-r", merge_call])
    if p is None:
        return -1
    with job.lock:
        job.set_proc(p)
        job["stage_label"] = "слияние частей проекта"
    q = pump_stdout(p)
    watch = StallWatch(job, p, "afx")
    seen: set[str] = set()
    try:
        while True:
            if p.poll() is not None:
                break
            now = _time.time()
            if os.path.isfile(merge_aelog):
                try:
                    with open(merge_aelog, encoding="utf-8-sig", errors="replace") as fh:
                        for line in fh:
                            line = line.rstrip("\r\n")
                            if line and line not in seen:
                                seen.add(line)
                                watch.touch(now)
                                if line.startswith("REELSI-") or line.startswith("comp ok: ") or "ok" in line:
                                    job.emit("  [merge aelog] " + line)
                except OSError:
                    pass  # журнал пишется параллельно AfterFX — дочитаем на следующем тике
            while True:
                try:
                    q_line = q.get_nowait()
                except queue.Empty:
                    break
                if q_line is None:
                    break
                out_line = q_line.rstrip("\r\n")
                if out_line.strip():
                    watch.touch(now)
                    job.emit(out_line)
            if watch.check(now):
                break
            _time.sleep(0.5)
        if os.path.isfile(merge_aelog):
            try:
                with open(merge_aelog, encoding="utf-8-sig", errors="replace") as fh:
                    for line in fh:
                        line = line.rstrip("\r\n")
                        if line and line not in seen:
                            seen.add(line)
                            job.emit("  [merge aelog] " + line)
            except OSError:
                pass  # финальное дочитывание: файл мог быть удалён или заблокирован
    finally:
        rc = p.wait()
        drain_emit(job, q)
        release_proc(job, p)
    return rc


def tail_master_log(job: RenderJob, aelog: str, seen: set[str], by_jsx: dict[str, str], timelines: dict[str, Any] | None = None) -> int:
    """Дочитать файл-лог мастера с последнего места: evalFile ok/ОШИБКА -> живой прогресс
    этапа «AfterFX собирает проект». seen — уже обработанные строки.
    timelines — словарь состояния {"stems": [...], "built": 0} для режима «Один на всё»
. Возвращает число новых таймлайнов (при timelines) либо новых «evalFile ok»
    (для ETA сборки)."""
    try:
        if not os.path.isfile(aelog):
            return 0
        with open(aelog, encoding="utf-8-sig", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return 0
    new_ok = 0
    new_tl = 0
    if timelines is not None:
        stems = timelines.get("stems", [])
        total_tl = sum(1 for ln in lines if ln.rstrip("\r\n").startswith("таймлайн ok: "))
        prev_tl = timelines.get("built", 0)
        new_tl = max(0, total_tl - prev_tl)
        if new_tl:
            timelines["built"] = total_tl
            b = total_tl
            for idx, stem in enumerate(stems):
                if idx < b:
                    item_set(job, job.lock, stem, stage="built")
                elif idx == b:
                    item_set(job, job.lock, stem, stage="aep")
                else:
                    item_set(job, job.lock, stem, stage="wait")
            with job.lock:
                if b < len(stems):
                    job["cur"] = stems[b]
                else:
                    job["cur"] = ""
    for line in lines:
        line = line.rstrip("\r\n")
        if not line or line in seen:
            continue
        seen.add(line)
        if "evalFile ok: " in line:
            path = line.split("evalFile ok: ", 1)[1].strip()
            norm_p = os.path.abspath(path).replace("\\", "/")
            seen.add(norm_p)
            if timelines is None:
                new_ok += 1
                stem = by_jsx.get(norm_p) or by_jsx.get(path.replace("\\", "/"))
                if stem:
                    # ролик собран мастером — готов к рендеру; до aerender ставим aep
                    item_set(job, job.lock, stem, stage="aep")
                    with job.lock:
                        job["cur"] = stem
                    job.emit("собран: {stem}", stem=stem)
        elif "evalFile ОШИБКА: " in line:
            path = line.split("evalFile ОШИБКА: ", 1)[1].split(" — ")[0].strip()
            stem = by_jsx.get(path.replace("\\", "/"))
            if stem:
                item_fail(job, job.lock, stem,
                          "мастер не собрал ролик (evalFile ОШИБКА, см. лог мастера)",
                          bucket="failed")
        elif line.startswith("REELSI-MASTER") or line.startswith("comp ok: ") or line.startswith("таймлайн ok: "):
            job.emit("  [aelog] " + line)
    return new_tl if timelines is not None else new_ok


def run_proc_batch(job: RenderJob, aer: str, aep_call: str, comps: Sequence[Any], render_dir: str,
                    p_aep_end: float = PHASE_AEP_END, t_render_base: float = DEFAULT_RENDER_SEC,
                    has_stats: bool = False) -> int:
    """aerender для общего проекта: ДВА живых прогресса. comps —
    [(стем, имя_композиции, кадры), …]: стем адресует строку очереди, имя композиции —
    файл на диске, кадры — M для процента текущей композиции, когда aerender его
    не печатает, и для ETA.
    - имя текущей композиции: из строки «Output To:», запасной — по порядку;
    - кадры текущей композиции: из блока Start/End/Duration/Frame Rate,
      запасной — comp_frames из .jsx;
    - pct элемента: доля ТЕКУЩЕЙ композиции (parse_progress, кадры (N)/(N/M));
    - job["pct"]: общий по набору = (готовых + доля текущей) / всего — монотонно,
      без прыжка к 1.0 на «Finished composition» (это конец ОДНОЙ, а не всего);
    - job["cur"]: имя текущей композиции;
    - job["eta"]: ETA рендера в секундах (скользящая скорость за 30-60 с);
    - сторож простоя — те же константы и та же схема, что у одиночного `run_proc`:
    молчащий aerender снимается, причина идёт в лог и в failed."""
    p = spawn_piped(job, [aer, "-project", aep_call,
                          "-mem_usage", str(AERENDER_MEM_USAGE[0]), str(AERENDER_MEM_USAGE[1])])
    if p is None:
        return -1
    with job.lock:
        job.set_proc(p)
        job["stage_label"] = "рендер"
        job["stage_done"] = 0
        job["stage_total"] = len(comps)
        job["pct"] = max(job.get("pct") or 0.0, p_aep_end)
        if has_stats:
            job["eta"] = t_render_base
            job["eta_phase"] = t_render_base
            job["eta_total"] = t_render_base
            job["eta_preliminary"] = True
        else:
            job["eta"] = None
            job["eta_phase"] = None
            job["eta_total"] = None
            job["eta_preliminary"] = False
    if job["cancel"]:
        kill_proc(p)
    done_names = []          # стемы, чей .mov уже готов
    next_idx = 0             # индекс следующей композиции по порядку очереди
    cur_stem = None          # стем текущей композиции
    comp_frames = {s: fr for s, _cn, fr in comps}  # стем -> кадры (запасные из .jsx)
    total_frames = sum(comp_frames.values()) or 0
    done_frames = 0          # кадры уже готовых композиций
    hdr_dur, hdr_fps, hdr_start, hdr_end = None, None, None, None
    t_start = _time.time()
    samples = []             # (сек от старта, суммарно отрендеренных кадров)
    # Вывод читает ФОНОВЫЙ поток (`pump_stdout`), а главный цикл сторожит простой
    # Пока главный поток сидел в `for line in p.stdout`, молчащий
    # aerender — окно ошибки, зависший плагин, недоступный сетевой диск — держал джоб
    # «рендер идёт» неограниченно долго: сторож был только у одиночного `run_proc`,
    # хотя CHANGELOG обещает его и `aerender` на наборе.
    q = pump_stdout(p)
    watch = StallWatch(job, p, "aerender")

    def _handle(line: str) -> None:
        """Разбор одной строки aerender — ровно прежнее тело цикла. Обработчик ОДИН и
        на живой цикл, и на добирание хвоста после выхода/снятия процесса."""
        nonlocal total_frames, done_frames, cur_stem, next_idx
        nonlocal hdr_dur, hdr_fps, hdr_start, hdr_end
        line = line.rstrip("\r\n")
        if not line.strip():
            return
        watch.touch()
        job.emit(line)

        # Блок параметров композиции от AE
        m_dur = TC_DUR.search(line)
        if m_dur:
            hdr_dur = m_dur.group(1)
        fps_val = parse_frame_rate(line)
        if fps_val is not None:
            hdr_fps = fps_val
        m_start = TC_START.search(line)
        if m_start:
            hdr_start = m_start.group(1)
        m_end = TC_END.search(line)
        if m_end:
            hdr_end = m_end.group(1)

        ae_frames = None
        if hdr_dur and hdr_fps:
            ae_frames = parse_timecode(hdr_dur, hdr_fps)
        elif hdr_start and hdr_end and hdr_fps:
            sf = parse_timecode(hdr_start, hdr_fps)
            ef = parse_timecode(hdr_end, hdr_fps)
            if sf is not None and ef is not None and ef >= sf:
                ae_frames = ef - sf + 1

        # Имя текущей композиции — из «Output To:»
        out_to = parse_output_to(line)
        if out_to:
            stem = comp_to_stem(out_to, comps)
            if stem is not None and stem not in done_names:
                cur_stem = stem
                comp_name = next((_cn for _s, _cn, _fr in comps if _s == cur_stem), cur_stem)
                with job.lock:
                    job["cur"] = comp_name
                item_set(job, job.lock, cur_stem, stage="render")
                if ae_frames:
                    comp_frames[cur_stem] = ae_frames
                    total_frames = sum(comp_frames.values()) or 0

        if "Finished composition" in line or "Total Time Elapsed" in line:
            # имя композиции из маркера — в кавычках с точкой, см. finished_comp_name
            # ищем по нему ролик — это meta["name"], а НЕ стем .jsx
            name = finished_comp_name(line)
            stem = comp_to_stem(name, comps) if name else None
            if stem is None:
                stem = cur_stem
            if stem is None:
                # иначе — следующий по порядку очереди
                if next_idx < len(comps):
                    stem = comps[next_idx][0]
                    next_idx += 1
            if stem:
                comp_name = next((_cn for _s, _cn, _fr in comps if _s == stem), stem)
                frames = comp_frames.get(stem, 0)
                done_names.append(stem)
                done_frames += frames or 0
                mov = os.path.join(render_dir, comp_name + ".mov")
                item_done(job, job.lock, stem, mov, bucket="result")
                item_set(job, job.lock, stem, pct=1.0)
                job.emit("Готово: {path}", path=mov)
                # общий прогресс: готовых (включая только что) / всего — монотонно в диапазоне фазы 3
                with job.lock:
                    job["stage_done"] = len(done_names)
                    job["stage_total"] = len(comps)
                    render_frac = min(1.0, len(done_names) / float(len(comps)))
                    pct_step = p_aep_end + render_frac * (1.0 - p_aep_end)
                    job["pct"] = max(job.get("pct") or 0.0, min(1.0, pct_step))
                    job["stage_label"] = "рендер"
                    job["cur"] = ""
                cur_stem = None
                hdr_dur, hdr_fps, hdr_start, hdr_end = None, None, None, None
                return

        # Если cur_stem еще не определен по Output To: — запасной вариант по порядку
        if cur_stem is None:
            for _s, _cn, _fr in comps:
                if _s not in done_names:
                    cur_stem = _s
                    break
            if cur_stem:
                comp_name = next((_cn for _s, _cn, _fr in comps if _s == cur_stem), cur_stem)
                with job.lock:
                    job["cur"] = comp_name
                item_set(job, job.lock, cur_stem, stage="render")

        if cur_stem:
            if ae_frames and comp_frames.get(cur_stem) != ae_frames:
                comp_frames[cur_stem] = ae_frames
                total_frames = sum(comp_frames.values()) or 0

            cur_frames = comp_frames.get(cur_stem)
            comp_name = next((_cn for _s, _cn, _fr in comps if _s == cur_stem), cur_stem)
            pr = parse_progress(line, cur_frames)
            if pr is not None:
                item_set(job, job.lock, cur_stem, pct=pr)
                with job.lock:
                    job["cur"] = comp_name
                    job["stage_done"] = len(done_names)
                    job["stage_total"] = len(comps)
                    render_frac = min(1.0, (len(done_names) + pr) / float(len(comps)))
                    pct_step = p_aep_end + render_frac * (1.0 - p_aep_end)
                    job["pct"] = max(job.get("pct") or 0.0, min(1.0, pct_step))
                    job["stage_label"] = "рендер"
                    # ETA: скользящая скорость кадров/с за последние 30-60 с
                    if cur_frames:
                        now = _time.time()
                        rendered = done_frames + int(round((pr or 0) * cur_frames))
                        samples.append((now - t_start, rendered))
                        if len(samples) > 1:
                            while samples and (now - t_start) - samples[0][0] > ETA_WINDOW:
                                samples.pop(0)
                        if (now - t_start) >= 15.0 and len(samples) > 1:
                            eta_calc = eta_secs(samples, total_frames, rendered)
                            if eta_calc is not None:
                                job["eta"] = eta_calc
                                job["eta_phase"] = eta_calc
                                job["eta_total"] = eta_calc
                                job["eta_preliminary"] = False
                        elif has_stats:
                            rem_frac = max(0.0, 1.0 - render_frac)
                            job["eta"] = rem_frac * t_render_base
                            job["eta_phase"] = rem_frac * t_render_base
                            job["eta_total"] = rem_frac * t_render_base
                            job["eta_preliminary"] = True

    try:
        while True:
            got = True
            try:
                ln = q.get(timeout=0.5)
            except queue.Empty:
                got = False          # тишина в очереди — простой проверяем ниже, не выходим
                ln = None
            now = _time.time()
            if watch.check(now):
                break
            if not got:
                continue             # строк не было — простой уже проверен
            if ln is None:
                break                # метка конца stdout: процесс отработал — ждём выход
            _handle(ln)
    finally:
        rc = p.wait()
        # Хвост вывода: после снятия по простою или «Стопу» последние строки aerender
        # (в том числе «Finished composition») ещё лежат в трубе и в очереди насоса.
        # Ждём метку конца stdout, но не дольше двух секунд: насос-демон не должен
        # держать джоб.
        deadline = _time.time() + 2.0
        while True:
            try:
                ln = q.get(timeout=0.1) if _time.time() < deadline else q.get_nowait()
            except queue.Empty:
                break
            if ln is None:
                deadline = 0.0      # stdout закрыт — дальше только остаток очереди
                continue
            _handle(ln)
        release_proc(job, p)
    with job.lock:
        job["eta"] = None      # рендер кончился — оценку гасим
        job["eta_phase"] = None
        job["eta_total"] = None
        job["stage_done"] = len(done_names)
        if done_names and len(done_names) == len(comps):
            job["pct"] = 1.0
    # композиции, чей .mov так и не появился — item_fail (aerender мог споткнуться)
    stall_reason = ("aerender не отвечает %d минут — прогон снят (сторож простоя)"
                    % (AE_STALL_KILL_SEC // 60))
    for stem, comp_name, _fr in comps:
        if stem not in done_names:
            mov = os.path.join(render_dir, comp_name + ".mov")
            if rendered_ok(mov):
                item_done(job, job.lock, stem, mov, bucket="result")
            else:
                item_fail(job, job.lock, stem,
                          stall_reason if watch.stalled
                          else "aerender не отрендерил (см. вывод aerender выше)",
                          bucket="failed")
    return AE_STALLED if watch.stalled else rc


def _child_registrar(job: RenderJob) -> Callable[[Any], None]:
    """Дверь «запомни ребёнка встроенного рендера»: по этому списку работает «Стоп».

    Дети встроенного рендера — node-съёмщик (а с ним и его Chrome) и ffmpeg куска со
    склейкой. Список живёт в том же поле, что у AE-ветки (`job.procs`), и гасится тем
    же путём (`render_kill` -> `kill_proc`): до этого «Остановить» на встроенном
    рендере не гасило НИЧЕГО, потому что render_kill знал только AfterFX/aerender, а
    «Стоп» был виден рендеру лишь между кадрами.

    Копим под замком джоба: список читает чужой поток (`/api/cancel`), и без замка он
    мог прочитать его ровно посередине правки.
    """
    def add(proc: Any) -> None:
        with job.lock:
            job.procs.append(proc)
    return add


def run_render_builtin(job: RenderJob, norm: Sequence[dict[str, Any]], outdir: str | None,
                       render_dir: str, host: str = "") -> None:
    """Рендер ВСТРОЕННЫМ движком: кадры рисует наш же предпросмотр (`core/webrender`).

    Это второй движок «Собрать и отрендерить»: тот же набор клипов, та же папка вывода,
    та же очередь этапов и то же окно прогресса, что у AE, — отличается только движок.
    After Effects при этом не нужен вовсе (его и не ищем).

    Почему один клип за раз, хотя набор — это набор: у встроенного движка каждый ролик
    снимается своей страницей и своим Chrome, и параллелить их значило бы делить один
    GPU между несколькими съёмщиками (а на Windows переполнение VRAM вешает машину).
    Правило рендер-пути то же, что в AE-ветке: несколько клипов — ОДНА очередь.

    Замок видеокарты берётся по КОДЕКУ (`codec_gpu_lock`): NVENC карту занимает и его
    замок остаётся, а Quick Sync, AMF и процессор — нет, и такой рендер идёт рядом с
    чужим запеканием голоса, не дожидаясь его.

    `host` — адрес запущенного сервера (его берёт `request.host` в api/render.py):
    план сцены, тело сборки и прокси живут там, а зашивать адрес нельзя — у
    изолированного профиля и у копии на другом порту он свой.

    Весь рендер идёт под арендой `web_render` (SV6b): кадры снимает Chrome, кодирует ffmpeg,
    и это та же внешняя нагрузка, что aerender. Без аренды сервис моделей не знал бы о ней и
    отдавал бы видеопамять своим счётам. Ждём допуска здесь же; «Стоп» в ожидании — не стартуем.
    """
    lease = _lease_acquire(job, "web_render", float(len(norm)),
                           on_wait=_wait_note(job, "рендер без AE"))
    if lease is None:
        job.emit("⏹ Остановлено")
        mark_stopped_waits(job)
        return
    try:
        _render_builtin_clips(job, norm, outdir, render_dir, host)
    finally:
        _lease_drop(job, lease)


def _render_builtin_clips(job: RenderJob, norm: Sequence[dict[str, Any]], outdir: str | None,
                          render_dir: str, host: str = "") -> None:
    """Тело встроенного рендера по клипам: вызывается только под арендой `web_render`."""
    from core import encoders, webrender
    from core.gpulock import codec_gpu_lock
    total_n = len(norm)
    host = host or os.environ.get("REELSI_HOST") or webrender.DEFAULT_HOST
    job.emit("=== Рендер без AE (встроенный): {count} файл(ов), папка вывода: {dir} ===",
             count=total_n, dir=render_dir)
    # Кодек мастера выбирается ЗДЕСЬ, а не внутри рендера: по нему решается, брать ли
    # замок видеокарты, и второй выбор кодека — это второй ответ «NVENC или нет».
    codec = encoders.pick("master")
    with job.lock:
        job["stage_label"] = "рендер без AE"
        job["stage_done"] = 0
        job["stage_total"] = total_n
        job["pct"] = 0.0
        job["ae"] = ""
        job["eta"] = None
        job["eta_phase"] = None
        job["eta_total"] = None
        job["eta_preliminary"] = False
    os.makedirs(render_dir, exist_ok=True)
    for i, j in enumerate(norm):
        if job["cancel"]:
            job.emit("⏹ Остановлено")
            mark_stopped_waits(job)
            return
        stem = os.path.splitext(os.path.basename(j["xml_path"]))[0]
        mov = os.path.join(render_dir, stem + ".mp4")
        with job.lock:
            job["cur"] = stem
            job["stage_done"] = i
            job["stage_total"] = total_n
            job["pct"] = max(0.0, min(1.0, i / float(total_n or 1)))
            # Дети ЭТОГО клипа: прошлый клип уже доснят, его процессы погашены, и в
            # списке «Стоп» им делать нечего.
            job.procs = []
        item_set(job, job.lock, stem, stage="render")
        job.emit("--- {stem}: рендер без AE -> {out} ---", stem=stem, out=mov)
        try:
            # Замок видеокарты берётся ТОЛЬКО под NVENC (`codec_gpu_lock`): Quick Sync,
            # AMF и процессор карту NVIDIA не занимают, и ждать им чужой RoFormer нечего —
            # ровно на этом владелец и спотыкался («выбран другой кодек, а он ждёт»).
            # Кадры рисует Chrome — это не CUDA-модель и не сессия кодека: на карте это
            # сотни мегабайт, а не гигабайты модели, и делить с ней нечего.
            with codec_gpu_lock(codec.args[1], "рендер без AE", emit=job.emit):
                webrender.render(
                    j["xml_path"], mov,
                    body={k: v for k, v in j.items() if k != "xml_path"},
                    host=host, cancel=lambda: bool(job["cancel"]),
                    emit=_builtin_progress(job, i), codec=codec,
                    on_child=_child_registrar(job))
        except ReelsiError:
            raise
        except SystemExit as e:
            txt = sysexit_text(e)
            job.emit("  ОШИБКА рендера: {err}", err=txt)
            item_fail(job, job.lock, stem, txt, bucket="failed")
            continue
        except Exception as e:
            job.emit("  ОШИБКА рендера: {err}", err=str(e))
            item_fail(job, job.lock, stem, str(e), bucket="failed")
            continue
        finally:
            # Список «Стоп» — на один клип: у доснятого процесса гасить нечего, а
            # мёртвые объекты в списке только путали бы уборку.
            with job.lock:
                job.procs = []
        if job["cancel"]:
            item_fail(job, job.lock, stem, "остановлено", bucket="failed")
            job.emit("⏹ Остановлено")
            mark_stopped_waits(job)
            return
        # «Готово» — по факту файла, а не по коду возврата: код 0 при пустом выходе
        # уже ловился в AE-ветке (aerender врал так же).
        if not os.path.isfile(mov) or os.path.getsize(mov) == 0:
            job.emit("  файла нет — смотри лог выше")
            item_fail(job, job.lock, stem, "файл не собрался", bucket="failed")
            continue
        item_done(job, job.lock, stem, mov, bucket="result")
        with job.lock:
            job["stage_done"] = i + 1
            job["pct"] = (i + 1) / float(total_n or 1)
        job.emit("Готово: {path}", path=mov)


def _builtin_progress(job: RenderJob, index: int) -> Any:
    """Дверь лога для встроенного рендера: строки в лог джоба + процент по кадрам.

    Кадры рендер печатает строкой «кадр N/M» — по ней и считается прогресс клипа:
    `pct` джоба идёт от клипов (i/total), а внутри клипа очередь этапов показывает
    долю кадров. Номер кадра в строке — СУММА готовых кадров всех кусков рендера
    (core.webrender._Progress), поэтому доля монотонна и не скачет между
    экземплярами Chrome. Без этого полоса стояла бы на месте весь клип.

    Форму разбирает ТОЛЬКО эта дверь, и форма у неё одна: сырой счётчик куска
    съёмщик печатает иначе (`кусок N: кадр a/b`, capture.mjs). Раньше обе строки
    выглядели одинаково, и процент клипа ходил вверх-вниз: суммарная строка давала
    19 %, а следом пришедшая сырая от отставшего куска — 5 %.
    """
    def emit(line: str = "", /, **vars: Any) -> None:
        m = _FRAME_RE.match(line)
        if m:
            n, total = int(m.group(1)), int(m.group(2))
            if total > 0:
                with job.lock:
                    items = job.get("items") or []
                    if 0 <= index < len(items):
                        items[index]["pct"] = max(0.0, min(1.0, n / float(total)))
                # В лог — каждая сотая часть, а не каждый кадр: 60 строк в секунду
                # вытеснили бы из лога всё остальное.
                if n % max(1, total // 20) and n != total:
                    return
        job.emit(line, **vars)
    return emit


# Строка прогресса РОЛИКА («кадр 12/180») — формат в одном месте: печатает её
# core/webrender._Progress (сумма готовых кадров всех кусков), разбирает эта дверь.
# Сырой счётчик куска съёмщика (capture.mjs) печатается ДРУГОЙ формой нарочно
# («кусок 3: кадр 79/1590»): раньше он подходил под эту же регулярку и уводил
# процент клипа назад — отставший кусок возвращал полосу с 19 % на 5 %.
_FRAME_RE = re.compile(r"^кадр\s+(\d+)/(\d+)$")


# --------------------------------------------------------------------------- #
# Выбор движка и подготовка задания
# --------------------------------------------------------------------------- #
# Движки рендера: DEFAULT_ENGINE — прежний путь (AfterFX + aerender), BUILTIN_ENGINE —
# рендер без After Effects (кадры снимает наш же предпросмотр, см. run_render_builtin).
DEFAULT_ENGINE = "ae"
BUILTIN_ENGINE = "builtin"
RENDER_ENGINES: tuple[str, ...] = (DEFAULT_ENGINE, BUILTIN_ENGINE)
# Заголовок задания в журнале — следствие выбора движка, а не знание роута: обе строки
# лежат ключами в static/i18n/en.json, по ним фронт подписывает окно прогресса.
_ENGINE_TITLES: dict[str, str] = {DEFAULT_ENGINE: "Рендер AE", BUILTIN_ENGINE: "Рендер без AE"}


@dataclass(frozen=True)
class RenderTask:
    """Задание рендера, разобранное из тела запроса: чем рендерить, куда и по какому адресу.

    engine — выбранный движок; render_dir — папка вывода (уже создана); outdir — папка
    сборки .jsx (пусто — рядом с исходным .xml); host — адрес ЗАПУЩЕННОГО сервера: он
    нужен встроенному движку (план сцены, тело сборки и прокси живут на сервере); title —
    заголовок задания в журнале.
    """

    engine: str
    render_dir: str
    outdir: str
    host: str
    title: str


def prepare_render_task(engine: str = "", render_dir: str = "", outdir: str = "",
                        host: str = "") -> RenderTask:
    """Выбор движка и подготовка задания рендера — то, что нужно ДО запуска потока.

    Роут принимает запрос и отдаёт ответ: он только вынимает строки из тела (`jstr`),
    а «каким движком, в какую папку и по какому адресу» решается здесь, рядом с
    диспетчером (`run_render_job`), которого эти же значения и кормят.

    Пустой `engine` — прежний AE-путь; неизвестное значение — отказ
    (`render_engine_bad`), а не молчаливый переход на AE: иначе опечатка в теле
    запроса тихо рендерила бы другим движком.

    Папку вывода создаём сразу: пишут в неё оба движка, и `.jsx` вписывает её
    абсолютным путём константой — не создай мы её здесь, сборка упала бы уже в
    потоке, где ошибку некому вернуть в ответ.

    Встроенному движку нужен ЗАПУЩЕННЫЙ сервер: `host` берётся из самого запроса
    (`request.host`), а не зашивается — у изолированного профиля и у копии на другом
    порту он свой.
    """
    eng = (engine or "").strip().lower() or DEFAULT_ENGINE
    if eng not in RENDER_ENGINES:
        raise ReelsiError(umsg("render_engine_bad",
                               f"Неизвестный движок рендера: {eng}", engine=eng))
    folder = (render_dir or "").strip().strip('"') or default_render_dir()
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as e:
        raise ReelsiError(umsg("render_outdir",
                               f"не создать папку вывода: {folder} — {e}",
                               dir=folder, err=str(e)))
    return RenderTask(engine=eng, render_dir=folder, outdir=(outdir or "").strip().strip('"'),
                      host=host, title=_ENGINE_TITLES[eng])


def run_render_job(job: RenderJob, norm: Sequence[dict[str, Any]], outdir: str | None,
                   render_dir: str, engine: str = "ae", host: str = "") -> None:
    """Диспетчер рендера по ДВИЖКУ.

    `engine == "builtin"` (встроенный) — рендер без After Effects: кадры снимает наш же
    предпросмотр, звук сводится по плану сцены (см. `run_render_builtin`). Любое другое
    значение — AE-путь: набор из ОДНОГО ролика идёт как раньше (`run_render_single`),
    набор из нескольких — конвейером `run_render_combined` (один общий Reelsi_all.jsx).

    Сервис моделей здесь больше НЕ гасится: рендер берёт аренды `ae_build` и `ae_render`,
    и сервис сам выгружает простаивающие модели, когда аренде нужна память (SV4). Метка
    задания (`job.tag`) — одна на прогон: по ней «Стоп» снимает ждущие вызовы сервиса.
    """
    tag = "render-" + uuid.uuid4().hex[:12]
    job.tag = tag
    # Приёмник журнала — строка «жду ресурсы» в лог рендера, когда его вызов стоит в очереди.
    with model_service.job_scope(tag, emit=job.emit):
        try:
            if not norm:
                job.emit("Набор пуст")
                return
            items_init(job, job.lock,
                       [os.path.splitext(os.path.basename(j["xml_path"]))[0] for j in norm])
            builtin = str(engine or "").strip().lower() == BUILTIN_ENGINE
            if builtin:
                run_render_builtin(job, norm, outdir, render_dir, host=host)
                return
            if len(norm) <= 1:
                run_render_single(job, norm, outdir, render_dir)
                return
            job.emit("=== Рендер AE: {count} файл(ов) в общий проект, папка вывода: {dir} ===",
                  count=len(norm), dir=render_dir)
            if job["cancel"]:
                mark_stopped_waits(job)
                return
            run_render_combined(job, norm, outdir, render_dir)
        except (ReelsiError, SystemExit) as e:
            # Последний рубеж диспетчера: тот же путь провала, что у Exception ниже, но в
            # лог и job["failed"] уходит понятный текст из umsg.
            txt = sysexit_text(e)
            log.error("Рендер прерван: %s", txt)
            job.emit("ОШИБКА: {err}", err=txt)
            with job.lock:
                job["failed"].append({"name": "рендер", "reason": txt})
        except ReelsiError: raise
        except Exception:
            log.exception("Сбой в потоке рендера")
            import traceback
            job.emit("ОШИБКА:\n{tb}", tb=traceback.format_exc().strip().splitlines()[-1])
            with job.lock:
                job["failed"].append({"name": "рендер", "reason": "внутренняя ошибка"})
        finally:
            # Аренды, что остались открытыми (сбой посреди конвейера), — отпустить.
            for lease in list(job.leases):
                _lease_drop(job, lease)
            with job.lock:
                job.update(running=False, done=True, cur="",
                            pct=(1.0 if job["result"] and not job["failed"] else (job["pct"] or 0)))
            # Журнал заданий: рендер закрыт. Раньше состояние жило только в
            # памяти, и после перезапуска сервера оборванный рендер выглядел как «не было».
            journal_finish(job)
