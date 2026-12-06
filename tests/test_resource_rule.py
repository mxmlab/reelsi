# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Сторож правила «модели — в сервис ресурсов» (решение владельца, 28.10).

Правило: любая новая модель грузится в сервисе ресурсов (`core/model_service.py` +
`core/resources.py`), внешняя программа — под арендой `Lease`. Чек-лист — в
`docs/ARCHITECTURE.md`, раздел «Сервис ресурсов».

Сторож статический: обходит `core/**/*.py`, `api/**/*.py`, `tools/**/*.py` и ищет
загрузку весов по шаблонам (`from_pretrained(`, `torch.hub.load(`, `InferenceSession(`,
`gigaam.load_model(`, `WhisperModel(`, `hf_hub_download(`, `snapshot_download(`). Каждый
найденный файл обязан быть в `ALLOWED` с причиной: либо он грузит модель через сервис
(обработчик), либо это запасной путь без сервиса, внешняя программа под арендой,
скачивание весов или стенд. Новый файл с загрузкой без записи в `ALLOWED` — красный тест.

Второй тест держит сам список: каждый путь из `ALLOWED` существует и в нём есть хотя бы
один шаблон загрузки, иначе запись гниёт (файл переименовали, загрузку убрали).

Запуск:  python -m pytest tests/test_resource_rule.py -q
"""
from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

# Шаблоны загрузки весов. Совпадение — подстрока строки кода (или докстринга): для
# сторожа этого достаточно, а разбор AST дал бы ложное спокойствие на `getattr`-обёртках.
PATTERNS = (
    "from_pretrained(",
    "torch.hub.load(",
    "InferenceSession(",
    "gigaam.load_model(",
    "WhisperModel(",
    "hf_hub_download(",
    "snapshot_download(",
)
SCAN_DIRS = ("core", "api", "tools")

_SERVICE = "грузит сервис ресурсов"
_FALLBACK = "запасной путь, когда сервиса нет (под gpu_lock)"

# {путь от корня репозитория: причина одной строкой}
ALLOWED = {
    "core/breath.py": f"{_SERVICE} (обработчик ced: вздохи и кашель); локальный счёт — для инструментов (train_breath, bench), не для нарезки",
    "core/ctc_asr.py": f"{_SERVICE} (обработчик ctc:*); запасного пути нет (30.10)",
    "core/emphasis.py": f"{_SERVICE} (обработчик emo); запасного пути нет (30.10)",
    "core/falign.py": f"{_SERVICE} (обработчик align_full); локальный путь без сервиса — запасной",
    "core/frvad.py": f"{_SERVICE} (обработчик frvad); скачивание весов (fetch)",
    "core/gigaam_cache.py": "не загрузка: шаблон упомянут в докстринге (как передавать download_root)",
    "core/gigaam_cut/asr.py": f"{_SERVICE} (обработчик GigaAM через transcribe_loaded); единственная дверь загрузки голов — load_head",
    "core/omni_asr.py": "отдельная программа под арендой Omni (процесс omni_asr.py, аренда `omni`)",
    "core/roto.py": f"{_SERVICE} (обработчики rvm_mask и rvm_head); {_FALLBACK}",
    "core/transcribe.py": f"{_SERVICE} (обработчик whisper:*); локальный счёт у субтитров по исходнику (subtitle_xml) — отдельный долг, см. отчёт OP",
    "core/voice_auto.py": (f"{_SERVICE} (обработчики vad, squim, sidon); запасного пути нет (30.10); "
                           "скачивание весов при старте (prefetch, не счёт)"),
    "core/whisper_cpp.py": "отдельная программа под арендой whisper.cpp (скачивание её модели)",
    "tools/train_breath.py": "стенд/инструмент, не боевой путь (переобучение детектора вздохов)",
}


def _scanned_files() -> list[Path]:
    files: list[Path] = []
    for name in SCAN_DIRS:
        files += sorted((ROOT / name).rglob("*.py"))
    return files


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _hits(path: Path) -> list[int]:
    """Номера строк файла, где есть шаблон загрузки весов."""
    text = path.read_text(encoding="utf-8")
    return [i for i, line in enumerate(text.splitlines(), 1)
            if any(p in line for p in PATTERNS)]


def test_загрузка_модели_только_в_списке():
    """Файл с загрузкой весов вне `ALLOWED` — падение: модель надо в сервис ресурсов."""
    bad = []
    for path in _scanned_files():
        rel = _rel(path)
        if rel not in ALLOWED and _hits(path):
            bad.append(
                f"{rel}: загрузка модели вне списка. Новая модель — в сервис ресурсов: "
                "docs/ARCHITECTURE.md, раздел «Сервис ресурсов» (чек-лист). Если это запасной путь "
                "или внешняя программа под арендой — допиши в ALLOWED с причиной."
            )
    assert not bad, "\n".join(bad)


def test_каждый_путь_из_списка_существует_и_грузит():
    """`ALLOWED` не гниёт: файл есть, в нём есть шаблон загрузки, причина не пустая."""
    problems = []
    for rel, reason in ALLOWED.items():
        path = ROOT / rel
        if not path.is_file():
            problems.append(f"{rel}: файла нет — убери из ALLOWED")
            continue
        if not _hits(path):
            problems.append(f"{rel}: шаблона загрузки в файле нет — убери из ALLOWED")
        if not reason.strip():
            problems.append(f"{rel}: пустая причина")
    assert not problems, "\n".join(problems)
