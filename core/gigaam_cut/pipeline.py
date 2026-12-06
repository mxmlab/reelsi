# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Оркестратор нарезки: GigaAM -> решение 27b -> пост-проход -> черновик.

Модуль называется pipeline, а не run, хотя функция в нём одна и зовётся run():
`from .run import run` в фасаде затенил бы подмодуль функцией, и `gigaam_cut.run`
означало бы то одно, то другое в зависимости от порядка импортов.

Порядок работы с VRAM здесь не косметика: на 16 ГБ держим ОДНУ тяжёлую модель за раз,
поэтому GigaAM выгружается ДО обращения к 27b, а тот — до рендера.
"""
from __future__ import annotations
import hashlib, io, os, shutil, tempfile
from typing import Any, Callable, Sequence, cast
import numpy as np
import soundfile as sf
from core import aicut
from core import xmlbuild
from core import align
from core import cut_subs
from core import sync
from core import draftrender
from core import cutstages
from core import frame
from core import model_service
from core.app_meta import env, wrap_emit
from core.app_meta import console_emit
from core.xml2ae.parse import Cancelled
from core.fileio import atomic_bytes_write, atomic_json_dump, remove_quiet
from core.project_file import write_project
from . import tune
from . import textpass
from . import audio_tags
from . import edge_snap
from . import voice_keep
from .asr import load_head, transcribe_words_for_cut, transcribe_words_whole
_orig_transcribe_words_whole = transcribe_words_whole
from .decide import clip_mp3_b64, decide_markup_voted
from .takes import build_cutlog, postprocess
from .tune import (_cut_breaths, _silence_bounds, apply_speaker,
                   keep_intervals, refine_keep)
from core.umsg import ReelsiError, umsg


def _reason_of(ex: BaseException) -> str:
    """Короткая причина сбоя для строки журнала: «Тип: текст» без длинных хвостов.

    Тексты чужих ошибок (Open, CUDA, файловая система) бывают длиннее строки
    лога, а причина в них — первые слова; многострочные — схлопываем в одну.
    """
    text = str(ex).replace("\n", " ").strip()
    return "%s: %s" % (type(ex).__name__, text[:200]) if text else type(ex).__name__


def _asr_no_service(why: str) -> ReelsiError:
    return ReelsiError(umsg("asr_no_service",
                            "сервис моделей не запустился: {why} — распознавание не посчитано",
                            why=why))


def words_for_cut(
    wav_path: str, engine: str, emit: Callable[..., Any],
    fallback: Callable[..., Any] | None = None,
    model_factory: Callable[[str], tuple[Callable[[], Any], Callable[[Any], None]]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Слова для нарезки: сервис моделей, и только он — запасного пути нет (решение владельца, 30.10).

    Две дороги, и обе кончаются одним и тем же: `(full_text, words)`.

    1. **Голова GigaAM** (`engine_head`): слова считает сервис моделей. Файловый замок НЕ берём:
       слоты сервиса делят карту сами, а чужой ролик не ждём (замер: загрузка 4.6–7.2 с против
       счёта 3–6 с, а ожидание замка — до 123 с из 147 с ролика).
    2. **Остальные движки** (`ctc:*`): их распознаёт `asr_backends` тоже через сервис.

    Сервиса нет или он отказал — `ReelsiError` с причиной: модель в процессе нарезки не
    грузится, её копия рядом с занятой картой вешала машину.

    `fallback` — подменённая функция распознавания (тесты): форма ответа та же, что у
    `transcribe_words_for_cut`, и она же вызывается на движках без головы GigaAM.
    `model_factory` — фабрика «модель + выгрузка» для локальной загрузки GigaAM внутри
    `transcribe_words_for_cut`; на пути нарезки она больше не нужна (голова идёт в сервис).
    """
    emit = wrap_emit(emit)
    words: list[dict[str, Any]] = []
    head = model_service.engine_head(engine)

    if head:
        # Замок НЕ берём: слоты сервиса делают то же самое, но без ожидания
        # чужого ролика, а чужой RoFormer сервис переждёт по свободной VRAM.
        # Сервиса нет — ошибка: запасного пути нет (30.10), модель здесь не грузим.
        try:
            got = model_service.transcribe(wav_path, head)
        except Cancelled:                # «Стоп» на распознавании — не «сервиса нет»: считать здесь нельзя
            raise
        except ReelsiError:
            raise
        except Exception as ex:
            raise _asr_no_service(_reason_of(ex)) from ex
        if not got:
            raise _asr_no_service("сервис не ответил словами")
        words = got
    else:
        # Движки не через GigaAM (ctc:*) распознаёт сервис внутри asr_backends. Замка здесь нет:
        # слоты сервиса делят карту сами, а `gpu_lock` ждал бы чужой ролик.
        aicut.warn_foreign_models(emit=emit)
        if fallback is not None:
            # Подменённая функция (тесты): у неё форма ответа боевой
            _text, words = fallback(wav_path, emit=emit)
        else:
            _text, words = transcribe_words_for_cut(
                wav_path, engine=engine, emit=emit, model_factory=model_factory)

    words = [w for w in words if w["w"].strip()]
    words.sort(key=lambda w: w["start"])
    return " ".join(w["w"] for w in words), words


