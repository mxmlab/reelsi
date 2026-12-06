# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Докачка недокачанных `*.partial` гугл-диска (core/rclone_resume.py и api/gdrive.py).

Настоящий rclone и сеть не запускаются: `_run_rclone` и `subprocess.run` подменяются.
Подделка `rclone cat` пишет в `stdout_to` кусок подготовленного содержимого начиная с
`--offset`, поэтому сборка файла, усечение и сверка md5 идут по-настоящему — на диске.
Живой процесс один: `sys.executable -c` в тесте `run_watched(stdout_to=...)`.

Запуск:  py -3.10 -m pytest tests/test_gdrive_resume.py -q -p no:cacheprovider
"""
import ctypes
import datetime
import hashlib
import json
import os
import stat
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

os.environ.setdefault("REELSI_NO_BROWSER", "1")

import api.gdrive as gdrive  # noqa: E402
from api.gdrive import GDFRESH, GDJOB  # noqa: E402
from core.jobproc import run_watched  # noqa: E402
from core.rclone import rclone_cmd, rclone_list_cmd, resume_cat_cmd  # noqa: E402
from core.rclone_resume import (  # noqa: E402
    MARGIN, contiguous_prefix, expected_files, find_partials, has_partials, parse_modtime,
)

FILE = "https://drive.google.com/file/d/1AbC_dEfGhI1234567890/view?usp=sharing"
FOLDER = "https://drive.google.com/drive/folders/1XyfxxxxxxxxxxxxxxxxxxxxxxxxxKHCh"
FOLDER_RK = ("https://drive.google.com/drive/u/0/folders/1XyfYYYYYYY"
             "?resourcekey=0-ABCDEFGHIXJQpIGqBJq3MC&usp=sharing")

MiB = 1 << 20
CONTENT = os.urandom(5 << 20)            # «настоящий» файл на гугл-диске: 5 МиБ
MD5 = hashlib.md5(CONTENT).hexdigest()
MTIME = "2024-12-24T23:58:18.000Z"       # ModTime, как его отдаёт `rclone lsjson`
MTIME_EPOCH = datetime.datetime(2024, 12, 24, 23, 58, 18,
                                tzinfo=datetime.timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for v in ("REELSI_RCLONE_REMOTE", "AUTOCUT_RCLONE_REMOTE", "REELSI_RCLONE_CONF",
              "AUTOCUT_RCLONE_CONF"):
        monkeypatch.delenv(v, raising=False)
    GDJOB.update(GDFRESH, log=[], log_base=0)
    yield
    GDJOB.update(GDFRESH, log=[], log_base=0)


def _texts():
    """Строки лога джоба такими, какими их увидит человек (шаблон + переменные)."""
    out = []
    for e in GDJOB["log"]:
        out.append(e["t"].format(**e["v"]) if isinstance(e, dict) else str(e))
    return out


def _has(fragment):
    return any(fragment in t for t in _texts())


class FakeRclone:
    """Подделка `_run_rclone`: `cat` пишет CONTENT[offset:] в stdout_to, остальное — код 0."""

    def __init__(self, rc=0, cancel=False):
        self.calls = []
        self.rc = rc
        self.cancel = cancel

    def __call__(self, args, emit, stat_cb=None, stdout_to=None):
        self.calls.append(list(args))
        if "cat" not in args:
            return 0
        off = int(args[args.index("--offset") + 1])
        stdout_to.write(CONTENT[off:])
        stdout_to.flush()
        if self.cancel:
            GDJOB["cancel"] = True           # «Стоп» нажат во время cat
            return 1
        return self.rc


def fake_listing(items=None, rc=0, stderr="", timeout=False):
    """Подделка `subprocess.run` для листинга `rclone lsjson`."""
    def run(args, **kw):
        run.calls.append(list(args))
        if timeout:
            raise subprocess.TimeoutExpired(args, 60)
        return subprocess.CompletedProcess(args, rc, stdout=json.dumps(items or []),
                                           stderr=stderr)
    run.calls = []
    return run


def _item(path, size=None, md5=MD5, mtime=MTIME):
    return {"Path": path, "IsDir": False,
            "Size": len(CONTENT) if size is None else size,
            "ModTime": mtime, "Hashes": {"md5": md5} if md5 else {}}


def _plan(dest, sub=None, root_only=False, files=None):
    return {"remote": "gdrive",
            "specs": [{"sub": sub, "root_only": root_only, "files": files, "dest": str(dest)}]}


def _cat_calls(fake):
    return [c for c in fake.calls if "cat" in c]


def _offset_of(cmd):
    return cmd[cmd.index("--offset") + 1]


def _install(monkeypatch, fake, listing):
    monkeypatch.setattr(gdrive, "_run_rclone", fake)
    monkeypatch.setattr(gdrive.subprocess, "run", listing)


# --- 1. contiguous_prefix --------------------------------------------------------------

def _mark_sparse_win(f):
    """Windows: пометить открытый файл разреженным (FSCTL_SET_SPARSE) до записи данных."""
    import msvcrt
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                    ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    k32.DeviceIoControl.restype = wintypes.BOOL
    got = wintypes.DWORD(0)
    ok = k32.DeviceIoControl(msvcrt.get_osfhandle(f.fileno()), 0x000900C4, None, 0, None, 0,
                             ctypes.byref(got), None)
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


def _write_sparse(path, pieces):
    """Записать куски по смещениям; между ними — дыры (на Windows файл помечается разреженным)."""
    with open(path, "wb") as f:
        if sys.platform == "win32":
            _mark_sparse_win(f)
        for off, data in pieces:
            f.seek(off)
            f.write(data)


def _sparse_or_skip(path):
    """Проверить, что дыра действительно получилась; иначе тест не про то."""
    if sys.platform == "win32":
        assert os.stat(path).st_file_attributes & stat.FILE_ATTRIBUTE_SPARSE_FILE
        return
    st = os.stat(path)
    if st.st_blocks * 512 >= st.st_size:
        pytest.skip("файловая система не держит дыры — разреженный файл не получится")


def test_contiguous_prefix_обычный_файл(tmp_path):
    p = tmp_path / "a.bin"
    p.write_bytes(CONTENT[:3 * MiB])
    assert contiguous_prefix(str(p)) == 3 * MiB


def test_contiguous_prefix_разреженный_с_дырой(tmp_path):
    p = tmp_path / "sparse.bin"
    _write_sparse(p, [(0, CONTENT[:MiB]), (64 * MiB, CONTENT[:MiB])])
    _sparse_or_skip(p)
    assert contiguous_prefix(str(p)) == MiB


def test_contiguous_prefix_разреженный_начинается_с_дыры(tmp_path):
    p = tmp_path / "hole_first.bin"
    _write_sparse(p, [(64 * MiB, CONTENT[:MiB])])
    _sparse_or_skip(p)
    assert contiguous_prefix(str(p)) == 0


def test_contiguous_prefix_пустой_файл(tmp_path):
    p = tmp_path / "empty.bin"
    p.write_bytes(b"")
    assert contiguous_prefix(str(p)) == 0


# --- 2. find_partials ------------------------------------------------------------------

def test_find_partials_находит_только_своё(tmp_path):
    names = ["C1733.MP4.e3056c72.partial", "C1733.MP4", "C1733.MP4.partial",
             "XC1733.MP4.ab12.partial", "C1733.MP4.ab12.partial.bak"]
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    assert find_partials(str(tmp_path), "C1733.MP4") == [
        os.path.join(str(tmp_path), "C1733.MP4.e3056c72.partial")]


def test_find_partials_спецсимволы_буквально(tmp_path):
    (tmp_path / "[A] x.mp4.ab12.partial").write_bytes(b"x")
    (tmp_path / "A x.mp4.cd34.partial").write_bytes(b"x")
    assert find_partials(str(tmp_path), "[A] x.mp4") == [
        os.path.join(str(tmp_path), "[A] x.mp4.ab12.partial")]


def test_find_partials_нет_папки(tmp_path):
    assert find_partials(str(tmp_path / "нет"), "C1.MP4") == []


# --- 3. has_partials -------------------------------------------------------------------

def test_has_partials_рекурсивно(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    assert has_partials(str(tmp_path)) is False
    (tmp_path / "a" / "b" / "x.MP4.ab.partial").write_bytes(b"1")
    assert has_partials(str(tmp_path)) is True
    assert has_partials(str(tmp_path / "нет")) is False


# --- 4. expected_files -----------------------------------------------------------------

ITEMS = [
    {"Path": "1/a/b.mp4", "IsDir": False, "Size": 10, "ModTime": MTIME,
     "Hashes": {"md5": "ABCDEF01"}},
    {"Path": "1/c.mp4", "IsDir": False, "Size": 20, "ModTime": MTIME, "Hashes": {}},
    {"Path": "1", "IsDir": True, "Size": -1, "ModTime": MTIME},
    {"Path": "2/d.mp4", "IsDir": False, "Size": 30, "ModTime": MTIME, "Hashes": {"md5": "ff"}},
    {"Path": "C1.MP4", "IsDir": False, "Size": 5, "ModTime": MTIME, "Hashes": {"md5": "AA"}},
    {"Path": "C2.MP4", "IsDir": False, "Size": 6, "ModTime": MTIME, "Hashes": {"md5": "BB"}},
    {"Path": "Документ", "IsDir": False, "Size": -1, "ModTime": MTIME},
]


def test_expected_files_подпапка_с_вложенностью():
    got = expected_files(ITEMS, {"sub": "1", "root_only": False, "files": None, "dest": "d"})
    assert [(f["rel"], f["remote"]) for f in got] == [("a/b.mp4", "1/a/b.mp4"),
                                                      ("c.mp4", "1/c.mp4")]


def test_expected_files_корень_группа():
    got = expected_files(ITEMS, {"sub": None, "root_only": True, "files": ["C1.MP4"], "dest": "d"})
    assert [(f["rel"], f["remote"]) for f in got] == [("C1.MP4", "C1.MP4")]


def test_expected_files_корень_без_группы():
    got = expected_files(ITEMS, {"sub": None, "root_only": True, "files": None, "dest": "d"})
    assert [f["remote"] for f in got] == ["C1.MP4", "C2.MP4"]


def test_expected_files_вся_ссылка_пропуски_и_md5():
    got = expected_files(ITEMS, {"sub": None, "root_only": False, "files": None, "dest": "d"})
    # папка «1» (IsDir) и документ (Size -1) мимо; md5 — в нижнем регистре, без md5 — None
    assert [f["remote"] for f in got] == ["1/a/b.mp4", "1/c.mp4", "2/d.mp4", "C1.MP4", "C2.MP4"]
    assert all(f["rel"] == f["remote"] for f in got)
    assert got[0]["md5"] == "abcdef01"
    assert got[1]["md5"] is None
    assert got[0]["size"] == 10


# --- 5. parse_modtime ------------------------------------------------------------------

def test_parse_modtime_четыре_формата_одно_время():
    a = parse_modtime("2024-12-24T23:58:18Z")
    b = parse_modtime("2024-12-24T23:58:18.000Z")
    c = parse_modtime("2024-12-24T23:58:18.123456789Z")
    assert a is not None and a == b
    assert abs(c - a - 0.123456789) < 1e-5
    # тот же момент, записанный с часовым поясом: +03:00 — это на три часа раньше по UTC
    d = parse_modtime("2026-10-23T02:12:12.1234567+03:00")
    e = parse_modtime("2026-10-22T23:12:12.1234567Z")
    assert d is not None and abs(d - e) < 1e-5


def test_parse_modtime_мусор_и_плохая_дата():
    assert parse_modtime("мусор") is None
    assert parse_modtime("") is None
    assert parse_modtime("2026-13-01T00:00:00Z") is None


# --- 6. resume_cat_cmd -----------------------------------------------------------------

def test_resume_cat_cmd_форма(monkeypatch, tmp_path):
    monkeypatch.setenv("REELSI_RCLONE_CONF", str(tmp_path / "rc.conf"))
    args = resume_cat_cmd("gdrive", FOLDER_RK, "1/C1.MP4", 2 * MiB)
    assert "cat" in args
    assert args[-4:] == ["--offset", str(2 * MiB), "--", "gdrive:1/C1.MP4"]
    assert args[args.index("--drive-root-folder-id") + 1] == "1XyfYYYYYYY"
    assert args[args.index("--drive-resource-key") + 1] == "0-ABCDEFGHIXJQpIGqBJq3MC"
    plain = resume_cat_cmd("gdrive", FOLDER, "C1.MP4", 0)
    assert "--drive-resource-key" not in plain
    assert plain[-4:] == ["--offset", "0", "--", "gdrive:C1.MP4"]


@pytest.mark.parametrize("url, remote_path, offset", [
    (FILE, "C1.MP4", 0),          # ссылка на файл — rclone cat не находит корень
    (FOLDER, "C1.MP4", -1),       # отрицательное смещение
    (FOLDER, "../x", 0),
    (FOLDER, "-x", 0),
    (FOLDER, "/x", 0),
    (FOLDER, "a//b", 0),          # пустой кусок пути
    (FOLDER, "", 0),
    (FOLDER, "a/../b", 0),
])
def test_resume_cat_cmd_отказы(url, remote_path, offset):
    with pytest.raises(ValueError):
        resume_cat_cmd("gdrive", url, remote_path, offset)


# --- 7. rclone_list_cmd(hashes=True) ---------------------------------------------------

def test_rclone_list_cmd_флаг_hash():
    with_hash = rclone_list_cmd("gdrive", FOLDER, hashes=True)
    assert "--hash" in with_hash
    assert with_hash.index("--hash") == with_hash.index("--files-only") + 1
    assert "--hash" not in rclone_list_cmd("gdrive", FOLDER)


# --- 8. run_watched(stdout_to=...) -----------------------------------------------------

def test_run_watched_данные_в_файл_строки_в_on_line(tmp_path):
    code = ("import sys; sys.stdout.buffer.write(b'\\x01\\x02' * 50000); sys.stdout.flush(); "
            "sys.stderr.write('Transferred: 1 MiB / 2 MiB, 50%\\n'); sys.stderr.flush()")
    seen = []

    def on_line(raw):
        seen.append(raw)
        return True

    out = tmp_path / "data.bin"
    with open(out, "wb") as fh:
        rc = run_watched([sys.executable, "-c", code], on_line,
                         set_proc=lambda p: None, cancelled=lambda: False,
                         stall_sec=60, stdout_to=fh)
    assert rc == 0
    assert out.read_bytes() == b"\x01\x02" * 50000
    assert any("Transferred: 1 MiB / 2 MiB, 50%" in s for s in seen)


# --- 9. _resume_all через ResumePlan ---------------------------------------------------

def test_докачка_дописывает_хвост_и_сверяет_md5(tmp_path, monkeypatch):
    part = tmp_path / "C1.MP4.ab12cd.partial"
    part.write_bytes(CONTENT[:3 * MiB])
    fake = FakeRclone()
    _install(monkeypatch, fake, fake_listing([_item("C1.MP4")]))
    gdrive._resume_all(_plan(tmp_path), FOLDER)
    final = tmp_path / "C1.MP4"
    assert final.read_bytes() == CONTENT
    assert not part.exists()
    cat = _cat_calls(fake)
    assert len(cat) == 1
    assert _offset_of(cat[0]) == str(3 * MiB - MARGIN)
    assert abs(os.path.getmtime(final) - MTIME_EPOCH) < 1
    assert _has("C1.MP4 докачан, md5 сошёлся")


def test_испорченное_начало_удаляется(tmp_path, monkeypatch):
    bad = bytes([CONTENT[0] ^ 0xFF]) + CONTENT[1:3 * MiB]
    part = tmp_path / "C1.MP4.ab12cd.partial"
    part.write_bytes(bad)
    fake = FakeRclone()
    _install(monkeypatch, fake, fake_listing([_item("C1.MP4")]))
    gdrive._resume_all(_plan(tmp_path), FOLDER)
    assert not part.exists()
    assert not (tmp_path / "C1.MP4").exists()
    assert _has("не сошлась по md5")


def test_готовый_файл_уже_есть_partial_не_трогаем(tmp_path, monkeypatch):
    (tmp_path / "C1.MP4").write_bytes(CONTENT)
    part = tmp_path / "C1.MP4.ab12cd.partial"
    part.write_bytes(CONTENT[:3 * MiB])
    fake = FakeRclone()
    _install(monkeypatch, fake, fake_listing([_item("C1.MP4")]))
    gdrive._resume_all(_plan(tmp_path), FOLDER)
    assert part.read_bytes() == CONTENT[:3 * MiB]
    assert fake.calls == []


def test_без_partial_листинга_нет(tmp_path, monkeypatch):
    (tmp_path / "C1.MP4").write_bytes(CONTENT)
    fake = FakeRclone()
    listing = fake_listing([_item("C1.MP4")])
    _install(monkeypatch, fake, listing)
    gdrive._resume_all(_plan(tmp_path), FOLDER)
    assert listing.calls == []
    assert fake.calls == []
    assert GDJOB["cur"] == GDFRESH["cur"]
    assert _texts() == []


def test_стоп_во_время_докачки(tmp_path, monkeypatch):
    part = tmp_path / "C1.MP4.ab12cd.partial"
    part.write_bytes(CONTENT[:3 * MiB])
    fake = FakeRclone(cancel=True)
    _install(monkeypatch, fake, fake_listing([_item("C1.MP4")]))
    gdrive._resume_all(_plan(tmp_path), FOLDER)
    assert part.exists()
    assert not (tmp_path / "C1.MP4").exists()


def test_нет_md5_не_докачиваем(tmp_path, monkeypatch):
    part = tmp_path / "C1.MP4.ab12cd.partial"
    part.write_bytes(CONTENT[:3 * MiB])
    fake = FakeRclone()
    _install(monkeypatch, fake, fake_listing([_item("C1.MP4", md5=None)]))
    gdrive._resume_all(_plan(tmp_path), FOLDER)
    assert _cat_calls(fake) == []
    assert part.read_bytes() == CONTENT[:3 * MiB]
    assert _has("на диске нет md5")


def test_два_partial_докачивается_больший(tmp_path, monkeypatch):
    small = tmp_path / "C1.MP4.aa11bb.partial"
    small.write_bytes(CONTENT[:MiB + 1])
    big = tmp_path / "C1.MP4.cc22dd.partial"
    big.write_bytes(CONTENT[:3 * MiB])
    fake = FakeRclone()
    _install(monkeypatch, fake, fake_listing([_item("C1.MP4")]))
    gdrive._resume_all(_plan(tmp_path), FOLDER)
    assert (tmp_path / "C1.MP4").read_bytes() == CONTENT
    assert _offset_of(_cat_calls(fake)[0]) == str(3 * MiB - MARGIN)
    assert not small.exists()
    assert not big.exists()


def test_подпапка_путь_в_cat(tmp_path, monkeypatch):
    part = tmp_path / "C1.MP4.ab.partial"
    part.write_bytes(CONTENT[:3 * MiB])
    fake = FakeRclone()
    _install(monkeypatch, fake, fake_listing([_item("1/C1.MP4")]))
    gdrive._resume_all(_plan(tmp_path, sub="1"), FOLDER)
    assert _cat_calls(fake)[0][-1] == "gdrive:1/C1.MP4"
    assert (tmp_path / "C1.MP4").read_bytes() == CONTENT


def test_листинг_с_ошибкой_не_роняет_скачивание(tmp_path, monkeypatch):
    part = tmp_path / "C1.MP4.ab12cd.partial"
    part.write_bytes(CONTENT[:3 * MiB])
    fake = FakeRclone()
    _install(monkeypatch, fake, fake_listing(rc=1, stderr="2026/10/24 10:00:00 ERROR : boom\n"))
    gdrive._resume_all(_plan(tmp_path), FOLDER)
    assert _has("не получилось проверить недокачанное")
    assert fake.calls == []
    assert part.exists()


def test_листинг_по_таймауту_не_роняет_скачивание(tmp_path, monkeypatch):
    part = tmp_path / "C1.MP4.ab12cd.partial"
    part.write_bytes(CONTENT[:3 * MiB])
    fake = FakeRclone()
    _install(monkeypatch, fake, fake_listing(timeout=True))
    gdrive._resume_all(_plan(tmp_path), FOLDER)
    assert _has("не получилось проверить недокачанное")
    assert fake.calls == []


# --- 10. _download_job: докачка раньше скачивания --------------------------------------

def test_докачка_идёт_раньше_скачивания(tmp_path, monkeypatch):
    part = tmp_path / "C1.MP4.ab12cd.partial"
    part.write_bytes(CONTENT[:3 * MiB])
    fake = FakeRclone()
    _install(monkeypatch, fake, fake_listing([_item("C1.MP4")]))
    steps = [(rclone_cmd("gdrive", FOLDER, str(tmp_path)), None)]
    gdrive._download_job(steps, FOLDER, _plan(tmp_path))
    assert len(fake.calls) == 2
    assert "cat" in fake.calls[0]
    assert "copy" in fake.calls[1]
    assert GDJOB["failed"] is False
    assert (tmp_path / "C1.MP4").read_bytes() == CONTENT


def test_статус_сбрасывается_после_докачки(tmp_path, monkeypatch):
    """Статус страницы не висит на значениях докачки: `copy` видит сброшенный прогресс."""
    part = tmp_path / "C1.MP4.ab12cd.partial"
    part.write_bytes(CONTENT[:3 * MiB])
    cat_seen = []
    copy_seen = []

    def fake(args, emit, stat_cb=None, stdout_to=None):
        if "cat" in args:
            cat_seen.append(True)
            # докачка пишет свою статистику в статус, как настоящий `rclone cat`
            stat_cb({"pct": 100, "bytes": "15 MiB", "total": "15 MiB"})
            stdout_to.write(CONTENT[int(args[args.index("--offset") + 1]):])
            return 0
        # момент `rclone copy`: что видит страница на этапе копирования
        copy_seen.append({k: GDJOB[k] for k in ("cur", "pct", "bytes", "total")})
        return 0

    _install(monkeypatch, fake, fake_listing([_item("C1.MP4")]))
    steps = [(rclone_cmd("gdrive", FOLDER, str(tmp_path)), None)]
    gdrive._download_job(steps, FOLDER, _plan(tmp_path))
    assert len(cat_seen) == 1          # докачка действительно прошла, а не пропущена
    assert len(copy_seen) == 1
    assert copy_seen[0]["cur"] == GDFRESH["cur"]
    assert copy_seen[0]["pct"] is None
    assert copy_seen[0]["bytes"] == "" and copy_seen[0]["total"] == ""


# --- 11. _map_steps: второй список выровнен с шагами -----------------------------------

def test_map_steps_возвращает_специ_по_шагам(tmp_path):
    raw = [
        {"dir": "1", "dest": str(tmp_path / "a")},
        {"dir": "", "dest": str(tmp_path / "b")},
        {"files": ["C1.MP4", "C2.MP4"], "prefix": "C", "dest": str(tmp_path / "c")},
        {"dir": "3", "dest": ""},                     # «не качать» — не попадает никуда
    ]
    steps, specs = gdrive._map_steps("gdrive", FOLDER, raw)
    assert len(steps) == len(specs) == 3
    assert specs[0] == {"sub": "1", "root_only": False, "files": None,
                        "dest": str(tmp_path / "a")}
    assert specs[1] == {"sub": None, "root_only": True, "files": None,
                        "dest": str(tmp_path / "b")}
    assert specs[2] == {"sub": None, "root_only": True, "files": ["C1.MP4", "C2.MP4"],
                        "dest": str(tmp_path / "c")}
