#!/usr/bin/env python
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Сэмплер ресурсов во время рендера AE: пишет CSV, ничего не завершает.

Запускается руками рядом с рендером. ТОЛЬКО читает: nvidia-smi, psutil, счётчик Windows
«GPU Process Memory» (через один вызов PowerShell за тик). Процессы не трогает — ни по
имени, ни по pid. Если счётчик недоступен, колонка VRAM по процессам пустая, сэмплер не падает.

Каждый тик: общее (VRAM карты, загрузка GPU и энкодера, RAM) и по процессам из --names
(pid, RSS, выделенная VRAM). Строка CSV на (тик, процесс) плюс строка `_total` на тик.
По выходу (Ctrl+C или --duration) — сводка в stdout. Файл CSV лучше задавать через --out:
по умолчанию он лежит в подпапке временного каталога, а его чистят посторонние процессы.

Запуск::

    py -3.10 tools/res_sampler.py --duration 6
    py -3.10 tools/res_sampler.py --interval 2 --names AfterFX.exe,aerender.exe
"""
from __future__ import annotations

import argparse
import csv
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

# psutil импортируется лениво, в функциях замера: его нет в зависимостях проекта (в CI он не
# стоит), а разборщики строк nvidia-smi и счётчика без него обязаны импортироваться — их
# проверяет tests/test_svbench.py, и импорт на уровне модуля ронял весь файл тестов на сборе.

# Личный путь в публикуемом коде запрещён (сторож test_public_clean). Временная папка —
# только запасной вариант: её чистят посторонние процессы, поэтому --out лучше задавать явно.
DEFAULT_OUT = str(Path(tempfile.gettempdir()) / "reelsi_svbench")
DEFAULT_NAMES = "AfterFX.exe,aerender.exe,AfterFX.com,python.exe"
# Выделенная видеопамять по процессам; экземпляр называется pid_<PID>_luid_..., значение — байты.
COUNTER_CMD = (r"(Get-Counter '\GPU Process Memory(*)\Dedicated Usage').CounterSamples"
               r" | ForEach-Object { $_.InstanceName + '|' + $_.CookedValue }")
CSV_HEADER = ["t_s", "time", "name", "pid", "rss_mib", "vram_mib", "gpu_used_mib", "gpu_free_mib",
              "gpu_util_pct", "enc_util_pct", "ram_used_gb", "ram_avail_gb"]
TOTAL = "_total"

_PID_RE = re.compile(r"pid_(\d+)_")
_MIB = 1024 * 1024


# ---------------------------------------------------------------- чистые функции

def parse_gpu_process_memory(lines: Iterable[str]) -> dict[int, float]:
    """Строки счётчика 'pid_<PID>_...|<байты>' -> {pid: МиБ}.

    У одного процесса экземпляров много (движки, адаптеры), поэтому значения одного pid
    складываются. Мусорные строки — без разделителя, без pid или с нечисловым значением —
    пропускаются молча: одна битая строка не должна обнулять весь тик.
    """
    out: dict[int, float] = {}
    for line in lines:
        name, sep, value = line.strip().rpartition("|")
        if not sep:
            continue
        m = _PID_RE.search(name)
        if not m:
            continue
        try:
            nbytes = float(value.strip().replace(",", "."))
        except ValueError:
            continue
        pid = int(m.group(1))
        out[pid] = out.get(pid, 0.0) + nbytes / _MIB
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


def _num(v: Any) -> float | None:
    """Ячейка CSV обратно в число; пустая — None."""
    if v in ("", None):
        return None
    return float(v)


def summarize_rows(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Пики и минимумы по всем тикам: RSS и VRAM по имени процесса, общая VRAM карты, мин. свободная RAM."""
    by_name: dict[str, dict[str, float | None]] = {}
    for r in rows:
        if r["name"] == TOTAL:
            continue
        acc = by_name.setdefault(r["name"], {"rss_peak_mib": None, "vram_peak_mib": None})
        rss, vram = _num(r["rss_mib"]), _num(r["vram_mib"])
        if rss is not None:
            acc["rss_peak_mib"] = max(rss, acc["rss_peak_mib"] or 0.0)
        if vram is not None:
            acc["vram_peak_mib"] = max(vram, acc["vram_peak_mib"] or 0.0)
    totals = [r for r in rows if r["name"] == TOTAL]
    used = [v for v in (_num(r["gpu_used_mib"]) for r in totals) if v is not None]
    avail = [v for v in (_num(r["ram_avail_gb"]) for r in totals) if v is not None]
    return {
        "ticks": len(totals),
        "by_name": by_name,
        "gpu_used_peak_mib": max(used) if used else None,
        "ram_avail_min_gb": min(avail) if avail else None,
    }


# ---------------------------------------------------------------- чтение (без записи и без kill)

