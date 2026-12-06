# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Метки звука в решении нарезки (замер 25.10: ошибок −21 %).

ПОЧЕМУ этот тест существует: модель решения видит только текст, а дубль владелец
выбирает на слух. Метки ⟨…⟩ к фразам легко сломать тихо: порядок меток, пороги z-оценки,
попадание меток в выравнивание ответа модели, забытый аргумент в пайплайне, выключатель,
который молча не выключает. Поэтому каждое звено проверяем отдельно:

1. `tagged_text` и `strip_tags`: пороги, порядок меток, «меньше трёх значений — без z-меток».
2. `decide_markup`: без `audio_text` запрос прежний; с ним — AUDIO_SYS и метки снимаются
   из ответа до выравнивания.
3. `decide_markup_voted` прокидывает `audio_text` в каждый прогон (и без него не передаёт).
4. `aicut.cut_audio_tags()` по умолчанию True, `set_cut_audio_tags` принимает только bool.
5. `pipeline`: вкл → `audio_text` уходит в голосование; выкл → None; сбой меток → None, нарезка идёт.
6. `phrase_features`: сбой внутри → None и строка лога; нет gigaam → эмоции нет, остальные метки есть.

Настоящие модели и GPU здесь не грузятся: эмоция подменяется, wav — синтетический синус.

Запуск: py -3.10 -m pytest tests/test_cut_audio_tags.py -q -p no:cacheprovider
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

os.environ.setdefault("REELSI_NO_BROWSER", "1")

from core.gigaam_cut import audio_tags  # noqa: E402
from core.gigaam_cut import decide  # noqa: E402
from core import model_service  # noqa: E402
from core.gigaam_cut import pipeline  # noqa: E402
from core.aicut import config as ai_config  # noqa: E402
from core.aicut import config_actions as ai_actions  # noqa: E402
from core.umsg import ReelsiError  # noqa: E402


def _nolog(*a: Any, **k: Any) -> None:
    return None


def _row(seg, emo=None, loud=None, live=None, tempo=None) -> dict[str, Any]:
    return {"seg": list(seg), "emo": emo, "loud": loud, "live": live, "tempo": tempo}


def _words(texts: list[str]) -> list[dict[str, Any]]:
    return [{"w": t, "start": float(i), "end": float(i) + 0.9, "prob": 0.99,
             "space_before": i > 0} for i, t in enumerate(texts)]


# ---------- 1. tagged_text / strip_tags ----------

def test_tagged_text_plain_phrases_have_no_tags():
    words = _words(["раз", "два", "три"])
    rows = [_row([0]), _row([1]), _row([2])]
    assert audio_tags.tagged_text(words, rows) == "раз\nдва\nтри"


def test_tagged_text_emotion_threshold_is_inclusive():
    words = _words(["а", "б"])
    rows = [_row([0], emo=0.5), _row([1], emo=0.49)]
    assert audio_tags.tagged_text(words, rows) == "а ⟨эмоционально⟩\nб"


def test_tagged_text_tag_order_and_directions():
    """Четыре z-метки в порядке стенда: эмоция, громкость, тон, темп. Выбросы — в последней фразе."""
    words = _words(["спокойно", "тут", "там", "громко"])
    rows = [
        _row([0], emo=0.0, loud=0.0, live=0.0, tempo=0.0),
        _row([1], emo=0.0, loud=0.0, live=0.0, tempo=0.0),
        _row([2], emo=0.0, loud=0.0, live=0.0, tempo=0.0),
        _row([3], emo=0.9, loud=100.0, live=100.0, tempo=100.0),
    ]
    out = audio_tags.tagged_text(words, rows).split("\n")
    assert out[:3] == ["спокойно", "тут", "там"]
    assert out[3] == "громко ⟨эмоционально, громко, живая интонация, быстро⟩"


