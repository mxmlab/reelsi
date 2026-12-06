# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Путь решения нарезки «звук» (замер 25.10: Argon со звуком режет вдвое точнее Luna).

ПОЧЕМУ этот тест существует: путь «звук» шлёт ролик провайдеру модели, и ошибка в любом
звене тихо меняет и модель, и то, что уходит в облако. Поэтому каждое звено проверяем отдельно:

1. `cut_path` и `set_cut_path`: умолчание «звук» (неявное), мусор — «звук», `set_cut_path`
   строгий и пишет оба значения явно; `cut_path_effective`: неявный «звук» — только у модели,
   которая по каталогу точно слышит, иначе текст.
2. Шаг `cut_audio`: умолчание ума off, название, выбор модели через `set_step_profile`.
3. `caps().audio_in`: True / False / None по записи каталога.
4. `_ask_openai_impl` с `audio`: user-сообщение — список input_audio + текст; без audio — строка.
5. `_ask_anthropic` с `audio` — понятная ошибка до запроса, звук в ошибке не светится.
6. `decide_markup` / `decide_markup_voted` с `audio`: system с AUDIO_NOTE, профиль cut_audio,
   метки звука не нужны; `audio` и `audio_text` вместе — ValueError; без audio — вызов прежний.
7. `clip_mp3_b64`: настоящий ffmpeg на синтетическом wav (если ffmpeg есть), временный файл удаляется.
8. Конвейер: путь «звук» не считает метки звука; явный «звук» с моделью без звука — ReelsiError
   до вызова; «звук» по умолчанию с моделью без звука — текстовая ветка и строка в журнале.
9. Интерфейс: элементы и функции на месте (статическая проверка, без браузера).

Сеть и настоящие модели здесь не трогаются: каталог, urlopen и вызов модели подменяются.

Запуск: py -3.10 -m pytest tests/test_cut_path.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("REELSI_NO_BROWSER", "1")

from core import aicut  # noqa: E402
from core.aicut import catalog  # noqa: E402
from core.aicut import config as ai_config  # noqa: E402
from core.aicut import config_actions as ai_actions  # noqa: E402
from core.gigaam_cut import decide  # noqa: E402
from core.gigaam_cut import pipeline  # noqa: E402
from core import model_service  # noqa: E402
from core.umsg import ReelsiError  # noqa: E402


def _nolog(*a: Any, **k: Any) -> None:
    return None


def _words(texts: list[str]) -> list[dict[str, Any]]:
    return [{"w": t, "start": float(i), "end": float(i) + 0.9, "prob": 0.99,
             "space_before": i > 0} for i, t in enumerate(texts)]


NO_CAPS = {"reasoning": None, "reasoning_kind": None, "efforts": None, "structured_output": None,
           "temperature": None, "out_limit": None, "ctx_limit": None, "cache": None,
           "default": None, "cost": None, "catalog_provider": None, "audio_in": None}


# ---------- 1. cut_path / set_cut_path ----------

def test_cut_path_default_is_audio_implicit(monkeypatch):
    monkeypatch.setattr(ai_config, "load_ai_config", lambda: {})
    assert ai_config.cut_path() == "audio"
    assert ai_config.cut_path_explicit() is False


@pytest.mark.parametrize("val", ["audio", "text"])
def test_cut_path_explicit_when_set(monkeypatch, val):
    monkeypatch.setattr(ai_config, "load_ai_config", lambda: {"cut_path": val})
    assert ai_config.cut_path() == val
    assert ai_config.cut_path_explicit() is True


@pytest.mark.parametrize("junk", ["Audio", "звук", "", None, 1, True, ["audio"]])
def test_cut_path_junk_falls_back_to_implicit_audio(monkeypatch, junk):
    monkeypatch.setattr(ai_config, "load_ai_config", lambda: {"cut_path": junk})
    assert ai_config.cut_path() == "audio"
    assert ai_config.cut_path_explicit() is False


def test_cut_path_survives_broken_config(monkeypatch):
    def boom():
        raise ValueError("битый json")
    monkeypatch.setattr(ai_config, "load_ai_config", boom)
    assert ai_config.cut_path() == "audio"
    assert ai_config.cut_path_explicit() is False


