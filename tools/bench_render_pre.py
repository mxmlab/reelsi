#!/usr/bin/env python
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Стенд предрасчёта рендера: сколько стоят части и можно ли брать голову из масок рото.

Зачем. Рендер сейчас сам грузит RVM, считает трек головы и маски рото, и всё это идёт
по очереди. Прежде чем строить «сервис ресурсов» (он решит, сколько расчётов пускать
параллельно по живым ресурсам машины), нужны три цифры:

  2a — сколько стоит каждая часть предрасчёта по роликам (загрузка RVM, трек головы, маски рото);
  2b — ускоряют ли 2–3 потока RVM на одной карте маски рото и сколько при этом видеопамяти;
  2c — можно ли брать позицию головы из масок рото вместо отдельного трека (сверка по времени).

Что НЕ делаем: рендер, сборку XML, запись рядом с XML и в папки клипов. Стенд читает XML
и видео, а пишет только внутрь --out: маски (у каждого прогона своя пустая папка, кэш масок
не переиспользуется), отчёт report.json / report.md и лог log.txt. Папку --out лучше задавать
явно: по умолчанию это подпапка временного каталога, а его чистят посторонние процессы.

Запуск::

    py -3.10 tools/bench_render_pre.py --smoke --xml "путь\\к\\ролику.xml"
    py -3.10 tools/bench_render_pre.py --xml A.xml --xml B.xml --max-sec 60 --threads 1,2,3 --pool-ranges 24

Полный замер гоняет архитектор; агентный прогон и смоук — только --smoke.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence, TypeVar

# Скрипт запускают и как `python tools/bench_render_pre.py`: тогда sys.path[0] — папка tools.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import headtrack, roto  # noqa: E402
from core.xml2ae.parse import parse_full  # noqa: E402

T = TypeVar("T")

# Личный путь в публикуемом коде запрещён (сторож test_public_clean). Временная папка —
# только запасной вариант: её чистят посторонние процессы, поэтому --out лучше задавать явно.
DEFAULT_OUT = str(Path(tempfile.gettempdir()) / "reelsi_svbench")
TRACK_FPS = 10            # частота трека головы и сверки масок (как в core.headtrack.track)
ROTO_W = 432              # ширина кадра трека головы
VRAM_MIN_MIB = 2048       # свободной VRAM меньше — уровень параллельности не гоняем
MATCH_TOL_SEC = 0.05      # допуск сопоставления точек трека и маски по времени
GPU_POLL_SEC = 0.5        # период опроса nvidia-smi во время уровня параллельности
SMOKE = {"max_sec": 8.0, "threads": "1,2", "pool_ranges": 4}

MATCH_COUNTERS = ("track_points", "track_with_hx", "pairs", "both_none",
                  "only_track_none", "only_mask_none", "covered")


# ---------------------------------------------------------------- чистые функции

def pick_ranges(ranges: Iterable[Sequence[float]], max_sec: float, min_sec: float) -> list[tuple[float, float]]:
    """Участки по порядку, пока сумма длительностей не дойдёт до max_sec.

    Короче min_sec — пропуск (рото такие всё равно не берёт). Последний участок режется
    по остатку, чтобы замер был ограничен по времени, а не по числу участков.
    """
    out: list[tuple[float, float]] = []
    left = float(max_sec)
    for a, b in ranges:
        if left <= 0:
            break
        dur = float(b) - float(a)
        if dur < min_sec:
            continue
        take = min(dur, left)
        if take < min_sec:
            continue
        out.append((float(a), float(a) + take))
        left -= take
    return out


