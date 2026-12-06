# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Головы GigaAM v4: имя головы -> (чекпойнт, выход), загрузка одной дверью, отказ старого пакета.

Настоящий пакет `gigaam` и веса здесь НЕ используются: пакет подменяется целиком через
`sys.modules`, модель — простой заглушкой. Тесты проходят и там, где пакета `gigaam`
и `torch` нет вовсе (так устроен CI).

Запуск:  python -m pytest tests/test_gigaam_v4.py -q
"""
from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import asr_backends, gigaam_cache, omni_asr  # noqa: E402
from core.gigaam_cut import asr  # noqa: E402
from core.umsg import ReelsiError  # noqa: E402


def _no_emit(*args: Any, **kwargs: Any) -> None:
    """Заглушка печати: прогресс здесь не проверяем."""


class _Word:
    def __init__(self, text: str, start: float, end: float) -> None:
        self.text = text
        self.start = start
        self.end = end


class _Result:
    """Результат одного transcribe: слова и текст, как у пакета gigaam."""

    def __init__(self, words: list[_Word]) -> None:
        self.words = words
        self.text = " ".join(w.text for w in words)


class _Model:
    """Заглушка головы: `transcribe` отдаёт заготовленный ответ."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer

    def transcribe(self, path: str, word_timestamps: bool = False) -> Any:
        return self.answer


