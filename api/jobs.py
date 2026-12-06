# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Джобы нарезки: запуск, отмена, статус.

Здесь живёт CURPROC — хэндл подпроцесса omni_cut. Он тут, а не в _core, намеренно:
CURPROC ПЕРЕПРИСВАИВАЕТСЯ (global), а `from ._core import CURPROC` связал бы имя один
раз, и «Стоп» убивал бы None вместо процесса. Читают его только run_omnicut_job и
_kill_curproc — оба здесь.
"""
import os, queue, threading, time, traceback, subprocess, shutil, tempfile
import concurrent.futures
from typing import Any, Sequence
from flask import request, jsonify, Response
from core import cutstages
from core import jobstate
from core import paths as _paths
from core.speakers import all_speakers
from ._core import (DEFAULT_BASE, JOB, LOCK, app_out_dir, bp, emit, is_reelsi_target, item_done,
                    item_fail, item_set, items_init, job_busy_text, job_finish,
                    job_start, job_tag, job_thread, jstr,
                    journal_interrupted, kill_tree, set_progress,
                    set_stalled, sysexit_text, task_popen_kwargs, umsg_err)
from core import model_service
from core.jobstate import pump_stdout
from core.umsg import ReelsiError, umsg
from core.app_meta import child_env, module_cmd
from core.applog import get_logger
from .videogen import VJOB, VLOCK

log = get_logger("reelsi.jobs")
CURPROC: subprocess.Popen[Any] | None = None          # текущий subprocess задачи (omni_cut) — чтобы «Стоп» мог убить дерево
CURWORK: list[str] = []            # рабочие каталоги задачи (omnicut_*, gigaamcut_*): omni_cut печатает
                        # их маркером WORK_DIR= в stdout, а _kill_curproc удаляет — иначе
                        # WAV камер (сотни МБ) переживают «Стоп» в %TEMP%. Путь проверяется
                        # is_safe_work_dir: ту же строку печатает ответ модели — см. там
# Реестры параллельных подпроцессов: ключ — порядковый номер (i) ролика.
# CURPROC/CURWORK остаются для обратной совместимости (k==1 и тесты).
CURPROCS: dict[int, subprocess.Popen[Any]] = {}
CURWORKS: dict[int, list[str]] = {}
# Замок записи прогресса пула. set_progress берёт LOCK сам, а LOCK нереентерабельный:
# звать его под `with LOCK` нельзя — поток виснет навсегда (самодедлок). Но и просто
# вынести вызов за LOCK мало: два ролика, кончающихся почти одновременно, писали бы
# прогресс вразнобой — отставший счётчиком мог лечь последним, и в статусе застревало
# бы «2 из 3». Поэтому счёт и запись идут одной критической секцией: PROGRESS_LOCK
# берётся РАНЬШЕ LOCK и только ради этого — обратного порядка в файле нет.
PROGRESS_LOCK = threading.Lock()
# Сторож простоя процесса нарезки: молчит дольше — в статус идёт флаг
# stalled и строка в лог, но процесс НЕ убивается. Долгая ASR (GigaAM на 40-минутной
# камере) молчит законно, и снимать её по тишине значило бы терять готовую работу.
# Константа, а не настройка: значение про реальные тайминги моделей, а не про вкус.
CUT_STALL_S = 20 * 60


def build_pairs(camdirs: Sequence[str], names_list: Sequence[Sequence[str]]) -> list[list[str]]:
    """Очередь (ИМЕНА файлов) + папки камер -> полные пути, с проверкой, что файлы есть.

    Очередь хранит только имена, папка приезжает отдельно — значит пара «очередь от
    одного спикера, папка от другого» склеивается в путь, которого нет, и это молча
    доезжало до ffmpeg. Тот падал кодом -2 (в отчёте — «код 1: CalledProcessError …
    4294967294»), и по логу нельзя было понять, что дело в папке (жалоба 2026-08-20:
    очередь Адилета, папка «камера1»). Проверяем ЗДЕСЬ и говорим прямым текстом."""
    if any(len(names) > len(camdirs) for names in names_list):
        raise ReelsiError(umsg("queue_desync",
            "Рассинхрон очереди: файлов в паре больше, чем папок камер"))
    pairs = [[os.path.join(camdirs[k], names[k]) for k in range(len(names))]
             for names in names_list]
    if not pairs:
        raise ReelsiError(umsg("queue_empty", "Очередь пуста"))
    missing = [p for cams in pairs for p in cams if p and not os.path.isfile(p)]
    if missing:
        lst = "; ".join(missing[:3]) + (f" (и ещё {len(missing) - 3})" if len(missing) > 3 else "")
        raise ReelsiError(umsg("queue_file_missing",
            f"Файла из очереди нет в папке камеры: {lst}. "
            "Очередь хранит только имена — проверьте папки камер.", path=lst))
    return pairs


def is_safe_work_dir(path: Any) -> bool:
    """Похож ли путь из строки `WORK_DIR=` на рабочий каталог нарезки.

    Маркер печатают свои же движки (core/omni_cut.py, core/gigaam_cut/pipeline.py),
    но в тот же stdout уходит и СЫРОЙ ответ модели: перевод строки в `notes` давал
    строку «WORK_DIR=<любой путь>», она попадала в CURWORK, и «Стоп» сносил этот
    путь целиком через shutil.rmtree. Поэтому пускаем дальше
    только каталог, который движок реально создаёт: tempfile.mkdtemp(prefix=…) —
    realpath лежит ПРЯМО в temp (никаких «..» и симлинков наружу) и имя начинается
    с omnicut_ или gigaamcut_. Всё прочее — обычная строка лога.
    """
    if not isinstance(path, str) or not path.strip():
        return False
    try:
        real = os.path.realpath(path.strip())
        tmp = os.path.realpath(tempfile.gettempdir())
    except (OSError, ValueError):
        return False
    if os.path.dirname(real) != tmp:
        return False
    return os.path.basename(real).startswith(("omnicut_", "gigaamcut_"))


def _kill_curproc() -> None:
    """Убить текущий subprocess вместе с детьми (omni_cut порождает omni_asr — им VRAM),
    и убрать его рабочие каталоги (см. CURWORK). Дерево убивает общая `_core.kill_tree`:
    раньше та же функция была скопирована здесь третьим экземпляром.
    При параллельном режиме (k > 1) убивает ВСЕ живые процессы из реестра CURPROCS."""
    with LOCK:
        p = CURPROC
        works = list(CURWORK)
        # Реестры параллельных подпроцессов
        reg_procs = list(CURPROCS.values())
        reg_works_all: list[str] = []
        for wl in CURWORKS.values():
            reg_works_all.extend(wl)
        CURPROCS.clear()
        CURWORKS.clear()
    if p and p.poll() is None:
        kill_tree(p)
    for rp in reg_procs:
        if rp.poll() is None:
            kill_tree(rp)
    for w in works + reg_works_all:          # temp-каталоги задачи (WAV камер и вырезок)
        shutil.rmtree(w, ignore_errors=True)


def _mark_stopped_waits() -> None:
    """«Стоп» по JOB["cancel"]: файлам, до которых работа не дошла (stage="wait"),
    проставить stage="stopped", чтобы очередь показывала их «остановлено», а не «в очереди»."""
    with LOCK:
        for it in JOB.get("items", []):
            if it.get("stage") == "wait":
                it["stage"] = "stopped"


def cut_engine_label(engine: str) -> str:
    """Короткое имя ASR-движка для подписи шага: «GigaAM-v3 (RU, CTC)» -> «GigaAM-v3».

    Подпись шага нарезки называла движок всегда «Omni», даже когда режет GigaAM
    (движок берётся из active_cut_asr, см. aicut.cut_asr_engine) — по этой строке
    человек понимает, чем именно его режут. Уточнения каталога в скобках
    отбрасываем: строка сама заключена в скобки («ИИ-нарезка (… + LLM)»).
    Неизвестный движок отдаём как есть."""
    try:
        from core import asr_backends
        meta = asr_backends.engine_meta(engine) or {}
        label = str(meta.get("label") or "")
    except ReelsiError: raise
    # подпись движка — косметика строки статуса: без неё показываем сам id движка
    except Exception:
        label = ""
    return label.split(" (")[0].strip() or engine


def run_omnicut_job(outdir: str, pairs: list[list[str]], model: str | None = None, draft: bool = True, speaker: str | None = None, dedupe: bool | None = None, stages: dict[str, Any] | None = None, votes: int | None = None) -> None:
    """ИИ-нарезка через omni_cut.py (движок нарезки + LLM) — как subprocess, стримим лог.
    stages — словарь ступеней нарезки; если задан, draft и dedupe берутся из него.
    draft — параметр сохранён для совместимости сигнатуры, в теле ни на что не влияет.
    Самопроверка стыков, Omni-ревью и SSM убраны 2026-10-24 вместе с кодом: без вызова
    их флаги и переключатели ничего не делали, поэтому в omni_cut они больше не передаются.
    speaker — профиль спикера (speakers/*.json): свои пороги нарезки под его
    студию и говор.
    dedupe — чистка дублей кодом: None = не передавать флаг (работает профиль
    спикера); явный bool перекрывает профиль спикера (см. omni_cut --dedupe/--no-dedupe)."""
    global CURPROC, CURWORK       # CURWORK тоже ПЕРЕПРИСВАИВАЕТСЯ ниже: без global он
                                  # становился локальным на всю функцию, и WORK_DIR=
                                  # копился в списке, которого _kill_curproc не видит —
                                  # «Стоп» молча оставлял WAV камер в %TEMP%
    try:
        raw_stages = dict(stages) if stages is not None else {}
        if stages is None:
            raw_stages["draft"] = draft
            if dedupe is not None:
                raw_stages["dedupe"] = dedupe
        # черновик был производной Omni-ревью (удалён 2026-10-24) — черновика
        # на сервере нет; прежнее поведение сохраняем явно
        raw_stages["draft"] = False

        norm_stages, _ = cutstages.normalize(raw_stages)
        os.makedirs(outdir, exist_ok=True)
        try:
            from core import draftrender
            draftrender.clean_tmp(outdir, emit=emit)   # авто-очистка _tmp перед новой нарезкой
        except ReelsiError: raise
        except Exception:
            pass  # уборка _tmp не удалась — нарезку из-за мусора не останавливаем
        # Очередь этапов по стемам набора: заводим ДО начала цикла, все — wait.
        items_init(JOB, LOCK, [os.path.splitext(os.path.basename(cams_i[0]))[0] for cams_i in pairs])

        from core import aicut
        k = aicut.cut_parallel_width(len(pairs))
        # Чем РЕЖЕТ этот прогон — в подпись шага. Раньше там всегда стояло «Omni»,
        # хотя движок слуха берётся из active_cut_asr (может быть GigaAM).
        cut_engine = cut_engine_label(aicut.cut_asr_engine(emit=emit))
        if k > 1:
            emit("ИИ-нарезка: {k} ролика одновременно", k=k)
        done_count = 0     # счётчик завершённых роликов (под LOCK)
        stall_count = 0    # счётчик МОЛЧАЩИХ роликов (под LOCK): флаг «нарезка молчит»
                           # ставится по нему, а не каждым подпроцессом своим set_stalled

        def _stall_mark(silent: bool) -> None:
            """Ролик замолчал (True) или снова заговорил/кончился (False).

            Флаг «нарезка молчит» держим счётчиком, а не по-роликовым флагом: при k > 1
            он мигал — один подпроцесс ставил set_stalled(True), сосед в это же время
            снимал его своим False, и сторож простоя показывал «тишина кончилась»,
            пока молчал первый ролик. Один молчит — флаг стоит.

            set_stalled зовём ВНЕ LOCK: он берёт тот же самый замок сам
            (jobstate.set_stalled(JOB, LOCK, …)), а LOCK не реентерабельный — вызов
            под ним повесил бы поток навсегда.
            """
            nonlocal stall_count
            with LOCK:
                if silent:
                    stall_count += 1
                elif stall_count:
                    stall_count -= 1
                flag = stall_count > 0
            set_stalled(flag)

        def _one(i: int, cams_i: list[str]) -> None:
            """Один ролик ИИ-нарезки. Вынесена из цикла без изменения логики."""
            nonlocal done_count
            global CURPROC, CURWORK
            parallel = k > 1
            if JOB["cancel"]:
                return
            stem = os.path.splitext(os.path.basename(cams_i[0]))[0]
            out_xml = os.path.join(outdir, f"{i:02d}_{stem}.xml")
            emit("[{i}/{n}] {stem} — ИИ-нарезка ({engine} + LLM), ~5–10 мин",
                 i=i, n=len(pairs), stem=stem, engine=cut_engine)
            if not parallel:
                set_progress(i, len(pairs), stem)
            else:
                with PROGRESS_LOCK:
                    with LOCK:
                        # Показать стемы в работе. Под LOCK — только счёт и разбор
                        # реестра: set_progress берёт этот же замок сам, и вызов под
                        # ним — самодедлок (LOCK нереентерабельный).
                        active_stems = [os.path.splitext(os.path.basename(
                            pairs[j - 1][0]))[0] for j in CURPROCS if j != i]
                        active_stems.append(stem)
                        done_now = done_count
                    set_progress(done_now, len(pairs), ", ".join(active_stems))
            item_set(JOB, LOCK, stem, stage="cut")
            cmd = module_cmd("omni_cut", "--out", out_xml)
            if not norm_stages.get("draft", False):
                cmd += ["--no-draft"]
            if model:
                cmd += ["--model", model]
            if speaker:
                cmd += ["--speaker", speaker]
            # прогонов решения: без флага omni_cut берёт число из настроек (cut_votes)
            if votes:
                cmd += ["--votes", str(votes)]
            # чистка дублей: явный флаг только когда задан явно (дефект 2),
            # чтобы без флага действовал профиль спикера
            explicit_dedupe = raw_stages.get("dedupe")
            if explicit_dedupe is not None:
                cmd += ["--dedupe"] if bool(explicit_dedupe) else ["--no-dedupe"]
            # флаги пропуска ступеней нарезки
            if not norm_stages.get("sense", True):
                cmd += ["--no-sense"]
            if not norm_stages.get("refine", True):
                cmd += ["--no-refine"]
            if not norm_stages.get("breath", True):
                cmd += ["--no-breath"]
            if not norm_stages.get("edges", True):
                cmd += ["--no-edges"]
            if not norm_stages.get("voice", True):
                cmd += ["--no-voice"]
            if norm_stages.get("pauses") == "off":
                cmd += ["--no-pauses"]
            # Число камер — ДЛИНА ЭТОЙ пары, а не len(camdirs): в одной очереди бывают
            # двухкамерные пары и однокамерный рилс подкаста (его запись — один абсолютный
            # путь). Счёт из camdirs резал бы рилс как «две камеры» и искал бы второй файл.
            for c in cams_i:                       # аудио всегда с первой; assign_cameras сводит 2..N
                if c:
                    cmd += ["--cam", c]
            stalled = False    # молчит ли ЭТОТ ролик; общий счётчик молчащих — в _stall_mark.
                               # Объявлен до try: в finally он нужен на любом пути падения
            try:
                with LOCK:
                    if not parallel:
                        CURWORK = []                # маркеры нового процесса ещё не печатались
                    CURWORKS[i] = []
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, encoding="utf-8", errors="replace", bufsize=1,
                                     env=child_env(), **task_popen_kwargs())
                with LOCK:
                    if not parallel:
                        CURPROC = p
                    CURPROCS[i] = p
                if JOB["cancel"]:            # «Стоп» успел проскочить между Popen и регистрацией
                    _kill_curproc()
                    return
                skip = ("Warning", "cudnn", "it/s", "casper", "Deprecat", "rope_scaling",
                        "Token2Wav", "weights_only", "SystemPrompt", "FutureWarning",
                        "torch.load", "Some weights", "newly init", "suggest you", "eager attention")
                tail: list[str] = []                 # хвост сырого вывода — причина падения для отчёта
                key_err: str | None = None           # содержательная строка ошибки (не просто хвост)
                ERRSIG = ("ImportError", "ModuleNotFoundError", "requires the following",
                          "No module named", "pip install", "CUDA out of memory",
                          "SystemExit", "Error:", "не принимает аудио", "баланс")
                # Чтение — через очередь с таймаутом: пока ждём строку, проверяем тишину
                # (сторож CUT_STALL_S). Раньше цикл сидел в блокирующем `for line in
                # p.stdout` и на зависшем процессе не выходил никогда.
                q = pump_stdout(p)
                last_out = time.time()
                while True:
                    try:
                        raw = q.get(timeout=0.5)
                    except queue.Empty:
                        if not stalled and time.time() - last_out >= CUT_STALL_S:
                            stalled = True
                            _stall_mark(True)
                            mins = int((time.time() - last_out) // 60) or 1
                            emit("  ⚠ нет вывода {min} мин — процесс жив, жду "
                                 "(долгая ASR может молчать)", min=mins)
                        continue
                    if raw is None:          # EOF stdout — процесс кончился (или убит «Стопом»)
                        break
                    last_out = time.time()
                    if stalled:              # вывод пошёл — простой кончился
                        stalled = False
                        _stall_mark(False)
                    line = raw.rstrip()
                    if not line:
                        continue
                    if line.startswith("STEP="):
                        # Ход работы внутри клипа — в очередь, в лог не идёт (служебная строка).
                        code = line[len("STEP="):].strip()
                        if code in jobstate.ITEM_STEPS:
                            item_set(JOB, LOCK, stem, step=code)
                        continue
                    if line.startswith("WORK_DIR="):
                        # omni_cut печатает свой temp-каталог: «Стоп» (taskkill /F,
                        # без атекситов) оставлял WAV камер в %TEMP% — чистим по
                        # этому пути в _kill_curproc. Строка служебная, в лог не идёт.
                        work = line[len("WORK_DIR="):].strip()
                        if is_safe_work_dir(work):
                            with LOCK:
                                if not parallel:
                                    CURWORK.append(work)
                                if i in CURWORKS:
                                    CURWORKS[i].append(work)
                            continue
                        # Не наш каталог — значит, строку напечатал не движок, а
                        # ответ модели (см. is_safe_work_dir). В CURWORK не пускаем
                        # и показываем как обычную строку лога.
                    tail.append(line)
                    del tail[:-5]
                    if any(s in line for s in ERRSIG):
                        key_err = line.strip()   # последняя осмысленная строка ошибки
                    if not any(x in line for x in skip):
                        if parallel:
                            emit("  [{stem}] " + line, stem=stem)
                        else:
                            emit("  " + line)
                # stdout отдал EOF — процесс уже мёртв (или убит «Стопом»), так что
                # ждать тут нечего; таймаут — страховка от призрачных хендлов
                # (внук, унаследовавший пайп), из-за которых wait() умеет висеть.
                p.wait(timeout=30)
                if JOB["cancel"]:
                    emit("  ⏹ клип прерван")
                elif os.path.isfile(out_xml):
                    # Одно место записи «готово»: item_done и кладёт путь
                    # в results, и переводит элемент в done — вторым местом их не развести.
                    # Путь ПОЛНЫЙ (см. run_job): клиент больше не склеивает папку сам.
                    item_done(JOB, LOCK, stem, out_xml)
                else:
                    reason = key_err or (tail[-1] if tail else "процесс не дал вывода")
                    if p.returncode:
                        reason = f"код {p.returncode}: {reason}"
                    emit("  ⚠ XML не создан — {reason}", reason=reason)
                    item_fail(JOB, LOCK, stem, reason)
            except (ReelsiError, SystemExit) as e:
                # SystemExit (umsg) — BaseException: без этой ветки понятная ошибка
                # шага уходила из потока мимо лога и failed.
                txt = sysexit_text(e)
                emit("  ОШИБКА: {err}", err=txt)
                item_fail(JOB, LOCK, stem, txt)
            except ReelsiError: raise
            except Exception:
                tb = traceback.format_exc()
                emit("  ОШИБКА:\n{tb}", tb=tb)
                item_fail(JOB, LOCK, stem, tb.strip().splitlines()[-1])
            finally:
                with PROGRESS_LOCK:
                    with LOCK:
                        if not parallel:
                            CURPROC = None
                        CURPROCS.pop(i, None)
                        CURWORKS.pop(i, None)
                        done_count += 1
                        done_now = done_count
                        active_stems = ([os.path.splitext(os.path.basename(
                            pairs[j - 1][0]))[0] for j in CURPROCS] if parallel else [])
                    if parallel:
                        # set_progress — ВНЕ LOCK: он берёт этот же замок сам (см. старт
                        # ролика). Снимок прогресса пишем, уже не держа LOCK.
                        set_progress(done_now, len(pairs),
                                     ", ".join(active_stems) if active_stems else "")
                if stalled:          # ролик кончился молчащим — снять его из счётчика
                    stalled = False
                    _stall_mark(False)

        if k == 1:
            # Последовательный режим: прежний цикл
            for i, cams_i in enumerate(pairs, 1):
                if JOB["cancel"]:
                    break
                _one(i, cams_i)
        else:
            # Параллельный режим: ThreadPoolExecutor
            with concurrent.futures.ThreadPoolExecutor(max_workers=k) as pool:
                futs: list[concurrent.futures.Future[None]] = []
                for i, cams_i in enumerate(pairs, 1):
                    if JOB["cancel"]:
                        break
                    futs.append(pool.submit(_one, i, cams_i))
                # Ждём завершения всех отправленных задач
                for fut in concurrent.futures.as_completed(futs):
                    try:
                        fut.result()
                    except ReelsiError:
                        raise          # понятная ошибка шага идёт наверх, в отчёт джоба
                    except Exception as e:
                        # внутри _one ошибки уже разложены по элементам, но падение
                        # САМОГО потока (в finally, в emit, в общем счётчике) иначе
                        # не оставляло следа вообще: молча терялся ролик целиком.
                        log.warning("ИИ-нарезка: поток ролика упал: %s", e, exc_info=True)

        if JOB["cancel"]:
            _mark_stopped_waits()          # «Стоп»: до чего не дошло — «остановлено»
        fails = JOB["failed"]
        if fails:
            emit("\n⚠ Не собрались ({n}):", n=len(fails))
            for f in fails:
                emit("  ✗ {name}: {reason}", name=f["name"], reason=f["reason"])
        if JOB["cancel"]:
            emit("\n⏹ Остановлено. Что успело собраться — в списке.")
        else:
            emit("\nГотово. Файлы в: {outdir}", outdir=outdir)
    except (ReelsiError, SystemExit) as e:
        # см. run_job: SystemExit — тот же путь провала, что у Exception, но с текстом
        # из umsg; без ветки задание заканчивалось «Готово» без единого клипа.
        txt = sysexit_text(e)
        emit("ОШИБКА (ИИ-нарезка прервана): {err}", err=txt)
        with LOCK:
            JOB["failed"].append({"name": "ИИ-нарезка", "reason": txt})
    except ReelsiError: raise
    except Exception:
        # см. run_job: без except падение вне цикла по клипам выглядело как «Готово».
        tb = traceback.format_exc()
        emit("ОШИБКА (ИИ-нарезка прервана):\n{tb}", tb=tb)
        with LOCK:
            JOB["failed"].append({"name": "ИИ-нарезка", "reason": tb.strip().splitlines()[-1]})
    finally:
        with LOCK:
            CURPROC = None
        job_finish()


def _votes_field(d: dict[str, Any]) -> int | None:
    """Поле `votes` тела запроса: целое 1..3 — явный выбор «Кастома»; всё прочее
    (нет поля, null, bool, строка не из цифр, 0 и 4+) — None: берётся настройка.
    bool отсекаем отдельно: True у int проходит как 1 и молча снял бы голосование."""
    raw = d.get("votes")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw if isinstance(raw, int) else str(raw).strip())
    except (ValueError, TypeError):
        return None
    return val if 1 <= val <= 3 else None


@bp.route("/api/omnicut_run", methods=["POST"])
def api_omnicut_run() -> Response:
    d = request.get_json() or {}
    outdir = jstr(d, "outdir").strip().strip('"')
    try:
        if not outdir:
            raise ReelsiError(umsg("no_result_dir", "Не задана папка результата"))
        pairs = build_pairs(d.get("camdirs") or [], d.get("pairs") or [])
        if not job_start(kind="cut", label="ИИ-нарезка"):
            raise ReelsiError(umsg("busy", job_busy_text("Уже выполняется")))
        raw_stages = d.get("stages")
        if raw_stages is None:
            raw_stages = {}
            if "draft" in d:
                raw_stages["draft"] = d.get("draft", False)
            if "dedupe" in d and d.get("dedupe") is not None:
                raw_stages["dedupe"] = d.get("dedupe")
        if not isinstance(raw_stages, dict):     # `"stages": 5` — не TypeError ниже
            raw_stages = {}
        try:
            # Именованные аргументы: при позиционном вызове перепутанный порядок
            # тихо отдаёт speaker в model, и ошибки не видно.
            threading.Thread(target=job_thread(run_omnicut_job),
                             kwargs=dict(outdir=outdir, pairs=pairs,
                                         model=jstr(d, "model") or None,
                                         draft=raw_stages.get("draft", False),
                                         speaker=jstr(d, "speaker").strip() or None,
                                         dedupe=raw_stages.get("dedupe"),
                                         stages=raw_stages,
                                         votes=_votes_field(d)),
                             daemon=True).start()
        except ReelsiError: raise
        except Exception:
            # Поток не родился (RuntimeError: can't start new thread) — отпускаем ровно
            # то, что занял job_start: иначе JOB["running"] висел бы до перезапуска
            # сервера, и нарезка не запускалась бы вовсе. Образец — api/render.py.
            with LOCK:
                JOB["running"] = False
            raise
        return jsonify(ok=True)
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


@bp.route("/api/draft_render", methods=["POST"])
def api_draft_render() -> Response:
    """Черновой .draft.mp4 по готовому XML (ручной перерендер после правок в редакторе).
    Фоновый JOB (рендер ~1-2 мин), лог в /api/status; NVENC с фолбэком на CPU."""
    d = request.get_json() or {}
    xml_path = jstr(d, "xml").strip().strip('"')
    try:
        if not os.path.isfile(xml_path):
            raise ReelsiError(umsg("file_not_found", f"Файл не найден: {xml_path}",
                                  path=xml_path))
        if not job_start(kind="draft", label="Черновик mp4"):
            raise ReelsiError(umsg("busy_other",
                                   job_busy_text("Уже выполняется другая задача")))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))

    def _run() -> None:
        try:
            from core import draftrender
            emit("[1/1] Черновик mp4: {name}", name=os.path.basename(xml_path))
            set_progress(1, 1)
            p = draftrender.render_draft(xml_path, emit=emit, force_cpu=bool(d.get("cpu")),
                                         cancel=lambda: JOB["cancel"])
            with LOCK:
                JOB["results"].append(p)
        except draftrender.RenderCancelled:
            emit("⏹ Черновик прерван")
        except (ReelsiError, SystemExit) as e:
            # draftrender отвечает понятной ошибкой через SystemExit — в лог идёт её
            # текст, а не пустота: мимо except Exception он проходил молча.
            emit("ОШИБКА: {err}", err=sysexit_text(e))
        except ReelsiError: raise
        except Exception:
            emit("ОШИБКА:\n{tb}", tb=traceback.format_exc())
        finally:
            job_finish()

    try:
        threading.Thread(target=job_thread(_run), daemon=True).start()
    except ReelsiError: raise
    except Exception:
        # см. api_omnicut_run: поток не родился — отдаём JOB["running"] обратно
        with LOCK:
            JOB["running"] = False
        raise
    return jsonify(ok=True)


def _tmp_targets() -> list[str]:
    """Папки, чей <outdir>/_tmp чистят кнопка и tmp_info: папка результата КАЖДОГО профиля
    спикера и папка вывода приложения.

    ПОЧЕМУ не одна выбранная: у каждого спикера своя папка результата, и мусор лежит во
    всех — кнопка чистила только текущую, а окно показывало «0 МБ» из-за прокси.
    Цель берётся из профилей, а не из тела запроса: путь из тела уже однажды снёс бы
    чужую папку (см. is_reelsi_target). Папка, не проходящая эту проверку (чужая, без
    *.project.json), сюда не попадает. Дубли (одна папка в двух профилях) схлопываем."""
    cands: list[str] = []
    for prof in all_speakers().values():
        od = prof.get("outdir")
        if isinstance(od, str) and od.strip():
            cands.append(od.strip().strip('"'))
    cands.append(app_out_dir(DEFAULT_BASE))
    out: list[str] = []
    seen: set[str] = set()
    for c in cands:
        if not os.path.isdir(c):
            continue
        r = _paths.real(c)
        key = os.path.normcase(r)
        if key in seen or not is_reelsi_target(r, "outdir"):
            continue
        seen.add(key)
        out.append(r)
    return out


def _clean_one_folder(outdir: str, body: dict[str, Any]) -> int:
    """Чистка одной папки результата по флагам запроса. Возвращает освобождённые байты."""
    import shutil, glob
    from core import draftrender
    freed = draftrender.clean_tmp(outdir, emit=lambda *a: None,
                                  proxies=bool(body.get("proxies")))
    if body.get("drafts"):
        for f in glob.glob(os.path.join(outdir, "*.draft.mp4")):
            try:
                freed += os.path.getsize(f)
                os.remove(f)
            except OSError:
                pass  # файл исчез между обходом и удалением — освобождать нечего
    if body.get("roto"):
        rd = os.path.join(os.path.dirname(outdir.rstrip("\\/")) or outdir, "roto", "_cache")
        for base in {rd, os.path.join(outdir, "roto", "_cache")}:
            if os.path.isdir(base):
                for root, _dirs, files in os.walk(base):
                    for f in files:
                        try:
                            freed += os.path.getsize(os.path.join(root, f))
                        except OSError:
                            pass  # файл исчез между обходом и замером — в объём не попадёт
                shutil.rmtree(base, ignore_errors=True)
    return freed


@bp.route("/api/clean_tmp", methods=["POST"])
def api_clean_tmp() -> Response:
    """Очистить временные файлы во ВСЕХ папках результата (см. `_tmp_targets`): <outdir>/_tmp
    (мусор и прокси-сироты; живые прокси — только при proxies=true), черновые .draft.mp4
    (drafts=true) и кэш рото (roto=true — пересчёт RVM). Присланный `outdir` игнорируется:
    цель берётся только из профилей и папки вывода приложения."""
    d = request.get_json() or {}
    try:
        folders: list[dict[str, Any]] = []
        total = 0
        for outdir in _tmp_targets():
            freed = _clean_one_folder(outdir, d)
            folders.append({"dir": outdir, "freed_mb": round(freed / 1e6, 1)})
            total += freed
        return jsonify(ok=True, freed_mb=round(total / 1e6, 1), folders=folders)
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))
    except Exception as e:  # любой сбой чистки уходит в JSON-ответ с текстом, сервер не падает
        return jsonify(**umsg_err(ReelsiError(umsg("clean_tmp_failed", f"{type(e).__name__}: {e}",
                                                   err=f"{type(e).__name__}: {e}"))))


@bp.route("/api/tmp_info")
def api_tmp_info() -> Response:
    """Что лежит в `_tmp` каждой папки результата: мусор, прокси-сироты (их уберёт очистка)
    и живые прокси (их очистка оставляет). Параметр `outdir` больше не нужен: если прислан —
    игнорируем. Итоги — суммы по папкам."""
    try:
        from core import draftrender
        folders: list[dict[str, Any]] = []
        sums = {"other": 0, "orphan": 0, "live": 0}
        for outdir in _tmp_targets():
            cls = draftrender.classify_tmp(outdir)
            row = {g: cls[g]["bytes"] for g in sums}
            for g in sums:
                sums[g] += row[g]
            folders.append({"dir": outdir, "other_mb": round(row["other"] / 1e6, 1),
                            "orphan_mb": round(row["orphan"] / 1e6, 1),
                            "live_mb": round(row["live"] / 1e6, 1)})
        return jsonify(ok=True, folders=folders,
                       other_mb=round(sums["other"] / 1e6, 1),
                       orphan_mb=round(sums["orphan"] / 1e6, 1),
                       live_mb=round(sums["live"] / 1e6, 1))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))
    except Exception as e:  # любой сбой замера уходит в JSON-ответ с текстом, сервер не падает
        return jsonify(**umsg_err(ReelsiError(umsg("tmp_info_failed", f"{type(e).__name__}: {e}",
                                                   err=f"{type(e).__name__}: {e}"))))


@bp.route("/api/cancel", methods=["POST"])
def api_cancel() -> Response:
    """Остановить текущую задачу: subprocess (ИИ-нарезка) убивается сразу с детьми
    (omni_asr держит VRAM), внутрипроцессные шаги (Whisper/сборка) — после текущего клипа.
    Выполняется ВСЕГДА (даже без JOB["running"]): массовая разметка — это цепочка
    обычных POST-ов без джоба, ей тоже нужны aicut.CANCEL и выгрузка LM Studio."""
    with LOCK:
        JOB["cancel"] = True
    if JOB["running"]:
        emit("⏹ Останавливаю… (текущий шаг может дорабатывать несколько секунд)")
        # Вызовы этого задания в сервисе ресурсов — и ждущие в очереди, и бегущие: без
        # `cancel_job` задание досчитало бы свою очередь. Метка — `sched_tag` (job_start).
        tag = job_tag()
        if tag:
            try:
                model_service.cancel_job(tag)
            except Exception:
                log.warning("сервис ресурсов не снял вызовы задания %s", tag, exc_info=True)
    # Рендер в AE живёт в своём RJOB и своим subprocess'ом — «Стоп» обязан убить
    # aerender с деревом, иначе процесс досчитает минуты в фоне.
    from .render import render_kill
    render_kill()
    # Скачивание с гугл-диска живёт в GDJOB и процессе rclone:
    from .gdrive import gdrive_kill
    gdrive_kill()
    # Подкаст: скачивание yt-dlp и ИИ-выбор кусков живут в своём PDJOB.
    from .podcast import podcast_kill
    podcast_kill()
    # Генерация видео живёт в своём VJOB, и раньше общая кнопка её не касалась: облачный
    # запрос молотил минуты и деньги, а остановить его было нечем вообще (F5 рвал только
    # опрос у клиента). Флаг ставим всегда — поток проверяет его между опросами статуса.
    with VLOCK:
        VJOB["cancel"] = True
    _kill_curproc()
    try:
        from core import aicut
        ep = aicut.cancel_call()   # CANCEL рвёт ретраи _ask_json (иначе он перезагрузит
                                   # выгруженную модель) + смена epoch убивает старый поток
        def _unload() -> None:     # не выгружать, если поверх уже стартовал новый ИИ-вызов
            try:
                if aicut.idle_since(ep):
                    aicut.unload_ours()
                    aicut.unsloth_cancel_ours()
            except ReelsiError: raise
            except Exception:
                log.warning("Не удалось выгрузить модели aicut при отмене", exc_info=True)
        threading.Thread(target=_unload, daemon=True).start()  # освободить VRAM LM Studio
    except ReelsiError: raise
    except Exception:
        log.warning("Сбой отмены вызова aicut при cancel", exc_info=True)
    return jsonify(ok=True)


@bp.route("/api/status")
def api_status() -> Response:
    """?since=N — отдать только строки лога после абсолютного индекса N (иначе весь лог).
    log_total — абсолютный счётчик строк (включая срезанные кэпом): клиент шлёт его
    обратно как since; log_total < since у клиента = новый джоб, надо сбросить кэш.
    stalled — процесс нарезки молчит дольше CUT_STALL_S, interrupted —
    задание, оборванное перезапуском сервера (журнал заданий, job_state.json)."""
    since = request.args.get("since", type=int)
    with LOCK:
        base = JOB["log_base"]
        total = base + len(JOB["log"])
        if since is None:
            log = list(JOB["log"])
        else:
            log = list(JOB["log"][max(0, since - base):]) if since < total else []
        # Номер в очереди прогона для каждого готового файла — ПАРАЛЛЕЛЬНЫЙ массив к results.
        # Ролики идут параллельно (cut_parallel_width), и results копит их в порядке ГОТОВНОСТИ;
        # клиенту нужен порядок очереди (items_init — в порядке набора). Берём его из items:
        # путь у готового элемента тот же, что ушёл в results (см. item_done). Нет в очереди
        # (драфт, старое задание) — null. Формат results не меняем: старые читатели целы.
        queue_pos = {str(it.get("path")): i for i, it in enumerate(JOB.get("items") or [])
                     if it.get("path")}
        result_order = [queue_pos.get(str(p)) for p in JOB["results"]]
        return jsonify(running=JOB["running"], done=JOB["done"], log=log, log_total=total,
                       results=JOB["results"], result_order=result_order, failed=JOB["failed"],
                       kind=JOB["kind"], label=JOB["label"], progress=JOB["progress"],
                       insmoved=JOB.get("insmoved") or {}, items=JOB.get("items") or [],
                       stalled=bool(JOB.get("stalled")),
                       interrupted=journal_interrupted("job"))


@bp.route("/api/cutstages")
def api_cutstages() -> Response:
    """Отдать единый список ступеней нарезки и дефолты.

    Интерфейс рисует ступени по ответу сервера, своей копии списка не держит.
    """
    return jsonify(
        stages=cutstages.STAGES,
        defaults=cutstages.DEFAULTS,
    )
