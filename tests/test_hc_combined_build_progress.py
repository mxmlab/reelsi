# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Задание HC: прогресс сборки проекта в режиме «Один на всё» (whole_file=True).

ExtendScript пишет строки «таймлайн ok: <имя>» в журнал мастера после каждого таймлайна,
Python отслеживает их по порядку строк в файле, переводя собранные ролики в stage=built,
текущий в stage=aep, оставшиеся держит в wait. stage_total равен числу роликов, stage_done
шагает от 0 до N.

Запуск: python -m pytest tests/test_hc_combined_build_progress.py -q
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import api.render as render  # noqa: E402
from core import jobstate, render_job  # noqa: E402


def _reset_job(names):
    render.RJOB.update(running=True, done=False, log=[], pct=None, cur="", ae="",
                       out_dir="", result=[], failed=[], cancel=False, items=[])
    jobstate.items_init(render.RJOB, render.RLOCK, names)


def test_tail_master_log_with_timelines(tmp_path):
    """(a) _tail_master_log с timelines на 3 стема:
    1) журнал REELSI-MASTER: начат + таймлайн ok: A -> вернул 1, built/aep/wait, cur = 2-й стем;
    2) дописали ещё таймлайн ok: A (то же имя) -> вернул 1, built/built/aep;
    3) повторный вызов без новых строк -> 0, стадии те же;
    4) дописали evalFile ok: <общий путь> -> вернул 0, у 3-го стема по-прежнему aep,
       строки «собран:» в логе нет, нормализованный путь в seen.
    """
    stems = ["01_A", "02_B", "03_C"]
    _reset_job(stems)
    for i, s in enumerate(stems):
        jobstate.item_set(render.RJOB, render.RLOCK, s, stage="aep" if i == 0 else "wait")
    render.RJOB["cur"] = stems[0]

    aelog = str(tmp_path / "reelsi_batch.aelog.txt")
    seen = set()
    timelines = {"stems": list(stems), "built": 0}
    combined_path = str(tmp_path / "Reelsi_all.jsx")
    norm_combined = os.path.abspath(combined_path).replace("\\", "/")
    by_jsx = {norm_combined: stems[-1]}

    # 1) REELSI-MASTER: начат + таймлайн ok: A
    with open(aelog, "w", encoding="utf-8") as f:
        f.write("REELSI-MASTER: начат\n")
        f.write("таймлайн ok: A\n")

    res1 = render_job.tail_master_log(render.RJOB, aelog, seen, by_jsx, timelines=timelines)
    assert res1 == 1
    stages1 = [it["stage"] for it in render.RJOB["items"]]
    assert stages1 == ["built", "aep", "wait"]
    assert render.RJOB["cur"] == stems[1]

    # 2) Дописали ещё таймлайн ok: A (то же самое имя композиции)
    with open(aelog, "a", encoding="utf-8") as f:
        f.write("таймлайн ok: A\n")

    res2 = render_job.tail_master_log(render.RJOB, aelog, seen, by_jsx, timelines=timelines)
    assert res2 == 1
    stages2 = [it["stage"] for it in render.RJOB["items"]]
    assert stages2 == ["built", "built", "aep"]
    assert render.RJOB["cur"] == stems[2]

    # 3) Повторный вызов без новых строк -> 0, стадии те же
    res3 = render_job.tail_master_log(render.RJOB, aelog, seen, by_jsx, timelines=timelines)
    assert res3 == 0
    stages3 = [it["stage"] for it in render.RJOB["items"]]
    assert stages3 == ["built", "built", "aep"]
    assert render.RJOB["cur"] == stems[2]

    # 4) Дописали evalFile ok: <общий путь>
    with open(aelog, "a", encoding="utf-8") as f:
        f.write(f"evalFile ok: {combined_path}\n")

    res4 = render_job.tail_master_log(render.RJOB, aelog, seen, by_jsx, timelines=timelines)
    assert res4 == 0
    stages4 = [it["stage"] for it in render.RJOB["items"]]
    assert stages4 == ["built", "built", "aep"]
    assert render.RJOB["cur"] == stems[2]

    # Строки «собран:» в логе быть не должно
    for e in render.RJOB["log"]:
        txt = e if isinstance(e, str) else e.get("t", "")
        assert "собран:" not in txt, f"Найдена нежелательная запись 'собран:': {e}"

    # Нормализованный путь обязан быть в seen
    assert norm_combined in seen