def test_tagged_text_quiet_and_monotone_and_slow():
    words = _words(["а", "б", "в", "г"])
    rows = [
        _row([0], loud=-100.0, live=-100.0, tempo=-100.0),
        _row([1], loud=0.0, live=0.0, tempo=0.0),
        _row([2], loud=0.0, live=0.0, tempo=0.0),
        _row([3], loud=0.0, live=0.0, tempo=0.0),
    ]
    out = audio_tags.tagged_text(words, rows).split("\n")
    assert out[0] == "а ⟨тихо, монотонно, медленно⟩"
    assert out[1:] == ["б", "в", "г"]


def test_tagged_text_needs_three_values_for_z_tags():
    """Меньше трёх значений по клипу — медиана и std ничего не значат: z-меток нет вовсе."""
    words = _words(["а", "б"])
    rows = [_row([0], loud=0.0, live=0.0, tempo=0.0), _row([1], loud=100.0, live=100.0, tempo=100.0)]
    assert audio_tags.tagged_text(words, rows) == "а\nб"


def test_tagged_text_multi_word_phrase_joins_words():
    words = _words(["раз", "два", "три", "четыре"])
    rows = [_row([0, 1, 2], emo=0.6), _row([3])]
    assert audio_tags.tagged_text(words, rows) == "раз два три ⟨эмоционально⟩\nчетыре"


def test_strip_tags_removes_every_tag_group():
    text = "раз ⟨тихо⟩ [два] три ⟨громко, быстро⟩ четыре"
    assert " ".join(audio_tags.strip_tags(text).split()) == "раз [два] три четыре"
    assert "⟨" not in audio_tags.strip_tags(text)


def test_phrases_split_on_pause_threshold():
    words = [{"w": "а", "start": 0.0, "end": 0.5}, {"w": "б", "start": 0.7, "end": 1.0},
             {"w": "в", "start": 1.4, "end": 1.6}]
    # пауза 0.2 с — та же фраза; 0.4 с — новая
    assert audio_tags.phrases(words) == [[0, 1], [2]]
    assert audio_tags.phrases([]) == []


# ---------- 2. decide_markup с меткой и без ----------

@pytest.fixture
def fake_ask(monkeypatch):
    """Подменяет вызов модели: запоминает system/user и отдаёт заранее заданный текст."""
    calls: list[dict[str, Any]] = []
    reply = {"text": ""}

    def fake(system, user, schema, **kw):
        calls.append({"system": system, "user": user})
        return {"text": reply["text"], "notes": ""}

    monkeypatch.setattr(decide.aicut, "_ask_json", fake)
    monkeypatch.setattr(decide, "_decide_reasoning", lambda: "off")
    monkeypatch.setattr(decide.aicut, "step_profile", lambda step: None)
    return calls, reply


def test_decide_without_audio_text_request_unchanged(fake_ask):
    calls, reply = fake_ask
    reply["text"] = "раз [два] три четыре пять"
    words = _words(["раз", "два", "три", "четыре", "пять"])
    _kept, drop, _n, _cl = decide.decide_markup(words, "", emit=_nolog)
    assert drop == {1}
    assert decide.AUDIO_SYS not in calls[0]["system"]
    assert calls[0]["system"] == decide._sys(decide.DECIDE_MARKUP_SYS)
    assert calls[0]["user"] == ("ПОЛНАЯ расшифровка ролика:\nраз два три четыре пять\n\n"
                                "Верни этот же текст целиком, заключив в [ ] всё, что выкинуть.")


def test_decide_with_audio_text_uses_tags_and_strips_them(fake_ask):
    calls, reply = fake_ask
    # модель вернула метки звука внутри ответа: слова «тихо» не должны лечь в выравнивание
    reply["text"] = "раз [два] ⟨тихо⟩ три ⟨громко⟩ четыре пять"
    words = _words(["раз", "два", "три", "четыре", "пять"])
    audio = "раз\nдва ⟨тихо⟩\nтри\nчетыре\nпять"
    _kept, drop, _n, _cl = decide.decide_markup(words, "", emit=_nolog, audio_text=audio)
    assert drop == {1}
    assert calls[0]["system"].endswith(decide.AUDIO_SYS)
    assert calls[0]["system"].startswith(decide._sys(decide.DECIDE_MARKUP_SYS))
    assert calls[0]["user"] == ("ПОЛНАЯ расшифровка ролика:\n" + audio +
                                "\n\nВерни этот же текст целиком, заключив в [ ] всё, что выкинуть.")


