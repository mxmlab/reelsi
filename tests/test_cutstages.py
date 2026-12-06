# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Тесты модуля cutstages: единый список ступеней и нормализация.

ПОЧЕМУ этот тест существует:
Список ступеней нарезки должен быть единственным источником правды.
Тест проверяет:
- normalize({}) возвращает дефолты и ветку gigaam;
- старое pauses="loud" читается молча как "speech", ветка gigaam, ступени не гасятся;
- включённые breath, dedupe или sense принудительно зажигают asr;
- при pauses="off" и всех снятых ступенях asr=False;
- нормализация идемпотентна: normalize(normalize(x)[0]) == normalize(x).
"""
import pytest
from core import cutstages


def test_normalize_empty_returns_defaults_and_gigaam():
    """normalize({}) возвращает дефолты и ветку gigaam.

    «Голос и паузы» включена по умолчанию и гасит подгон, вздохи и края: они остаются в словаре,
    но выключены. Их собственные умолчания (True) видны, когда «Голос» выключен — см. ниже.
    """
    stages, branch = cutstages.normalize({})
    assert branch == "gigaam"
    assert stages == {
        "pauses": "speech",
        "asr": True,
        "sense": True,
        "dedupe": False,
        "voice": True,
        "refine": False,
        "breath": False,
        "edges": False,
        "draft": False,
    }


def test_voice_off_brings_back_replaced_stages_defaults():
    """Выключил «Голос» — заменённые ступени снова по своим умолчаниям (True)."""
    stages, _ = cutstages.normalize({"voice": False})
    assert stages["voice"] is False
    for key in ("refine", "breath", "edges"):
        assert stages[key] is True, key


def test_voice_replaces_is_data_not_code():
    """Список заменяемых ступеней — поле `replaces` в данных, а не второй список в коде."""
    voice = next(s for s in cutstages.STAGES if s["key"] == "voice")
    assert voice["replaces"] == ["refine", "breath", "edges"]
    assert voice["default"] is True and voice["needs"] == ["asr"]
    assert "voice" in cutstages.DEFAULTS


def test_legacy_loud_reads_as_speech_and_keeps_gigaam_stages():
    """Старое сохранённое pauses='loud' читается молча как 'speech': ветка gigaam,
    ступени sense, refine, breath НЕ гасятся. Значение лежит в ui_state.json и
    localStorage у людей — ошибкой или пропавшей нарезкой оно быть не должно."""
    stages, branch = cutstages.normalize({"pauses": "loud", "voice": False})
    assert branch == "gigaam"
    assert stages["pauses"] == "speech"
    assert stages["asr"] is True
    for key in ("sense", "refine", "breath"):
        assert stages[key] is True, key
    assert "dedupe" in stages
    assert "draft" in stages


def test_asr_computed_from_needs_and_pauses():
    """Проверка вычисления флага asr:
    - pauses='speech' зажигает asr даже при всех снятых булевых флагах;
    - включённые sense, dedupe или breath зажигают asr;
    - при pauses='off' и снятых зависимых ступенях asr=False."""
    # pauses='speech' -> asr=True
    stages, _ = cutstages.normalize({
        "voice": False,
        "pauses": "speech",
        "sense": False,
        "dedupe": False,
        "refine": False,
        "breath": False,
    })
    assert stages["asr"] is True

    # pauses='off', но sense=True -> asr=True
    stages, _ = cutstages.normalize({
        "voice": False,
        "pauses": "off",
        "sense": True,
        "dedupe": False,
        "refine": False,
        "breath": False,
    })
    assert stages["asr"] is True

    # pauses='off', но breath=True -> asr=True
    stages, _ = cutstages.normalize({
        "voice": False,
        "pauses": "off",
        "sense": False,
        "dedupe": False,
        "refine": False,
        "breath": True,
    })
    assert stages["asr"] is True

    # pauses='off', но dedupe=True -> asr=True
    stages, _ = cutstages.normalize({
        "voice": False,
        "pauses": "off",
        "sense": False,
        "dedupe": True,
        "refine": False,
        "breath": False,
    })
    assert stages["asr"] is True

    # pauses='off', refine=True (не требует asr), остальные False -> asr=False
    stages, _ = cutstages.normalize({
        "voice": False,
        "pauses": "off",
        "sense": False,
        "dedupe": False,
        "refine": True,
        "breath": False,
    })
    assert stages["asr"] is False

    # pauses='off' и всё снято -> asr=False
    stages, _ = cutstages.normalize({
        "voice": False,
        "pauses": "off",
        "sense": False,
        "dedupe": False,
        "refine": False,
        "breath": False,
        "draft": False,
    })
    assert stages["asr"] is False


@pytest.mark.parametrize("raw_input", [
    {},
    {"pauses": "loud"},
    {"pauses": "off", "sense": False, "dedupe": False, "refine": False, "breath": False},
    {"pauses": "speech", "draft": True, "refine": False},
    {"pauses": "loud", "dedupe": True, "draft": True},
    {"sense": True, "refine": False},
])
def test_normalize_is_idempotent(raw_input):
    """Нормализация идемпотентна: normalize(normalize(x)[0]) == normalize(x)."""
    res1, br1 = cutstages.normalize(raw_input)
    res2, br2 = cutstages.normalize(res1)
    assert res1 == res2
    assert br1 == br2


def test_stages_panel_visibility_flag():
    """Все ступени имеют флаг panel (bool). У draft panel=False, у остальных panel=True."""
    for s in cutstages.STAGES:
        assert "panel" in s, f"У ступени {s['key']} нет флага panel"
        assert isinstance(s["panel"], bool)
        if s["key"] == "draft":
            assert s["panel"] is False
        else:
            assert s["panel"] is True