def gigaam_factory(
    head: str, emit: Callable[..., Any]
) -> tuple[Callable[[], Any], Callable[[Any], None]]:
    """Модель GigaAM и её выгрузка — для ЗАПАСНОГО пути в этом процессе.

    Фабрику зовут один раз на ролик: `asr.words_with_model` первым вызовом отдаёт
    модель, вторым — выгружает её. Так веса читаются с диска ОДИН раз (раньше их
    читал и `unload_ours`, и `transcribe_words_for_cut`), а после ролика VRAM
    освобождается.

    `unload` — освободить веса GigaAM в своём процессе. На этом пути их не
    грузили (модель читает фабрика и отдаёт `words_with_model`), поэтому выгрузка
    просто отпускает кеш: правила «держать запас VRAM» требуются и здесь, если
    что-то успело осесть в памяти.
    """
    def model() -> Any:
        # Локальный импорт нарочно: `gigaam` тянет torch, и импортировать его в
        # начале ролика (до выбора пути) значило бы платить за это на сервисном пути.
        emit("GigaAM: загрузка {model} (локально, word_timestamps)…", model=head, flush=True)
        return load_head(head)

    def unload(_m: Any) -> None:
        model_service.unload_models()

    return model, unload



def _breath_stage(cur_keep: Any, cur_assign: Any, wav_path: str, words: Any, out: str,
                  emit: Callable[..., Any]) -> tuple[Any, Any, list[Any]]:
    """Вздохи и кашель: CED считает только сервис моделей, в этом процессе веса не читаем.

    Прежний запасной путь считал CED в процессе нарезки под `gpu_lock("вздохи")`. Запасного
    пути нет (решение владельца, 30.10): копия модели рядом с занятой картой вешала машину.
    Сервиса нет или он не прочитал веса — `ReelsiError`, задача падает понятной ошибкой.

    Сервис нужен и без json модели вздохов: кашель считается отдельным шагом по тем же весам CED,
    поэтому прежнее «детектор выключен — сервис не поднимаем» больше не действует.
    """
    emit = wrap_emit(emit)
    try:
        model_service.preload_breath()
        return _cut_breaths(cur_keep, cur_assign, wav_path, words, out,
                            emit=emit, service=True)
    except model_service.ServiceUnavailable as ex:
        raise ReelsiError(umsg("breath_no_service",
                               "сервис моделей не запустился: {why} — вздохи и кашель не посчитаны",
                               why=str(ex))) from ex



def _audio_file_diag(wav_path: str) -> str:
    """Факты о файле звука на момент сбоя: наличие, размер, каталог."""
    exists = os.path.exists(wav_path)
    if exists:
        try:
            sz = os.path.getsize(wav_path)
            file_info = f"существует, {sz} байт ({sz / (1024 * 1024):.2f} МБ)"
        except ReelsiError: raise
        except Exception as e:
            # ошибка уходит в текст диагностики (file_info) — это и есть сообщение, поэтому не глотаем молча
            file_info = f"существует, размер неизвестен ({e})"
    else:
        file_info = "НЕ существует"

    parent = os.path.dirname(wav_path) or "."
    if os.path.exists(parent):
        try:
            items = os.listdir(parent)
            items_str = ", ".join(items) if items else "пусто"
            dir_info = f"в '{parent}': [{items_str}]"
        except ReelsiError: raise
        except Exception as e:
            # ошибка уходит в текст диагностики (dir_info) — это и есть сообщение
            dir_info = f"каталог '{parent}' недоступен ({e})"
    else:
        dir_info = f"каталог '{parent}' НЕ существует"

    return f"WAV '{wav_path}' ({file_info}; {dir_info})"


def _guard_keep(keep: Sequence[Any], words: Sequence[Any]) -> None:
    """Санитарный гард доли речи: меньше 25% (или пусто) — отказ от перезаписи."""
    kept_s = sum(e - s for s, e in keep)
    src_s = (words[-1]["end"] - words[0]["start"]) if words else 0.0
    if not keep or (src_s > 0 and kept_s < 0.25 * src_s):
        raise ReelsiError(
            f"ИИ вырезал почти весь ролик: осталось {kept_s:.1f}с из {src_s:.1f}с "
            f"({len(keep)} сег.). Ничего не перезаписываю — прошлая нарезка цела. "
            f"Проверь модель и промпт в настройках ⚙ и запусти ещё раз.")