def test_decide_strips_tags_before_parse_markup(fake_ask, monkeypatch):
    """Метки ⟨…⟩ из ответа снимаются ДО parse_markup: иначе слово «тихо» внутри метки
    попадает в выравнивание и может сдвинуть флаг выкидывания. Мутация «убрать strip_tags»
    красит этот тест: в parse_markup приходит текст с «⟨»."""
    calls, reply = fake_ask
    reply["text"] = "громко сказал ⟨тихо⟩ [он] тихо ушёл"
    words = _words(["громко", "сказал", "он", "тихо", "ушёл"])
    seen: list[str] = []
    real_parse = decide.parse_markup

    def spy(text):
        seen.append(text)
        return real_parse(text)

    monkeypatch.setattr(decide, "parse_markup", spy)
    _kept, drop, _n, _cl = decide.decide_markup(words, "", emit=_nolog,
                                                audio_text="громко\nсказал ⟨тихо⟩\nон\nтихо\nушёл")
    assert seen, "parse_markup не вызывался"
    assert all("⟨" not in t and "⟩" not in t for t in seen), seen
    assert drop == {2}


def test_decide_markup_voted_passes_audio_text_to_every_run(monkeypatch):
    seen: list[Any] = []

    def fake(words, full_text, model=None, emit=None, silence_bounds=None, audio_text=None):
        seen.append(audio_text)
        return set(), set(), "", []

    monkeypatch.setattr(decide, "decide_markup", fake)
    decide.decide_markup_voted(_words(["а", "б"]), "", votes=3, audio_text="А ⟨тихо⟩")
    assert seen == ["А ⟨тихо⟩"] * 3
    seen.clear()
    decide.decide_markup_voted(_words(["а", "б"]), "", votes=1, audio_text="X")
    assert seen == ["X"]


def test_decide_markup_voted_without_audio_text_passes_no_kwarg(monkeypatch):
    """Без метки звука вызов прежний: аргумента audio_text вовсе нет (старые фейки это терпят)."""
    got: list[bool] = []

    def fake(words, full_text, model=None, emit=None, silence_bounds=None):
        got.append(True)
        return set(), set(), "", []

    monkeypatch.setattr(decide, "decide_markup", fake)
    decide.decide_markup_voted(_words(["а"]), "", votes=2)
    decide.decide_markup_voted(_words(["а"]), "", votes=1)
    assert len(got) == 3


# ---------- 3. настройка cut_audio_tags ----------

@pytest.mark.parametrize("cfg, want", [
    ({}, True),
    ({"cut_audio_tags": True}, True),
    ({"cut_audio_tags": False}, False),
    ({"cut_audio_tags": "no"}, True),
    ({"cut_audio_tags": 0}, True),
    ({"cut_audio_tags": None}, True),
])
def test_cut_audio_tags_default_on_non_bool_is_true(monkeypatch, cfg, want):
    monkeypatch.setattr(ai_config, "load_ai_config", lambda: cfg)
    assert ai_config.cut_audio_tags() is want


def test_cut_audio_tags_survives_broken_config(monkeypatch):
    def boom():
        raise ValueError("битый json")
    monkeypatch.setattr(ai_config, "load_ai_config", boom)
    assert ai_config.cut_audio_tags() is True


def test_set_cut_audio_tags_false_writes_and_true_removes():
    cfg: dict[str, Any] = {}
    ai_actions.set_cut_audio_tags(cfg, {"value": False})
    assert cfg["cut_audio_tags"] is False
    ai_actions.set_cut_audio_tags(cfg, {"value": True})
    assert "cut_audio_tags" not in cfg


