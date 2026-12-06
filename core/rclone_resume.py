# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Докачка недокачанных файлов гугл-диска: чистые функции и чтение файлов.

ПОЧЕМУ модуль есть. Скачивание может оборваться («Стоп», сторож простоя, падение
сервера), и тогда в папке остаётся `<имя>.<суффикс>.partial`. Диагноз (замерен):
1. rclone докачивать не умеет: флагов resume нет, повтор качает файл с нуля.
2. Большие файлы rclone пишет в 4 потока кусками по 64 МиБ, поэтому `.partial` —
   РАЗРЕЖЕННЫЙ файл с дырами. «Продолжить с размера файла» нельзя: внутри останутся
   нули. Годится только начало, заполненное подряд от нуля.
3. Дописать хвост умеет `rclone cat --offset N` (данные в stdout, статистика в stderr).

Здесь нет HTTP и состояния джоба: разбор листинга, поиск `.partial`, сколько байт
заполнено подряд, md5 и формат размеров. Сама докачка (запуск rclone, сверка, замена
файла) — в `api/gdrive.py` (`_resume_all`, `_resume_file`).
"""
import datetime
import hashlib
import os
import re
import stat
import sys
from typing import Any, TypedDict

MARGIN = 1 << 20   # отступ от конца заполненного начала: последний кусок записи мог не дойти до диска


class ResumeSpec(TypedDict):        # одна команда скачивания: откуда и куда
    sub: str | None                 # подпапка ссылки (источник remote:sub) или None
    root_only: bool                 # только файлы корня ссылки (--max-depth 1)
    files: list[str] | None         # только эти файлы корня (группа по приставке)
    dest: str                       # папка назначения


class ResumePlan(TypedDict):
    remote: str
    specs: list[ResumeSpec]


class RemoteFile(TypedDict):
    rel: str            # путь внутри dest, через "/"
    remote: str         # путь от корня ссылки, через "/" (для rclone cat)
    size: int
    mtime: float | None
    md5: str | None     # в нижнем регистре


def has_partials(dest: str) -> bool:
    """Есть ли в `dest` (рекурсивно) хоть один файл `*.partial`. Нет папки → False."""
    for _root, _dirs, files in os.walk(dest):
        if any(name.endswith(".partial") for name in files):
            return True
    return False


# Формат ModTime из `rclone lsjson`: дата, время, дробь секунд любой длины и зона (Z или ±ЧЧ:ММ).
# fromisoformat в Python 3.10 не понимает ни `Z`, ни девять знаков дроби — разбираем сами.
_MODTIME_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$")


def parse_modtime(s: str) -> float | None:
    """`ModTime` rclone → секунды epoch. Не разобралось → None."""
    m = _MODTIME_RE.match(s)
    if not m:
        return None
    base, frac, zone = m.group(1), m.group(2), m.group(3)
    try:
        when = datetime.datetime.fromisoformat(base + ("+00:00" if zone == "Z" else zone))
    except ValueError:
        return None
    return when.timestamp() + (float("0." + frac) if frac else 0.0)


def expected_files(items: list[dict[str, Any]], spec: ResumeSpec) -> list[RemoteFile]:
    """Что из ответа `rclone lsjson -R --files-only --hash` (вся ссылка) окажется в
    `spec["dest"]` после этой команды скачивания.

    Фильтр повторяет `rclone_cmd`: подпапка — файлы под `sub/`; корень — только файлы
    без «/» (и из `files`, если это группа); иначе — вся ссылка. Пропускаем не-объекты,
    папки, пустой путь и размер -1 (документы Google: их rclone не качает как файлы).
    """
    sub = spec["sub"]
    prefix = sub + "/" if sub is not None else None
    only = set(spec["files"]) if spec["files"] is not None else None
    out: list[RemoteFile] = []
    for it in items:
        if not isinstance(it, dict) or it.get("IsDir"):
            continue
        path = str(it.get("Path") or "")
        size = it.get("Size")
        if not path or not isinstance(size, int) or size < 0:
            continue
        if prefix is not None:
            if not path.startswith(prefix):
                continue
            rel = path[len(prefix):]
        elif spec["root_only"]:
            if "/" in path or (only is not None and path not in only):
                continue
            rel = path
        else:
            rel = path
        h = (it.get("Hashes") or {}).get("md5")
        out.append({"rel": rel, "remote": path, "size": size,
                    "mtime": parse_modtime(str(it.get("ModTime") or "")),
                    "md5": str(h).lower() if h else None})
    return out


def find_partials(dirpath: str, name: str) -> list[str]:
    """Полные пути `.partial`-файлов от `name` в `dirpath` (не рекурсивно), по имени.

    Ищем `<name>.<суффикс>.partial`, суффикс — буквы и цифры (короткий хеш rclone).
    Имя длиннее 100 символов rclone укорачивает — такие здесь не находятся, и файл
    просто скачается заново. Нет папки → []. Сортировка по имени — порядок стабильный.
    """
    if not os.path.isdir(dirpath):
        return []
    pat = re.compile("^" + re.escape(name) + r"\.[0-9A-Za-z]+\.partial$")
    out: list[str] = []
    for n in sorted(os.listdir(dirpath)):
        full = os.path.join(dirpath, n)
        if pat.match(n) and os.path.isfile(full):
            out.append(full)
    return out


def contiguous_prefix(path: str) -> int:
    """Сколько байт от начала файла заполнено ПОДРЯД (до первой дыры).

    Пустой файл → 0. Любая ошибка ОС → 0: осторожность, а не угадывание — такой файл
    докачивать не из чего, он скачается заново целиком.
    """
    try:
        size = os.path.getsize(path)
        if size == 0:
            return 0
        if sys.platform == "win32":
            # Обычный файл без дыр заполнен целиком; разреженный спрашиваем у системы.
            if not os.stat(path).st_file_attributes & stat.FILE_ATTRIBUTE_SPARSE_FILE:
                return size
            return _prefix_win(path, size)
        return _prefix_hole(path, size)
    except OSError:
        return 0


def _prefix_hole(path: str, size: int) -> int:
    """Не-Windows: `SEEK_HOLE` от начала даёт первую дыру (а без дыр — конец файла)."""
    seek_hole = getattr(os, "SEEK_HOLE", None)
    if seek_hole is None:
        return 0
    fd = os.open(path, os.O_RDONLY)
    try:
        hole = os.lseek(fd, 0, seek_hole)
    finally:
        os.close(fd)
    return min(hole, size)


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _FSCTL_QUERY_ALLOCATED_RANGES = 0x000940CF
    _ERROR_MORE_DATA = 234

    class _Range(ctypes.Structure):
        _fields_ = [("offset", ctypes.c_longlong), ("length", ctypes.c_longlong)]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
                                     wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    _k32.DeviceIoControl.restype = wintypes.BOOL

    def _prefix_win(path: str, size: int) -> int:
        """Windows: первый занятый диапазон должен начинаться с нуля — тогда это начало."""
        with open(path, "rb") as f:
            h = msvcrt.get_osfhandle(f.fileno())
            q = _Range(0, size)
            out = _Range()
            got = wintypes.DWORD(0)
            ok = _k32.DeviceIoControl(h, _FSCTL_QUERY_ALLOCATED_RANGES, ctypes.byref(q),
                                      ctypes.sizeof(q), ctypes.byref(out), ctypes.sizeof(out),
                                      ctypes.byref(got), None)
        if not ok and ctypes.get_last_error() != _ERROR_MORE_DATA:
            return 0
        if got.value < ctypes.sizeof(out):   # занятых диапазонов нет вовсе
            return 0
        if out.offset != 0:                  # файл начинается с дыры
            return 0
        return min(out.length, size)         # MORE_DATA: диапазонов больше, первый заполнен


def md5_file(path: str) -> str:
    """md5 файла блоками по 8 МиБ: большой файл в память не читаем."""
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            blk = f.read(8 << 20)
            if not blk:
                break
            h.update(blk)
    return h.hexdigest()


def size_text(n: int) -> str:
    """Размер в тех же единицах, что пишет rclone в логе: GiB от 1 ГиБ, иначе MiB."""
    if n >= 1 << 30:
        return f"{n / 2**30:.2f} GiB"
    return f"{n / 2**20:.1f} MiB"
