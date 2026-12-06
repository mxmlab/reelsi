# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""FireRedVAD: вероятность речи по кадрам 10 мс — признак ступени «Голос» нарезки.

Зачем. Модель решения «оставить / вырезать» (`core/gigaam_cut/voice_keep.py`) берёт
вероятность речи по каждому кадру 10 мс как один из 14 признаков. FireRedVAD (ONNX, CPU,
крошечная модель) — тот же счёт, что был замерен на стенде `speechbench`.

Веса НЕ лежат в репозитории (политика NOTICE: «never bundled»): файлы качаются из GitHub
по закреплённому коммиту и проверяются по sha256. Кеш — `REELSI_FRVAD_DIR` или
`~/.cache/reelsi/fireredvad/<коммит>/`, общий для всех рабочих копий.

Счёт — здесь, в одном месте. Сервис моделей (`core/model_service.py`, обработчик `frvad`)
только зовёт `frame_probs` и держит сессию в памяти; второго пути к счёту нет.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys
import threading
import urllib.request
from typing import Any

import numpy as np

from core.app_meta import console_emit
from core.fileio import atomic_bytes_write
from core.umsg import ReelsiError

# Закреплённый коммит репозитория FireRedTeam/FireRedVAD (Apache-2.0). Меняется только
# вместе с суммами ниже: новые веса — новая версия, сервис обязан прочитать их заново.
COMMIT = "c30ec49e8cc69642b0ee65362eba11b9d11c6e54"
BASE_URL = ("https://raw.githubusercontent.com/FireRedTeam/FireRedVAD/%s"
            "/pretrained_models/onnx_models/" % COMMIT)
# {имя файла: (размер в байтах, sha256)} — проверка при каждом скачивании и при каждом запуске.
FILES = {
    "fireredvad_vad.onnx": (2388488, "a226e68e695548754a9ab5480a55bbcb8522aa69111cb97e4f093ddce63ad5dc"),
    "cmvn.ark": (1311, "c87f6f13edf0f0ec7535ddfc9cc3387d9268cb234b70182d566c5e2edf3ca473"),
}
# Выход FireRed опережает речь на 40 мс: 4 кадра по 10 мс. Стенд vadbench, круг 2:
# корреляция с TEN-VAD максимальна при сдвиге +4 кадра.
SHIFT = 4
SR = 16000
FRAME = 160          # отсчётов на кадр 10 мс при 16 кГц
N_MELS = 80          # размер признака fbank, как у модели и у `cmvn.ark`

# Суммы, посчитанные один раз за процесс: {путь файла: сошлась ли сумма}. Ключ — путь,
# поэтому смена `REELSI_FRVAD_DIR` даёт новую проверку; после скачивания запись сбрасывается.
_SUM_OK: dict[str, bool] = {}
_SUM_LOCK = threading.Lock()
# CMVN читается из `cmvn.ark` один раз на путь: это те же 80+80 чисел на весь процесс.
_CMVN: dict[str, tuple[np.ndarray, np.ndarray]] = {}


def model_dir() -> str:
    """Папка весов: `REELSI_FRVAD_DIR`, иначе общий кеш под закреплённым коммитом."""
    override = os.environ.get("REELSI_FRVAD_DIR", "").strip()
    if override:
        return os.path.abspath(override)
    return os.path.join(os.path.expanduser("~"), ".cache", "reelsi", "fireredvad", COMMIT)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _good(name: str) -> bool:
    """Файл на месте, размер и sha256 сошлись. Сумма — один раз за процесс на путь."""
    path = os.path.join(model_dir(), name)
    size, digest = FILES[name]
    if not os.path.isfile(path) or os.path.getsize(path) != size:
        return False
    with _SUM_LOCK:
        if path not in _SUM_OK:
            _SUM_OK[path] = _sha256(path) == digest
        return _SUM_OK[path]


def cached() -> bool:
    """Оба файла на месте и суммы сошлись. Сети не трогает: только смотрит кеш."""
    return all(_good(name) for name in FILES)


def _download(url: str) -> bytes:
    """Скачать один файл целиком в память (весов 2.4 МБ). Подмена в тестах — без сети."""
    with urllib.request.urlopen(url, timeout=60) as resp:
        return resp.read()