@pytest.mark.parametrize("bad", ["false", 0, 1, None, "true"])
def test_set_cut_audio_tags_rejects_non_bool(bad):
    with pytest.raises(ReelsiError):
        ai_actions.set_cut_audio_tags({}, {"value": bad})


def test_set_cut_audio_tags_is_registered():
    assert ai_actions.ACTIONS["set_cut_audio_tags"] is ai_actions.set_cut_audio_tags


# ---------- 4. пайплайн ----------

@pytest.fixture
def pipe_env(monkeypatch):
    """Внешние зависимости пайплайна — заглушки (как в test_cut_votes)."""
    monkeypatch.setattr(pipeline.aicut, "unload_ours", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.aicut, "warn_foreign_models", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.xmlbuild, "build", lambda *a, **k: {"total_s": 10.0, "segments": 1})
    monkeypatch.setattr(pipeline.draftrender, "clean_tmp", lambda *a, **k: None)
    orig_dedupe = pipeline.tune.DEDUPE
    yield
    pipeline.tune.DEDUPE = orig_dedupe


def _run_pipeline(monkeypatch, tmp_path) -> list[Any]:
    words = _words(["слово0", "слово1", "слово2"])
    text = " ".join(w["w"] for w in words)
    monkeypatch.setattr(pipeline, "transcribe_words_whole", lambda *a, **k: (text, words))
    # Голова GigaAM идёт в сервис моделей (запасного пути нет): он отдаёт те же слова.
    monkeypatch.setattr(model_service, "transcribe", lambda wav, head: [dict(w) for w in words])
    monkeypatch.setattr(pipeline, "refine_keep", lambda k, *a, **kw: (k, list(range(len(k)))))
    monkeypatch.setattr(pipeline, "_cut_breaths", lambda k, a, *args, **kw: (k, a, []))
    got: list[Any] = []

    def fake_voted(*args, **kwargs):
        got.append(kwargs.get("audio_text"))
        return set(range(len(args[0]))), set(), "", []

    monkeypatch.setattr(pipeline, "decide_markup_voted", fake_voted)
    stages = {"voice": False, "pauses": "speech", "asr": True, "sense": True, "dedupe": True,
              "refine": True, "breath": False, "draft": False}
    pipeline._run("dummy.wav", ["cam1.mp4"], [0.0], str(tmp_path / "out.xml"), 50.4,
                  stages=stages, emit=_nolog, votes=1)
    return got


def test_pipeline_on_passes_tagged_text(monkeypatch, tmp_path, pipe_env):
    monkeypatch.setattr(pipeline.aicut, "cut_audio_tags", lambda: True)
    rows = [_row([0]), _row([1], emo=0.9), _row([2])]
    monkeypatch.setattr(pipeline.audio_tags, "phrase_features", lambda wav, words, emit: rows)
    got = _run_pipeline(monkeypatch, tmp_path)
    assert got == ["слово0\nслово1 ⟨эмоционально⟩\nслово2"]


def test_pipeline_off_passes_none_and_does_not_listen(monkeypatch, tmp_path, pipe_env):
    monkeypatch.setattr(pipeline.aicut, "cut_audio_tags", lambda: False)

    def must_not_run(*a, **k):
        raise AssertionError("при выключенных метках звук не слушаем")

    monkeypatch.setattr(pipeline.audio_tags, "phrase_features", must_not_run)
    assert _run_pipeline(monkeypatch, tmp_path) == [None]


def test_pipeline_features_none_still_cuts(monkeypatch, tmp_path, pipe_env):
    monkeypatch.setattr(pipeline.aicut, "cut_audio_tags", lambda: True)
    monkeypatch.setattr(pipeline.audio_tags, "phrase_features", lambda wav, words, emit: None)
    assert _run_pipeline(monkeypatch, tmp_path) == [None]


# ---------- 5. phrase_features: сбои и отсутствие модели ----------

