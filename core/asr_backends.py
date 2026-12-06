# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Pluggable ASR backends — единый реестр «кто слушает звук».

Один источник истины: имя движка -> `transcribe_words(wav_path, engine=…) ->
[{"w","start","end"[,"prob"]}]` (секунды от начала переданного wav). Отсюда
берут движки И субтитры (шаг 2 «Разметка»), И самопроверка стыков на главной.

Имена движков:
    "whisper" / "whisper:large-v3" / "whisper:medium" / "whisper:small"
    "whisper.cpp:large-v3" / "whisper.cpp:medium" / "whisper.cpp:small"
                     — нативный whisper-cli (whisper_cpp.py): Metal на Mac,
                       Vulkan на AMD; без пословной вероятности
    "gigaam"                 — GigaAM-v3 (RU), CTC, родные тайминги
    "ctc:<ключ>"             — любая CTC-модель из `asr_engines.json` (другие языки)
    "omni"                   — Omni (Qwen/облако), фразы -> слова интерполяцией

Метаданные каждого движка (`engines()`) описывают ЯЗЫК и способность отдавать
пословную ВЕРОЯТНОСТЬ (`prob`). Вероятность — не украшение: на ней держится
самопроверка стыков (слово, обрезанное катом, получает низкую вероятность),
поэтому движки без неё в селектор самопроверки не попадают.

Добавить язык = дописать запись в `asr_engines.json` (см. файл), код не трогать.

