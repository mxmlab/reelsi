# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Нарезка одного ролика по целому файлу GigaAM (единственный путь нарезки).

sync камер -> обработка голоса спикера -> gigaam_cut: GigaAM распознаёт файл целиком,
LLM решает рез -> Premiere XML (пишет gigaam_cut) и сайдкары `.project.json` / `.cuts.json`
(пишет этот модуль). Логика самой нарезки — в пакете core/gigaam_cut/.

    python omni_cut.py --cam1 A.MP4 --cam2 B.MP4 --out cut.xml
"""
import sys, os, argparse, tempfile
from typing import Any, cast

# Импорт до первого try: сторож `except ReelsiError` ниже обязан видеть это имя.
from core.umsg import ReelsiError, cli_error

try:
    cast(Any, sys.stdout).reconfigure(encoding="utf-8")
    cast(Any, sys.stderr).reconfigure(encoding="utf-8")   # текст ошибки идёт в stderr — иначе \uXXXX
except ReelsiError: raise
except Exception:
    pass  # поток без reconfigure — русский текст ошибки и так уходит в stderr
from core import arrowfix  # noqa: F401  # предзагрузка pyarrow до torch во избежание краша arrow.dll, не переставлять ниже
from core import sync
from core import speakers
from core import voicefx
from core import voice_auto
from core.app_meta import wrap_emit
from core.fileio import atomic_json_dump
from core.project_file import write_project


def write_cut_project(out: str, cams: list[str], offsets: list[float], cam_return: int,
                      scale: float, keep: Any, speaker: str | None) -> None:
    """project.json (сайдкар редактора нарезки) — пишется ЦЕЛИКОМ заново.

    speaker кладём сюда, чтобы шаг AE подхватил его стиль, не спрашивая заново.
    Флаг `text_subs` сюда не переносим: прошлой нарезки он относится к её XML, а не к этой.
    Перенос из старого project.json воскрешал бы флаг, и правка блоков пересобрала бы
    субтитры, которых в XML нет (решение владельца 27.10: субтитры только на шаге 2)."""
    proj: dict[str, Any] = {"cams": cams, "offsets": offsets, "fps": 60, "cam_return": cam_return,
                            "scale": scale, "keep": [[round(s, 3), round(e, 3)] for s, e in keep]}
    if speaker:
        proj["speaker"] = speaker
    write_project(os.path.splitext(out)[0] + ".project.json", cast(Any, proj))


def main(work: str) -> None:
    """Собственно нарезка. `work` — рабочий каталог (создаёт обёртка в
    `__main__`, он же чистит в finally; при «Стоп» его удаляет сервер в
    `_kill_curproc` по маркеру WORK_DIR= из stdout)."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--cam1")
    ap.add_argument("--cam2")
    ap.add_argument("--cam", action="append", default=[],
                    help="камера (можно повторять для 3-4 камер; аудио ВСЕГДА с первой)")
    ap.add_argument("--model", default=None, help="модель LM Studio для keep/drop (деф. 27b)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--scale", type=float, default=50.4)
    ap.add_argument("--cam_return", type=int, default=2)
    ap.add_argument("--no-draft", action="store_true", help="без чернового .draft.mp4")
    ap.add_argument("--speaker", default=None,
                    help="профиль спикера (speakers/*.json): пороги нарезки под "
                         "его студию и говор")
    ap.add_argument("--dedupe", dest="dedupe", action=argparse.BooleanOptionalAction,
                    default=None,
                    help="чистка дублей кодом. Явный флаг (пришёл с галки "
                         "шага 1) перекрывает профиль спикера; без флага — профиль "
                         "либо дефолт False")
    ap.add_argument("--no-sense", action="store_true",
                    help="без ИИ-разметки смысловых кусков")
    ap.add_argument("--no-refine", action="store_true",
                    help="без подгона резов по звуку")
    ap.add_argument("--no-breath", action="store_true",
                    help="без вырезания вздохов")
    ap.add_argument("--no-edges", action="store_true",
                    help="без доводки краёв по звуку")
    ap.add_argument("--no-pauses", action="store_true",
                    help="без вырезания пауз")
    ap.add_argument("--no-voice", action="store_true",
                    help="без ступени «Голос и паузы» (тогда подгон, вздохи и края по старым правилам)")
    ap.add_argument("--votes", type=int, default=None,
                    help="прогонов решения 1..3, голосование большинством "
                         "(деф. — из настроек)")
    a = ap.parse_args()
    cams = [c for c in ([a.cam1, a.cam2] + list(a.cam)) if c]
    if not cams:
        ap.error("нужна хотя бы одна камера (--cam1 или --cam)")
    N = len(cams)
    wavs = [os.path.join(work, f"a{k}.wav") for k in range(N)]
    print("извлекаю аудио...", flush=True)
    sync.extract_audio(cams[0], wavs[0])
    offsets = [0.0]
    for k in range(1, N):
        sync.extract_audio(cams[k], wavs[k])
        off, conf = sync.find_offset(wavs[0], wavs[k])
        offsets.append(off)
        print(f"синк К{k+1}: {off:+.3f}s (увер. {conf:.2f})", flush=True)

    # === GigaAM whole-file путь (отдельный пакет gigaam_cut/) ===
    # Движок нарезки резолвится из active_cut_asr внутри gigaam_cut.
    # Голос спикера (настройки — в профиле speakers/*.json). Синхронизация камер
    # выше посчитана по СЫРОМУ звуку, поэтому подмена wavs[0] её не трогает:
    # Включена обработка (`core.voicefx.voice_fx_on`) — нарезка слушает голос
    # ПОСЛЕ ВСЕЙ цепочки спикера (шумодав + включённые VST-плагины) и громкость
    # стиля: распознавание, вздохи и паузы идут по тому же звуку, что уедет в
    # ролик. Собирает цепочку `apply_cut_fx` той же дверью, что и вывод
    # (`render_cached`), и кеширует её целиком: повторная нарезка без правок
    # ничего не печёт заново. Итоговый `.voice.wav` тут НЕ запекается: он
    # печётся на выводе (сборка AE/XML/DRP/черновик) под настройки на тот момент.
    # Шаг сам терпит сбой: нарезка важнее обработки.
    _vemit = wrap_emit(lambda m: print(m, flush=True))
    speaker_prof = speakers.load(a.speaker) if a.speaker else None
    voicefx.apply_cut_fx(wavs[0], cams[0], speaker_prof, emit=_vemit)
    from core.gigaam_cut import run as _gc_run
    voice_auto.step(voice_auto.STEP_ASR)
    stages: dict[str, Any] = {}
    # Явный draft: в CLI без флага --no-draft черновик включён
    stages["draft"] = not a.no_draft
    if a.dedupe is not None:
        stages["dedupe"] = a.dedupe
    if a.no_sense:
        stages["sense"] = False
    if a.no_refine:
        stages["refine"] = False
    if a.no_breath:
        stages["breath"] = False
    if a.no_edges:
        stages["edges"] = False
    if a.no_pauses:
        stages["pauses"] = "off"
    if a.no_voice:
        stages["voice"] = False
    keep, cutlog, draft_path, info = _gc_run(
        wavs[0], cams, offsets, a.out, a.scale, model=a.model,
        cam_return=a.cam_return, speaker=a.speaker, stages=stages,
        emit=lambda *a, **k: print(*a, flush=True), votes=a.votes)
    voice_auto.step(voice_auto.STEP_BUILD)
    write_cut_project(a.out, cams, offsets, a.cam_return, a.scale, keep, a.speaker)
    # cut-log: что именно и почему убрано
    cutlog.sort(key=lambda c: c["t0"])
    logf = os.path.splitext(a.out)[0] + ".cuts.json"
    atomic_json_dump(logf, cutlog, indent=1)
    print(f"\n=== ЧТО УБРАНО ({len(cutlog)}) — решения ИИ ===", flush=True)
    for c in cutlog:
        print(f"  {c['t0']:6.1f}-{c['t1']:6.1f}  [{c['source']}]  «{c['text'][:70]}»  — {c['reason'][:70]}", flush=True)
    print(f"\n-> {a.out}  ({info.get('total_s', 0):.0f}s, {info.get('segments')} сег., {N} кам.)  + {os.path.basename(logf)}", flush=True)
    return


if __name__ == "__main__":
    try:
        # Рабочий каталог камер не переживает «Стоп»: taskkill /F убивает процесс без
        # атекситов, и omnicut_* с WAV целой камеры остаётся в %TEMP% (до ~230 МБ за
        # отмену). Маркер WORK_DIR= печатается сразу — сервер (api/jobs.py) читает его
        # из stdout и чистит каталог в _kill_curproc. finally здесь — для штатного
        # выхода и SystemExit («вырезал почти всё»).
        import tempfile, shutil
        _work = tempfile.mkdtemp(prefix="omnicut_")
        print(f"WORK_DIR={_work}", flush=True)
        try:
            main(_work)
        finally:
            shutil.rmtree(_work, ignore_errors=True)
    except ReelsiError as e:
        cli_error(e)