class _FakePackage:
    """Подменённый пакет gigaam: запоминает вызовы `load_model`, а при `error` бросает её."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def load_model(self, name: str, **kwargs: Any) -> Any:
        self.calls.append((name, kwargs))
        if self.error is not None:
            raise self.error
        return _Model(None)


def _install_package(monkeypatch: pytest.MonkeyPatch, pkg: _FakePackage, tmp_path: Path) -> str:
    """Ставит подменённый пакет и папку весов во временную; возвращает папку весов."""
    mod = types.ModuleType("gigaam")
    mod.load_model = pkg.load_model
    monkeypatch.setitem(sys.modules, "gigaam", mod)
    weights = str(tmp_path / "gigaam")
    monkeypatch.setattr(gigaam_cache, "gigaam_dir", lambda: weights)
    return weights


def _wav(tmp_path: Path) -> str:
    path = tmp_path / "clip.wav"
    sf.write(str(path), np.zeros(16000, dtype="int16"), 16000, subtype="PCM_16")
    return str(path)


# --------------------------------------------------------------------------- #
# 1. Имя головы -> (чекпойнт, выход)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("head", "expected"),
    [
        ("v4_ctc", ("v4_ctc", "raw")),
        ("v4_e2e_ctc", ("v4_ctc", "e2e")),
        ("v4_rnnt", ("v4_rnnt", "raw")),
        ("v4_e2e_rnnt", ("v4_rnnt", "e2e")),
        ("v3_ctc", ("v3_ctc", None)),
    ],
)
def test_head_spec_maps_name_to_checkpoint_and_output(head: str, expected: tuple[str, str | None]) -> None:
    assert asr.head_spec(head) == expected


# --------------------------------------------------------------------------- #
# 2. Разбор результата: словарь выбирает выход, старый ответ — как раньше
# --------------------------------------------------------------------------- #
def _words_text(words: list[dict[str, Any]]) -> list[str]:
    return [w["w"] for w in words]


def test_manual_words_take_e2e_output_when_head_asks_for_it(tmp_path: Path) -> None:
    raw = _Result([_Word("привет", 0.1, 0.4), _Word("мир", 0.5, 0.9)])
    e2e = _Result([_Word("Привет,", 0.1, 0.4), _Word("мир.", 0.5, 0.9)])
    model = _Model({"raw": raw, "e2e": e2e})
    model._reelsi_out = "e2e"
    words = asr._transcribe_words_manual(model, _wav(tmp_path), emit=_no_emit)
    assert _words_text(words) == ["Привет,", "мир."]


def test_manual_words_take_raw_output_when_head_asks_for_it(tmp_path: Path) -> None:
    raw = _Result([_Word("привет", 0.1, 0.4), _Word("мир", 0.5, 0.9)])
    e2e = _Result([_Word("Привет,", 0.1, 0.4), _Word("мир.", 0.5, 0.9)])
    model = _Model({"raw": raw, "e2e": e2e})
    model._reelsi_out = "raw"
    words = asr._transcribe_words_manual(model, _wav(tmp_path), emit=_no_emit)
    assert _words_text(words) == ["привет", "мир"]


def test_manual_words_default_to_raw_without_output_mark(tmp_path: Path) -> None:
    raw = _Result([_Word("привет", 0.1, 0.4), _Word("мир", 0.5, 0.9)])
    e2e = _Result([_Word("Привет,", 0.1, 0.4), _Word("мир.", 0.5, 0.9)])
    model = _Model({"raw": raw, "e2e": e2e})
    words = asr._transcribe_words_manual(model, _wav(tmp_path), emit=_no_emit)
    assert _words_text(words) == ["привет", "мир"]


def test_manual_words_keep_old_single_result_shape(tmp_path: Path) -> None:
    old = _Result([_Word("привет", 0.1, 0.4), _Word("мир", 0.5, 0.9)])
    model = _Model(old)
    words = asr._transcribe_words_manual(model, _wav(tmp_path), emit=_no_emit)
    assert _words_text(words) == ["привет", "мир"]
    assert words[0]["start"] == 0.1 and words[0]["end"] == 0.4


# --------------------------------------------------------------------------- #
# 3. load_head: одна дверь, чекпойнт и выход на модели
# --------------------------------------------------------------------------- #
def test_load_head_v4_e2e_rnnt_loads_checkpoint_and_marks_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pkg = _FakePackage()
    weights = _install_package(monkeypatch, pkg, tmp_path)
    model = asr.load_head("v4_e2e_rnnt")
    assert pkg.calls == [("v4_rnnt", {"download_root": weights})]
    assert getattr(model, "_reelsi_out") == "e2e"


def test_load_head_v3_keeps_name_and_has_no_output_mark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pkg = _FakePackage()
    weights = _install_package(monkeypatch, pkg, tmp_path)
    model = asr.load_head("v3_ctc")
    assert pkg.calls == [("v3_ctc", {"download_root": weights})]
    assert getattr(model, "_reelsi_out") is None


# --------------------------------------------------------------------------- #
# 4. Старый пакет не знает v4: понятная ошибка, а не «поломка нарезки»
# --------------------------------------------------------------------------- #
def test_load_head_old_package_raises_readable_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pkg = _FakePackage(error=ValueError("Model 'v4_ctc' not found in the registry"))
    _install_package(monkeypatch, pkg, tmp_path)
    with pytest.raises(ReelsiError) as info:
        asr.load_head("v4_ctc")
    text = str(info.value)
    assert "v4_ctc" in text
    assert "gigaam" in text
    assert info.value.code == "gigaam_head_old"


def test_load_head_other_value_error_is_not_hidden(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pkg = _FakePackage(error=ValueError("битые веса"))
    _install_package(monkeypatch, pkg, tmp_path)
    with pytest.raises(ValueError, match="битые веса"):
        asr.load_head("v4_ctc")


# --------------------------------------------------------------------------- #
# 5. Каталог движков: нарезка только у v4_ctc, умолчание — v3
# --------------------------------------------------------------------------- #
def test_catalog_v4_cut_flags_and_checkpoints() -> None:
    ctc = asr_backends.engine_meta("gigaam:v4_ctc")
    rnnt = asr_backends.engine_meta("gigaam:v4_rnnt")
    e2e = asr_backends.engine_meta("gigaam:v4_e2e_rnnt")
    assert ctc is not None and ctc["cut"] is True and ctc["gigaam"] == "v4_ctc"
    assert rnnt is not None and rnnt["cut"] is False and rnnt["gigaam"] == "v4_rnnt"
    assert e2e is not None and e2e["cut"] is False and e2e["gigaam"] == "v4_e2e_rnnt"
    default = asr_backends.engine_meta("gigaam")
    assert default is not None and default["gigaam"] == "v3_ctc"


# --------------------------------------------------------------------------- #
# 6. Омни-путь: текст выбранного выхода
# --------------------------------------------------------------------------- #
def test_omni_gigaam_file_text_returns_selected_output() -> None:
    raw = _Result([_Word("привет", 0.0, 0.4)])
    e2e = _Result([_Word("Привет,", 0.0, 0.4)])
    model = _Model({"raw": raw, "e2e": e2e})
    model._reelsi_out = "e2e"
    arr = np.zeros(1600, dtype=np.int16)
    assert omni_asr._gigaam_file_text(model, arr) == "Привет,"