def nvsmi(fields: str) -> list[list[float | None]]:
    """Строки nvidia-smi по GPU. Нет nvidia-smi или сбой — пустой список."""
    try:
        res = subprocess.run(
            ["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    return [parse_nvsmi_row(ln) for ln in res.stdout.splitlines() if ln.strip()]


def read_gpu_process_memory() -> dict[int, float] | None:
    """Выделенная VRAM по pid одним вызовом PowerShell. Счётчик недоступен — None."""
    try:
        res = subprocess.run(["powershell", "-NoProfile", "-Command", COUNTER_CMD],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return parse_gpu_process_memory(res.stdout.splitlines())


def match_processes(names: set[str]) -> list[tuple[int, str, float]]:
    """Процессы из names (без учёта регистра): (pid, имя, RSS в МиБ). Только чтение."""
    import psutil
    out: list[tuple[int, str, float]] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = proc.info.get("name") or ""
            if name.lower() not in names:
                continue
            out.append((proc.info["pid"], name, proc.memory_info().rss / _MIB))
        except (psutil.Error, OSError):
            continue  # процесс ушёл или не отдаёт данные — пропускаем
    return out


def _row(t_s: float, stamp: str, name: str, pid: int | None, rss: float | None, vram: float | None,
         gpu: Sequence[float | None], ram_used_gb: float, ram_avail_gb: float) -> dict[str, Any]:
    used, free, util, enc = (list(gpu) + [None] * 4)[:4]

    def cell(v: Any) -> Any:
        return "" if v is None else v

    return {
        "t_s": t_s, "time": stamp, "name": name, "pid": cell(pid),
        "rss_mib": cell(None if rss is None else round(rss, 1)),
        "vram_mib": cell(None if vram is None else round(vram, 1)),
        "gpu_used_mib": cell(used), "gpu_free_mib": cell(free),
        "gpu_util_pct": cell(util), "enc_util_pct": cell(enc),
        "ram_used_gb": ram_used_gb, "ram_avail_gb": ram_avail_gb,
    }


def sample_tick(names: set[str], t_s: float) -> list[dict[str, Any]]:
    """Один тик: строки по процессам и строка _total."""
    import psutil
    stamp = datetime.now().strftime("%H:%M:%S")
    gpu_rows = nvsmi("memory.used,memory.free,utilization.gpu,utilization.encoder")
    gpu: Sequence[float | None] = gpu_rows[0] if gpu_rows else []
    vm = psutil.virtual_memory()
    ram_used_gb = round(vm.used / (1024 ** 3), 2)
    ram_avail_gb = round(vm.available / (1024 ** 3), 2)
    vram_map = read_gpu_process_memory()
    rows = []
    for pid, name, rss in match_processes(names):
        # Процесс есть, а в счётчике его нет — видеопамяти он не держит (0), а не «неизвестно».
        vram = None if vram_map is None else vram_map.get(pid, 0.0)
        rows.append(_row(t_s, stamp, name, pid, rss, vram, gpu, ram_used_gb, ram_avail_gb))
    rows.append(_row(t_s, stamp, TOTAL, None, None, None, gpu, ram_used_gb, ram_avail_gb))
    return rows


# ---------------------------------------------------------------- запуск

def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Сэмплер ресурсов рендера: только чтение, ничего не завершает.")
    p.add_argument("--out", default=None,
                   help="файл CSV (по умолчанию res_<время>.csv в папке стенда)")
    p.add_argument("--interval", type=float, default=2.0, help="период тика, сек")
    p.add_argument("--duration", type=float, default=0.0, help="сколько секунд писать (0 — до Ctrl+C)")
    p.add_argument("--names", default=DEFAULT_NAMES, help="имена процессов через запятую")
    return p.parse_args(argv)


def print_summary(path: Path, summary: dict[str, Any]) -> None:
    print(f"CSV: {path}")
    print(f"тиков: {summary['ticks']}")
    print(f"{'процесс':<24}{'пик RSS, МиБ':>14}{'пик VRAM, МиБ':>16}")
    for name, acc in sorted(summary["by_name"].items()):
        rss = "—" if acc["rss_peak_mib"] is None else f"{acc['rss_peak_mib']:.1f}"
        vram = "—" if acc["vram_peak_mib"] is None else f"{acc['vram_peak_mib']:.1f}"
        print(f"{name:<24}{rss:>14}{vram:>16}")
    used = summary["gpu_used_peak_mib"]
    avail = summary["ram_avail_min_gb"]
    print(f"пик занятой VRAM карты: {'—' if used is None else f'{used:.0f} МиБ'}")
    print(f"минимум свободной RAM: {'—' if avail is None else f'{avail:.2f} ГБ'}")


def _utf8_console() -> None:
    """Вывод в перенаправленный поток на Windows идёт в cp1252 и роняет русский текст: переводим в UTF-8."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    _utf8_console()
    args = parse_args(argv)
    path = Path(args.out) if args.out else Path(DEFAULT_OUT) / f"res_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    names = {n.strip().lower() for n in args.names.split(",") if n.strip()}
    rows: list[dict[str, Any]] = []
    t0 = time.monotonic()
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_HEADER)
        writer.writeheader()
        try:
            while True:
                tick_start = time.monotonic()
                tick_rows = sample_tick(names, round(tick_start - t0, 2))
                writer.writerows(tick_rows)
                fh.flush()
                rows.extend(tick_rows)
                if args.duration > 0 and time.monotonic() - t0 >= args.duration:
                    break
                time.sleep(max(0.0, args.interval - (time.monotonic() - tick_start)))
        except KeyboardInterrupt:
            print("остановлено (Ctrl+C)")
    print_summary(path, summarize_rows(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
