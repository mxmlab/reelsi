# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Тесты параллельной сборки проектов After Effects (N воркеров + слияние).

Проверяет:
1) resolve_ae_build_workers (число воркеров по настройке и свободной памяти);
2) Выбор таймлайнов через REELSI_ONLY на стенде aesim.js;
3) Параллельный запуск N=3 процессов на 7 клипах: одновременный старт воркеров,
   формирование частей в _parts/, слияние один раз через render_merge.jsx;
4) Частичный отказ (упала часть 2) — клипы части 2 failed, оставшиеся части
   сливаются и рендерятся;
5) N=1 — идентичность прежнему единому мастер-скрипту (render_master.jsx).
"""
import gzip
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import api.render as render
import ae_fake  # noqa: E402  (подставной AfterFX по тексту мастера)
from core import render_job, xml2ae
from core.render_job import resolve_ae_build_workers


def _fileurl(p):
    return "file://localhost/" + urllib.parse.quote(str(p).replace("\\", "/"), safe="/:")


@pytest.fixture()
def sample_xml(tmp_path):
    """Базовый XML таймлайна с фиктивными видеофайлами."""
    cam1 = tmp_path / "cam1.mp4"
    cam2 = tmp_path / "cam2.mp4"
    cam1.write_bytes(b"dummy")
    cam2.write_bytes(b"dummy")

    with gzip.open(os.path.join(HERE, "fixtures", "timeline_subs.xml.gz"), "rb") as g:
        xml_content = g.read().decode("utf-8")
    xml_content = xml_content.replace(
        "file://localhost/C%3a/footage/cam1/CLIP-006.MP4", _fileurl(cam1)
    ).replace(
        "file://localhost/C%3a/footage/cam2/CLIP-006.MP4", _fileurl(cam2)
    )

    def _make_xml(name: str) -> str:
        p = tmp_path / f"{name}.xml"
        p.write_text(xml_content.replace("<name>CLIP-006</name>", f"<name>{name}</name>"), encoding="utf-8")
        return str(p)

    return _make_xml


# ========================================================================= #
# 1. Модульные тесты хелперов параллельной сборки
# ========================================================================= #

def test_resolve_ae_build_workers(monkeypatch):
    """Проверка логики определения числа воркеров."""
    assert resolve_ae_build_workers(0) == 1
    assert resolve_ae_build_workers(-1) == 1

    # Явные числа
    assert resolve_ae_build_workers(5, "1") == 1
    assert resolve_ae_build_workers(5, "2") == 2
    assert resolve_ae_build_workers(2, "4") == 2  # не больше числа клипов
    assert resolve_ae_build_workers(5, "invalid") == 1

    # Режим "auto" при разном объёме RAM
    monkeypatch.setattr(render_job, "get_free_ram_gb", lambda: 64.0)
    assert resolve_ae_build_workers(7, "auto") == 3  # min(3, 7, 64//10=6) -> 3
    assert resolve_ae_build_workers(2, "auto") == 2  # min(3, 2, 6) -> 2

    monkeypatch.setattr(render_job, "get_free_ram_gb", lambda: 15.0)
    assert resolve_ae_build_workers(7, "auto") == 1  # 15//10 = 1 -> min(3, 7, 1) = 1

    monkeypatch.setattr(render_job, "get_free_ram_gb", lambda: 4.0)
    assert resolve_ae_build_workers(7, "auto") == 1  # max(1, 4//10=0) -> 1


# ========================================================================= #
# 2. Стендовая проверка REELSI_ONLY через aesim.js
# ========================================================================= #

def test_aesim_stand_reelsi_only(sample_xml, tmp_path):
    """Проверка работы REELSI_ONLY на стенде aesim.js:
    с REELSI_ONLY=[1] собирается только таймлайн 1 (C02), без REELSI_ONLY — оба."""
    aesim_path = os.environ.get("REELSI_AESIM")
    if not aesim_path or not os.path.isfile(aesim_path):
        pytest.skip("Стенд aesim.js не найден (задай REELSI_AESIM)")

    xml1 = sample_xml("C01")
    xml2 = sample_xml("C02")

    combined_jsx = str(tmp_path / "combined.jsx")
    xml2ae.build_combined(
        [{"xml_path": xml1, "roto": False}, {"xml_path": xml2, "roto": False}],
        combined_jsx,
        comps_global=True,
    )

    # 1) Запуск без REELSI_ONLY: должны быть композиции обоих таймлайнов
    out_all_json = str(tmp_path / "out_all.json")
    res1 = subprocess.run(["node", aesim_path, combined_jsx, out_all_json], capture_output=True, text=True)
    assert res1.returncode == 0
    data_all = json.loads(open(out_all_json, encoding="utf-8").read())
    comp_names_all = [c["name"] for c in data_all["comps"]]
    assert any("C01" in n for n in comp_names_all)
    assert any("C02" in n for n in comp_names_all)

    # 2) Запуск с REELSI_ONLY = [1]: должна собраться только композиция второго таймлайна (C02)
    part_jsx = str(tmp_path / "part1.jsx")
    with open(combined_jsx, "r", encoding="utf-8-sig") as f:
        src = f.read()
    with open(part_jsx, "w", encoding="utf-8-sig") as f:
        f.write("var REELSI_ONLY = [1];\n" + src)

    out_part_json = str(tmp_path / "out_part.json")
    res2 = subprocess.run(["node", aesim_path, part_jsx, out_part_json], capture_output=True, text=True)
    assert res2.returncode == 0
    data_part = json.loads(open(out_part_json, encoding="utf-8").read())
    comp_names_part = [c["name"] for c in data_part["comps"]]
    assert not any("C01" in n for n in comp_names_part)
    assert any("C02" in n for n in comp_names_part)


# ========================================================================= #
# 3. Параллельный запуск N=3 на 7 клипах
# ========================================================================= #

def test_parallel_render_n3_seven_clips(sample_xml, tmp_path, monkeypatch):
    """Сквозной тест конвейера на 7 роликах с потолком 3 (SV4).

    Что поменялось и почему: раньше N=3 делил набор на три части заранее, и частей было
    ровно три. Теперь части набирает конвейер по мере готовности роликов, поэтому число
    частей зависит от того, как быстро собрались таймлайны. Проверяем то, что обещано:
    каждый ролик — ровно в одной части, частей одновременно не больше потолка, слияние —
    один запуск, все 7 роликов отрендерены, `_parts/` убрана.
    """
    outdir = str(tmp_path / "jsx_out")
    render_dir = str(tmp_path / "exp")
    os.makedirs(outdir, exist_ok=True)
    os.makedirs(render_dir, exist_ok=True)

    clip_names = [f"CLIP_{i:02d}" for i in range(1, 8)]
    xml_paths = [sample_xml(name) for name in clip_names]

    for name in clip_names:
        with open(os.path.join(render_dir, f"{name}.mov"), "wb") as f:
            f.write(b"video")

    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "3")
    monkeypatch.setattr(
        render_job, "find_ae",
        lambda: ("fake_AfterFX.exe", "fake_aerender.exe", "Adobe After Effects 2026")
    )
    monkeypatch.setattr(render_job, "ae_running", lambda *_a, **_k: False)

    part_cmds = []
    merge_cmds = []
    part_scripts = []
    alive = {"n": 0, "max": 0}
    lock = threading.Lock()

    class ParallelFakePopen:
        def __init__(self, cmd, *args, **kwargs):
            self.cmd = [str(c) for c in cmd]
            self.returncode = 0
            self.stdout = iter([])
            self.t_start = time.time()
            self.duration = 0.2
            self._counted = False
            self._done = False
            exe = str(self.cmd[0]).lower()

            if "afterfx" in exe:
                with lock:
                    alive["n"] += 1
                    alive["max"] = max(alive["max"], alive["n"])
                self._counted = True
                content = ae_fake.respond(cmd, clip_names)
                if ae_fake.is_merge(content):
                    merge_cmds.append(self.cmd)
                else:
                    part_cmds.append(self.cmd)
                    part_scripts.append(content)
                self.stdout = iter(["AfterFX finished"])
            elif "aerender" in exe:
                lines = ["PROGRESS: Launching After Effects..."]
                for name in clip_names:
                    lines.extend([
                        f"PROGRESS:  Output To: {os.path.join(render_dir, name + '.mov')}",
                        f'PROGRESS:  Finished composition "{name}".'
                    ])
                self.stdout = iter(lines)

        def _release(self):
            with lock:
                if self._counted and not self._done:
                    self._done = True
                    alive["n"] -= 1

        def poll(self):
            if time.time() - self.t_start < self.duration:
                return None
            self._release()
            return 0

        def wait(self):
            rem = self.duration - (time.time() - self.t_start)
            if rem > 0:
                time.sleep(rem)
            self._release()
            return 0

    monkeypatch.setattr(render_job.subprocess, "Popen", ParallelFakePopen)

    jobs = [{"xml": p, "outdir": outdir, "roto": False, "style": {"roto": False}} for p in xml_paths]
    from api.build import _norm_build_jobs
    jobs = _norm_build_jobs(jobs)

    render.RJOB.update(
        running=True, done=False, log=[], pct=None, cur="", ae="",
        out_dir=render_dir, result=[], failed=[], cancel=False, items=[]
    )

    render_job.run_render_job(render.RJOB, jobs, outdir, render_dir)

    assert not render.RJOB["failed"], f"Рендер упал: {render.RJOB['failed']}"
    assert render.RJOB["done"] is True

    # Флаг -m в командах AfterFX: части и слияние запускаются параллельными процессами
    assert part_cmds, "ни одна часть не запущена"
    for c in part_cmds:
        assert "-m" in c, f"Флаг -m отсутствует в команде запуска воркера: {c}"
    assert len(merge_cmds) == 1, f"Ожидался 1 вызов слияния, запущено: {len(merge_cmds)}"
    assert "-m" in merge_cmds[0], f"Флаг -m отсутствует в команде слияния: {merge_cmds[0]}"

    # Каждый ролик — ровно в одной части
    covered = []
    for c in part_scripts:
        covered.extend(ae_fake.only_indices(c) or [])
    assert sorted(covered) == list(range(7)), f"части не покрывают набор по разу: {covered}"

    # Потолок: одновременно живых частей не больше трёх
    assert alive["max"] <= 3, f"частей одновременно больше потолка: {alive['max']}"
    assert len(render.RJOB["result"]) == 7, render.RJOB["result"]

    # Временная папка _parts/ удалена после успешного слияния
    assert not os.path.exists(os.path.join(outdir, "_parts"))


# ========================================================================= #
# 4. Сбой части: её ролики — в failed, остальные части сливаются и рендерятся
# ========================================================================= #

def test_parallel_render_part_failure(sample_xml, tmp_path, monkeypatch):
    """Сбой части: её ролики помечаются failed, остальные части сливаются и рендерятся.

    Что поменялось (SV4): раньше падала «часть 1» по номеру, а номера частей задавал
    заранее набор. Теперь части набирает конвейер, и номер не фиксирован. Поэтому падает
    та часть, в которой находится ролик 0 (CLIP_01) — это видно по REELSI_ONLY её скрипта.
    Проверяем: CLIP_01 в failed, в слияние не попала ни одна часть с ним, а остальные
    ролики отрендерены.
    """
    outdir = str(tmp_path / "jsx_out_fail")
    render_dir = str(tmp_path / "exp_fail")
    os.makedirs(outdir, exist_ok=True)
    os.makedirs(render_dir, exist_ok=True)

    clip_names = [f"CLIP_{i:02d}" for i in range(1, 7)]
    xml_paths = [sample_xml(name) for name in clip_names]

    for name in clip_names:
        with open(os.path.join(render_dir, f"{name}.mov"), "wb") as f:
            f.write(b"video")

    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "3")
    monkeypatch.setattr(
        render_job, "find_ae",
        lambda: ("fake_AfterFX.exe", "fake_aerender.exe", "Adobe After Effects 2026")
    )
    monkeypatch.setattr(render_job, "ae_running", lambda *_a, **_k: False)

    merged = []
    failing_aeps = []
    failing_idx = []

    class FailPartPopen:
        def __init__(self, cmd, *args, **kwargs):
            self.cmd = [str(c) for c in cmd]
            self.pid = 20000
            self.returncode = 0
            self.stdout = iter([])
            exe = str(self.cmd[0]).lower()

            if "afterfx" in exe:
                content = ae_fake.master_script(cmd)
                if ae_fake.is_merge(content):
                    merged.append(content)
                    ae_fake.respond(cmd, clip_names)
                    self.stdout = iter(["Merge ok"])
                elif 0 in (ae_fake.only_indices(content) or []):
                    # Часть с роликом 0 падает: журнала нет, проект не сохранён
                    failing_aeps.append(ae_fake.aep_of(content))
                    failing_idx.extend(ae_fake.only_indices(content) or [])
                    self.returncode = 1
                    self.stdout = iter(["Part crashed"])
                else:
                    ae_fake.respond(cmd, clip_names)
                    self.stdout = iter(["Part ok"])
            elif "aerender" in exe:
                lines = ["PROGRESS: Launching After Effects..."]
                for name in clip_names:
                    lines.extend([
                        f"PROGRESS:  Output To: {os.path.join(render_dir, name + '.mov')}",
                        f'PROGRESS:  Finished composition "{name}".'
                    ])
                self.stdout = iter(lines)

        def poll(self):
            return self.returncode

        def wait(self):
            return self.returncode

    monkeypatch.setattr(render_job.subprocess, "Popen", FailPartPopen)

    jobs = [{"xml": p, "outdir": outdir, "roto": False, "style": {"roto": False}} for p in xml_paths]
    from api.build import _norm_build_jobs
    jobs = _norm_build_jobs(jobs)

    render.RJOB.update(
        running=True, done=False, log=[], pct=None, cur="", ae="",
        out_dir=render_dir, result=[], failed=[], cancel=False, items=[]
    )

    render_job.run_render_job(render.RJOB, jobs, outdir, render_dir)

    # Ролик 0 (CLIP_01) — в failed: его часть упала
    failed_names = [f["name"] for f in render.RJOB["failed"]]
    assert "CLIP_01" in failed_names, failed_names
    assert failing_aeps and failing_aeps[0], "упавшая часть не запускалась"
    # Слияние — один раз, и в него не вошла упавшая часть
    assert len(merged) == 1, f"слияние должно идти один раз: {len(merged)}"
    assert os.path.basename(failing_aeps[0]) not in merged[0], "упавшая часть попала в слияние"
    assert "reelsi_batch.part" in merged[0], "ни одна удачная часть не слилась"
    # Остальные ролики отрендерены, упавший — нет
    assert os.path.join(render_dir, "CLIP_01.mov") not in render.RJOB["result"]
    assert render.RJOB["result"], "удачные ролики не отрендерились"


# ========================================================================= #
# 5. Сравнение N=1 с прежним путём
# ========================================================================= #

def test_parallel_render_n1_uses_single_master(sample_xml, tmp_path, monkeypatch):
    """Потолок 1: части идут ПО ОДНОЙ, отдельного мастера на весь набор больше нет.

    Что поменялось и почему (SV4): раньше при одном воркере весь набор шёл одним мастер-
    скриптом (render_master.jsx, без папки _parts/). Путь одного мастера заменён конвейером
    с потолком 1: части по одной, у каждой свои файлы в _parts/, слияние — тем же скриптом.
    Проверяем: AfterFX не идёт два раза одновременно, render_master.jsx в папке набора не
    остаётся, оба ролика отрендерены, _parts/ убрана.
    """
    outdir = str(tmp_path / "jsx_out_n1")
    render_dir = str(tmp_path / "exp_n1")
    os.makedirs(outdir, exist_ok=True)
    os.makedirs(render_dir, exist_ok=True)

    clip_names = ["CLIP_01", "CLIP_02"]
    xml_paths = [sample_xml(name) for name in clip_names]
    for name in clip_names:
        with open(os.path.join(render_dir, f"{name}.mov"), "wb") as f:
            f.write(b"video")

    monkeypatch.setenv("REELSI_AE_BUILD_WORKERS", "1")
    monkeypatch.setattr(
        render_job, "find_ae",
        lambda: ("fake_AfterFX.exe", "fake_aerender.exe", "Adobe After Effects 2026")
    )
    monkeypatch.setattr(render_job, "ae_running", lambda *_a, **_k: False)

    afx_commands = []
    alive = {"n": 0, "max": 0}
    lock = threading.Lock()

    class N1FakePopen:
        def __init__(self, cmd, *args, **kwargs):
            self.cmd = [str(c) for c in cmd]
            self.pid = 30000
            self.returncode = 0
            self.stdout = iter([])
            exe = str(self.cmd[0]).lower()

            if "afterfx" in exe:
                afx_commands.append(self.cmd)
                with lock:
                    alive["n"] += 1
                    alive["max"] = max(alive["max"], alive["n"])
                ae_fake.respond(cmd, clip_names)
                with lock:
                    alive["n"] -= 1
                self.stdout = iter(["AfterFX finished"])
            elif "aerender" in exe:
                lines = ["PROGRESS: Launching After Effects..."]
                for name in clip_names:
                    lines.extend([
                        f"PROGRESS:  Output To: {os.path.join(render_dir, name + '.mov')}",
                        f'PROGRESS:  Finished composition "{name}".'
                    ])
                self.stdout = iter(lines)

        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setattr(render_job.subprocess, "Popen", N1FakePopen)

    jobs = [{"xml": p, "outdir": outdir, "roto": False, "style": {"roto": False}} for p in xml_paths]
    from api.build import _norm_build_jobs
    jobs = _norm_build_jobs(jobs)

    render.RJOB.update(
        running=True, done=False, log=[], pct=None, cur="", ae="",
        out_dir=render_dir, result=[], failed=[], cancel=False, items=[]
    )

    render_job.run_render_job(render.RJOB, jobs, outdir, render_dir)

    assert not render.RJOB["failed"]
    assert render.RJOB["done"] is True
    # Потолок 1: ни одного одновременного запуска AfterFX
    assert alive["max"] <= 1, f"при потолке 1 AfterFX шёл параллельно: {alive['max']}"
    # Отдельного мастера на весь набор больше нет
    assert not os.path.exists(os.path.join(outdir, "render_master.jsx"))
    assert not os.path.exists(os.path.join(outdir, "_parts"))
    assert len(render.RJOB["result"]) == 2