def _edge_stage(stages: dict[str, Any], keep: Any, assign: Any, wav_path: str,
                emit: Callable[..., Any]) -> tuple[Any, Any, list[tuple[float, float]]]:
    """Ступень «Края по звуку»: правило владельца поверх подгона и вздохов.

    Идёт ПОСЛЕ подгона и вздохов (он уже выровнял куски по звуку) и ДО гарда и
    сборки XML. Звук тот же wav, что у подгона и вздохов. Сбой чтения звука — не
    повод ронять нарезку: предупреждение в лог и края как были. Пустой результат
    тоже откатываем: нарезка важнее доводки. assign идёт за родителями кусков,
    поэтому дыра внутри куска не меняет камеру. Возвращает (keep, assign, срезы для cutlog).
    """
    if not stages.get("edges", True):
        return keep, assign, []
    try:
        mask = edge_snap.speech_mask(wav_path, tune.EDGE_DB)
        # Длину берём из самого wav: маска короче звука на окно 30 мс, и хвост
        # последнего куска законно доходит до конца файла.
        duration = sf.info(wav_path).duration
    except Exception as ex:
        emit("  края по звуку: звук не прочитан ({err_type}: {err}), края оставлены как были",
             err_type=type(ex).__name__, err=str(ex), flush=True)
        return keep, assign, []
    new_keep, parents, st = edge_snap.snap_keep_stats(
        keep, mask, tune.EDGE_PAD_HEAD, tune.EDGE_PAD_TAIL, tune.EDGE_HOLE)
    # Кусок не выходит за начало и конец звука (обрезка и выброс — с родителями)
    new_keep, parents = edge_snap.clamp_keep(new_keep, parents, duration)
    # Кусок не шире исходного: доводка расширяла края и возвращала вырезанные паузы
    new_keep, parents = edge_snap.shrink_only(list(keep), new_keep, parents)
    # Инвариант: куски упорядочены и не накладываются, с наложением монтаж не сойдётся
    for j in range(len(new_keep)):
        a, b = new_keep[j]
        if a > b or (j + 1 < len(new_keep) and b > new_keep[j + 1][0] + 1e-9):
            k = min(j + 1, len(new_keep) - 1)
            raise ReelsiError(umsg("edge_overlap",
                "края по звуку: куски наложились, кусок {j} [{a0:.2f}–{b0:.2f}] "
                "и кусок {k} [{a1:.2f}–{b1:.2f}]. XML не записан",
                j=j, k=k, a0=a, b0=b, a1=new_keep[k][0], b1=new_keep[k][1]))
    if not new_keep and keep:
        emit("  края по звуку: ничего не осталось, края оставлены как были", flush=True)
        return keep, assign, []
    new_assign = [assign[p] for p in parents] if assign is not None else None
    spans = edge_snap.removed_spans(list(keep), new_keep)
    emit("  края по звуку: подрезано краёв {n_edges}, вырезано вдохов {n_holes} ({sec:.1f} с)",
         n_edges=st["edges"], n_holes=st["holes"], sec=st["sec"], flush=True)
    return new_keep, new_assign, spans


# --------------------------------------------------------------------------- #
# Оркестратор
# --------------------------------------------------------------------------- #
def _added_outside(new: Sequence[tuple[float, float]], old: Sequence[tuple[float, float]]) -> float:
    """Сколько секунд новые куски добавили сверх исходных: «по краям добрано» в строке лога."""
    total = 0.0
    for a, b in new:
        part = b - a
        for s, e in old:
            part -= max(0.0, min(b, e) - max(a, s))
        total += max(0.0, part)
    return total


def _write_voicefeat(path: str, res: Any, keep: Sequence[tuple[float, float]], words: Sequence[Any],
                     model_name: str, model_sha: str) -> None:
    """Сайдкар `.voicefeat.npz` — вход самообучения (VD): признаки и куски, звук заново не читаем.

    Пишем через `core.fileio`: в памяти, затем атомарно. Куски — решения ДО extend (как пришли из модели).
    """
    buf = io.BytesIO()
    np.savez_compressed(
        buf,
        X=np.asarray(res.X, dtype=np.float32),
        pieces=np.asarray(keep, dtype=np.float64).reshape(-1, 2),
        words_start=np.asarray([w["start"] for w in words], dtype=np.float64),
        words_end=np.asarray([w["end"] for w in words], dtype=np.float64),
        words_text=np.asarray([w["w"] for w in words], dtype=str),
        n=np.asarray(len(res.X), dtype=np.int64),
        model=np.asarray([model_name, model_sha], dtype=str),
        post=np.asarray(voice_keep.POST, dtype=np.float64),
        version=np.asarray(1, dtype=np.int64),
    )
    atomic_bytes_write(path, buf.getvalue())


