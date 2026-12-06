# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Тесты гарда покрытия текста моделью (decide_markup в gigaam_cut).

ПОЧЕМУ эти тесты существуют:
1. Если модель вернула пустой ответ, отказ или текст другого ролика,
   align_markup даёт cover < MIN_COVER (0.5). Раньше пустой drop маскировал
   сбой под «резать нечего» и перезаписывал out.xml 100% исходником.
   Теперь decide_markup обязан падать с ReelsiError, защищая готовые файлы.
"""
import json
from pathlib import Path
import pytest
from core.gigaam_cut import decide, pipeline, tune
from core.umsg import ReelsiError

_WORDS_VOCAB = [
    "первый", "второй", "третий", "четвертый", "пятый", "шестой", "седьмой", "восьмой",
    "девятый", "десятый", "одиннадцатый", "двенадцатый", "тринадцатый", "четырнадцатый",
    "пятнадцатый", "шестнадцатый", "семнадцатый", "восемнадцатый", "девятнадцатый",
    "двадцатый",
]


@pytest.fixture(autouse=True)
def _restore_tune_globals():
    """Сохраняет и восстанавливает глобалы tune после каждого теста."""
    saved = {g: getattr(tune, g) for g in tune._CUT_GLOBALS.values()}
    saved["SPEAKER"] = tune.SPEAKER
    saved["_DB_TUNED"] = tune._DB_TUNED
    yield
    for k, v in saved.items():
        setattr(tune, k, v)


@pytest.fixture
def _mock_pipeline_env(monkeypatch):
    """Подменяет внешние вызовы (VRAM, аудио-фильтры, сборку XML)."""
    monkeypatch.setattr(pipeline.aicut, "unload_ours", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.aicut, "warn_foreign_models", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "refine_keep", lambda k, *a, **kw: (k, list(range(len(k)))))
    monkeypatch.setattr(pipeline, "_cut_breaths", lambda k, a, *args, **kw: (k, a, []))
    monkeypatch.setattr(pipeline.model_service, "preload_breath", lambda: None)  # CED — сервис (30.10)
    monkeypatch.setattr(pipeline.draftrender, "clean_tmp", lambda *a, **k: None)
    # Слова подменены на голове GigaAM (`model_service.transcribe`). Без пакета gigaam (в CI его нет)
    # нарезка откатывается на CTC-движок мимо этой подмены и падает «сервис не поднимается». Зелёными
    # тесты были лишь после соседа по воркеру, который через `model_service._install_subst` оставил
    # заглушку gigaam в sys.modules.
    monkeypatch.setattr("core.aicut.config.gigaam_installed", lambda: True)

    def fake_build(cams, keep, offsets, out_path, **kw):
        Path(out_path).write_bytes(b"<xml>new_cut</xml>")
        return {"total_s": sum(e - s for s, e in keep), "segments": len(keep)}

    monkeypatch.setattr(pipeline.xmlbuild, "build", fake_build)


def _make_dummy_words(count=20, dur_per_word=1.0):
    """Генерирует список уникальных слов заданной длительности."""
    words = []
    for i in range(count):
        w = _WORDS_VOCAB[i % len(_WORDS_VOCAB)]
        words.append({
            "w": w,
            "start": float(i * dur_per_word),
            "end": float((i + 1) * dur_per_word),
            "prob": 0.99,
            "space_before": i > 0,
        })
    text = " ".join(w["w"] for w in words)
    return text, words


@pytest.mark.parametrize("bad_response", [
    {},
    {"text": ""},
    {"text": "Извините, не могу помочь"},
    {"text": "совершенно другой текст про космические корабли и дальние планеты галактики"},
])
def test_unrelated_or_empty_model_response_raises_reelsierror(
    monkeypatch, tmp_path, _mock_pipeline_env, bad_response
):
    """Ответ модели не про этот ролик -> ReelsiError, исходный XML цел, сайдкаров нет."""
    text, words = _make_dummy_words(count=20, dur_per_word=1.0)
    monkeypatch.setattr(pipeline.model_service, "transcribe", lambda *a, **k: words)  # слова — сервис (30.10)
    monkeypatch.setattr(pipeline.aicut, "_ask_json", lambda *a, **k: bad_response)

    out_xml = tmp_path / "out.xml"
    out_xml.write_bytes(b"<xml>original_cut</xml>")

    with pytest.raises(ReelsiError) as exc_info:
        pipeline.run(
            "dummy.wav", ["cam1.mp4"], [0.0], str(out_xml), 50.4,
            stages={"voice": False, "draft": False, "sense": True, "dedupe": False},
            emit=lambda *a, **k: None,
        )

    msg = str(exc_info.value)
    assert "ответ модели не про этот ролик" in msg
    assert "ничего не перезаписываю" in msg
    assert "проверь модель и промпт" in msg.lower()
    # Файлы нарезки не должны быть затронуты
    assert out_xml.read_bytes() == b"<xml>original_cut</xml>"
    assert not (tmp_path / "out.project.json").exists()
    assert not (tmp_path / "out.cuts.json").exists()


def test_clean_full_text_without_brackets_succeeds_empty_drop(
    monkeypatch, tmp_path, _mock_pipeline_env
):
    """Весь наш текст без скобок -> нарезка успешна, drop пуст, XML перезаписан."""
    text, words = _make_dummy_words(count=20, dur_per_word=1.0)
    monkeypatch.setattr(pipeline.model_service, "transcribe", lambda *a, **k: words)  # слова — сервис (30.10)
    response = {"text": text, "notes": "резать нечего", "duplicate_groups": []}
    monkeypatch.setattr(pipeline.aicut, "_ask_json", lambda *a, **k: response)

    out_xml = tmp_path / "out.xml"
    out_xml.write_bytes(b"<xml>original_cut</xml>")

    keep, cutlog, draft, info = pipeline.run(
        "dummy.wav", ["cam1.mp4"], [0.0], str(out_xml), 50.4,
        stages={"voice": False, "draft": False, "sense": True, "dedupe": False},
        emit=lambda *a, **k: None,
    )

    assert len(keep) > 0
    assert out_xml.read_bytes() == b"<xml>new_cut</xml>"
    assert (tmp_path / "out.project.json").exists()
    cuts_file = tmp_path / "out.cuts.json"
    assert cuts_file.exists()
    cuts_data = json.loads(cuts_file.read_text(encoding="utf-8"))
    assert len(cuts_data) == 0


def test_text_with_bracketed_fragment_cuts_fragment(
    monkeypatch, tmp_path, _mock_pipeline_env
):
    """Наш текст с фрагментом в скобках -> нарезка успешна, фрагмент вырезан."""
    text, words = _make_dummy_words(count=20, dur_per_word=1.0)
    monkeypatch.setattr(pipeline.model_service, "transcribe", lambda *a, **k: words)  # слова — сервис (30.10)
    # Заключаем слова 2 и 3 ("третий четвертый") в скобки
    marked_words = list(_WORDS_VOCAB[:20])
    marked_words[2] = "[" + marked_words[2]
    marked_words[3] = marked_words[3] + "]"
    marked_text = " ".join(marked_words)

    response = {"text": marked_text, "notes": "вырезан дубль", "duplicate_groups": []}
    monkeypatch.setattr(pipeline.aicut, "_ask_json", lambda *a, **k: response)

    out_xml = tmp_path / "out.xml"
    out_xml.write_bytes(b"<xml>original_cut</xml>")

    keep, cutlog, draft, info = pipeline.run(
        "dummy.wav", ["cam1.mp4"], [0.0], str(out_xml), 50.4,
        stages={"voice": False, "draft": False, "sense": True, "dedupe": False},
        emit=lambda *a, **k: None,
    )

    assert out_xml.read_bytes() == b"<xml>new_cut</xml>"
    cuts_file = tmp_path / "out.cuts.json"
    assert cuts_file.exists()
    cuts_data = json.loads(cuts_file.read_text(encoding="utf-8"))
    assert len(cuts_data) == 1
    assert "третий четвертый" in cuts_data[0]["text"]


def test_min_cover_constant_value():
    """Константа MIN_COVER равна 0.5."""
    assert decide.MIN_COVER == 0.5


def test_min_cover_no_cut_constant_value():
    """Константа MIN_COVER_NO_CUT равна 0.9."""
    assert decide.MIN_COVER_NO_CUT == 0.9


def test_half_transcript_without_brackets_raises_reelsierror(
    monkeypatch, tmp_path, _mock_pipeline_env
):
    """Половина транскрипта без скобок (cover=0.5, drop пуст) -> ReelsiError (порог 0.9)."""
    text, words = _make_dummy_words(count=20, dur_per_word=1.0)
    monkeypatch.setattr(pipeline.model_service, "transcribe", lambda *a, **k: words)  # слова — сервис (30.10)
    # Ровно половина слов ролика без скобок
    half_text = " ".join(w["w"] for w in words[:10])
    response = {"text": half_text, "notes": "обрыв ответа", "duplicate_groups": []}
    monkeypatch.setattr(pipeline.aicut, "_ask_json", lambda *a, **k: response)

    out_xml = tmp_path / "out.xml"
    out_xml.write_bytes(b"<xml>original_cut</xml>")

    with pytest.raises(ReelsiError) as exc_info:
        pipeline.run(
            "dummy.wav", ["cam1.mp4"], [0.0], str(out_xml), 50.4,
            stages={"voice": False, "draft": False, "sense": True, "dedupe": False},
            emit=lambda *a, **k: None,
        )

    msg = str(exc_info.value)
    assert "ответ модели не про этот ролик" in msg
    assert "ничего не перезаписываю" in msg
    assert out_xml.read_bytes() == b"<xml>original_cut</xml>"


def test_ninety_two_percent_transcript_without_brackets_succeeds(
    monkeypatch, tmp_path, _mock_pipeline_env
):
    """92% транскрипта без скобок (cover=0.92 >= 0.9, drop пуст) -> успешно проходит."""
    text, words = _make_dummy_words(count=25, dur_per_word=1.0)
    monkeypatch.setattr(pipeline.model_service, "transcribe", lambda *a, **k: words)  # слова — сервис (30.10)
    # 23 слова из 25 = 92%
    ninety_two_text = " ".join(w["w"] for w in words[:23])
    response = {"text": ninety_two_text, "notes": "почти весь текст", "duplicate_groups": []}
    monkeypatch.setattr(pipeline.aicut, "_ask_json", lambda *a, **k: response)

    out_xml = tmp_path / "out.xml"
    out_xml.write_bytes(b"<xml>original_cut</xml>")

    keep, cutlog, draft, info = pipeline.run(
        "dummy.wav", ["cam1.mp4"], [0.0], str(out_xml), 50.4,
        stages={"voice": False, "draft": False, "sense": True, "dedupe": False},
        emit=lambda *a, **k: None,
    )

    assert len(keep) > 0
    assert out_xml.read_bytes() == b"<xml>new_cut</xml>"
    cuts_file = tmp_path / "out.cuts.json"
    assert cuts_file.exists()
    cuts_data = json.loads(cuts_file.read_text(encoding="utf-8"))
    assert len(cuts_data) == 0


def test_half_transcript_with_brackets_succeeds(
    monkeypatch, tmp_path, _mock_pipeline_env
):
    """Половина транскрипта со скобками (cover=0.5, drop не пуст) -> успешно проходит (порог 0.5)."""
    text, words = _make_dummy_words(count=20, dur_per_word=1.0)
    monkeypatch.setattr(pipeline.model_service, "transcribe", lambda *a, **k: words)  # слова — сервис (30.10)
    # 10 слов из 20 (50%), одно слово в скобках -> drop не пуст
    half_words = [w["w"] for w in words[:10]]
    half_words[2] = "[" + half_words[2] + "]"
    half_text = " ".join(half_words)
    response = {"text": half_text, "notes": "вырезано слово", "duplicate_groups": []}
    monkeypatch.setattr(pipeline.aicut, "_ask_json", lambda *a, **k: response)

    out_xml = tmp_path / "out.xml"
    out_xml.write_bytes(b"<xml>original_cut</xml>")

    keep, cutlog, draft, info = pipeline.run(
        "dummy.wav", ["cam1.mp4"], [0.0], str(out_xml), 50.4,
        stages={"voice": False, "draft": False, "sense": True, "dedupe": False},
        emit=lambda *a, **k: None,
    )

    assert len(keep) > 0
    assert out_xml.read_bytes() == b"<xml>new_cut</xml>"
    cuts_file = tmp_path / "out.cuts.json"
    assert cuts_file.exists()
    cuts_data = json.loads(cuts_file.read_text(encoding="utf-8"))
    assert len(cuts_data) == 1

