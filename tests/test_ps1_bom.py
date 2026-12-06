# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
r"""Сторож кодировки PowerShell-скриптов: не-ASCII → UTF-8 с BOM.

Windows PowerShell 5.1 (тот, что стоит в Windows по умолчанию и запускает
`install.ps1`) читает файл БЕЗ BOM как ANSI. Кириллица в строках превращается
в байты, часть которых он принимает за «умные» кавычки, — и файл не
разбирается вовсе (на `install.ps1` было 5 ошибок разбора, с BOM — 0).
PowerShell 7 читает такой файл как UTF-8, поэтому у разработчика с `pwsh`
ошибка не видна.

Правило: каждый `*.ps1` с не-ASCII символами начинается с BOM UTF-8. Файл из
одного ASCII BOM не нужен — его любая кодировка читает одинаково.

Запуск: python -m pytest tests/test_ps1_bom.py -q
"""
import os

from gitfiles import ROOT, tracked

BOM = b"\xef\xbb\xbf"


def _ps1_files() -> list[str]:
    return sorted(p for p in tracked() if p.lower().endswith(".ps1")
                  and os.path.isfile(os.path.join(ROOT, p)))


def test_ps1_present():
    """Сторож не пустой: install.ps1 в списке, иначе проверять нечего."""
    assert "install.ps1" in _ps1_files()


def test_non_ascii_ps1_has_bom():
    bad = []
    for rel in _ps1_files():
        with open(os.path.join(ROOT, rel), "rb") as f:
            data = f.read()
        if data.startswith(BOM):
            continue
        if any(b > 0x7F for b in data):
            bad.append(rel)
    assert not bad, (
        "PowerShell 5.1 прочтёт эти файлы как ANSI и не разберёт кириллицу — "
        f"сохранить в UTF-8 с BOM: {bad}")