def _voice_stage(keep: Any, assign: Any, wav_path: str, words: Any, out: str, speaker: str | None,
                 emit: Callable[..., Any]) -> tuple[Any, Any, list[dict[str, Any]], list[dict[str, Any]]]:
    """Ступень «Голос и паузы»: по кадрам 10 мс решает, что оставить; заменяет подгон, вздохи и края.

    Звук — тот же wav, что у подгона и вздохов (`breath.read_mono`). Вероятности речи — сервис
    моделей (FireRedVAD): без него ступень падает понятной ошибкой, запасного пути нет. Модель — общая
    (`voice_keep.model_path`). Причины вырезов пишет `voice_keep.reason`, здесь их не дублируем.

    Возвращает (keep, assign, метки для .breaths.json, вырезы для cutlog). Метки пишутся ВСЕГДА,
    даже пустым списком (как `_cut_breaths`): иначе редактор показал бы метки прошлого прогона.
    """
    from core import breath
    emit = wrap_emit(emit)
    try:
        firered = model_service.frvad_probs(wav_path)
    except model_service.ServiceUnavailable as ex:
        # Код общий с автозвуком (`core/voice_auto.py`): текст и перевод берутся по коду, {what} — что не посчиталось.
        raise ReelsiError(umsg("voice_no_service",
                               "сервис моделей не запустился: {why} — {what} не посчитано",
                               why=str(ex), what="ступень «Голос»")) from ex
    x = breath.read_mono(wav_path)
    mpath = voice_keep.model_path(speaker)
    model = voice_keep.load_model(mpath)
    res = voice_keep.run(x, firered, words, list(keep), model)
    new_keep = res.pieces_new
    if not new_keep and keep:
        raise ReelsiError("ступень «Голос» не оставила ни одного куска — прошлая нарезка цела")
    if any(p < 0 for p in res.parents):
        raise ReelsiError("ступень «Голос»: кусок без родителя — нарезка не записана")
    new_assign = [assign[p] for p in res.parents] if assign is not None else None

    name = os.path.basename(mpath)
    with open(mpath, "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()
    base = os.path.splitext(out)[0]
    atomic_json_dump(base + ".breaths.json", res.marks, indent=1)
    _write_voicefeat(base + ".voicefeat.npz", res, keep, words, name, sha)

    removed_sec = sum(r["t1"] - r["t0"] for r in res.removed)
    emit("  голос: кусков {n_in} → {n_out}, вырезано {sec:.1f} с, по краям добрано {add:.1f} с, модель {name}",
         n_in=len(keep), n_out=len(new_keep), sec=removed_sec,
         add=_added_outside(new_keep, keep), name=name, flush=True)
    return new_keep, new_assign, res.marks, res.removed


def run(wav_path: str, cams: Sequence[str], offsets: Sequence[float], out: str, scale: float, model: str | None = None,
        cam_return: int = 2, no_draft: bool = False, speaker: str | None = None, dedupe: bool | None = None, stages: dict[str, Any] | None = None, emit: Callable[..., Any] = console_emit,
        engine: str | None = None, votes: int | None = None) -> tuple[Any, Any, Any, Any]:
    """Полный GigaAM-путь. Возвращает (keep, cutlog, draft_path, info).

    wav_path  — 16кГц wav камеры 1 (уже извлечён sync'ом в omni_cut)
    cams       — список путей к камерам (для xmlbuild/рендера)
    offsets    — синхронизация камер
    out        — итоговый XML (xmlbuild пишет сюда каждую итерацию)
    scale      — вертикальный scale для xmlbuild
    model      — модель LM Studio для 27b (None -> активный профиль)
    speaker    — профиль спикера (speakers/*.json): свои пороги под его студию
                 и говор. None = калибровка по спикеру A, как было
    dedupe     — чистка дублей кодом. None = профиль спикера
                 (`speakers.CUT_DEFAULTS.dedupe`) либо дефолт False.
    stages     — словарь ступеней нарезки; если задан, draft/dedupe/etc
                 берутся из него.
    engine     — ASR-движок с пословными таймингами (None -> aicut.cut_asr_engine()).
    votes      — прогонов решения (1..3). None -> настройка из ai_config (aicut.cut_votes()).
    """
    emit = wrap_emit(emit)
    apply_speaker(speaker, emit=emit)
    raw_stages = dict(stages) if stages is not None else {}
    if stages is None:
        raw_stages["draft"] = not no_draft
        if dedupe is not None:
            raw_stages["dedupe"] = dedupe

    norm_stages, branch = cutstages.normalize(raw_stages)

    if branch == "gigaam" and not norm_stages.get("asr", True):
        raise ValueError("GigaAM-ветка требует распознавания речи (asr=True)")

    # Отличаем явное задание dedupe (галка/флаг) от дефолта:
    # если dedupe задан явно в сыром входе — перекрываем tune.DEDUPE и печатаем упоминание галки;
    # если не задан — tune.DEDUPE не трогаем (остаётся из apply_speaker), в postprocess передаём None.
    explicit_dedupe = raw_stages.get("dedupe")
    if explicit_dedupe is not None:
        dedupe_bool = bool(explicit_dedupe)
        tune.DEDUPE = dedupe_bool
        if dedupe_bool:
            emit("  чистка дублей: включена (галка шага 1)", flush=True)
        else:
            emit("  чистка дублей: ВЫКЛЮЧЕНА (галка шага 1)", flush=True)
        postprocess_dedupe = dedupe_bool
    else:
        postprocess_dedupe = None
    work = tempfile.mkdtemp(prefix="gigaamcut_")
    # Маркер для сервера (api/jobs.py): «Стоп» = taskkill /F, атекситы не идут, и
    # gigaamcut_* с черновыми/вырезочными WAV оставался в %TEMP% — _kill_curproc
    # чистит каталог по этому маркеру. finally закрывает штатный путь и SystemExit
    # («ИИ вырезал почти весь ролик»).
    print(f"WORK_DIR={work}", flush=True)
    try:
        return _run(wav_path, cams, offsets, out, scale, model=model,
                    cam_return=cam_return, no_draft=no_draft,
                    speaker=speaker, dedupe=postprocess_dedupe, stages=norm_stages, emit=emit,
                    engine=engine, votes=votes)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _run(wav_path: str, cams: Sequence[str], offsets: Sequence[float], out: str, scale: float, model: str | None = None,
         cam_return: int = 2, no_draft: bool = False, speaker: str | None = None, dedupe: bool | None = None, stages: dict[str, Any] | None = None, emit: Callable[..., Any] = console_emit,
         engine: str | None = None, votes: int | None = None) -> tuple[Any, Any, Any, Any]:

    emit = wrap_emit(emit)
    N = len(cams)
    if stages is None:
        raw = {}
        raw["draft"] = not no_draft
        if dedupe is not None:
            raw["dedupe"] = dedupe
        stages, _ = cutstages.normalize(raw)
    else:
        stages, _ = cutstages.normalize(stages)

    if engine is None:
        engine = aicut.cut_asr_engine(emit=emit)

    # --- Шаг 1-2: GigaAM/CTC целиком -> слова с РОДНЫМИ таймингами (без wav2vec2) ---
    # Слова просим у сервиса моделей: он держит веса в памяти и считает слоты
    # разом. Не ответил — ошибка задачи (см. words_for_cut), здесь не считаем.
    # Подменённая в тестах функция подменяет распознавание целиком: модель
    # там не грузится, и разбирать её жизненный цикл нечего.
    emit("== GigaAM whole-file нарезка ==", flush=True)
    if transcribe_words_whole is not _orig_transcribe_words_whole:
        full_text, words = words_for_cut(wav_path, engine, emit,
                                         fallback=transcribe_words_whole)
    else:
        full_text, words = words_for_cut(wav_path, engine, emit,
                                         model_factory=lambda head: gigaam_factory(head, emit))
    if not words:
        raise RuntimeError("GigaAM не дал ни одного слова — проверь аудио")
    # Второй проход: Whisper правит написание слов CTC (тайминги остаются CTC) — по этому
    # тексту решается разрез. Слова исходника (`sub_src`) сохраняем для разбора правок на
    # шаге 1; субтитры из них не строим — решение владельца 27.10. Выключено — ничего не меняем.
    text_engine = aicut.cut_text_asr_engine(emit=emit)
    sub_src: list[dict[str, Any]] | None = None
    if text_engine:
        words, sub_src = textpass.text_pass(wav_path, words, text_engine, emit)
        full_text = " ".join(w["w"] for w in words)
    src_s = (words[-1]["end"] - words[0]["start"]) if words else 0.0
    silence_bounds: Any
    if stages.get("pauses") != "off":
        silence_bounds = _silence_bounds(words)
        if silence_bounds:
            emit("  тишина: {count} жёстких границ реза (всегда вырезаются)",
                 count=len(silence_bounds), flush=True)
    else:
        silence_bounds = []

    # --- Шаг 4: 27b решает ДОСЛОВНО (по всем словам, с полным контекстом) ---
    if stages.get("sense", True):
        # Метки звука считаем ДО выгрузки LM Studio: модель эмоций берёт видеопамять,
        # и LM Studio должна уже отпустить её, а не держать рядом.
        audio_text = None
        audio: tuple[str, str] | None = None
        cut_path_eff = aicut.cut_path_effective()
        if cut_path_eff == "text" and aicut.cut_path() == "audio" and not aicut.cut_path_explicit():
            # «Звук» по умолчанию, а модель шага cut_audio не слышит (или каталог о ней не
            # знает) — идём текстом. Строка в журнале, иначе непонятно, почему не «звук».
            try:
                no_audio_model = aicut.resolve_profile(
                    None, None, name=aicut.step_profile("cut_audio")).get("model") or "?"
            except Exception:  # профиля нет — имя модели в строке журнала не главное
                no_audio_model = "?"
            emit("  путь решения: текст — модель «{model}» не принимает звук "
                 "(путь «звук» включается сам только у модели со звуковым входом)",
                 model=no_audio_model, flush=True)
        if cut_path_eff == "audio":
            # Путь «звук»: модель шага cut_audio слушает весь ролик сама, поэтому метки
            # звука здесь не считаем. Модель без звукового входа по каталогу — отказ до вызова.
            prof = aicut.resolve_profile(None, None, name=aicut.step_profile("cut_audio"))
            emit("  путь решения: звук ({model})", model=prof.get("model"), flush=True)
            if aicut.catalog.caps(prof.get("provider"), prof.get("model"), emit=emit)["audio_in"] is False:
                raise ReelsiError(umsg("model_no_audio",
                                       "Модель «{model}» не принимает звук — выбери для пути «звук» модель со звуковым входом",
                                       model=prof.get("model") or "?"))
            # Отрезок — весь ролик с полсекундой по краям (как в стенде): модель слышит тот же текст.
            audio = (clip_mp3_b64(wav_path, max(0.0, words[0]["start"] - 0.5), words[-1]["end"] + 0.5), "mp3")
        elif aicut.cut_audio_tags():
            rows = audio_tags.phrase_features(wav_path, words, emit)
            if rows:
                audio_text = audio_tags.tagged_text(words, rows)
                emit("  метки звука: {n} фраз, с метками {m}",
                     n=len(rows), m=audio_text.count("⟨"), flush=True)
        else:
            emit("  метки звука: выключены (настройки)", flush=True)
        # Модель LM Studio грузит и держит аренду сам запрос решения (`llm.hold_local_model`):
        # выгружать «наши» модели здесь нельзя — это выгрузило бы модель соседнего ролика.
        if audio is not None:
            # Модель пути «звук» — профиль шага cut_audio (не CLI-переопределение `model`).
            kept, drop, _notes, cutlog = decide_markup_voted(
                words, full_text, model=None, emit=emit, silence_bounds=silence_bounds,
                votes=votes if votes else aicut.cut_votes(), audio=audio)
        else:
            kept, drop, _notes, cutlog = decide_markup_voted(
                words, full_text, model=model, emit=emit, silence_bounds=silence_bounds,
                votes=votes if votes else aicut.cut_votes(), audio_text=audio_text)
        rule = {i: "decide_markup" for i in drop}
        # Санитарный гард решения модели (до чистки кодом):
        # если 27b забраковала почти всю речь, postprocess (особенно veto_unique_drops
        # при dedupe=True) не должен маскировать сбой возвратом всего текста под видом успеха.
        model_keep = keep_intervals(words, kept, silence_bounds)
        model_keep = [(s, e) for s, e in model_keep if round(e * 60) - round(s * 60) > 0]
        _guard_keep(model_keep, words)
    else:
        kept = set(range(len(words)))
        drop = set()
        _notes = ""
        cutlog = []
        rule = {}

    # --- Шаг 4б: чистка решения кодом (повторы/обрубки/микро-островки) ---
    # Умная модель размечает текст сама; force_takes/dedupe_repeats режут
    # перечисления и ролевую речь, veto_unique_drops возвращает верно
    # вырезанный оффтопик (замер на 5 роликах: 6 из 6 вырезов кода ошибочны).
    # Поэтому при выключенном dedupe включаем light-режим (только drop_micro_keeps).
    # История: старый замер на C1353 показал, что со спором код страховал от
    # сноса всех заходов разом («чтобы не дать» ×3), поэтому при включённом
    # dedupe (галка «Правка нарезки кодом») спор с моделью по-прежнему доступен.
    # rule — атрибуция вырезов: кто снял кусок, видно в .cuts.json.
    postprocess(words, kept, drop, silence_bounds,
                light=(env("LIGHT_POST") == "1"), emit=emit,
                dedupe=dedupe, rule=rule)

    # --- финал: пересобрать XML по итоговому keep (на всякий случай актуальный) ---
    keep = keep_intervals(words, kept, silence_bounds)
    keep = [(s, e) for s, e in keep if round(e * 60) - round(s * 60) > 0]
    # Санитарный гард (см. тот же в omni_cut): пустой keep оставлял last_info=None,
    # и вызывающий падал невнятным AttributeError уже ПОСЛЕ полного прогона
    # GigaAM+LLM. Плюс защищаем готовый out.xml от перезаписи пустышкой.
    # Гард проверяется ТОЛЬКО когда включён sense.
    if stages.get("sense", True):
        _guard_keep(keep, words)
    # Камеры раскладываем по СМЫСЛОВЫМ кускам, и только потом подгоняем резы по
    # звуку: refine режет фразу на части (вдох/пауза внутри), а assign_cameras
    # обязан менять камеру на соседнем куске — без наследования картинка прыгала
    # бы прямо на вдохе посреди фразы.
    assign = (align.assign_cameras(keep, N, return_every=cam_return, big_chunk_sec=6.0)
              if N > 1 else None)

    def _apply_audio_stages(cur_keep: Any, cur_assign: Any) -> tuple[Any, Any, list[Any], list[Any]]:
        # «Голос и паузы» заменяет подгон, вздохи и края (normalize гасит их сам): один шаг вместо трёх.
        if stages.get("voice", False):
            return _voice_stage(cur_keep, cur_assign, wav_path, words, out, speaker, emit)
        if stages.get("refine", True):
            k, parents = refine_keep(cur_keep, wav_path, words=words, emit=emit)
            a = [cur_assign[p] for p in parents] if cur_assign is not None else None
        else:
            k = cur_keep
            a = cur_assign
        if stages.get("breath", True):
            k, a, b_marks = _breath_stage(k, a, wav_path, words, out, emit)
        else:
            b_marks = []
        return k, a, b_marks, []

    voice_cuts: list[dict[str, Any]] = []
    if stages.get("voice", False) or stages.get("refine", True) or stages.get("breath", True):
        try:
            keep, assign, breath_marks, voice_cuts = _apply_audio_stages(keep, assign)
        except (sf.SoundFileError, FileNotFoundError, OSError) as ex:
            diag = _audio_file_diag(wav_path)
            emit("  сбой чтения аудио ({err_type}: {err}), пробую перевыпустить WAV: {diag}",
                 err_type=type(ex).__name__, err=str(ex), diag=diag, flush=True)
            try:
                if cams:
                    sync.extract_audio(cams[0], wav_path)
                else:
                    raise RuntimeError(f"нет камер для извлечения звука ({cams})")
                keep, assign, breath_marks, voice_cuts = _apply_audio_stages(keep, assign)
                emit("  WAV успешно перевыпущен, подгон звука и вздохи выполнены", flush=True)
            except ReelsiError: raise
            except Exception as retry_ex:
                diag_after = _audio_file_diag(wav_path)
                raise ReelsiError(
                    f"Не удалось прочитать аудио для подгона нарезки и вздохов: {retry_ex}. "
                    f"Повторное извлечение звука из {cams[0] if cams else 'камеры'} не помогло. "
                    f"Диагностика: {diag_after}. Прошлая нарезка цела.") from retry_ex
    else:
        breath_marks = []

    # --- края по звуку: после подгона и вздохов, до гарда и XML (см. _edge_stage) ---
    if stages.get("voice", False):
        edge_spans: list[tuple[float, float]] = []      # края — часть «Голоса», отдельного шага нет
    else:
        keep, assign, edge_spans = _edge_stage(stages, keep, assign, wav_path, emit)

    # --- зеркальный санитарный гард: речь > 30с одним куском — отказ ---
    # Речь длиннее 30с, вышедшая ОДНИМ куском, — признак того, что ступени подгона
    # по звуку и вздохов не отработали (HOLE_MIN=0.15с на живой речи всегда режет
    # несколько дыр). Защищаем готовый XML от перезаписи неразрезанным роликом.
    # Проверяется, когда включён refine, breath или voice.
    if stages.get("refine", True) or stages.get("breath", True) or stages.get("voice", False):
        kept_s = sum(e - s for s, e in keep)
        if len(keep) == 1 and (kept_s > 30.0 or src_s > 30.0):
            raise ReelsiError(
                f"Нарезка вернула весь ролик одним куском: {kept_s:.1f}с "
                f"({len(keep)} сег., исходная речь {src_s:.1f}с > 30с) — "
                f"подгон по звуку и детектор вздохов не разделили речь. "
                f"Ничего не перезаписываю — прошлая нарезка цела.")

    # Формат ролика берём у спикера нарезки — сайдкара рядом с XML ещё нет (его
    # пишем ниже, после XML), а формат нужен прямо сейчас: он задаёт размер
    # секвенции. Профиля нет (обычная CLI-нарезка) — 9:16, как было.
    _seq_w, _seq_h = frame.frame_size(frame.speaker_format(speaker))
    # Субтитры в XML не кладём: решение владельца 27.10 — они считаются на шаге 2 после
    # утверждения нарезки (Whisper, отдельно). Поэтому и .words.json/.srt здесь не пишем.
    last_info = xmlbuild.build(cams, keep, offsets, out, assign=assign,
                               seq_w=_seq_w, seq_h=_seq_h,
                               sub_words=None, music_path=None)
    # Субтитры прошлой нарезки этого клипа снимаем ПОСЛЕ удачной сборки: иначе старые
    # .words.json/.srt остались бы рядом с новым XML без субтитров, и шаг 2 или редактор
    # приняли бы их за свои.
    cut_subs.clear_sidecars(out)
    # Вход самообучения прошлой нарезки снимаем, когда ступень «Голос» выключена: иначе старый
    # .voicefeat.npz остался бы рядом с новым XML. (.breaths.json и .cuts.json перезаписываются всегда.)
    if not stages.get("voice", False):
        remove_quiet(os.path.splitext(out)[0] + ".voicefeat.npz")
    if sub_src:
        # Слова всего исходника — для разбора правок на шаге 1 и стенда калибровки нарезки.
        # Сохраняем ПОСЛЕ удачной сборки: если сборка упала, прошлая нарезка осталась бы
        # рядом с чужими словами.
        cut_subs.save_source_words(out, sub_src)
    # обновить cutlog под итоговый drop (после возможных возвратов). rule — имя
    # функции/источника, снявшего каждый кусок: без него «кто виноват
    # в лишнем резе» не видно, всё помечено «GigaAM + 27b».
    cutlog = build_cutlog(words, drop, silence_bounds, breath_marks, rule=rule,
                          edge_spans=edge_spans, voice_spans=voice_cuts)

    # --- сайдкары пишем ДО чернового рендера, а не после (2026-08-13) ---
    # Раньше их писал omni_cut.py уже ПОСЛЕ возврата пайплайна — то есть после
    # рендера черновика. «Стоп»/крах на рендере (он минутный) оставлял XML и
    # breaths.json на месте, а project.json/cuts.json — нет: 11 роликов двух
    # спикеров (11-12.08) так и остались без cuts.json, и ручная доводка по ним
    # не превращается в разметку для train_breath. Пишем здесь, сразу после XML:
    # рендер может умереть когда угодно, разметка — уже на диске.
    proj = {"cams": cams, "offsets": offsets, "fps": 60, "cam_return": cam_return,
            "scale": scale, "keep": [[round(s, 3), round(e, 3)] for s, e in keep]}
    if speaker:
        proj["speaker"] = speaker
    write_project(os.path.splitext(out)[0] + ".project.json", cast(Any, proj))
    cutlog.sort(key=lambda c: c["t0"])
    atomic_json_dump(os.path.splitext(out)[0] + ".cuts.json", cutlog, indent=1)

    # --- финальный черновик по итоговому keep (консистентно с XML) ---
    # draft_path возвращается всегда, а присваивался только при черновике: при
    # --no-draft (или падении render_draft) в конце 5-10-минутного прогона
    # GigaAM+LLM падал UnboundLocalError. Инициализируем заранее.
    draft_path = None
    if stages.get("draft", False):
        try:
            draft_path = draftrender.render_draft(out, emit=emit)
        except ReelsiError: raise
        except Exception as ex:
            emit("  финальный черновик не собрался: {err}", err=str(ex), flush=True)

    # --- чистка временных файлов ---
    try:
        draftrender.clean_tmp(os.path.dirname(out) or ".", emit=lambda *x: None)
    except ReelsiError: raise
    except Exception:
        pass  # уборка _tmp не удалась — результат нарезки уже готов

    emit("\n-> GigaAM-cut: {out}  ({n_keep} интервалов, {n_drop} слов вырезано)",
         out=out, n_keep=len(keep), n_drop=len(drop), flush=True)
    return keep, cutlog, draft_path, last_info