# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Дорожка голоса ПОВЕРХ автозвука: превью, живой хост и вывод слышат один и тот же вход.

Баг 27.10: превью и живой хост звали `denoise_track` с СЫРЫМ звуком камеры, в обход автозвука,
и владелец слышал в превью другой голос, чем уходил в ролик. Здесь четыре проверки:

1. `voice_track` при включённом автозвуке берёт вход из `clip_wav`, при выключенном — исходник;
2. `voice_track_ready` ничего не считает и отвечает честно (нет автозвука / нет дорожки → None);
3. `_voice_run_bake` (запекание превью) зовёт `voice_track`, а не `denoise_track` — сторож двери;
4. мутация: тот же сторож падает, если вернуть `denoise_track(src, ...)`.

Модели, ffmpeg и сеть не трогаются: `clip_wav`, `denoise_track`, `voice_track` подменены.

Запуск:  py -3.10 -m pytest tests/test_voice_track_auto.py -q
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from core import voice_auto, voicefx  # noqa: E402

CLIP_WAV = "/автозвук/клип.wav"
FX_AUTO = {"auto": True, "denoise": {"on": True, "engine": "roformer", "mix": 80}}
FX_RAW = {"auto": False, "denoise": {"on": True, "engine": "roformer", "mix": 80}}


@pytest.fixture
def cam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Файл камеры и изолированный кеш голоса (чтобы не трогать боевой `_voicefx`)."""
    monkeypatch.setattr(voicefx, "VOICEFX_DIR", str(tmp_path / "_voicefx"))
    src = tmp_path / "cam1.mp4"
    src.write_bytes(b"x")
    return str(src)


def _record_denoise(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Подмена шумодава: запоминает, с каким входом его позвали; отдаёт фиктивный путь."""
    calls: list[str] = []

    def fake(s: str, d: dict[str, Any], *a: Any, **k: Any) -> str:
        calls.append(s)
        return "/дорожка/" + os.path.basename(s) + ".wav"
    monkeypatch.setattr(voicefx, "denoise_track", fake)
    return calls


# --------------------------------------------------------------------------- #
# 1. voice_track: вход — автозвук или исходник
# --------------------------------------------------------------------------- #
def test_voice_track_with_auto_feeds_denoise_the_auto_wav(
        cam: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_denoise(monkeypatch)
    monkeypatch.setattr(voice_auto, "clip_wav", lambda src, emit=None, **k: CLIP_WAV)
    voicefx.voice_track(cam, FX_AUTO)
    assert calls == [CLIP_WAV], "шумодав должен идти по автозвуку, а не по %s" % calls


def test_voice_track_without_auto_feeds_denoise_the_source(
        cam: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_denoise(monkeypatch)

    def must_not_run(*a: Any, **k: Any) -> str:
        raise AssertionError("автозвук не должен считаться при выключенном флаге")
    monkeypatch.setattr(voice_auto, "clip_wav", must_not_run)
    voicefx.voice_track(cam, FX_RAW)
    assert calls == [cam]


# --------------------------------------------------------------------------- #
# 2. voice_track_ready: без счёта, честный None
# --------------------------------------------------------------------------- #
def test_ready_auto_on_but_no_auto_cache_is_none(cam: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_auto, "cached_wav", lambda src: None)
    assert voicefx.voice_track_ready(cam, FX_AUTO) is None


def test_ready_auto_cache_present_but_track_missing_is_none(
        cam: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_auto, "cached_wav", lambda src: CLIP_WAV)
    assert voicefx.voice_track_ready(cam, FX_AUTO) is None


def test_ready_auto_cache_and_track_present_returns_track_path(
        cam: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_auto, "cached_wav", lambda src: CLIP_WAV)
    dn = voicefx.normalize_fx(FX_AUTO)["denoise"]
    track = voicefx.denoise_cache_path(CLIP_WAV, dn)
    os.makedirs(os.path.dirname(track), exist_ok=True)
    Path(track).write_bytes(b"RIFF")
    assert voicefx.voice_track_ready(cam, FX_AUTO) == track


def test_ready_auto_off_uses_source_track_path(cam: str) -> None:
    dn = voicefx.normalize_fx(FX_RAW)["denoise"]
    assert voicefx.voice_track_ready(cam, FX_RAW) is None
    track = voicefx.denoise_cache_path(cam, dn)
    os.makedirs(os.path.dirname(track), exist_ok=True)
    Path(track).write_bytes(b"RIFF")
    assert voicefx.voice_track_ready(cam, FX_RAW) == track


# --------------------------------------------------------------------------- #
# 3. Запекание превью (не-final) зовёт voice_track, а не denoise_track — сторож двери
# --------------------------------------------------------------------------- #
@pytest.fixture
def api_bake(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Модуль api/voicefx с пустыми очередями; замок запекания занят, как при `_voice_reserve`."""
    from api import voicefx as apivfx
    monkeypatch.setattr(apivfx, "VOICEJOBS", {})
    monkeypatch.setattr(apivfx, "VOICECUR", {"xml": ""})
    apivfx.VOICERUN.acquire()
    yield apivfx
    if apivfx.VOICERUN.locked():
        apivfx.VOICERUN.release()


def _bake_once(apivfx: Any, cam: str, fx: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
               denoise_calls: list[str], door_calls: list[str]) -> None:
    xml = "/клип/кадр.xml"
    with apivfx.VOICELOCK:
        slot = apivfx._new_slot(xml, cam, fx)
        slot["running"] = True
        apivfx.VOICEJOBS[xml] = slot
        apivfx.VOICECUR["xml"] = xml

    def fake_voice_track(src: str, norm: Any, **kw: Any) -> str:
        door_calls.append(src)
        return "/дорожка/голос.wav"
    monkeypatch.setattr(voicefx, "voice_track", fake_voice_track)
    monkeypatch.setattr(voicefx, "denoise_track",
                        lambda s, d, *a, **k: denoise_calls.append(s) or "/сырой.wav")
    apivfx._voice_run_bake(xml, cam, fx)


def test_bake_preview_goes_through_voice_track(cam: str, monkeypatch: pytest.MonkeyPatch,
                                               api_bake: Any) -> None:
    denoise_calls: list[str] = []
    door_calls: list[str] = []
    _bake_once(api_bake, cam, FX_AUTO, monkeypatch, denoise_calls, door_calls)
    assert door_calls == [cam], "запекание превью не пошло через voice_track: %s" % door_calls
    assert denoise_calls == [], "запекание превью звало denoise_track в обход двери: %s" % denoise_calls


# --------------------------------------------------------------------------- #
# 4. Мутация (проверена вручную, см. отчёт): `voice_track` в `_voice_run_bake` заменён на
# `denoise_track(src, ...)` — этот же тест обязан падать. Сам тест в коде не мутирует.
# --------------------------------------------------------------------------- #
