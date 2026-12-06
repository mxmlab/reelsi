# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Субтитры по исходнику (`core/subtitle_xml.py`): распознавание идёт через сервис моделей (решение 30.10).

Раньше без кеша слов `add_subtitles` звал `transcribe.transcribe` в процессе клиента — веса Whisper
грузились мимо сервиса. Теперь слова берёт `model_service.asr_words`; сервиса нет — `ReelsiError`.
"""
from pathlib import Path
from typing import Any

import pytest

from core import model_service, sync, transcribe
from core.umsg import ReelsiError

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "timeline_nosubs.xml"
WORDS_60 = [{"w": "привет", "start": 2.9, "end": 3.1}]


def _no_emit(*a, **k):
    pass


@pytest.fixture
def cache_miss(monkeypatch, tmp_path):
    """Кеша слов нет — добываем их из исходника; звук не извлекаем (распознавание подменено)."""
    monkeypatch.setattr(transcribe, "load_words_cache", lambda path: None)
    monkeypatch.setattr(transcribe, "words_cache_path", lambda src, **kw: str(tmp_path / "нет-кэша.json"))
    monkeypatch.setattr(sync, "extract_audio", lambda src, wav: None)
    saved: list[Any] = []
    monkeypatch.setattr(transcribe, "save_words_cache", lambda path, words: saved.append(words))
    return saved


def _xml(tmp_path):
    p = tmp_path / "edited.xml"
    p.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    return p


def test_без_сервиса_ReelsiError_и_whisper_здесь_не_грузится(tmp_path, monkeypatch, cache_miss):
    """Сервиса нет → `ReelsiError`; `transcribe.transcribe` (веса Whisper в этом процессе) не зовётся.

    Мутация: вернуть `transcribe.transcribe(wav, model=model)` — тест красный (он вернёт слова, без ошибки).
    """
    from core import subtitle_xml

    def refused(*args, **kwargs):
        raise model_service.ServiceUnavailable("тест: сервиса моделей нет")

    monkeypatch.setattr(model_service, "asr_words", refused)
    monkeypatch.setattr(transcribe, "transcribe",
                        lambda *a, **k: pytest.fail("Whisper загружен в процессе клиента"))
    with pytest.raises(ReelsiError) as ei:
        subtitle_xml.add_subtitles(str(_xml(tmp_path)), str(tmp_path / "out.xml"), emit=_no_emit)
    assert "слова исходника не распознаны" in str(ei.value)
    assert cache_miss == [], "без распознавания кеш слов не пишется"


def test_сервис_отдаёт_слова_размером_модели_по_умолчанию(tmp_path, monkeypatch, cache_miss):
    """Сервис отвечает словами: `asr_words` получает размер модели по умолчанию, слова идут в субтитры."""
    from core import subtitle_xml

    seen: list[tuple[str, str]] = []

    def asr(wav, kind, model, opts):
        seen.append((kind, model))
        return list(WORDS_60)

    monkeypatch.setattr(model_service, "asr_words", asr)
    monkeypatch.setattr(transcribe, "transcribe",
                        lambda *a, **k: pytest.fail("Whisper загружен в процессе клиента"))
    res = subtitle_xml.add_subtitles(str(_xml(tmp_path)), str(tmp_path / "out.xml"), emit=_no_emit)
    assert seen == [("whisper", transcribe.DEFAULT_MODEL_SIZE)]
    assert res["subtitles"] == 1, res
    assert cache_miss == [WORDS_60], "распознанные слова уходят в кеш"
