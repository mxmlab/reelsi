# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Автозвук: диагноз клипа → восстановление (Sidon) при браке → паузы → громкость.

Зачем. Голос камеры 1 бывает двух видов: хороший (тогда его нужно лишь выровнять по
громкости и не портить) и брак — горячая запись, где лимитер камеры придавил громкие
слоги, или звук, который Squim оценивает ниже 3.2 PESQ. Брак восстанавливает модель
Sidon, а шум в паузах приглушается в обоих случаях. Порядок шагов — тот, что замерен
владельцем на слух (стенд `cutcheck/sound_chain.py`, ветки `pauses` и
`loudness`; правило «брак» — `chain5_bench.py`). Замер: брак на одном клипе PESQ 3.41→3.83
(Auphonic 3.71); хороший звук не тронут; клипы без брака — только громкость.

Шаги, по порядку (строго так):
1. диагноз всего клипа: детектор речи Silero (маска речи), шум в паузах, пик, громкость
   (ebur128), PESQ по Squim (медиана по окнам клипа);
2. брак ⇔ (пик > −1 дБFS и громкость > −17 LUFS) или PESQ < 3.2;
3. брак → Sidon на всём звуке клипа; хороший звук Sidon НЕ трогает (он сдвигает тембр
   на ~3 дБ — на хорошем звуке это порча);
4. паузы — по маске речи ПОСЛЕ шага 3, диагноз пересчитан на результате;
5. громкость к −18 LUFS одним усилением; лимитер — только если пик вышел выше −1 дБFS
   (на чистом звуке alimiter портит его даже без ограничения: PESQ 3.60→3.37).

Все тяжёлые модели (Silero, Squim, Sidon) — ТОЛЬКО через сервис моделей
(`core/model_service`). Сервис недоступен — задача падает ошибкой с причиной: в этом процессе
эти модели не грузятся. Результат кешируется по исходнику (путь, mtime, размер) и
`AUTO_VERSION`: повторная нарезка и печать того же клипа ничего не считают заново.

Ход работы виден в очереди: `step()` печатает служебную строку `STEP=<код>` (см.
`api/jobs.py`, там она в лог не попадает).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Any, Callable

import numpy as np

from core.app_meta import console_emit
from core.fileio import atomic_json_dump, atomic_stream_write
from core.umsg import ReelsiError, umsg

# Версия алгоритма: меняется, когда меняется сам результат обработки. Входит в ключ кеша,
# поэтому старые файлы просто перестают находиться (ничего не удаляя).
AUTO_VERSION = 1

SR = 48000                    # частота дорожки шагов 1–5 (как у звука камеры в проекте)
SR16 = 16000                  # частота Silero, Squim и входа Sidon

TARGET_LUFS = -18.0           # громкость клипа после обработки
HOT_PEAK_DB = -1.0            # горячая запись: пик выше этого...
HOT_LUFS = -17.0              # ...и громкость выше этой (лимитер камеры придавил слоги)
PESQ_BAD = 3.2                # Squim PESQ ниже этого — брак

VAD_THRESHOLD = 0.35          # порог детектора речи Silero
SQUIM_WINDOWS = 6             # окон для PESQ — не больше, не меньше
SQUIM_WIN_S = 20.0            # длина окна PESQ, с
NOISE_FRAME_S = 0.025         # кадр для уровня шума, с

SIDON_CHUNK_S = 30.0          # кусок Sidon: 96 с, как в демо, берут видеопамяти в разы больше
#   замер 26.10: 96 с — 8.5 ГБ сверх весов (на Windows переполнение вешает машину), 60 с —
#   3.4 ГБ, 30 с — 1.1 ГБ, 20 с — 0.7 ГБ; отличие от цельного прогона: 30 с — 1.9 дБ, 20 с — 2.7 дБ.
SIDON_OVERLAP_S = 0.5         # перекрытие соседних кусков с каждой стороны границы, с
SIDON_PAD_S = 1.5             # хвост тишины в конце — как у демо, чтобы модель не обрезала слово

PRE_S = 0.20                  # запас ДО речи, с — приглушение не трогает его
HOLD_S = 0.30                 # удержание ПОСЛЕ речи, с
FADE_S = 0.10                 # края огибающей — косинус, с
LONG_PAUSE_S = 0.8            # пауза длиннее — глушим почти в ноль
LONG_DEPTH_DB = 40.0          # глубина длинной паузы, дБ
PAUSE_OK_DB = -65.0           # шум в паузах ПОСЛЕ громкости не громче этого — паузы не трогаем
PAUSE_DEPTH_MIN_DB = 6.0      # короткие паузы — на clip(шум + 65 + 6, 6, 18) дБ
PAUSE_DEPTH_MAX_DB = 18.0

LIMITER_LEVEL = 10 ** (-1 / 20)                   # порог лимитера: −1 дБFS
LIMITER_AF = "alimiter=limit=0.89:level=false:asc=0:attack=1:release=50"

SIDON_HPF_HZ = 50.0           # срез перед Sidon, как у демо
SIDON_PEAK = 0.9              # нормировка входа Sidon: 0.9 от пика клипа
SIDON_TIMEOUT_S = 4 * 3600    # у счёта целого клипа есть потолок времени