def test_set_cut_path_writes_both_values_explicitly():
    cfg: dict[str, Any] = {"cut_path": "audio"}
    ai_actions.set_cut_path(cfg, {"value": "text"})
    assert cfg["cut_path"] == "text"
    ai_actions.set_cut_path(cfg, {"value": "audio"})
    assert cfg["cut_path"] == "audio"
    empty: dict[str, Any] = {}
    ai_actions.set_cut_path(empty, {"value": "text"})
    assert empty == {"cut_path": "text"}


# ---------- 1б. cut_path_effective: таблица решения ----------

def _cut_audio_model(monkeypatch, audio_in, mods=(ai_config,)):
    """Модель шага cut_audio — «google/gem» на openrouter, audio_in по каталогу — как задано.

    Подменяется и в config (им пользуется cut_path_effective), и в пакете aicut (его зовёт
    конвейер для имени модели в журнале): имена связаны при импорте отдельно.
    """
    for mod in mods:
        monkeypatch.setattr(mod, "step_profile", lambda step: "gem" if step == "cut_audio" else None)
        monkeypatch.setattr(mod, "resolve_profile",
                            lambda *a, name=None, **k: {"provider": "openrouter", "model": "google/gem",
                                                        "name": name})
    monkeypatch.setattr(catalog, "caps", lambda p, m, emit=None: dict(NO_CAPS, audio_in=audio_in))


def _set_path(monkeypatch, path, explicit, mods=(ai_config,)):
    for mod in mods:
        monkeypatch.setattr(mod, "cut_path", lambda: path)
        monkeypatch.setattr(mod, "cut_path_explicit", lambda: explicit)


@pytest.mark.parametrize("audio_in, want", [(True, "audio"), (False, "text"), (None, "text")])
def test_effective_default_audio_depends_on_catalog(monkeypatch, audio_in, want):
    _set_path(monkeypatch, "audio", False)
    _cut_audio_model(monkeypatch, audio_in)
    assert ai_config.cut_path_effective() == want


def test_effective_explicit_audio_ignores_catalog(monkeypatch):
    _set_path(monkeypatch, "audio", True)
    _cut_audio_model(monkeypatch, False)
    assert ai_config.cut_path_effective() == "audio"


def test_effective_explicit_text(monkeypatch):
    _set_path(monkeypatch, "text", True)
    _cut_audio_model(monkeypatch, True)
    assert ai_config.cut_path_effective() == "text"


def test_effective_default_error_while_probing_is_text(monkeypatch):
    _set_path(monkeypatch, "audio", False)
    _cut_audio_model(monkeypatch, True)

    def boom(*a, **k):
        raise RuntimeError("профиля нет")

    monkeypatch.setattr(ai_config, "resolve_profile", boom)
    assert ai_config.cut_path_effective() == "text"


def test_effective_reads_real_config_without_key(monkeypatch):
    # Сквозь настоящие cut_path/cut_path_explicit: ключа нет — неявный «звук», модель не
    # слышит — текст; та же модель слышит — звук.
    monkeypatch.setattr(ai_config, "load_ai_config", lambda: {})
    _cut_audio_model(monkeypatch, False)
    assert ai_config.cut_path_effective() == "text"
    _cut_audio_model(monkeypatch, True)
    assert ai_config.cut_path_effective() == "audio"


@pytest.mark.parametrize("bad", ["", "Audio", "звук", None, 1, True, "auto"])
def test_set_cut_path_rejects_junk(bad):
    with pytest.raises(ReelsiError):
        ai_actions.set_cut_path({}, {"value": bad})


def test_set_cut_path_is_registered():
    assert ai_actions.ACTIONS["set_cut_path"] is ai_actions.set_cut_path


# ---------- 2. шаг cut_audio ----------

def test_cut_audio_step_defaults_and_title():
    assert ai_config.STEP_REASONING_DEFAULT["cut_audio"] == "low"
    assert ai_config.STEP_REASONING_DEFAULT["cut"] == "medium"
    assert ai_config.STEP_TITLES["cut_audio"] == "Нарезка (звук)"