Модели здесь не грузятся: веса Whisper, CTC и GigaAM — только в сервисе моделей. Сервиса нет —
`ReelsiError` (запасного пути нет, решение владельца 30.10). Модели LM Studio держат аренду,
и выгрузку под нужду решает сервис. Возвращает ОДИН И ТОТ ЖЕ пословный контракт, на который расчитан `xmlbuild`.
Движок по умолчанию — "whisper", поэтому нетронутый селектор ничего не меняет.
"""
import os, json, subprocess, tempfile, logging
from typing import Any
from core import paths
from core.app_meta import child_env, console_emit, module_cmd, wrap_emit
from core.umsg import ReelsiError, umsg
from core.applog import get_logger

log = get_logger(__name__)

ENGINES_JSON = paths.data("asr_engines.json")

# name -> callable(wav_path, **opts) -> [{"w","start","end"[,"prob"]}]
ASR_BACKENDS: dict[str, Any] = {}

WHISPER_SIZES = ["large-v3", "large-v3-turbo", "medium", "small"]

# Встроенные движки. lang: 'multi' | ISO-код; prob: даёт ли пословную вероятность;
# subs/cut: где движок предлагается в UI.
# cut: True — отдаёт родные границы звучания слова (CTC), годен для нарезки;
# False — RNN-T (эмиссия токенов), whisper (грубые границы) или omni (без таймингов).
_BUILTIN = [{"id": "whisper:%s" % s, "label": "Whisper %s" % s, "lang": "multi",
             "kind": "whisper", "prob": True, "subs": s in ("large-v3", "large-v3-turbo"), "cut": False}
            for s in WHISPER_SIZES] + [
    # GigaAM: один и тот же энкодер, разные головы. CTC — чистая акустика (быстро,
    # для нарезки); RNN-T — внутренняя языковая модель ПРАВИТ слова; e2e — сверх
    # того пунктуация и нормализация текста (это то, что нужно субтитрам).
    {"id": "gigaam", "label": "GigaAM-v3 (RU, CTC)", "lang": "ru", "kind": "ctc",
     "prob": False, "subs": True, "cut": True, "gigaam": "v3_ctc"},
    # RNN-T-головы в нарезку НЕ пускаем: они отдают кадр эмиссии токена, а не
    # границы звучания (см. _widen) — резать по ним нельзя.
    {"id": "gigaam:v3_rnnt", "label": "GigaAM-v3 RNN-T (RU, точнее слова)", "lang": "ru",
     "kind": "ctc", "prob": False, "subs": True, "cut": False, "gigaam": "v3_rnnt"},
    {"id": "gigaam:v3_e2e_rnnt", "label": "GigaAM-v3 e2e RNN-T (RU, слова + пунктуация)",
     "lang": "ru", "kind": "ctc", "prob": False, "subs": True, "cut": False,
     "gigaam": "v3_e2e_rnnt"},
    # GigaAM v4 (пакет gigaam 1.0, ru+en). Умолчание нарезки остаётся v3: на 60 клипах с
    # правками владельца, ступень «Голос и паузы» с общей моделью, у v4_ctc цена ошибок
    # 4.73 на минуту против 4.20 у v3_ctc, резов сквозь слово 505 против 424, и распознаёт
    # на треть дольше. Поэтому v4 — выбор в настройках, а не умолчание.
    {"id": "gigaam:v4_ctc", "label": "GigaAM-v4 (RU+EN, CTC)", "lang": "ru", "kind": "ctc",
     "prob": False, "subs": True, "cut": True, "gigaam": "v4_ctc"},
    {"id": "gigaam:v4_rnnt", "label": "GigaAM-v4 RNN-T (RU+EN, точнее слова)", "lang": "ru",
     "kind": "ctc", "prob": False, "subs": True, "cut": False, "gigaam": "v4_rnnt"},
    {"id": "gigaam:v4_e2e_rnnt", "label": "GigaAM-v4 e2e RNN-T (RU+EN, слова + пунктуация)",
     "lang": "ru", "kind": "ctc", "prob": False, "subs": True, "cut": False,
     "gigaam": "v4_e2e_rnnt"},
    {"id": "gigaam:multilingual_large_ctc", "label": "GigaAM multilingual 600M (70+ языков, CTC)",
     "lang": "multi", "kind": "ctc", "prob": False, "subs": True, "cut": True,
     "gigaam": "multilingual_large_ctc"},
    {"id": "omni", "label": "Omni (Qwen / облако)", "lang": "multi", "kind": "omni",
     "prob": False, "subs": True, "cut": False},
    # whisper.cpp: те же веса Whisper, но нативный движок — единственный способ
    # дать Mac (Metal) и AMD (Vulkan) транскрипцию быстрее CPU (CTranslate2 их
    # не поддерживает). Пословной вероятности нет.
    {"id": "whisper.cpp:large-v3", "label": "whisper.cpp large-v3 (Metal/Vulkan)",
     "lang": "multi", "kind": "whisper_cpp", "prob": False, "subs": True,
     "cut": False},
    {"id": "whisper.cpp:medium", "label": "whisper.cpp medium (Metal/Vulkan)",
     "lang": "multi", "kind": "whisper_cpp", "prob": False, "subs": True,
     "cut": False},
    {"id": "whisper.cpp:small", "label": "whisper.cpp small (Metal/Vulkan)",
     "lang": "multi", "kind": "whisper_cpp", "prob": False, "subs": True,
     "cut": False},
]


def _custom() -> list[dict[str, Any]]:
    """CTC-движки других языков из `asr_engines.json` (правится руками).
    Формат записи: {"id","label","lang","model"[,"device"]}. Битый JSON или не тот тип
    пишут предупреждение в лог и возвращают пустой список, не роняя UI."""
    if not os.path.exists(ENGINES_JSON):
        return []
    try:
        with open(ENGINES_JSON, encoding="utf-8") as f:
            raw = json.load(f)
    except ReelsiError: raise
    except Exception as exc:
        logging.getLogger(__name__).warning("Не удалось прочитать %s: %s", ENGINES_JSON, exc)
        return []

    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        engines_val = raw.get("engines")
        if not isinstance(engines_val, list):
            logging.getLogger(__name__).warning("%s: поле 'engines' должно быть списком", ENGINES_JSON)
            return []
        items = engines_val
    else:
        logging.getLogger(__name__).warning("%s: ожидается список или словарь с ключом 'engines'", ENGINES_JSON)
        return []

    out = []
    for e in items:
        if not isinstance(e, dict):
            continue
        model = e.get("model")
        if not isinstance(model, str) or not model:
            continue
        if any(e.get(k) is not None and not isinstance(e.get(k), str) for k in ("id", "label", "lang", "device")):
            continue
        eid = e.get("id") or ("ctc:" + (e.get("lang") or model).split("/")[-1])
        out.append({"id": eid if eid.startswith("ctc:") else "ctc:" + eid,
                    "label": e.get("label") or eid, "lang": e.get("lang") or "?",
                    "kind": "ctc", "prob": True, "subs": True, "cut": True,
                    "model": model, "device": e.get("device") or "cuda"})
    return out


def engines() -> list[dict[str, Any]]:
    """Все движки: встроенные + пользовательские (для UI и валидации)."""
    return _BUILTIN + _custom()


def engine_meta(engine: str | None) -> dict[str, Any] | None:
    """Метаданные движка по имени. «whisper» = «whisper:large-v3»."""
    engine = engine or "whisper"
    if engine == "whisper":
        engine = "whisper:large-v3"
    for e in engines():
        if e["id"] == engine:
            return e
    return None


def transcribe_words(wav_path: str, engine: str = "whisper", emit: Any = console_emit, use_terms: bool = True, **opts: Any) -> list[dict[str, Any]]:
    """Единая точка входа. Неизвестный движок -> whisper (поведение по умолчанию
    не меняется, если селектор не трогали).

    На выходе — проход по словарю терминов (terms.py): названий и аббревиатур из своей
    темы ни один движок не знает и подставляет похожее слово. Чиним ЗДЕСЬ, в одной точке, а
    не в gen_subs: так поправленные слова получают и субтитры, и всё, что читает ленту.
    use_terms=False — для самопроверки: там слова сверяются с нарезкой один в один, а
    словарь склеивает несколько слов в один термин и сбил бы сверку."""
    emit = wrap_emit(emit)
    meta = engine_meta(engine)
    if meta is None:
        words = _whisper(wav_path, **opts)
    elif meta["kind"] == "whisper":
        opts.setdefault("model_size", meta["id"].split(":", 1)[1])
        words = _whisper(wav_path, **opts)
    elif meta["id"].startswith("ctc:"):
        words = _ctc(wav_path, meta["model"], meta.get("device", "cuda"), **opts)
    elif meta.get("gigaam"):
        words = _gigaam(wav_path, model_name=meta["gigaam"], **opts)
    elif meta["kind"] == "whisper_cpp":
        size = meta["id"].split(":", 1)[1] if ":" in meta["id"] else "large-v3"
        words = _whisper_cpp(wav_path, size=size, **opts)
    else:
        words = ASR_BACKENDS[meta["id"]](wav_path, **opts)
    if not use_terms:
        return words
    try:
        from core import terms
        return terms.fix_words(words, emit=emit)
    except ReelsiError: raise
    except Exception as e:                    # словарь не должен ронять транскрипцию
        emit("⚠ словарь терминов пропущен: {err}", err=str(e))
        return words


def register(name: str, fn: Any) -> None:
    ASR_BACKENDS[name] = fn


def _service_words(kind: str, model: str, wav_path: str, opts: dict[str, Any],
                   what: str, emit: Any) -> list[dict[str, Any]]:
    """Слова распознавания из сервиса моделей. Сервиса нет — `ReelsiError`: запасного пути нет (30.10).

    Распознавание живёт в сервисе ресурсов: он держит веса между роликами и сам решает,
    сколько счётов идут разом. Отказ счёта тоже не уходит в этот процесс: повтор того же сбоя
    здесь занял бы видеопамять второй раз.
    """
    from core import model_service
    emit = wrap_emit(emit)
    try:
        words = model_service.asr_words(wav_path, kind, model, opts)
    except model_service.ServiceUnavailable as ex:
        raise ReelsiError(umsg("asr_backend_no_service",
                               "сервис моделей не запустился: {why} — распознавание ({what}) не посчитано",
                               why=str(ex), what=what)) from ex
    emit("распознавание {what} — сервис ресурсов", what=what)
    return words


# --------------------------------------------------------------------------- #
# Whisper (faster-whisper, GPU) — the original hardcoded path
# --------------------------------------------------------------------------- #
def _whisper(wav_path: str, **opts: Any) -> list[dict[str, Any]]:
    from core import aicut
    from core import transcribe
    # emit — приёмник журнала задания; у `transcribe` свой приёмник по умолчанию, поэтому
    # передаём его только когда он есть (см. ниже, где он уходит в сервис).
    emit = opts.pop("emit", None)
    aicut.warn_foreign_models()
    # Веса Whisper — только в сервисе моделей: там они живут между роликами (запасного пути нет, 30.10).
    size = str(opts.get("model_size") or transcribe.DEFAULT_MODEL_SIZE)
    return _service_words("whisper", size, wav_path,
                          {k: v for k, v in opts.items() if k != "model_size"}, "Whisper", emit)


register("whisper", _whisper)


# --------------------------------------------------------------------------- #
# CTC других языков (transformers): текст И тайминги И вероятности из одной
# акустической модели — тот же принцип, что у GigaAM, forced-align не нужен.
# --------------------------------------------------------------------------- #
def _ctc(wav_path: str, model_id: str, device: str = "cuda", **opts: Any) -> list[dict[str, Any]]:
    """CTC: только сервис моделей (веса держатся там). Сервиса нет — `ReelsiError`, запасного пути нет (30.10)."""
    from core import aicut
    aicut.warn_foreign_models()
    return _service_words("ctc", model_id, wav_path, {"device": device}, "CTC", None)





# --------------------------------------------------------------------------- #
# GigaAM (локально): весь файл одной моделью -> слова с родными таймингами
# --------------------------------------------------------------------------- #
def _widen(words: list[dict[str, Any]], min_dur: float = 0.14, gap: float = 0.02) -> list[dict[str, Any]]:
    """Растянуть слишком короткие слова (RNN-T-головы).

    У CTC кадр эмиссии = момент звучания буквы, длительность слова честная. У
    RNN-T токены слова часто вылетают ОДНИМ кадром, и слово получает 0.04с — в
    субтитрах это вспышка на 2 кадра. Растягиваем такое слово в СВОБОДНУЮ паузу
    (сначала вперёд, до следующего слова, потом назад), не наезжая на соседей."""
    for i, w in enumerate(words):
        if w["end"] - w["start"] >= min_dur:
            continue
        nxt = words[i + 1]["start"] - gap if i + 1 < len(words) else w["start"] + min_dur
        w["end"] = round(min(max(w["end"], w["start"] + min_dur), max(w["end"], nxt)), 3)
        if w["end"] - w["start"] < min_dur:
            prv = words[i - 1]["end"] + gap if i else 0.0
            w["start"] = round(max(min(w["start"], w["end"] - min_dur), prv), 3)
    return words


def _gigaam(wav_path: str, model_name: str = "v3_ctc", **opts: Any) -> list[dict[str, Any]]:
    """GigaAM: сервис моделей (веса держатся там между вызовами). Сервиса нет — `ReelsiError`:
    отдельного процесса в обход сервиса нет (запасного пути нет, 30.10)."""
    from core import aicut
    aicut.warn_foreign_models()
    words = _service_words("gigaam", model_name, wav_path, {}, "GigaAM", None)
    return _widen(words) if model_name.endswith("rnnt") else words





register("gigaam", _gigaam)


# --------------------------------------------------------------------------- #
# whisper.cpp (локально, нативно): Metal на Mac, Vulkan на AMD — быстрее CPU,
# которого CTranslate2 не умеет обходить. Вся логика — в whisper_cpp.py.
# --------------------------------------------------------------------------- #
def _whisper_cpp(wav_path: str, size: str = "large-v3", **opts: Any) -> list[dict[str, Any]]:
    """Прогнать whisper-cli в отдельном процессе (паттерн _ctc): нативный краш
    не убивает Flask. Возвращает общий контракт [{"w","start","end"}] (сек)."""
    from core import model_service, whisper_cpp
    # Аренда: нативный whisper-cli тоже занимает процессор/GPU, а сервис моделей о нём не знал бы.
    # Ждёт допуска здесь же; «Стоп» задания снимает аренду через `cancel_job` (см. `Lease.__enter__`).
    # `required`: без сервиса whisper-cli не запускается — иначе шёл бы мимо учёта карты.
    with model_service.Lease("whisper_cpp", units=1.0, required=True):
        return whisper_cpp.transcribe(wav_path, size=size)


# --------------------------------------------------------------------------- #
# Omni (Qwen / GigaAM) — phrase-level -> word-level (interpolated)
# --------------------------------------------------------------------------- #
def _split_phrases(phrases: Any) -> list[dict[str, Any]]:
    """Разбить фразы [{start,end,text}] на слова с линейной интерполяцией
    таймингов внутри фразы. Контракт: [{w,start,end}] в секундах."""
    words: list[dict[str, Any]] = []
    for ph in phrases or []:
        text = (ph.get("text") or "").strip()
        if not text:
            continue
        s, e = float(ph.get("start", 0.0)), float(ph.get("end", 0.0))
        toks = text.split()
        if not toks:
            continue
        n = len(toks)
        for i, t in enumerate(toks):
            ws = s + (e - s) * (i / n)
            we = s + (e - s) * ((i + 1) / n)
            words.append({"w": t, "start": round(ws, 3), "end": round(we, 3)})
    return words


def _omni(wav_path: str, engine: str | None = None, refine: bool = False, **opts: Any) -> list[dict[str, Any]]:
    """Omni-транскрипция клипа. Конкретный локальный движок (qwen/gigaam)
    берётся из `aicut.omni_local_engine()` — единый источник истины (как в нарезке).
    Запускаем `omni_asr.py` отдельным процессом (устоявшийся паттерн в omni_cut.py),
    чтобы тяжёлый torch/bnb не мешался с ctranslate2 в одном процессе. Фразы
    [{start,end,text}] режем на слова с интерполяцией; при refine=True уточняем
    словные тайминги через сервис моделей (`model_service.align_full`)."""
    from core import aicut
    aicut.unload_ours()
    aicut.warn_foreign_models()
    eng = engine or aicut.omni_local_engine()   # 'qwen' | 'gigaam'
    # уникальное имя + чистка: раньше при returncode 0 без записи результата
    # молча читался ПРОШЛЫЙ файл (чужие субтитры вместо ошибки)
    fd, out = tempfile.mkstemp(prefix="_omni_subs_", suffix=".json")
    os.close(fd)
    os.remove(out)
    cmd = module_cmd("omni_asr", wav_path, "--out", out)
    if eng:
        cmd += ["--engine", eng]
    try:
        # Таймаут вместо вечного висяка: omni_asr молотит минуты, но при загрузке
        # движка/недодиске умеет и не завершиться вообще. Зависший процесс
        # жрал бы VRAM, пока юзер не перезапустит сервер — subprocess без хэндла
        # не убить даже «Стопом» (CURPROC хранит только omni_cut).
        # stderr захватываем через PIPE, чтобы при ошибке дать пользователю хвост stderr,
        # а stdout оставляем унаследованным, чтобы прогресс обработки доходил до лога.
        from core import model_service
        # Аренда под процесс Omni: без неё сервис не знает, что модель Qwen/Omni занимает карту
        # (torch/bnb, отдельно от CTranslate2), и отдаёт её своим счётам поверх.
        with model_service.Lease("omni", units=1.0, required=True):
            subprocess.run(cmd, check=True, stderr=subprocess.PIPE, timeout=3600, env=child_env())
        if not os.path.isfile(out):
            raise RuntimeError("Omni-субтитры: движок не записал результат")
        phrases = json.load(open(out, encoding="utf-8"))
    except subprocess.CalledProcessError as e:
        err = (e.stderr or b"").decode("utf-8", "replace").strip()
        tail = err[-300:] if err else str(e)
        raise RuntimeError(f"Omni-субтитры: {tail}") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("Omni-субтитры: процесс завис (> 1 ч) — прервано")
    finally:
        try:
            os.remove(out)
        except ReelsiError: raise
        except OSError:
            pass  # временный wav уже убран
    if refine:
        try:
            from core import model_service
            from core.xml2ae.parse import Cancelled
            full_text = " ".join(
                (p.get("text") or "").strip()
                for p in phrases if (p.get("text") or "").strip())
            if full_text:
                # Выравнивание — только в сервисе: wav2vec2 там держится между роликами. Сервиса нет —
                # ошибка задачи: запасного пути нет (30.10), `except ReelsiError` выше пропускает её наружу.
                try:
                    return model_service.align_full(wav_path, full_text)
                except model_service.ServiceUnavailable as ex:
                    raise ReelsiError(umsg("align_no_service",
                                           "сервис моделей не запустился: {why} — выравнивание слов не посчитано",
                                           why=str(ex))) from ex
        except ReelsiError: raise
        except Cancelled: raise        # «Стоп» — не сбой выравнивания: фразы по словам не раскидываем
        except Exception:
            pass  # пословное выравнивание не удалось — фразы раскидываем по словам ниже
    return _split_phrases(phrases)


register("omni", _omni)