def test_phrase_features_exception_inside_gives_none_and_log(monkeypatch):
    def boom(wav, words, emit):
        raise RuntimeError("взрыв внутри")

    monkeypatch.setattr(audio_tags, "_features", boom)
    logs: list[tuple[tuple, dict]] = []
    res = audio_tags.phrase_features("x.wav", _words(["а"]), lambda *a, **k: logs.append((a, k)))
    assert res is None
    # wrap_emit подставляет причину в строку до того, как колбэк её увидит
    assert any(a and str(a[0]).startswith("  метки звука не посчитаны") and "взрыв" in str(a[0])
               for a, _k in logs), logs


def test_phrase_features_missing_wav_gives_none(tmp_path):
    """Отсутствующий wav — не падаем, а None."""
    res = audio_tags.phrase_features(str(tmp_path / "нет.wav"), _words(["а", "б"]), _nolog)
    assert res is None


def test_phrase_features_without_gigaam_keeps_tone_tags(monkeypatch, tmp_path):
    """Нет gigaam: эмоции нет (emo=None), громкость/тон/темп считаются, строка в логе."""
    import importlib
    import importlib.machinery

    import numpy as np
    import soundfile as sf
    from core import emphasis as E

    # test_emphasis_prosody подменяет librosa в sys.modules на весь процесс (тот же xdist-воркер):
    # здесь берём настоящий модуль, иначе метки звука тестируются на заглушке без load().
    # Тон считает НАСТОЯЩИЙ librosa.yin — это и проверяется; в CI librosa не ставят, там тест
    # пропускается с этой причиной. Ищем пакет на диске (PathFinder), а не через sys.modules: там может
    # лежать заглушка соседнего теста без __spec__, и importorskip/find_spec приняли бы её за пакет.
    if importlib.machinery.PathFinder.find_spec("librosa") is None:
        pytest.skip("тон считает настоящий librosa.yin, а librosa не установлен (в CI его нет)")
    monkeypatch.delitem(sys.modules, "librosa", raising=False)
    monkeypatch.setitem(sys.modules, "librosa", importlib.import_module("librosa"))

    sr = 16000
    t = np.arange(int(3.0 * sr)) / sr
    y = (0.3 * np.sin(2 * np.pi * 180.0 * t)).astype("float32")
    wav = tmp_path / "tone.wav"
    sf.write(str(wav), y, sr)

    def no_gigaam():
        raise RuntimeError("пакет gigaam не установлен — головы emo нет")

    monkeypatch.setattr(E, "load_emo_model", no_gigaam)
    words = [{"w": "аа", "start": 0.0, "end": 1.0}, {"w": "ббб", "start": 1.0, "end": 2.0},
             {"w": "вв", "start": 2.5, "end": 2.9}]
    logs: list[tuple] = []
    rows = audio_tags.phrase_features(str(wav), words, lambda *a, **k: logs.append((a, k)))
    assert rows is not None and len(rows) == 2          # фраза «аа ббб» и фраза «вв» (пауза 0.5 с)
    assert all(r["emo"] is None for r in rows)
    assert rows[0]["seg"] == [0, 1] and rows[1]["seg"] == [2]
    assert any(a and str(a[0]).startswith("  эмоция фраз не посчитана") for a, _k in logs), logs


def test_load_emo_отказ_сервиса_пробрасывается(monkeypatch):
    """Сервиса нет → `ReelsiError` наружу: эмоцию не теряем молча, задача падает (решение владельца, 30.10).

    Мутация: убрать `except ReelsiError: raise` в `_load_emo_or_none` — отказ проглотится, тест красный.
    """
    from core import emphasis
    from core.umsg import ReelsiError

    def refused():
        raise ReelsiError("сервис моделей не запустился: тест — эмоция фраз не посчитана")

    monkeypatch.setattr(emphasis, "load_emo_model", refused)
    with pytest.raises(ReelsiError):
        audio_tags._load_emo_or_none(lambda *a, **k: None)