SIDON_REPO = "sarulab-speech/sidon-v0.1"
SIDON_PREPROC = "facebook/w2v-bert-2.0"

# Ход работы для интерфейса: служебная строка на stdout, в лог не идёт. Коды — те же,
# что понимает очередь (`core/jobstate.ITEM_STEPS`); новый код добавлять туда же.
STEP_CHECK = "voice:check"
STEP_RESTORE = "voice:restore"
STEP_OK = "voice:ok"
STEP_PAUSES = "voice:pauses"
STEP_DONE = "voice:done"
STEP_CHAIN = "voice:chain"
STEP_OFF = "voice:off"
STEP_ASR = "asr"              # распознавание клипа (нарезка)
STEP_BUILD = "build"          # сборка XML


def _print_step(code: str) -> None:
    """Печать хода работы по умолчанию: строка для родительского процесса нарезки."""
    print(f"STEP={code}", flush=True)


_step_hook: Callable[[str], None] = _print_step


def set_step_hook(hook: Callable[[str], None] | None) -> Callable[[str], None]:
    """Заменить печать хода работы (сборка в процессе сервера пишет очередь напрямую).

    Возвращает прежнюю функцию — вызывающий вернёт её обратно. None — печать по умолчанию.
    """
    global _step_hook
    prev = _step_hook
    _step_hook = hook if hook is not None else _print_step
    return prev


def step(code: str) -> None:
    """Сообщить ход работы. Сбой печати не должен ронять обработку голоса."""
    try:
        _step_hook(code)
    except Exception:  # noqa: BLE001 — интерфейс хода работы не важнее звука
        pass


# --------------------------------------------------------------------------- #
# Звук: чтение, запись, маска речи, уровни
# --------------------------------------------------------------------------- #
def read_wav(path: str) -> tuple[np.ndarray, int]:
    """WAV → (моно float32, частота). Стерео сводим в моно: шаги работают с одним каналом."""
    import soundfile as sf
    y, sr = sf.read(path, dtype="float32", always_2d=False)
    if y.ndim > 1:
        y = y.mean(axis=1).astype(np.float32)
    return y, int(sr)


def write_wav(path: str, y: np.ndarray, sr: int = SR) -> None:
    """Записать моно WAV PCM16 атомарно (`core.fileio`).

    Нарезка читает этот файл сразу после шага: недописанный WAV был бы тихой тишиной.
    """
    import soundfile as sf
    data = np.clip(np.asarray(y, dtype=np.float32), -1.0, 1.0)

    def _write(f: Any) -> None:
        sf.write(f, data, sr, format="WAV", subtype="PCM_16")
    atomic_stream_write(path, _write)


def read_mono16(wav: str) -> np.ndarray:
    """WAV → моно 16 кГц float32: вход Silero и Squim (их модели ждут 16 кГц)."""
    from scipy.signal import resample_poly
    y, sr = read_wav(wav)
    if sr == SR16:
        return y
    g = math.gcd(SR16, sr)
    return resample_poly(y, SR16 // g, sr // g).astype(np.float32)


def segments_mask(segments: list[list[float]] | list[tuple[float, float]], n: int,
                  sr: int = SR) -> np.ndarray:
    """Маска речи по семплам: True там, где речь. Отрезки — в секундах."""
    mask = np.zeros(int(n), dtype=bool)
    for s, e in segments:
        a = max(0, int(round(float(s) * sr)))
        b = min(int(n), int(round(float(e) * sr)))
        if b > a:
            mask[a:b] = True
    return mask


def _frame_db(y: np.ndarray, sr: int, win: float = NOISE_FRAME_S) -> tuple[np.ndarray, int]:
    """Уровень кадров (дБFS) — одна мера и для шума, и для паузы."""
    f = int(sr * win)
    n = len(y) // f
    if n <= 0:
        return np.zeros(0, dtype=np.float32), f
    frames = y[: n * f].reshape(n, f)
    return 20 * np.log10(np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12)), f


def noise_db(y: np.ndarray, sr: int, mask: np.ndarray) -> float:
    """Шум клипа: медиана уровня кадров ВНЕ речи (дБFS).

    Кадр «вне речи», если речи в нём меньше половины. Пауз мало (меньше 20 кадров) — берём
    10-й перцентиль всех кадров: медиана по горстке кадров врала бы о шуме.
    """
    db, f = _frame_db(y, sr)
    if len(db) == 0:
        return -120.0
    fm = mask[: len(db) * f].reshape(len(db), f).mean(axis=1) > 0.5
    pause = db[~fm]
    if len(pause) > 20:
        return float(np.median(pause))
    return float(np.percentile(db, 10))


