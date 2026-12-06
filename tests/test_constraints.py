# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Сторож constraints.txt: файл согласован с requirements*.txt и с установщиками и CI.

Окружение здесь НЕ читается: ни importlib.metadata, ни pip. В CI оно другое, и сверка
«с установленным» покраснела бы без причины. Проверяется только текст файлов; сравнение
версий с диапазонами — через packaging, как это делает pip. Перегенерация после правки
диапазона: py -3.10 tools/make_constraints.py
"""
import re
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent
CONSTRAINTS = ROOT / "constraints.txt"
REQUIREMENTS_FILES = ("requirements.txt", "requirements-optional.txt", "requirements-dev.txt")
INSTALLERS = ("install.ps1", "install.sh")
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

PIN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*==[^\s;@]+$")
# Не должны попадать в файл: torch-семейство ставят установщики под видеокарту,
# nvidia-* и triton — его хвост, gigaam ставится из git и версией закреплён в своей строке.
FORBIDDEN_NAMES = frozenset({"torch", "torchaudio", "torchvision", "triton", "gigaam"})
FORBIDDEN_PREFIXES = ("nvidia-",)
REGEN_HINT = "поменял диапазон — перегенерируй: py -3.10 tools/make_constraints.py"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")


def _content_lines() -> list[str]:
    """Строки constraints.txt без пустых и комментариев."""
    lines = []
    for raw in _read(CONSTRAINTS).splitlines():
        line = raw.rstrip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def _forbidden(name: str) -> bool:
    return name in FORBIDDEN_NAMES or name.startswith(FORBIDDEN_PREFIXES)


def _pins() -> dict[str, str]:
    """{каноническое имя: закреплённая версия} из constraints.txt."""
    pins: dict[str, str] = {}
    for line in _content_lines():
        name, _, version = line.partition("==")
        pins[canonicalize_name(name)] = version
    return pins


def _requirement_lines() -> list[tuple[str, Requirement]]:
    """(имя файла, Requirement) для строк requirements*.txt, кроме установки из git."""
    found: list[tuple[str, Requirement]] = []
    for file_name in REQUIREMENTS_FILES:
        for raw in _read(ROOT / file_name).splitlines():
            line = raw.split(" #", 1)[0].strip()
            if not line or line.startswith(("#", "-")) or "@" in line:
                continue
            found.append((file_name, Requirement(line)))
    return found


# --------------------------------------------------------------------------- #
# 1-2. Формат строк и запретные пакеты
# --------------------------------------------------------------------------- #


def test_каждая_строка_constraints_точный_пин():
    """Каждая не-комментарий строка — ровно `имя==версия`: без путей, file:, @, URL и маркеров."""
    bad = [line for line in _content_lines() if not PIN_RE.match(line)]
    assert not bad, f"строки constraints.txt не вида имя==версия: {bad}"


def test_нет_torch_triton_nvidia_и_gigaam():
    """torch-семейство, triton, nvidia-* и gigaam в constraints.txt не попадают."""
    bad = [line for line in _content_lines() if _forbidden(line.partition("==")[0])]
    assert not bad, (
        "в constraints.txt попали пакеты, которые ставят установщики или которые закреплены "
        f"в своей строке (git): {bad}"
    )


# --------------------------------------------------------------------------- #
# 3. Каждый пакет из requirements закреплён и попадает в свой диапазон
# --------------------------------------------------------------------------- #


def test_каждый_пакет_из_requirements_закреплён_в_диапазоне():
    """Имя из requirements*.txt закреплено в constraints.txt, версия внутри диапазона."""
    pins = _pins()
    problems = []
    checked = 0
    for file_name, req in _requirement_lines():
        name = canonicalize_name(req.name)
        if _forbidden(name):
            continue
        checked += 1
        if name not in pins:
            problems.append(f"{file_name}: {name} не закреплён")
            continue
        version = pins[name]
        if not req.specifier.contains(version, prereleases=True):
            problems.append(
                f"{file_name}: {name}=={version} вне диапазона «{req.specifier}»")
    assert checked > 0, "в requirements*.txt не нашлось ни одного пакета для сверки"
    assert not problems, "\n".join(problems) + "\n" + REGEN_HINT


# --------------------------------------------------------------------------- #
# 4. Установщики и CI ставят с constraints.txt
# --------------------------------------------------------------------------- #


def test_установщики_ставят_с_constraints():
    """Каждая строка `pip install -r` в install.ps1 и install.sh содержит constraints.txt."""
    for rel in INSTALLERS:
        lines = [line for line in _read(ROOT / rel).splitlines() if "pip install -r" in line]
        assert lines, f"в {rel} нет строк pip install -r — сторож пустой"
        for line in lines:
            assert "constraints.txt" in line, (
                f"в {rel} установка без constraints.txt: {line.strip()}")


def test_ci_ставит_и_аудирует_с_constraints():
    """В ci.yml строки `pip install -r requirements-dev.txt` и шаг pip-audit читают constraints."""
    lines = _read(CI_WORKFLOW).splitlines()
    dev_installs = [line for line in lines if "pip install -r requirements-dev.txt" in line]
    assert dev_installs, "в ci.yml нет строк pip install -r requirements-dev.txt"
    for line in dev_installs:
        assert "constraints.txt" in line, (
            f"в ci.yml установка dev-инструментов без constraints.txt: {line.strip()}")

    audit = [line for line in lines if line.strip().startswith("pip-audit -r")]
    assert len(audit) == 1, f"в ci.yml не ровно одна строка pip-audit: {audit}"
    assert "constraints.txt" in audit[0], (
        f"pip-audit в ci.yml проверяет не constraints.txt: {audit[0].strip()}")
    assert "--ignore-vuln" in audit[0], "в pip-audit пропали исключения --ignore-vuln"


def test_smoke_в_ci_ставит_без_constraints():
    """Джоба smoke идёт на Python 3.12–3.14, а constraints.txt — версии под 3.10.

    С constraints под 3.14 pip собирал scipy из исходников и падал (готовых сборок закреплённых
    версий под 3.14 нет). Строка установки smoke обязана быть без constraints.txt.
    """
    lines = [ln for ln in _read(CI_WORKFLOW).splitlines() if "pip install numpy scipy soundfile flask" in ln
             and "pillow" not in ln]
    assert len(lines) == 1, f"строка установки джобы smoke не найдена однозначно: {lines}"
    assert "constraints.txt" not in lines[0], (
        f"джоба smoke ставит с constraints.txt (версии под 3.10): {lines[0].strip()}")


# --------------------------------------------------------------------------- #
# 5. Санити
# --------------------------------------------------------------------------- #


def test_в_constraints_больше_пятидесяти_пакетов():
    """Пустой или урезанный файл не пройдёт остальные проверки молча."""
    count = len(_pins())
    assert count > 50, f"в constraints.txt всего {count} пакетов — файл урезан или пуст"