def round_robin(lists: Sequence[Sequence[T]], n: int) -> list[tuple[int, T]]:
    """По кругу между списками: по одному элементу из каждого, пока не набрано n.

    Возвращает пары (индекс списка, элемент). Так общий набор кусков не достаётся одному
    ролику целиком, когда роликов несколько.
    """
    out: list[tuple[int, T]] = []
    pos = [0] * len(lists)
    while len(out) < n:
        moved = False
        for i, lst in enumerate(lists):
            if len(out) >= n:
                break
            if pos[i] < len(lst):
                out.append((i, lst[pos[i]]))
                pos[i] += 1
                moved = True
        if not moved:
            break
    return out


def frames_for(ranges: Iterable[Sequence[float]], fps: float) -> int:
    """Число кадров на участках: сумма round((e - s) * fps)."""
    return sum(int(round((float(b) - float(a)) * fps)) for a, b in ranges)


def percentile(values: Sequence[float], p: float) -> float | None:
    """Перцентиль с линейной интерполяцией (как numpy по умолчанию). Пусто — None."""
    s = sorted(values)
    if not s:
        return None
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p / 100.0
    f = math.floor(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


def match_heads(track_pts: Sequence[Sequence[Any]], mask_pts: Sequence[Sequence[Any]],
                tol: float = MATCH_TOL_SEC) -> dict[str, Any]:
    """Сопоставить точки трека и маски по времени и посчитать счётчики (п. 2c).

    track_pts, mask_pts — [(t_сек, hx | None), ...]. Для каждой точки трека берётся ближайшая
    по времени точка маски в пределах tol; без неё точка в пары не попадает. Возвращает
    счётчики из MATCH_COUNTERS и список |Δhx| в процентах ширины кадра по парам, где
    головы есть с обеих сторон (deltas — для сведения по роликам, в отчёт не идёт).
    """
    ms = sorted(((float(t), hx) for t, hx in mask_pts), key=lambda p: p[0])
    times = [p[0] for p in ms]
    res: dict[str, Any] = {k: 0 for k in MATCH_COUNTERS}
    res["deltas"] = []
    for t, hx_t in ((float(p[0]), p[1]) for p in track_pts):
        if hx_t is not None:
            res["track_with_hx"] += 1
        if not times:
            continue
        j = bisect.bisect_left(times, t)
        near = min((k for k in (j - 1, j) if 0 <= k < len(times)), key=lambda k: abs(times[k] - t))
        if abs(times[near] - t) > tol + 1e-9:
            continue
        hx_m = ms[near][1]
        res["pairs"] += 1
        if hx_t is None and hx_m is None:
            res["both_none"] += 1
        elif hx_t is None:
            res["only_track_none"] += 1
        elif hx_m is None:
            res["only_mask_none"] += 1
        else:
            res["covered"] += 1
            res["deltas"].append(abs(hx_t - hx_m) * 100.0)
    res["track_points"] = len(track_pts)
    return res


def summarize_heads(parts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Сложить счётчики по роликам и пересчитать среднее, p95, максимум и покрытие по сумме.

    Суммировать времена между роликами нельзя (у каждого свой отсчёт), поэтому сводятся
    только счётчики и список |Δhx| по парам.
    """
    out: dict[str, Any] = {k: sum(p[k] for p in parts) for k in MATCH_COUNTERS}
    deltas = [d for p in parts for d in p["deltas"]]
    out["both_hx"] = len(deltas)
    out["delta_mean_pct"] = round(statistics.fmean(deltas), 3) if deltas else None
    p95 = percentile(deltas, 95)
    out["delta_p95_pct"] = round(p95, 3) if p95 is not None else None
    out["delta_max_pct"] = round(max(deltas), 3) if deltas else None
    out["coverage"] = round(out["covered"] / out["track_with_hx"], 4) if out["track_with_hx"] else None
    return out


def parse_nvsmi_row(line: str) -> list[float | None]:
    """Строка nvidia-smi (CSV без единиц): '1234, 56, [N/A]' -> [1234.0, 56.0, None]."""
    out: list[float | None] = []
    for cell in line.split(","):
        try:
            out.append(float(cell.strip()))
        except ValueError:
            out.append(None)
    return out


def summarize_gpu_samples(samples: Sequence[Sequence[float | None]]) -> dict[str, Any]:
    """Пик занятой VRAM (memory.used, вся карта) и средние загрузки GPU и энкодера по опросам."""
    used = [s[0] for s in samples if s[0] is not None]
    gpu = [s[1] for s in samples if len(s) > 1 and s[1] is not None]
    enc = [s[2] for s in samples if len(s) > 2 and s[2] is not None]
    return {
        "gpu_samples": len(samples),
        "vram_peak_mib": max(used) if used else None,
        "gpu_util_mean": round(statistics.fmean(gpu), 1) if gpu else None,
        "enc_util_mean": round(statistics.fmean(enc), 1) if enc else None,
    }


# ---------------------------------------------------------------- nvidia-smi и опрос

def nvsmi(fields: str) -> list[list[float | None]]:
    """Строки nvidia-smi по GPU для списка полей. Нет nvidia-smi или сбой — пустой список."""
    try:
        res = subprocess.run(
            ["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    return [parse_nvsmi_row(ln) for ln in res.stdout.splitlines() if ln.strip()]


class GpuPoller:
    """Фоновый опрос nvidia-smi на время уровня параллельности. Только читает."""

    def __init__(self, every: float = GPU_POLL_SEC) -> None:
        self.every = every
        self.samples: list[list[float | None]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            rows = nvsmi("memory.used,utilization.gpu,utilization.encoder")
            if rows:
                self.samples.append((rows[0] + [None, None, None])[:3])
            self._stop.wait(self.every)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        self._thread.join(timeout=30)
        return summarize_gpu_samples(self.samples)


# ---------------------------------------------------------------- лог прогона

class RunLog:
    """Лог прогона: строки уходят в файл внутри --out и (через say) в консоль. Потоки пишут разом."""

    def __init__(self, path: Path) -> None:
        self._fh = open(path, "a", encoding="utf-8")
        self._lock = threading.Lock()

    def emit(self, line: str = "", /, **vars: Any) -> None:
        text = line
        if vars:
            try:
                text = line.format(**vars)
            except (KeyError, IndexError, ValueError):
                text = line
        with self._lock:
            self._fh.write(text + "\n")
            self._fh.flush()

    def say(self, text: str) -> None:
        print(text, flush=True)
        self.emit(text)

    def close(self) -> None:
        self._fh.close()


# ---------------------------------------------------------------- 2c: маски -> голова

def read_mask_heads(mask_path: str, start: float, fps: int = TRACK_FPS, ow: int = ROTO_W) -> list[tuple[float, float | None]]:
    """Голова по каждому кадру маски рото: [(t_сек, hx | None), ...] тем же правилом, что трек.

    Кадры читаем ffmpeg-ом в gray, порог > 127 (это alpha > 0.5), t = start + i/fps.
    Размер кадра — по пробе маски и той же формуле, что у core.headtrack.track.
    """
    import numpy as np

    mw, mh, _, _ = roto._probe(mask_path)
    oh = int(round((mh * ow / float(mw)) / 2.0)) * 2
    frame_bytes = ow * oh
    cmd = ["ffmpeg", "-v", "error", "-i", mask_path,
           "-vf", f"fps={fps},scale={ow}:-2", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=frame_bytes * 9)
    out: list[tuple[float, float | None]] = []
    i = 0
    try:
        for batch in roto.iter_frames(proc.stdout, frame_bytes, 8):
            for raw in batch:
                arr = np.frombuffer(raw, np.uint8).reshape(oh, ow) > 127
                out.append((round(start + i / float(fps), 4), headtrack.hx_from_mask(arr)))
                i += 1
    finally:
        # Убиваем только СВОЙ дочерний ffmpeg по дескриптору процесса, не по имени.
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        if proc.stdout:
            proc.stdout.close()
    return out


# ---------------------------------------------------------------- 2a: фазы одного ролика

def timed(fn: Callable[[], Any]) -> tuple[float, Any, str | None]:
    """Замер одной фазы: (секунды, результат, текст ошибки или None). Ошибка не валит стенд."""
    t0 = time.perf_counter()
    try:
        val = fn()
        err = None
    except Exception as ex:  # ошибка фазы уходит в отчёт, стенд идёт дальше
        val = None
        err = f"{type(ex).__name__}: {ex}"
    return time.perf_counter() - t0, val, err


def video_info(xml: str, max_sec: float) -> dict[str, Any]:
    """Видео Камеры 1 и его участки для замера (ограничены max_sec)."""
    meta, cams, _subs, _ins = parse_full(xml)
    if not cams or not cams[0].get("path"):
        raise RuntimeError("в XML нет Камеры 1 с путём к видео")
    video = cams[0]["path"]
    ranges = pick_ranges(headtrack.cam1_ranges(cams, meta["fps"], cam=1), max_sec, roto.MIN_SEG_SEC)
    w, h, src_fps, _raw = roto._probe(video)
    return {"xml": xml, "video": video, "w": w, "h": h, "src_fps": src_fps, "ranges": ranges}


def measure_video(idx: int, info: dict[str, Any], run_dir: Path, log: RunLog) -> tuple[dict[str, Any], dict[str, Any]]:
    """2a + 2c для одного ролика, фазы строго по порядку, как в рендере.

    Возвращает (запись для отчёта, части сверки головы для сведения по роликам).
    """
    ranges = info["ranges"]
    video = info["video"]
    emit = log.emit
    errors: list[str] = []
    rec: dict[str, Any] = {
        "idx": idx, "label": f"{idx}. {Path(video).name}", "xml": info["xml"], "video": video,
        "w": info["w"], "h": info["h"], "src_fps": info["src_fps"],
        "ranges": [[round(a, 3), round(b, 3)] for a, b in ranges],
        "range_sec": round(sum(b - a for a, b in ranges), 3),
        "frames_src": frames_for(ranges, info["src_fps"]),
        "frames_track": frames_for(ranges, TRACK_FPS),
    }
    log.say(f"[{idx}] {Path(video).name}: участков {len(ranges)}, {rec['range_sec']} с исходника")

    s_load, _, e_load = timed(roto._load)
    s_rel_rvm, _, e_rel = timed(lambda: roto.release(emit=emit))
    s_head, head_res, e_head = timed(lambda: headtrack.track(video, ranges, emit=emit, fps=TRACK_FPS))
    pts = [(float(p[0]), p[1]) for p in head_res["pts"]] if head_res else []

    # Пустая папка масок на прогон: кэш не переиспользуем, иначе замер мерит чтение, а не счёт.
    mask_dir = run_dir / f"masks_{idx:02d}"
    mask_dir.mkdir(parents=True)
    fails: list[dict[str, Any]] = []
    s_roto, masks, e_roto = timed(lambda: roto.alpha_for_ranges(
        video, ranges, out_dir=str(mask_dir), bottom_pct=0, emit=emit, failures=fails))
    timed(lambda: roto.release(emit=emit))

    for name, err in (("загрузка RVM", e_load), ("выгрузка RVM", e_rel),
                      ("трек головы", e_head), ("рото", e_roto)):
        if err:
            errors.append(f"{name}: {err}")
    errors.extend(f"кусок {f['start']:.2f}-{f['end']:.2f}: {f['error']}" for f in fails)

    rec["phases"] = {
        "load_rvm_s": round(s_load, 3), "release_rvm_s": round(s_rel_rvm, 3),
        "head_track_s": round(s_head, 3), "roto_s": round(s_roto, 3),
    }
    rec["phase_sum_s"] = round(s_load + s_rel_rvm + s_head + s_roto, 3)
    rec["roto_fps"] = round(rec["frames_src"] / s_roto, 2) if s_roto > 0 and masks is not None else None
    rec["roto_masks"] = len(masks or [])

    # 2c: маски читаем уже вне замеров фаз; время сопоставления в отчёт не идёт.
    mask_pts: list[tuple[float, float | None]] = []
    for m in masks or []:
        try:
            mask_pts.extend(read_mask_heads(m["mask"], m["start"]))
        except Exception as ex:
            errors.append(f"чтение маски {m['start']:.2f}: {type(ex).__name__}: {ex}")
    part = match_heads(pts, mask_pts)
    rec["head_compare"] = summarize_heads([part])
    rec["errors"] = errors
    log.say(f"[{idx}] фазы: RVM {rec['phases']['load_rvm_s']} с, трек {rec['phases']['head_track_s']} с, "
            f"рото {rec['phases']['roto_s']} с; ошибок: {len(errors)}")
    return rec, part


# ---------------------------------------------------------------- 2b: параллельность RVM

def _pool_task(item: dict[str, Any], out_path: Path, emit: Callable[..., Any]) -> str | None:
    """Один кусок пула: RVM на отрезке. Ошибка возвращается текстом, поток не валит стенд."""
    try:
        res = roto.alpha_for_video(item["video"], str(out_path), bottom_pct=0, start=item["start"],
                                   n_frames=item["n"], emit=emit)
    except Exception as ex:
        return f"{type(ex).__name__}: {ex}"
    return None if res else "маска пустая"


def pool_level(k: int, items: Sequence[dict[str, Any]], run_dir: Path, log: RunLog) -> dict[str, Any]:
    """Один уровень параллельности k: все куски пула на k потоках одной карты."""
    level: dict[str, Any] = {"k": k}
    before = nvsmi("memory.used,memory.free")
    if not before or before[0][1] is None:
        level["skipped"] = "nvidia-smi не отдал свободную VRAM"
        log.say(f"k={k}: пропуск — nvidia-smi не отдал свободную VRAM")
        return level
    used0, free = before[0][0], before[0][1]
    if free < VRAM_MIN_MIB:
        level["skipped"] = f"мало VRAM: {free:.0f} МиБ"
        log.say(f"k={k}: пропуск — мало VRAM: {free:.0f} МиБ")
        return level

    level_dir = run_dir / "pool" / f"k{k}"
    level_dir.mkdir(parents=True)  # пустая папка уровня
    try:
        roto._load()  # модель грузим ДО пула, чтобы потоки не грузили её наперегонки
    except Exception as ex:
        level["skipped"] = f"RVM не загрузилась: {type(ex).__name__}: {ex}"
        log.say(f"k={k}: пропуск — {level['skipped']}")
        return level

    emit = log.emit
    errors: list[str] = []
    poller = GpuPoller()
    poller.start()
    t0 = time.perf_counter()
    try:
        with ThreadPoolExecutor(max_workers=k) as ex:
            futs = [ex.submit(_pool_task, it, level_dir / f"p{i:03d}.mp4", emit) for i, it in enumerate(items)]
            for i, fut in enumerate(futs):
                err = fut.result()
                if err:
                    errors.append(f"кусок {i}: {err}")
    finally:
        wall = time.perf_counter() - t0
        gpu = poller.stop()
        roto.release(emit=emit)

    frames = sum(it["n"] for it in items)
    level.update({
        "wall_s": round(wall, 3), "frames": frames,
        "fps_total": round(frames / wall, 2) if wall > 0 else None,
        "vram_used_before_mib": used0, "vram_peak_mib": gpu["vram_peak_mib"],
        "gpu_util_mean": gpu["gpu_util_mean"], "enc_util_mean": gpu["enc_util_mean"],
        "gpu_samples": gpu["gpu_samples"], "errors": errors,
    })
    log.say(f"k={k}: {wall:.1f} с, {frames} кадров, пик VRAM {gpu['vram_peak_mib']} МиБ, ошибок {len(errors)}")
    return level


# ---------------------------------------------------------------- отчёт

def _f(v: Any, nd: int = 2) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def render_md(report: dict[str, Any]) -> str:
    """Отчёт report.md: три таблицы — фазы по роликам, параллельность, голова."""
    lines = [f"# Прогон {report['run']}", ""]
    lines += ["## Фазы по роликам (2a)", "",
              "| Ролик | Участков | Сек. исходника | Загрузка RVM, с | Выгрузка RVM, с | Трек головы, с "
              "| Рото, с | Сумма, с | Кадров исходника | Рото, кадр/с | Кадров трека (10 fps) |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for v in report["videos"]:
        ph = v["phases"]
        lines.append(f"| {v['label']} | {len(v['ranges'])} | {_f(v['range_sec'], 1)} "
                     f"| {_f(ph['load_rvm_s'], 2)} | {_f(ph['release_rvm_s'], 2)} | {_f(ph['head_track_s'], 2)} "
                     f"| {_f(ph['roto_s'], 2)} | {_f(v['phase_sum_s'], 2)} | {v['frames_src']} "
                     f"| {_f(v['roto_fps'], 2)} | {v['frames_track']} |")
    lines.append("")

    lines += ["## Параллельность RVM (2b)", "",
              "| Потоков k | Итого, с | Кадров | Кадров/с всего | Ускорение к k=1 | VRAM до, МиБ "
              "| VRAM пик, МиБ | GPU ср., % | Энкодер ср., % | Ошибок |",
              "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for lv in report["levels"]:
        if "skipped" in lv:
            lines.append(f"| {lv['k']} | пропуск: {lv['skipped']} | | | | | | | | |")
            continue
        lines.append(f"| {lv['k']} | {_f(lv['wall_s'], 2)} | {lv['frames']} | {_f(lv['fps_total'], 2)} "
                     f"| {_f(lv['speedup'], 2)} | {_f(lv['vram_used_before_mib'], 0)} "
                     f"| {_f(lv['vram_peak_mib'], 0)} | {_f(lv['gpu_util_mean'], 1)} "
                     f"| {_f(lv['enc_util_mean'], 1)} | {len(lv['errors'])} |")
    if not report["levels"]:
        lines.append("| — | пул пуст | | | | | | | | |")
    lines.append("")

    lines += ["## Голова из масок против трека (2c)", "",
              "| Ролик | Точек трека | С головой | Пар по времени | Обе пусто | Только трек пуст "
              "| Только маска пуста | Пар с головами | Среднее abs(Δhx), % | p95, % | Максимум, % | Покрытие |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    rows = [(v["label"], v["head_compare"]) for v in report["videos"]]
    rows.append(("Сумма", report["head_total"]))
    for label, c in rows:
        lines.append(f"| {label} | {c['track_points']} | {c['track_with_hx']} | {c['pairs']} "
                     f"| {c['both_none']} | {c['only_track_none']} | {c['only_mask_none']} | {c['both_hx']} "
                     f"| {_f(c['delta_mean_pct'], 3)} | {_f(c['delta_p95_pct'], 3)} "
                     f"| {_f(c['delta_max_pct'], 3)} | {_f(c['coverage'], 4)} |")
    lines.append("")

    problems = [f"{v['label']}: {e}" for v in report["videos"] for e in v["errors"]]
    problems += report["errors"]
    if problems:
        lines += ["## Ошибки", ""] + [f"- {p}" for p in problems] + [""]
    return "\n".join(lines)


# ---------------------------------------------------------------- прогон

def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Стенд предрасчёта рендера: фазы, параллельность RVM, голова из рото.")
    p.add_argument("--xml", action="append", default=[], help="XML роликов (можно несколько раз)")
    p.add_argument("--out", default=DEFAULT_OUT, help="папка прогонов (внутри — run_<время>/)")
    p.add_argument("--max-sec", type=float, default=60.0, help="секунд исходника на ролик")
    p.add_argument("--threads", default="1,2,3", help="уровни параллельности RVM через запятую")
    p.add_argument("--pool-ranges", type=int, default=24, help="кусков в общем наборе для замера параллельности")
    p.add_argument("--smoke", action="store_true",
                   help="быстрый прогон: один (первый) ролик, 8 с, потоки 1,2, 4 куска")
    args = p.parse_args(argv)
    if not args.xml:
        p.error("нужен хотя бы один --xml")
    if args.smoke:
        args.xml = args.xml[:1]
        args.max_sec = SMOKE["max_sec"]
        args.threads = SMOKE["threads"]
        args.pool_ranges = SMOKE["pool_ranges"]
    args.thread_levels = [int(x) for x in str(args.threads).split(",") if x.strip()]
    return args


def run(args: argparse.Namespace, run_dir: Path, log: RunLog) -> dict[str, Any]:
    report: dict[str, Any] = {
        "run": run_dir.name,
        "params": {"xml": args.xml, "max_sec": args.max_sec, "threads": args.thread_levels,
                   "pool_ranges": args.pool_ranges, "smoke": bool(args.smoke), "track_fps": TRACK_FPS,
                   "match_tol_sec": MATCH_TOL_SEC, "vram_min_mib": VRAM_MIN_MIB},
        "videos": [], "levels": [], "head_total": {}, "errors": [],
    }
    infos: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    for idx, xml in enumerate(args.xml, 1):
        try:
            info = video_info(xml, args.max_sec)
        except Exception as ex:
            report["errors"].append(f"{xml}: {type(ex).__name__}: {ex}")
            log.say(f"[{idx}] пропуск: {report['errors'][-1]}")
            continue
        if not info["ranges"]:
            report["errors"].append(f"{xml}: нет участков Камеры 1 длиннее {roto.MIN_SEG_SEC} с")
            log.say(f"[{idx}] пропуск: {report['errors'][-1]}")
            continue
        rec, part = measure_video(idx, info, run_dir, log)
        report["videos"].append(rec)
        infos.append(info)
        parts.append(part)

    # 2b: общий набор кусков по кругу между роликами, один и тот же для всех уровней.
    pool_pick = round_robin([i["ranges"] for i in infos], args.pool_ranges)
    items = [{"video": infos[vi]["video"], "start": a, "end": b,
              "n": int(round((b - a) * infos[vi]["src_fps"]))} for vi, (a, b) in pool_pick]
    report["pool"] = {"ranges": len(items), "frames": sum(it["n"] for it in items)}
    if items:
        for k in args.thread_levels:
            report["levels"].append(pool_level(k, items, run_dir, log))
    else:
        report["errors"].append("общий набор кусков пуст — параллельность не замерена")
        log.say(report["errors"][-1])

    base = next((lv for lv in report["levels"] if lv["k"] == 1 and lv.get("fps_total")), None)
    for lv in report["levels"]:
        lv["speedup"] = round(lv["fps_total"] / base["fps_total"], 2) if base and lv.get("fps_total") else None

    report["head_total"] = summarize_heads(parts) if parts else summarize_heads([])
    return report


def _utf8_console() -> None:
    """Вывод в перенаправленный поток на Windows идёт в cp1252 и роняет русский текст: переводим в UTF-8."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    _utf8_console()
    args = parse_args(argv)
    run_dir = Path(args.out) / datetime.now().strftime("run_%Y%m%d_%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=False)  # новая папка на прогон, старые не трогаем
    log = RunLog(run_dir / "log.txt")
    try:
        report = run(args, run_dir, log)
    finally:
        log.close()
    (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                                         encoding="utf-8")
    md = render_md(report)
    (run_dir / "report.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"отчёт: {run_dir / 'report.md'}")
    return 0 if report["videos"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
