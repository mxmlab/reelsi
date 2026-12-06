# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Подставной After Effects для тестов конвейера рендера (SV4).

Настоящий AfterFX читает скрипт, пишет свой журнал по пути из `REELSI_MASTER_LOG`, сохраняет
проект по пути из `new File("...aep")` и печатает «таймлайн ok:» за каждый ролик, который
собрал. Здесь то же самое делается по ТЕКСТУ мастера, поэтому тест не зависит ни от папки,
ни от номера части: конвейер сам решает, где лежат файлы и какая часть какой номер получит.

Ролики части берутся из `REELSI_ONLY` — того же списка, по которому настоящий мастер выбирает
таймлайны из общего файла. Имена — по индексу ролика набора (`names[i]`).
"""
from __future__ import annotations

import json
import re
from typing import Any, Sequence

_LOG_RE = re.compile(r'REELSI_MASTER_LOG\s*=\s*"([^"]+)"')
_AEP_RE = re.compile(r'new File\("([^"]+\.aep)"\)')
_ONLY_RE = re.compile(r'REELSI_ONLY\s*=\s*(\[[^\]]*\])')


def master_script(cmd: Sequence[Any]) -> str:
    """Текст мастера: последний аргумент AfterFX — путь к его .jsx."""
    with open(str(cmd[-1]), encoding="utf-8-sig", errors="replace") as fh:
        return fh.read()


def is_merge(content: str) -> bool:
    """Скрипт слияния частей (его писал `_write_merge_master`), а не часть набора."""
    return "REELSI-MERGE" in content


def only_indices(content: str) -> list[int] | None:
    """Индексы роликов части (`REELSI_ONLY`); None — в скрипте списка нет (слияние)."""
    m = _ONLY_RE.search(content)
    return json.loads(m.group(1)) if m else None


def respond(cmd: Sequence[Any], names: Sequence[str], *, write_aep: bool = True) -> str:
    """Ответ подставного AfterFX на запуск `cmd`: журнал, проект и строки «таймлайн ok:».

    `write_aep=False` — проект НЕ пересохраняется (нужно для проверки «.aep не обновлён»).
    Возвращает текст скрипта, чтобы вызывающий мог записать, что именно запускалось.
    """
    content = master_script(cmd)
    log_m = _LOG_RE.search(content)
    aep_m = _AEP_RE.search(content)
    if is_merge(content):
        lines = ["REELSI-MASTER: начат", "REELSI-MERGE: начат", "save#1: ok", "REELSI-MERGE: готово"]
    else:
        only = only_indices(content)
        if only is None:
            only = list(range(len(names)))
        lines = (["REELSI-MASTER: начат"]
                 + ["таймлайн ok: %s" % names[i] for i in only]
                 + ["save#1: ok", "exists=true", "REELSI-MASTER: готово"])
    if log_m:
        with open(log_m.group(1), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    if aep_m and write_aep:
        with open(aep_m.group(1), "wb") as fh:
            fh.write(b"fake_aep")
    return content


def aelog_of(cmd: Sequence[Any]) -> str | None:
    """Путь журнала, который этот запуск AfterFX должен был бы написать."""
    m = _LOG_RE.search(master_script(cmd))
    return m.group(1) if m else None


def aep_of(content: str) -> str | None:
    """Путь проекта, который этот скрипт должен сохранить (`new File("...aep")`)."""
    m = _AEP_RE.search(content)
    return m.group(1) if m else None