def test_set_step_profile_accepts_cut_audio():
    cfg: dict[str, Any] = {"profiles": {"gem": {"provider": "openrouter", "model": "google/gemini"}}}
    ai_actions.set_step_profile(cfg, {"step": "cut_audio", "name": "gem"})
    assert cfg["step_profiles"]["cut_audio"] == "gem"
    ai_actions.set_step_profile(cfg, {"step": "cut_audio", "name": ""})
    assert "cut_audio" not in cfg["step_profiles"]


def test_set_reasoning_step_accepts_cut_audio_off():
    cfg: dict[str, Any] = {"profiles": {}}
    ai_actions.set_reasoning_step(cfg, {"step": "cut_audio", "level": "off"})
    assert cfg["reasoning_steps"]["cut_audio"] == "off"


def test_cut_parallel_width_uses_cut_audio_step_on_audio_path(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(ai_config, "cut_path_effective", lambda: "audio")
    monkeypatch.setattr(ai_config, "step_is_local", lambda step: seen.append(step) or True)
    assert ai_config.cut_parallel_width(5) == 1
    assert seen == ["cut_audio"]


def test_cut_parallel_width_uses_cut_step_when_effective_is_text(monkeypatch):
    # Настроен «звук» по умолчанию, а модель не слышит: нарезка идёт текстом — считаем по cut.
    seen: list[str] = []
    _set_path(monkeypatch, "audio", False)
    _cut_audio_model(monkeypatch, False)
    monkeypatch.setattr(ai_config, "step_is_local", lambda step: seen.append(step) or True)
    assert ai_config.cut_parallel_width(5) == 1
    assert seen == ["cut"]


# ---------- 3. caps().audio_in ----------

def _fake_catalog(monkeypatch, data):
    monkeypatch.setattr(catalog, "ensure_catalog", lambda emit=None: data)


def test_caps_audio_in_true(monkeypatch):
    _fake_catalog(monkeypatch, {"google": {"models": {
        "gem": {"modalities": {"input": ["text", "image", "audio"]}}}}})
    assert catalog.caps("openrouter", "gem")["audio_in"] is True


def test_caps_audio_in_false(monkeypatch):
    _fake_catalog(monkeypatch, {"google": {"models": {
        "txt": {"modalities": {"input": ["text"]}}}}})
    assert catalog.caps("openrouter", "txt")["audio_in"] is False


@pytest.mark.parametrize("entry", [{}, {"modalities": {}}, {"modalities": {"input": "audio"}}])
def test_caps_audio_in_none_when_field_missing(monkeypatch, entry):
    _fake_catalog(monkeypatch, {"google": {"models": {"m": entry}}})
    assert catalog.caps("openrouter", "m")["audio_in"] is None


def test_caps_audio_in_none_when_model_unknown(monkeypatch):
    _fake_catalog(monkeypatch, {"google": {"models": {}}})
    assert catalog.caps("openrouter", "нет-такой")["audio_in"] is None


# ---------- 4. _ask_openai_impl со звуком ----------

class _FakeRespCM:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _openai_prof() -> dict[str, Any]:
    return {"provider": "openrouter", "base_url": "https://x/v1", "api_key": "k",
            "model": "test/audio-model", "reasoning": "off", "name": "t"}


@pytest.fixture
def capture_openai(monkeypatch):
    """Перехват отправки: запоминает payload, ответ — валидный JSON. Каталог не трогаем."""
    sent: dict[str, Any] = {}

    def fake_urlopen(req, timeout=None):
        sent["payload"] = json.loads(req.data.decode("utf-8"))
        return _FakeRespCM()

    def fake_stream(r, emit, tick=3.0):
        return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                "usage": None}

    monkeypatch.setattr(aicut.llm.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(aicut.llm, "_read_stream", fake_stream)
    monkeypatch.setattr(aicut.llm.catalog, "caps", lambda p, m, emit=None: dict(NO_CAPS))
    return sent


def test_openai_with_audio_sends_input_audio_list(capture_openai):
    audio = ("QUJDRA==", "mp3")
    out = aicut.llm._ask_openai_impl(_openai_prof(), "sys", "user text", {"type": "object"},
                                     emit=_nolog, audio=audio)
    assert out == {"ok": True}
    msg = capture_openai["payload"]["messages"][1]
    assert msg["role"] == "user"
    assert msg["content"] == [
        {"type": "input_audio", "input_audio": {"data": "QUJDRA==", "format": "mp3"}},
        {"type": "text", "text": "user text"},
    ]


def test_openai_without_audio_content_stays_string(capture_openai):
    aicut.llm._ask_openai_impl(_openai_prof(), "sys", "user text", {"type": "object"}, emit=_nolog)
    assert capture_openai["payload"]["messages"][1] == {"role": "user", "content": "user text"}


def test_ask_json_passes_audio_to_openai(monkeypatch):
    seen: dict[str, Any] = {}

    def fake_openai(prof, system, user, schema, **kw):
        seen.update(kw)
        return {"ok": True}

    monkeypatch.setattr(aicut.llm, "resolve_profile", lambda *a, **k: _openai_prof())
    monkeypatch.setattr(aicut.llm, "_ask_openai", fake_openai)
    aicut._ask_json("s", "u", {"type": "object"}, audio=("B", "mp3"))
    assert seen["audio"] == ("B", "mp3")


# ---------- 5. _ask_anthropic со звуком ----------

def test_anthropic_with_audio_raises_before_request(monkeypatch):
    def must_not_run(*a, **k):
        raise AssertionError("к Anthropic со звуком не ходим")

    monkeypatch.setattr(aicut.llm, "_ask_anthropic_impl", must_not_run)
    prof = {"provider": "anthropic", "model": "claude-x", "api_key": "k", "base_url": ""}
    with pytest.raises(ReelsiError) as ei:
        aicut.llm._ask_anthropic(prof, "s", "u", {"type": "object"}, audio=("SECRETB64", "mp3"))
    assert "SECRETB64" not in str(ei.value)


# ---------- 6. decide: путь «звук» ----------

@pytest.fixture
def fake_decide(monkeypatch):
    calls: list[dict[str, Any]] = []
    reply = {"text": ""}

    def fake(system, user, schema, **kw):
        calls.append({"system": system, "user": user, **kw})
        return {"text": reply["text"], "notes": ""}

    monkeypatch.setattr(decide.aicut, "_ask_json", fake)
    monkeypatch.setattr(decide, "_decide_reasoning", lambda step="cut": "off")
    monkeypatch.setattr(decide.aicut, "step_profile", lambda step: "P_" + step)
    return calls, reply


def test_decide_audio_request_shape(fake_decide):
    calls, reply = fake_decide
    reply["text"] = "раз [два] три"
    words = _words(["раз", "два", "три"])
    _kept, drop, _n, cutlog = decide.decide_markup(words, "", emit=_nolog, audio=("B64", "mp3"))
    c = calls[0]
    assert drop == {1}
    assert c["system"] == decide._sys(decide.DECIDE_MARKUP_SYS) + decide.AUDIO_NOTE
    assert decide.AUDIO_SYS not in c["system"]
    assert c["user"] == ("ПОЛНАЯ расшифровка ролика:\nраз два три\n\n"
                         "Верни этот же текст целиком, заключив в [ ] всё, что выкинуть.")
    assert c["profile"] == "P_cut_audio"
    assert c["audio"] == ("B64", "mp3")
    assert c["step"] == "cut-audio"
    assert cutlog[0]["source"] == "звук (разметка)"
    assert cutlog[0]["reason"] == "слова (GigaAM + звук, разметка)"


def test_decide_text_request_unchanged(fake_decide):
    calls, reply = fake_decide
    reply["text"] = "раз [два] три"
    words = _words(["раз", "два", "три"])
    _kept, drop, _n, cutlog = decide.decide_markup(words, "", emit=_nolog)
    c = calls[0]
    assert drop == {1}
    assert "audio" not in c
    assert c["profile"] == "P_cut"
    assert c["step"] == "cut-markup"
    assert c["system"] == decide._sys(decide.DECIDE_MARKUP_SYS)
    assert cutlog[0]["source"] == "27b (разметка)"


def test_decide_audio_and_audio_text_together_is_value_error(fake_decide):
    with pytest.raises(ValueError):
        decide.decide_markup(_words(["а"]), "", emit=_nolog, audio=("B", "mp3"), audio_text="а")


def test_decide_markup_voted_rejects_both(monkeypatch):
    with pytest.raises(ValueError):
        decide.decide_markup_voted(_words(["а"]), "", votes=1, audio=("B", "mp3"), audio_text="а")


def test_decide_markup_voted_passes_audio_to_every_run(monkeypatch):
    seen: list[Any] = []

    def fake(words, full_text, model=None, emit=None, silence_bounds=None, audio=None):
        seen.append(audio)
        return set(), set(), "", []

    monkeypatch.setattr(decide, "decide_markup", fake)
    decide.decide_markup_voted(_words(["а", "б"]), "", votes=3, audio=("B", "mp3"))
    assert seen == [("B", "mp3")] * 3


def test_clip_mp3_b64_cuts_real_audio(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg не найден в PATH")
    import base64

    import numpy as np
    import soundfile as sf

    sr = 16000
    t = np.arange(int(2.0 * sr)) / sr
    wav = tmp_path / "clip.wav"
    sf.write(str(wav), (0.3 * np.sin(2 * np.pi * 220.0 * t)).astype("float32"), sr)
    before = set(os.listdir(tmp_path))
    b64 = decide.clip_mp3_b64(str(wav), 0.0, 1.0)
    data = base64.b64decode(b64)
    assert len(data) > 0
    # mp3: ID3-заголовок или кадровая синхронизация 0xFFE/0xFFF
    assert data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)
    # временный файл рядом с wav удалён
    assert set(os.listdir(tmp_path)) == before


def test_clip_mp3_b64_ffmpeg_failure_raises_without_audio(tmp_path, monkeypatch):
    import subprocess as sp

    def failing(cmd, **kw):
        return sp.CompletedProcess(cmd, 1, b"", b"x")

    monkeypatch.setattr(decide.subprocess, "run", failing)
    wav = tmp_path / "clip.wav"
    wav.write_bytes(b"")
    with pytest.raises(ReelsiError):
        decide.clip_mp3_b64(str(wav), 0.0, 1.0)
    assert os.listdir(tmp_path) == ["clip.wav"]


# ---------- 7. конвейер ----------

@pytest.fixture
def pipe(monkeypatch):
    """Конвейер до решения: всё внешнее — заглушки. Возвращает список вызовов решения."""
    # Голова GigaAM и CED идут в сервис моделей (запасного пути нет): в тестах отвечают заранее.
    monkeypatch.setattr(model_service, "transcribe", lambda wav, head: pipeline.transcribe_words_whole(wav)[1])
    monkeypatch.setattr(model_service, "preload_breath", lambda: None)
    monkeypatch.setattr(pipeline.aicut, "unload_ours", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.aicut, "warn_foreign_models", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.xmlbuild, "build", lambda *a, **k: {"total_s": 10.0, "segments": 1})
    monkeypatch.setattr(pipeline.draftrender, "clean_tmp", lambda *a, **k: None)
    words = _words(["слово0", "слово1", "слово2"])
    text = " ".join(w["w"] for w in words)
    monkeypatch.setattr(pipeline, "transcribe_words_whole", lambda *a, **k: (text, words))
    monkeypatch.setattr(pipeline, "refine_keep", lambda k, *a, **kw: (k, list(range(len(k)))))
    monkeypatch.setattr(pipeline, "_cut_breaths", lambda k, a, *args, **kw: (k, a, []))
    calls: list[dict[str, Any]] = []

    def fake_voted(*args, **kwargs):
        calls.append(kwargs)
        return set(range(len(args[0]))), set(), "", []

    monkeypatch.setattr(pipeline, "decide_markup_voted", fake_voted)
    return calls


def _run(tmp_path) -> None:
    stages = {"voice": False, "pauses": "speech", "asr": True, "sense": True, "dedupe": True,
              "refine": True, "breath": False, "draft": False}
    pipeline._run("dummy.wav", ["cam1.mp4"], [0.0], str(tmp_path / "out.xml"), 50.4,
                  stages=stages, emit=_nolog, votes=1)


def _audio_path(monkeypatch, audio_in, explicit=True):
    """Путь «звук» (явный по умолчанию) и модель шага cut_audio с заданным audio_in.

    cut_path_effective живёт в config и зовёт его имена, конвейер — имена пакета aicut:
    подменяем в обоих местах, сама cut_path_effective остаётся настоящей.
    """
    _set_path(monkeypatch, "audio", explicit, mods=(ai_config, pipeline.aicut))
    _cut_audio_model(monkeypatch, audio_in, mods=(ai_config, pipeline.aicut))


def _run_logged(tmp_path) -> list[str]:
    """Как _run, но возвращает строки журнала (шаблон, подставленный параметрами)."""
    lines: list[str] = []

    def emit(msg: Any = "", *a: Any, flush: bool = False, **kw: Any) -> None:
        try:
            lines.append(str(msg).format(**kw))
        except Exception:
            lines.append(str(msg))

    stages = {"voice": False, "pauses": "speech", "asr": True, "sense": True, "dedupe": True,
              "refine": True, "breath": False, "draft": False}
    pipeline._run("dummy.wav", ["cam1.mp4"], [0.0], str(tmp_path / "out.xml"), 50.4,
                  stages=stages, emit=emit, votes=1)
    return lines


def test_pipeline_audio_path_skips_tags_and_passes_audio(monkeypatch, tmp_path, pipe):
    _audio_path(monkeypatch, True)
    monkeypatch.setattr(pipeline.aicut, "cut_audio_tags", lambda: True)

    def must_not_run(*a, **k):
        raise AssertionError("на пути «звук» метки звука не считаем")

    monkeypatch.setattr(pipeline.audio_tags, "phrase_features", must_not_run)
    seen_clip: list[tuple] = []

    def fake_clip(wav, t0, t1):
        seen_clip.append((t0, t1))
        return "B64"

    monkeypatch.setattr(pipeline, "clip_mp3_b64", fake_clip)
    _run(tmp_path)
    assert len(pipe) == 1
    assert pipe[0]["audio"] == ("B64", "mp3")
    assert "audio_text" not in pipe[0]
    # отрезок: первое слово − 0.5 (не меньше 0) … последнее + 0.5
    assert seen_clip == [(0.0, pytest.approx(3.4))]


def test_pipeline_audio_path_rejects_model_without_audio_before_call(monkeypatch, tmp_path, pipe):
    _audio_path(monkeypatch, False)
    monkeypatch.setattr(pipeline, "clip_mp3_b64", lambda *a, **k: pytest.fail("звук резать не надо"))
    with pytest.raises(ReelsiError):
        _run(tmp_path)
    assert pipe == []


def test_pipeline_audio_path_unknown_model_still_tries(monkeypatch, tmp_path, pipe):
    _audio_path(monkeypatch, None)
    monkeypatch.setattr(pipeline, "clip_mp3_b64", lambda *a, **k: "B64")
    _run(tmp_path)
    assert len(pipe) == 1 and pipe[0]["audio"] == ("B64", "mp3")


def test_pipeline_text_path_unchanged(monkeypatch, tmp_path, pipe):
    _set_path(monkeypatch, "text", True, mods=(ai_config, pipeline.aicut))
    _cut_audio_model(monkeypatch, True, mods=(ai_config, pipeline.aicut))
    monkeypatch.setattr(pipeline.aicut, "cut_audio_tags", lambda: False)
    monkeypatch.setattr(pipeline, "clip_mp3_b64", lambda *a, **k: pytest.fail("на пути «текст» звук не режем"))
    _run(tmp_path)
    assert len(pipe) == 1
    assert "audio" not in pipe[0]
    assert pipe[0]["audio_text"] is None


def test_pipeline_default_audio_model_without_audio_goes_text(monkeypatch, tmp_path, pipe):
    # «Звук» по умолчанию + модель без звука: не ошибка, а текстовая ветка и строка о причине.
    _audio_path(monkeypatch, False, explicit=False)
    monkeypatch.setattr(pipeline.aicut, "cut_audio_tags", lambda: False)
    monkeypatch.setattr(pipeline, "clip_mp3_b64", lambda *a, **k: pytest.fail("звук резать не надо"))
    lines = _run_logged(tmp_path)
    assert len(pipe) == 1
    assert "audio" not in pipe[0]
    assert pipe[0]["audio_text"] is None
    assert any("путь решения: текст — модель «google/gem» не принимает звук" in s for s in lines), lines


@pytest.mark.parametrize("audio_in", [False, None])
def test_pipeline_default_audio_tags_still_work_when_falling_back(monkeypatch, tmp_path, pipe, audio_in):
    # Откат на текст — это ОБЫЧНАЯ текстовая ветка: метки звука считаются, как раньше.
    _audio_path(monkeypatch, audio_in, explicit=False)
    monkeypatch.setattr(pipeline.aicut, "cut_audio_tags", lambda: True)
    monkeypatch.setattr(pipeline.audio_tags, "phrase_features", lambda *a, **k: [{"x": 1}])
    monkeypatch.setattr(pipeline.audio_tags, "tagged_text", lambda words, rows: "слово0 ⟨метка⟩")
    monkeypatch.setattr(pipeline, "clip_mp3_b64", lambda *a, **k: pytest.fail("звук резать не надо"))
    _run(tmp_path)
    assert len(pipe) == 1
    assert "audio" not in pipe[0]
    assert pipe[0]["audio_text"] == "слово0 ⟨метка⟩"


def test_pipeline_default_audio_hearing_model_sends_audio(monkeypatch, tmp_path, pipe):
    _audio_path(monkeypatch, True, explicit=False)
    monkeypatch.setattr(pipeline, "clip_mp3_b64", lambda *a, **k: "B64")
    lines = _run_logged(tmp_path)
    assert len(pipe) == 1 and pipe[0]["audio"] == ("B64", "mp3")
    assert not any("путь решения: текст" in s for s in lines)


# ---------- 8. интерфейс (статически) ----------

def test_ui_has_cut_path_controls():
    html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'id="cut_path"' in html
    assert 'onchange="setCutPath(this.value)"' in html
    assert 'data-conn="cut_audio"' in html and 'data-model="cut_audio"' in html
    assert 'data-reas="cut_audio"' in html
    assert 'id="reas_hint_cut_audio"' in html


def test_ui_js_has_cut_path_functions():
    js = (ROOT / "static" / "app" / "10-settings.js").read_text(encoding="utf-8")
    assert "function fillCutPath()" in js
    assert "async function setCutPath(" in js
    assert "action:'set_cut_path'" in js
    assert "fillCutPath();" in js.split("function fillAIProfileSelects")[1].split("}")[0]
    # Сводка и строки текстового пути — по ЭФФЕКТИВНОМУ пути (показываем то, что шлём).
    assert "AICFG.cut_path_effective" in js
    summary = js.split("function cutSummary()")[1].split("\nfunction ")[0]
    assert "AICFG.cut_path_effective==='audio'" in summary
    assert "AICFG.cut_path==='audio'" not in summary
    fill = js.split("function fillCutPath()")[1].split("\nasync function ")[0]
    assert "cut_path_effective" in fill
    assert "d.cut_path_effective" in js.split("async function setCutPath(")[1].split("\n// ")[0]
    assert "d.cut_path_effective" in js.split("function applyAICfg(")[1].split("\n// ")[0]


def test_api_answer_has_cut_path_effective():
    src = (ROOT / "api" / "ai.py").read_text(encoding="utf-8")
    assert '"cut_path_effective": aicut.cut_path_effective()' in src
