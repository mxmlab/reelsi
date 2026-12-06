# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""FireRedVAD: вероятность речи по кадрам 10 мс, счёт в `core/frvad.py`.

Golden — против эталона стенда (`tests/fixtures/frvad_synth_ref.npz`, звук синтетический).
Веса качаются из GitHub по закреплённому коммиту; нет сети — тесты, которым нужна сессия,
пропускаются с причиной. Тесты проверки суммы и скачивания сети не трогают: подменяют `_download`.

Сервисная часть (`frvad_probs` == локальному счёту, одна загрузка сессии на двух клиентов)
лежит в `tests/test_model_service.py`, рядом с остальными тестами обработчиков: там фикстура сервиса.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from core import frvad
from core.umsg import ReelsiError

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "frvad_synth_ref.npz"


def _noemit(*args: Any, **kwargs: Any) -> None:
    """Тихий emit для скачивания: тесты не печатают в консоль."""


@pytest.fixture(scope="module")
def session() -> Any:
    """Сессия FireRedVAD на процессоре. Нет сети и весов — пропуск с причиной."""
    pytest.importorskip("onnxruntime")
    pytest.importorskip("torchaudio")
    try:
        return frvad.load_session()
    except ReelsiError as ex:
        pytest.skip("веса FireRedVAD недоступны: %s" % ex)


def test_golden_совпадает_с_эталоном_стенда(session: Any) -> None:
    """Сырые вероятности == эталону стенда: max|Δ| ≤ 0.02, mean|Δ| ≤ 0.002.

    Мутация: `window_type` не `povey` (hanning) или `preemphasis` другой — счёт уплывает
    сильнее порога, тест краснеет.
    """
    ref = np.load(FIXTURE)
    x = ref["x"]
    p_ref = ref["p_raw"]
    p = frvad.probs_raw(session, x.astype(np.float32) / 32768)
    assert p.shape == p_ref.shape, (p.shape, p_ref.shape)
    delta = np.abs(p.astype(np.float64) - p_ref.astype(np.float64))
    assert float(delta.max()) <= 0.02, "max|Δ| = %g" % float(delta.max())
    assert float(delta.mean()) <= 0.002, "mean|Δ| = %g" % float(delta.mean())


def test_сдвиг_на_четыре_кадра(session: Any, tmp_path: Path) -> None:
    """`frame_probs` сдвигает ряд на SHIFT=4 кадра вперёд: p[4:] == raw[:-4], p[:4] == raw[0].

    Мутация: `SHIFT = 0` — ряд не сдвинут, `p[4:] == raw[:-4]` не выполнится, тест красный.
    """
    import soundfile as sf
    from core import breath

    x = np.load(FIXTURE)["x"]
    wav = str(tmp_path / "synth.wav")
    sf.write(wav, x, 16000, subtype="PCM_16")
    p = frvad.frame_probs(session, wav)
    raw = frvad.probs_raw(session, breath.read_mono(wav))
    assert p.shape == raw.shape
    assert np.array_equal(p[4:], raw[:-4])
    assert np.array_equal(p[:4], np.repeat(raw[:1], 4))


def test_read_cmvn_формы_и_знаки(session: Any) -> None:
    """CMVN из `cmvn.ark`: 80 средних и 80 обратных σ, все конечные, обратные σ > 0."""
    mean, inv_std = frvad.read_cmvn(os.path.join(frvad.model_dir(), "cmvn.ark"))
    assert mean.shape == (80,)
    assert inv_std.shape == (80,)
    assert np.all(np.isfinite(mean)) and np.all(np.isfinite(inv_std))
    assert np.all(inv_std > 0)


def test_испорченный_файл_не_проходит_и_чинится(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Файл нужного размера, но с чужим содержимым: `cached()` False; `fetch` кладёт верный файл.

    Скачивание подменено копией настоящих весов из кеша (сети тест не трогает). Настоящих весов
    в кеше нет — пропуск: проверить «верный файл» не с чем.
    """
    real_dir = frvad.model_dir()
    if not frvad.cached():
        pytest.skip("настоящих весов в кеше нет, сверять «верный файл» не с чем")

    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("REELSI_FRVAD_DIR", str(work))
    for name, (size, _digest) in frvad.FILES.items():
        (work / name).write_bytes(b"\x00" * size)          # размер сошёлся, сумма — нет
    assert frvad.cached() is False

    def copy_real(url: str) -> bytes:
        return Path(real_dir, url.rsplit("/", 1)[1]).read_bytes()

    monkeypatch.setattr(frvad, "_download", copy_real)
    frvad.fetch(_noemit)
    assert frvad.cached() is True


def test_неверная_сумма_при_скачивании_даёт_ошибку(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Скачалось не то (нужный размер, чужой sha256): ReelsiError, файла и `.part` не остаётся."""
    work = tmp_path / "bad"
    monkeypatch.setenv("REELSI_FRVAD_DIR", str(work))

    def garbage(url: str) -> bytes:
        size = frvad.FILES[url.rsplit("/", 1)[1]][0]
        return b"\x01" * size

    monkeypatch.setattr(frvad, "_download", garbage)
    with pytest.raises(ReelsiError):
        frvad.fetch(_noemit)
    for name in frvad.FILES:
        assert not (work / name).exists()
        assert not (work / (name + ".part")).exists()


def test_сбой_сети_даёт_ошибку_с_причиной(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сеть недоступна: ReelsiError (не голое исключение сети), `prefetch` не бросает."""
    monkeypatch.setenv("REELSI_FRVAD_DIR", str(tmp_path / "offline"))

    def offline(url: str) -> bytes:
        raise OSError("сети нет (тест)")

    monkeypatch.setattr(frvad, "_download", offline)
    with pytest.raises(ReelsiError):
        frvad.fetch(_noemit)
    res = frvad.prefetch(_noemit)
    assert res["frvad"].startswith("err: ") and "сети нет" in res["frvad"]