def fetch(emit: Any = console_emit) -> None:
    """Скачать недостающее (или испорченное) в кеш. Сумма не сошлась — ничего не пишем, `ReelsiError`.

    Проверка идёт по байтам ДО записи: битый файл на диск не попадает, поэтому временного
    `*.part` и своей атомарной записи нет — запись за `core.fileio.atomic_bytes_write`.
    """
    folder = model_dir()
    os.makedirs(folder, exist_ok=True)
    for name, (size, digest) in FILES.items():
        if _good(name):
            continue
        path = os.path.join(folder, name)
        emit("FireRedVAD: качаю {name}", name=name)
        try:
            data = _download(BASE_URL + name)
        except Exception as ex:  # noqa: BLE001 — любой сбой сети — понятная ошибка с причиной
            raise ReelsiError("FireRedVAD: %s не скачался (%s)" % (name, ex)) from ex
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise ReelsiError("FireRedVAD: контрольная сумма %s не сошлась, файл не записан" % name)
        atomic_bytes_write(path, data)
        with _SUM_LOCK:
            _SUM_OK.pop(path, None)


def prefetch(emit: Any = console_emit) -> dict[str, str]:
    """Прогреть кеш. Возвращает `{"frvad": "ok" | "err: текст"}`; не бросает — как `voice_auto.prefetch`."""
    try:
        fetch(emit)
        return {"frvad": "ok"}
    except Exception as ex:  # noqa: BLE001 — прогрев не должен ронять ни старт, ни установку
        emit("FireRedVAD не скачался ({err})", err=ex)
        return {"frvad": "err: %s" % (ex,)}


def read_cmvn(path: str) -> tuple[np.ndarray, np.ndarray]:
    """`cmvn.ark` (Kaldi, бинарная матрица double 2 x 81) -> (среднее, 1/σ), по 80 чисел.

    Разбор по байтам, без kaldiio: заголовок `\\0BDM ` + два целых с байтом-размером 4.
    Формула — класс `CMVN` стенда (`fireredvad/core/audio_feat.py`): строка 0 — суммы,
    строка 1 — суммы квадратов, последний столбец строки 0 — число кадров.
    """
    with open(path, "rb") as f:
        data = f.read()
    if not data.startswith(b"\x00BDM "):
        raise ReelsiError("FireRedVAD: %s — не бинарная double-матрица Kaldi" % path)
    pos = 5
    if data[pos:pos + 1] != b"\x04":
        raise ReelsiError("FireRedVAD: %s — неожиданный формат строк" % path)
    rows = struct.unpack_from("<i", data, pos + 1)[0]
    pos += 5
    if data[pos:pos + 1] != b"\x04":
        raise ReelsiError("FireRedVAD: %s — неожиданный формат столбцов" % path)
    cols = struct.unpack_from("<i", data, pos + 1)[0]
    pos += 5
    if rows != 2 or cols != N_MELS + 1:
        raise ReelsiError("FireRedVAD: %s — ожидалась матрица 2 x %d, а не %d x %d"
                          % (path, N_MELS + 1, rows, cols))
    stats = np.frombuffer(data, dtype="<f8", count=rows * cols, offset=pos).reshape(rows, cols)
    count = stats[0, N_MELS]
    if count < 1:
        raise ReelsiError("FireRedVAD: %s — число кадров меньше единицы" % path)
    mean = stats[0, :N_MELS] / count
    variance = stats[1, :N_MELS] / count - mean * mean
    variance = np.maximum(variance, 1e-20)          # пол дисперсии, как в стенде
    inv_std = 1.0 / np.sqrt(variance)
    return mean.astype(np.float64), inv_std.astype(np.float64)


def _cmvn() -> tuple[np.ndarray, np.ndarray]:
    path = os.path.join(model_dir(), "cmvn.ark")
    with _SUM_LOCK:
        got = _CMVN.get(path)
    if got is None:
        got = read_cmvn(path)
        with _SUM_LOCK:
            _CMVN[path] = got
    return got