def squim_windows(dur: float, n: int = SQUIM_WINDOWS, win: float = SQUIM_WIN_S) -> list[list[float]]:
    """Окна PESQ: до `n` окон по `win` секунд, равномерно по клипу.

    Клип короче окна — оценка по всему клипу: окно больше клипа Squim не получит.
    """
    if dur <= win:
        return [[0.0, float(dur)]]
    k = min(n, max(1, int(dur // win)))
    starts = np.linspace(0.0, dur - win, k)
    return [[float(s), float(s + win)] for s in starts]


# Эталонная ebur128-измерялка: ffmpeg печатает интегральную громкость в конце разбора.
_LUFS_RE = re.compile(r"I:\s+(-?[\d.]+) LUFS")


def measure_lufs(path: str) -> float:
    """Интегральная громкость файла, LUFS (ffmpeg ebur128). Нет данных — −70 (тишина)."""
    r = subprocess.run(["ffmpeg", "-v", "info", "-nostats", "-i", path,
                        "-af", "ebur128", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=3600)
    found = _LUFS_RE.findall(r.stderr or "")
    return float(found[-1]) if found else -70.0


def measure(wav: str, segments: list[list[float]]) -> dict[str, Any]:
    """Уровни клипа: шум в паузах, пик, громкость. Маска речи — из `segments` (секунды)."""
    y, sr = read_wav(wav)
    mask = segments_mask(segments, len(y), sr)
    peak = float(20 * np.log10(np.max(np.abs(y)) + 1e-12)) if len(y) else -120.0
    return {"noise": noise_db(y, sr, mask), "peak": peak, "lufs": measure_lufs(wav),
            "dur": len(y) / float(sr)}


def diagnose(wav: str, *, vad: Callable[[str], list[list[float]]],
             squim: Callable[[str, list[list[float]]], list[float]]) -> dict[str, Any]:
    """Диагноз клипа: уровни, маска речи (как отрезки) и PESQ по окнам.

    Без маски в результате: маска — производное отрезков и едет отдельно (для кеша
    диагноза достаточно отрезков). `vad` и `squim` — дверь к моделям (сервис или
    запасной путь), подменяются в тестах.
    """
    segments = [[float(a), float(b)] for a, b in vad(wav)]
    d = measure(wav, segments)
    windows = squim_windows(d["dur"])
    values = [float(x) for x in squim(wav, windows)]
    d["pesq"] = float(np.median(values)) if values else float("nan")
    d["segments"] = segments
    return d


def is_brak(d: dict[str, Any]) -> tuple[bool, str]:
    """Брак клипа: горячая запись или низкий PESQ. Вернуть (брак?, причина для лога).

    Горячая запись — первая причина: если громкость придавлена лимитером камеры, PESQ тоже
    низок, а лечит это один и тот же Sidon, так что причина в логе одна и та же.
    """
    if float(d["peak"]) > HOT_PEAK_DB and float(d["lufs"]) > HOT_LUFS:
        return True, "горячая запись"
    pesq = float(d.get("pesq", float("nan")))
    if math.isfinite(pesq) and pesq < PESQ_BAD:
        return True, "PESQ %.1f" % pesq
    return False, ""


# --------------------------------------------------------------------------- #
# Паузы: огибающая по маске речи
# --------------------------------------------------------------------------- #
def smooth_mask(mask: np.ndarray, sr: int) -> np.ndarray:
    """Маска речи → огибающая 0..1: речь расширена на PRE_S до и HOLD_S после, края — косинус.

    Запас ДО речи нужен, чтобы первое слово не обрезалось приглушением; удержание ПОСЛЕ —
    чтобы хвост слова не глох. Края сглажены окном FADE_S, без щелчка.
    """
    from scipy.signal import fftconvolve
    out = np.zeros(len(mask), dtype=np.float32)
    pre, hold = int(PRE_S * sr), int(HOLD_S * sr)
    edges = np.flatnonzero(np.diff(np.concatenate([[0], mask.astype(np.int8), [0]])))
    for s, e in zip(edges[::2], edges[1::2]):
        out[max(0, s - pre):min(len(mask), e + hold)] = 1.0
    k = int(FADE_S * sr) | 1
    win = np.hanning(k)
    win = (win / win.sum()).astype(np.float32)
    return np.clip(fftconvolve(out, win, mode="same"), 0.0, 1.0).astype(np.float32)


def pause_envelope(mask: np.ndarray, sr: int, depth_short: float,
                   long_pause: float = LONG_PAUSE_S,
                   long_depth: float = LONG_DEPTH_DB) -> np.ndarray:
    """Множители громкости по семплам: паузы приглушены, речь — 1.

    Короткие паузы — на `depth_short` дБ, паузы длиннее `long_pause` — на `long_depth`.
    Глубина сглажена тем же окном, что края: переход между глубинами без щелчка. Защиты
    «громче шума — речь» нет намеренно: она сохраняла вдох перед первым словом.
    """
    from scipy.signal import fftconvolve
    env = smooth_mask(mask, sr)
    depth = np.full(len(mask), float(depth_short), dtype=np.float32)
    edges = np.flatnonzero(np.diff(np.concatenate([[1], mask.astype(np.int8), [1]])))
    for a, b in zip(edges[::2], edges[1::2]):
        if (b - a) / float(sr) > long_pause:
            depth[a:b] = float(long_depth)
    k = int(FADE_S * sr) | 1
    win = np.hanning(k)
    depth = fftconvolve(depth, win / win.sum(), mode="same")
    return (10 ** (-depth * (1.0 - env) / 20.0)).astype(np.float32)


# --------------------------------------------------------------------------- #
# Громкость и лимитер
# --------------------------------------------------------------------------- #
def _limit(y: np.ndarray, sr: int, work: str) -> np.ndarray:
    """Лимитер ffmpeg — только когда пик выше −1 дБFS (см. `loudness`)."""
    a = os.path.join(work, "lim_in.wav")
    b = os.path.join(work, "lim_out.wav")
    write_wav(a, y, sr)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", a, "-af", LIMITER_AF,
                    "-ar", str(sr), b], check=True, timeout=3600)
    z, _ = read_wav(b)
    return z[: len(y)]


def loudness(y: np.ndarray, sr: int, target: float, work: str) -> tuple[np.ndarray, float]:
    """Громкость к `target` LUFS одним усилением. Лимитер — только если пик вышел за −1 дБFS.

    Возвращает (звук, применённое усиление в дБ). Замер владельца: лимитер на чистом звуке
    портит его даже без ограничения, поэтому без пика над порогом его не вызываем.
    """
    tmp = os.path.join(work, "loud.wav")
    write_wav(tmp, y, sr)
    gain = float(target) - measure_lufs(tmp)
    out = (y * 10 ** (gain / 20.0)).astype(np.float32)
    if out.size and float(np.max(np.abs(out))) > LIMITER_LEVEL:
        out = _limit(out, sr, work)
    return out, gain


# --------------------------------------------------------------------------- #
# Модели: протокол и загрузка
# --------------------------------------------------------------------------- #
# Протокол модели (его же реализуют подмены в тестах):
#   vad:   segments(y16) -> [(start_s, end_s), ...]
#   squim: pesq(y16) -> float         (один отрезок клипа, 16 кГц)
#   sidon: session() -> объект с reset() ; restore(w16) -> float32 на 48 кГц, длина = 3 * len(w16)
#          (у самих весов Sidon reset/restore нет: состояние — только у сессии вызова)
def load_model(kind: str) -> Any:
    """Настоящая модель по виду. Вызывает только сервис или запасной путь — не тесты."""
    if kind == "vad":
        return _SileroModel()
    if kind == "squim":
        return _SquimModel()
    if kind == "sidon":
        return _SidonModel()
    raise ValueError("неизвестная модель автозвука: %r" % (kind,))


def _device() -> str:
    """Устройство моделей: та же дверь, что у всех моделей сервиса."""
    from core import device
    return device.pick_device()


class _SileroModel:
    """Детектор речи Silero (torch.hub): маска речи по 16 кГц."""

    def __init__(self) -> None:
        import torch
        model, utils = torch.hub.load("snakers4/silero-vad", "silero_vad",
                                      trust_repo=True, verbose=False)
        self._model = model
        self._get_ts = utils[0]

    def segments(self, y16: np.ndarray) -> list[tuple[float, float]]:
        import torch
        ts = self._get_ts(torch.from_numpy(np.ascontiguousarray(y16, dtype=np.float32)),
                          self._model, sampling_rate=SR16, threshold=VAD_THRESHOLD)
        return [(t["start"] / float(SR16), t["end"] / float(SR16)) for t in ts]


class _SquimModel:
    """Squim (torchaudio) — оценка PESQ без эталона."""

    def __init__(self) -> None:
        import torch
        from torchaudio.pipelines import SQUIM_OBJECTIVE
        self._dev = _device()
        self._model = SQUIM_OBJECTIVE.get_model().to(self._dev).eval()
        self._torch = torch

    def pesq(self, y16: np.ndarray) -> float:
        torch = self._torch
        x = torch.from_numpy(np.ascontiguousarray(y16, dtype=np.float32)).to(self._dev)
        with torch.inference_mode():
            _stoi, pesq, _sisdr = self._model(x.unsqueeze(0))
        return float(pesq.reshape(-1)[0].item())


class _SidonModel:
    """Sidon (sarulab-speech/sidon-v0.1): восстановление речи. Код — по демо авторов.

    Здесь только ВЕСА. Состояние (признак прошлого куска) у каждого вызова своё — сессия
    `session()`: общий объект на два вызова разом смешивал звук клипов (замер 30.10:
    max|d| = 1.38 при амплитуде ≤ 0.9). Поэтому `reset`/`restore` у самого объекта нет:
    отдать его в `sidon_wav` нельзя.
    """

    def __init__(self) -> None:
        import torch
        import transformers
        from huggingface_hub import hf_hub_download
        self._torch = torch
        self._dev = _device()
        fe_path = hf_hub_download(SIDON_REPO, filename="feature_extractor_cuda.pt")
        dec_path = hf_hub_download(SIDON_REPO, filename="decoder_cuda.pt")
        self._pre = transformers.SeamlessM4TFeatureExtractor.from_pretrained(SIDON_PREPROC)
        self._fe = torch.jit.load(fe_path, map_location=self._dev).to(self._dev)
        self._dec = torch.jit.load(dec_path, map_location=self._dev).to(self._dev)

    def session(self) -> "_SidonSession":
        """Сессия одного вызова восстановления: своё состояние, веса общие."""
        return _SidonSession(self)


class _SidonSession:
    """Состояние одного восстановления: признак прошлого куска. Веса — в `_SidonModel`.

    Кеш признака переносится внутри куска; между кусками `reset()` его сбрасывает, потому
    что куски перекрываются (см. `sidon_wav`).
    """

    def __init__(self, model: _SidonModel) -> None:
        self._m = model
        self._cache: Any = None

    def reset(self) -> None:
        self._cache = None

    def restore(self, w16: np.ndarray) -> np.ndarray:
        m = self._m
        torch = m._torch
        with torch.inference_mode():
            x = torch.from_numpy(np.ascontiguousarray(w16, dtype=np.float32))
            inp = m._pre(torch.nn.functional.pad(x, (160, 160)), return_tensors="pt")
            feat = m._fe(inp["input_features"].to(m._dev))["last_hidden_state"]
            if self._cache is not None:
                feat = torch.cat([self._cache, feat], dim=1)
            out = m._dec(feat.transpose(1, 2)).reshape(-1)[:-960]
            self._cache = feat[:, -1:]
        return out.float().cpu().numpy()


# --------------------------------------------------------------------------- #
# Счёт по моделям (одинаков для сервиса и запасного пути)
# --------------------------------------------------------------------------- #
def vad_wav(model: Any, wav: str) -> list[list[float]]:
    """Отрезки речи файла, секунды. Считает модель `vad`."""
    return [[float(a), float(b)] for a, b in model.segments(read_mono16(wav))]


def squim_wav(model: Any, wav: str, windows: list[list[float]]) -> list[float]:
    """PESQ по каждому окну файла. Считает модель `squim`."""
    y16 = read_mono16(wav)
    out: list[float] = []
    for t0, t1 in windows:
        a = int(round(float(t0) * SR16))
        b = min(len(y16), int(round(float(t1) * SR16)))
        out.append(float(model.pesq(y16[a:b])))
    return out


def sidon_pieces(segments: list[list[float]], dur: float,
                 chunk_s: float = SIDON_CHUNK_S) -> list[float]:
    """Границы кусков Sidon, секунды: 0 … dur. Внутренние границы — в паузах.

    Кусок не длиннее `chunk_s`: граница — ПОСЛЕДНЯЯ середина паузы не позже `chunk_s`
    от начала куска (но не ближе секунды к нему); пауз нет — ровно `chunk_s`. Кусок
    короче `chunk_s` идёт последним.
    """
    gaps = [(segments[i][1] + segments[i + 1][0]) / 2.0
            for i in range(len(segments) - 1) if segments[i + 1][0] > segments[i][1]]
    bounds = [0.0]
    s0 = 0.0
    while dur - s0 > chunk_s:
        e0 = s0 + chunk_s
        cands = [g for g in gaps if s0 + 1.0 < g <= e0]
        cut = max(cands) if cands else e0
        bounds.append(cut)
        s0 = cut
    bounds.append(float(dur))
    return bounds


def _fade_in(n: int) -> np.ndarray:
    """Косинусное нарастание из n отсчётов; нарастание и спад в сумме дают 1 (без провала)."""
    j = np.arange(n, dtype=np.float32)
    return (0.5 - 0.5 * np.cos(np.pi * (j + 0.5) / max(1, n))).astype(np.float32)


def sidon_wav(vad_model: Any, sidon_model: Any, wav: str, out: str,
              emit: Callable[..., Any] = console_emit,
              before_piece: Callable[[], None] | None = None) -> float:
    """Восстановление Sidon всего файла в `out` (48 кГц). Возвращает длительность, с.

    Вход — как у демо: 0.9 от пика клипа, срез 50 Гц, 16 кГц. Куски — по паузам речи
    (`sidon_pieces`), соседние перекрываются на `SIDON_OVERLAP_S` с каждой стороны границы
    и склеиваются косинусом на этом перекрытии. `before_piece` зовётся перед каждым куском —
    сервис ждёт там свободной видеопамяти под кусок.
    """
    from scipy.signal import butter, resample_poly, sosfilt
    y, sr = read_wav(wav)
    if sr != SR:
        g = math.gcd(SR, sr)
        y = resample_poly(y, SR // g, sr // g).astype(np.float32)
        sr = SR
    n48 = len(y)
    peak = float(np.max(np.abs(y))) if n48 else 0.0
    if peak <= 0.0:
        write_wav(out, y, SR)
        return n48 / float(SR)
    segments = vad_wav(vad_model, wav)
    w = (SIDON_PEAK * y / peak).astype(np.float32)
    sos = butter(2, SIDON_HPF_HZ, "highpass", fs=SR, output="sos")
    w = sosfilt(sos, w).astype(np.float32)
    w16 = resample_poly(w, 1, 3).astype(np.float32)
    w16 = np.concatenate([w16, np.zeros(int(SIDON_PAD_S * SR16), dtype=np.float32)])
    n16 = len(w16)
    bounds = [int(round(b * SR16)) for b in sidon_pieces(segments, n16 / float(SR16))]
    bounds[-1] = n16
    bounds = [min(max(0, b), n16) for b in bounds]
    ov = int(SIDON_OVERLAP_S * SR16)
    res = np.zeros(n16 * 3, dtype=np.float32)
    pieces = len(bounds) - 1
    emit("голос: Sidon — {n} кус. по ~{s} с", n=pieces, s=int(SIDON_CHUNK_S))
    for i in range(pieces):
        core_a, core_b = bounds[i], bounds[i + 1]
        a = max(0, core_a - ov) if i > 0 else 0
        c = min(n16, core_b + ov) if i < pieces - 1 else n16
        if before_piece is not None:
            before_piece()
        sidon_model.reset()
        got: np.ndarray = np.asarray(sidon_model.restore(w16[a:c]), dtype=np.float32).reshape(-1)
        p48 = (c - a) * 3
        if len(got) < p48:
            got = np.concatenate([got, np.zeros(p48 - len(got), dtype=np.float32)])
        piece = got[:p48].copy()
        weight = np.ones(p48, dtype=np.float32)
        l48 = min(2 * ov * 3, p48 // 2)
        if i > 0 and l48 > 0:
            weight[:l48] *= _fade_in(l48)
        if i < pieces - 1 and l48 > 0:
            weight[p48 - l48:] *= _fade_in(l48)[::-1]
        res[a * 3:a * 3 + p48] += piece * weight
    out_y = res[:n48] if len(res) >= n48 else np.concatenate([res, np.zeros(n48 - len(res), np.float32)])
    write_wav(out, out_y, SR)
    return n48 / float(SR)


# --------------------------------------------------------------------------- #
# Шаги 1–5 клипа
# --------------------------------------------------------------------------- #
def _pause_depth(noise_after: float) -> float:
    """Глубина коротких пауз, дБ: зажата в [6, 18] и привязана к шуму после громкости."""
    return float(np.clip(noise_after + 65.0 + 6.0, PAUSE_DEPTH_MIN_DB, PAUSE_DEPTH_MAX_DB))


def process(src_wav: str, out_wav: str, emit: Callable[..., Any] = console_emit, *,
            vad: Callable[[str], list[list[float]]] | None = None,
            squim: Callable[[str, list[list[float]]], list[float]] | None = None,
            sidon: Callable[[str, str], float] | None = None) -> dict[str, Any]:
    """Шаги 1–6 для одного WAV (48 кГц моно): диагноз → (брак → Sidon) → паузы → громкость.

    Пишет `out_wav` (PCM16 48 кГц той же длины, что вход). Модели — через `vad`, `squim`,
    `sidon`; по умолчанию — сервис моделей, при его отказе — этот процесс. Кеша здесь нет:
    его ведёт `clip_wav`. Возвращает словарь диагноза и решения (он же идёт в json кеша).
    """
    vad = vad or (lambda p: _vad_any(p, emit))
    squim = squim or (lambda p, w: _squim_any(p, w, emit))
    sidon = sidon or (lambda p, o: _sidon_any(p, o, emit))
    work = tempfile.mkdtemp(prefix="_auto_work_", dir=os.path.dirname(os.path.abspath(out_wav)))
    try:
        step(STEP_CHECK)
        d = diagnose(src_wav, vad=vad, squim=squim)
        brak, why = is_brak(d)
        cur = src_wav
        segments = d["segments"]
        if brak:
            step(STEP_RESTORE)
            cur = os.path.join(work, "sidon.wav")
            sidon(src_wav, cur)
            segments = [[float(a), float(b)] for a, b in vad(cur)]
            d = {**d, **measure(cur, segments)}     # диагноз пересчитан на результате
        else:
            step(STEP_OK)
        step(STEP_PAUSES)
        y, sr = read_wav(cur)
        gain = TARGET_LUFS - float(d["lufs"])
        noise_after = float(d["noise"]) + gain
        depth: float | None = None
        if noise_after > PAUSE_OK_DB:
            depth = _pause_depth(noise_after)
            mask = segments_mask(segments, len(y), sr)
            y = (y * pause_envelope(mask, sr, depth)).astype(np.float32)
        y, applied = loudness(y, sr, TARGET_LUFS, work)
        write_wav(out_wav, y, sr)
        step(STEP_DONE)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    head = "звук: брак ({why}) → восстановление" if brak else "звук: в порядке →"
    if brak:
        head = head.format(why=why)
    pauses = ("паузы −%d дБ" % round(depth)) if depth is not None else ""
    tail = "громкость −18 LUFS"
    line = " ".join(p for p in (head, pauses, tail) if p)
    emit(line)
    return {"brak": bool(brak), "reason": why, "pause_db": depth, "gain_db": applied,
            "noise": float(d["noise"]), "peak": float(d["peak"]), "lufs": float(d["lufs"]),
            "pesq": float(d["pesq"]), "log": line, "version": AUTO_VERSION}


# --------------------------------------------------------------------------- #
# Дверь к моделям: только сервис моделей
# --------------------------------------------------------------------------- #
# Запасного пути нет (решение владельца, 30.10): веса грузит только сервис. Сервиса нет — задача
# падает понятной ошибкой, а модель в процессе клиента не грузится: её копия держит видеопамять,
# которую ждёт сервис, и машина вешается. Ответ сервиса `{ok: False}` приходит как `ReelsiError`
# и идёт наверх так же. `load_model` здесь не вызывается — его зовёт сам сервис.
def _no_service(what: str, e: BaseException) -> ReelsiError:
    return ReelsiError(umsg("voice_no_service",
                            "сервис моделей не запустился: {why} — {what} не посчитано",
                            why=str(e), what=what))


def _vad_any(wav: str, emit: Callable[..., Any]) -> list[list[float]]:
    from core import model_service as ms
    wav = os.path.abspath(wav)
    try:
        return [[float(a), float(b)] for a, b in ms.vad_segments(wav)]
    except ms.ServiceUnavailable as e:
        raise _no_service("детектор речи", e) from e


def _squim_any(wav: str, windows: list[list[float]], emit: Callable[..., Any]) -> list[float]:
    from core import model_service as ms
    wav = os.path.abspath(wav)
    try:
        return [float(x) for x in ms.squim_pesq(wav, windows)]
    except ms.ServiceUnavailable as e:
        raise _no_service("оценка качества (PESQ)", e) from e


def _sidon_any(wav: str, out: str, emit: Callable[..., Any]) -> float:
    from core import model_service as ms
    wav, out = os.path.abspath(wav), os.path.abspath(out)
    try:
        return float(ms.sidon_restore(wav, out))
    except ms.ServiceUnavailable as e:
        raise _no_service("восстановление голоса (Sidon)", e) from e


# --------------------------------------------------------------------------- #
# Кеш клипа: исходник камеры → обработанный WAV рядом с кешем голоса
# --------------------------------------------------------------------------- #
_KEY_LOCKS: dict[str, threading.Lock] = {}
_KEY_LOCKS_GUARD = threading.Lock()


def _key_lock(key: str) -> threading.Lock:
    """Замок счёта одного клипа: два заказчика одного клипа ждут друг друга, а не считают дважды."""
    with _KEY_LOCKS_GUARD:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = _KEY_LOCKS[key] = threading.Lock()
        return lock


def _cache_dir() -> str:
    """Папка кеша: рядом с кешем голоса (`voicefx.VOICEFX_DIR`), в подпапке `auto`."""
    from core import voicefx
    return os.path.join(voicefx.VOICEFX_DIR, "auto")


def clip_key(src: str) -> str:
    """Ключ кеша клипа: исходник (путь, mtime, размер) и версия алгоритма."""
    try:
        st = os.stat(src)
        mtime, size = st.st_mtime, st.st_size
    except OSError:
        mtime, size = 0.0, 0
    raw = "|".join([os.path.realpath(src), repr(mtime), str(size), "auto=%d" % AUTO_VERSION])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _extract_clip(src: str, dst: str) -> None:
    """Звук камеры 1 в WAV 48 кГц МОНО: клип целиком, с нуля (таймлайн — от 0)."""
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src, "-vn", "-ac", "1",
           "-ar", str(SR), "-c:a", "pcm_s16le", dst]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=3600)
    if r.returncode != 0 or not os.path.isfile(dst):
        raise RuntimeError("ffmpeg не извлёк звук: %s" % ((r.stderr or "").strip()[-200:] or r.returncode))


def _publish(src: str, dst: str) -> None:
    """Скопировать готовый WAV в кеш атомарно: читатель видит либо старый файл, либо полный новый."""
    def _write(f: Any) -> None:
        with open(src, "rb") as r:
            shutil.copyfileobj(r, f, 1024 * 1024)
    atomic_stream_write(dst, _write)


def clip_wav(src: str, emit: Callable[..., Any] = console_emit, **models: Any) -> str:
    """Обработанный звук ВСЕГО клипа (48 кГц моно) — путь к кешу. Считает один раз.

    `models` — те же двери `vad`/`squim`/`sidon`, что у `process` (тесты подменяют их).
    Кеш: `<папка кеша>/auto/<ключ>.wav` и рядом `.json` с диагнозом и строкой лога.
    """
    key = clip_key(src)
    cdir = _cache_dir()
    out = os.path.join(cdir, key + ".wav")
    meta = os.path.join(cdir, key + ".json")
    if os.path.isfile(out) and os.path.isfile(meta):
        return out
    with _key_lock(key):
        if os.path.isfile(out) and os.path.isfile(meta):
            return out
        os.makedirs(cdir, exist_ok=True)
        work = tempfile.mkdtemp(prefix="_auto_", dir=cdir)
        try:
            raw = os.path.join(work, "raw.wav")
            _extract_clip(src, raw)
            tmp = os.path.join(work, "clip.wav")
            res = process(raw, tmp, emit, **models)
            _publish(tmp, out)
            atomic_json_dump(meta, {"src": os.path.realpath(src), **res})
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return out


def cached_wav(src: str) -> str | None:
    """Путь к ГОТОВОМУ автозвуку клипа из кеша, без счёта; None — его ещё нет.

    Условие то же, что в начале `clip_wav`: есть и WAV, и `.json` (WAV без меты — недописанный
    кеш, его не отдаём). Нужен превью и живому хосту, чтобы взять звук после автозвука,
    не запуская сам автошаг.
    """
    key = clip_key(src)
    cdir = _cache_dir()
    out = os.path.join(cdir, key + ".wav")
    meta = os.path.join(cdir, key + ".json")
    if os.path.isfile(out) and os.path.isfile(meta):
        return out
    return None


def cached_result(src: str) -> dict[str, Any] | None:
    """Решение по клипу из кеша (без счёта); None — клип ещё не обработан."""
    meta = os.path.join(_cache_dir(), clip_key(src) + ".json")
    try:
        with open(meta, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Прогрев: модели скачиваются в кеш заранее, а в память/видеопамять НЕ грузятся.
# Зачем: без этого первый брак в нарезке качал бы ~2 ГБ посреди работы, и клип
# молча ждал сеть. Ошибка сети никого не роняет — модель докачается при первом браке.
# --------------------------------------------------------------------------- #
def _hub_dir() -> str:
    import torch
    return str(torch.hub.get_dir())


def _silero_cached() -> bool:
    import glob
    return bool(glob.glob(os.path.join(_hub_dir(), "snakers4_silero-vad*")))


def _squim_path() -> str:
    """Файл весов Squim в кеше torchaudio — та же дверь, что у get_model(), без модели."""
    from torchaudio.pipelines import SQUIM_OBJECTIVE
    return os.path.join(_hub_dir(), "torchaudio", "models", SQUIM_OBJECTIVE._path)


def _fetch_silero() -> None:
    """Репозиторий Silero — в кеш torch.hub. Модель крошечная (~2 МБ): грузим на CPU и сразу отпускаем."""
    if _silero_cached():
        return
    import torch
    model, _utils = torch.hub.load("snakers4/silero-vad", "silero_vad",
                                   trust_repo=True, verbose=False)
    del model


def _fetch_squim() -> None:
    """Веса Squim — `_download_asset` торчаудио: скачивает только при отсутствии файла."""
    if os.path.isfile(_squim_path()):
        return
    from torchaudio.pipelines import SQUIM_OBJECTIVE
    from torchaudio.utils import _download_asset
    _download_asset(f"models/{SQUIM_OBJECTIVE._path}")


def _hf_get(repo: str, filename: str) -> None:
    """Файл из Hugging Face: есть в кеше — ничего не качаем (без обращения к сети)."""
    from huggingface_hub import hf_hub_download
    try:
        hf_hub_download(repo, filename=filename, local_files_only=True)
    except (OSError, ValueError):
        hf_hub_download(repo, filename=filename)


def _fetch_sidon() -> None:
    """Sidon: два веса и конфиг препроцессора. Веса самой модели НЕ грузим — только файлы."""
    _hf_get(SIDON_REPO, "feature_extractor_cuda.pt")
    _hf_get(SIDON_REPO, "decoder_cuda.pt")
    from transformers import SeamlessM4TFeatureExtractor
    try:
        SeamlessM4TFeatureExtractor.from_pretrained(SIDON_PREPROC, local_files_only=True)
    except (OSError, ValueError):
        SeamlessM4TFeatureExtractor.from_pretrained(SIDON_PREPROC)


PREFETCH_PARTS: tuple[tuple[str, Callable[[], None]], ...] = (
    ("silero", _fetch_silero),
    ("squim", _fetch_squim),
    ("sidon", _fetch_sidon),
)


def prefetch(emit: Callable[..., Any] = console_emit,
             parts: tuple[tuple[str, Callable[[], None]], ...] | None = None) -> dict[str, str]:
    """Скачать недостающее в кеш. Возвращает {модель: 'ok' | 'err: текст'}.

    Не бросает: сбой одной модели не мешает остальным, текст ошибки уходит в лог и в ответ.
    `parts` — подмена для тестов; по умолчанию — три настоящих загрузчика.
    """
    out: dict[str, str] = {}
    for name, fetch in (parts if parts is not None else PREFETCH_PARTS):
        try:
            fetch()
            out[name] = "ok"
        except Exception as e:  # noqa: BLE001 — прогрев не должен ронять ни старт, ни установку
            out[name] = "err: %s" % (e,)
            emit("модели автозвука: {name} не скачалась ({err})", name=name, err=e)
    return out


def cached_status() -> dict[str, bool]:
    """Что уже лежит в кеше — без скачивания и без загрузки моделей (для doctor и старта)."""
    from huggingface_hub import try_to_load_from_cache
    status = {"silero": _silero_cached(), "squim": os.path.isfile(_squim_path())}
    names = ("feature_extractor_cuda.pt", "decoder_cuda.pt")
    status["sidon"] = all(isinstance(try_to_load_from_cache(SIDON_REPO, n), str) for n in names) \
        and isinstance(try_to_load_from_cache(SIDON_PREPROC, "preprocessor_config.json"), str)
    return status


def _cli(argv: list[str] | None = None) -> int:
    """`python -m core.voice_auto --prefetch`: код 0 — всё в кеше, 1 — что-то не скачалось."""
    import argparse

    ap = argparse.ArgumentParser(prog="python -m core.voice_auto",
                                 description="Модели автозвука: прогрев кеша.")
    ap.add_argument("--prefetch", action="store_true",
                    help="скачать недостающие модели (Silero, Squim, Sidon) в кеш")
    args = ap.parse_args(argv)
    if not args.prefetch:
        ap.print_help()
        return 0
    print("Скачиваю модели автозвука (~2 ГБ)…", flush=True)
    res = prefetch(console_emit)
    bad = [k for k, v in res.items() if v != "ok"]
    if bad:
        print("модели автозвука: не скачались (%s) — докачаются при первом браке" % ", ".join(bad),
              flush=True)
        return 1
    print("модели автозвука: готовы", flush=True)
    return 0


if __name__ == "__main__":
    import sys
    from core.umsg import ReelsiError, cli_error
    try:
        sys.exit(_cli())
    except ReelsiError as e:
        cli_error(e)