def fbank(x: Any) -> np.ndarray:
    """Признаки fbank [T, 80] из звука float32 в [-1, 1].

    Отсчёты переводятся в int16 ТАК ЖЕ, как на стенде, и уходят в Kaldi-fbank в шкале int16.
    Параметры подобраны под `KaldifeatFbank` стенда: окно `povey`, preemphasis 0.97,
    snip_edges, без dither, энергия не добавляется. Совпадение проверяет golden-тест.
    """
    import torch
    import torchaudio
    xi = np.clip(np.round(np.asarray(x, dtype=np.float32) * 32768), -32768, 32767).astype(np.int16)
    wav = torch.from_numpy(xi.astype(np.float32)[None])
    feats = torchaudio.compliance.kaldi.fbank(
        wav, num_mel_bins=N_MELS, frame_length=25.0, frame_shift=10.0, dither=0.0,
        sample_frequency=float(SR), window_type="povey")
    return feats.numpy().astype(np.float32)


def load_session() -> Any:
    """Сессия ONNX на процессоре (модель крошечная, карту не занимает). Нет весов — скачивает их."""
    if not cached():
        fetch(console_emit)
    import onnxruntime as ort
    return ort.InferenceSession(os.path.join(model_dir(), "fireredvad_vad.onnx"),
                                providers=["CPUExecutionProvider"])


def probs_raw(session: Any, x: Any) -> np.ndarray:
    """Сырые вероятности речи, по одной на кадр 10 мс, БЕЗ сдвига: длина `len(x) // 160`."""
    n = len(x) // FRAME
    if n == 0:
        return np.zeros(0, dtype=np.float32)
    feats = fbank(x)
    if len(feats) == 0:                        # звук короче одного окна 25 мс: речи в нём нет
        return np.zeros(n, dtype=np.float32)
    mean, inv_std = _cmvn()
    cmvn = (feats.astype(np.float64) - mean) * inv_std
    out = session.run(None, {"feat": cmvn.astype(np.float32)[None]})[0].reshape(-1)[:n]
    p = out.astype(np.float32)
    if len(p) < n:                             # модель отдала меньше кадров — хвост без речи
        p = np.concatenate([p, np.zeros(n - len(p), dtype=np.float32)])
    return p


def _shift(raw: np.ndarray) -> np.ndarray:
    """Сдвиг на `SHIFT` кадров вперёд: кадр i получает вероятность кадра i-SHIFT; начало повторяет первый."""
    if len(raw) == 0:
        return raw
    k = min(SHIFT, len(raw))
    return np.concatenate([np.repeat(raw[:1], k), raw[:len(raw) - k]]).astype(np.float32)


def frame_probs(session: Any, wav_path: str) -> np.ndarray:
    """Вероятность речи по кадрам 10 мс для файла `wav_path` (со сдвигом). Частота — только 16 кГц."""
    import soundfile as sf
    from core import breath
    rate = sf.info(wav_path).samplerate
    if rate != SR:
        raise ReelsiError("FireRedVAD: звук %s Гц, нужно 16000 Гц" % rate)
    raw = probs_raw(session, breath.read_mono(wav_path))
    return _shift(raw)


def _cli(argv: list[str] | None = None) -> int:
    """`python -m core.frvad --prefetch`: код 0 — веса в кеше, 1 — что-то не скачалось."""
    ap = argparse.ArgumentParser(prog="python -m core.frvad",
                                 description="FireRedVAD: прогрев весов в кеш.")
    ap.add_argument("--prefetch", action="store_true",
                    help="скачать веса (2.4 МБ) в кеш и проверить суммы")
    args = ap.parse_args(argv)
    if not args.prefetch:
        ap.print_help()
        return 0
    # Консоль Windows по умолчанию cp1252: строки на русском упали бы на первом же `print`
    # (установщик зовёт этот CLI). Поток без reconfigure — печатаем как есть.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass  # поток без reconfigure (перенаправлен или замещён): печатаем как есть, это не ошибка
    res = prefetch()
    return 0 if all(v == "ok" for v in res.values()) else 1


if __name__ == "__main__":
    from core.umsg import cli_error
    try:
        sys.exit(_cli())
    except ReelsiError as e:
        cli_error(e)
