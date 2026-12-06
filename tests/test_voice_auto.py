# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Автозвук (core/voice_auto): правило брака, паузы, громкость, цепочка, кеш, сервис, UI.

Модели здесь НЕ настоящие: Silero, Squim и Sidon подменены (`vad`/`squim`/`sidon` в
`process`, `REELSI_MODEL_SERVICE_SUBST_AUTO` для сервиса). Сети нет, весов нет, карты нет.
ffmpeg нужен только там, где он уже есть в проекте; громкость (ebur128) в тестах подменена.

Запуск:  py -3.10 -m pytest tests/test_voice_auto.py -q
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import textwrap
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from core import jobstate, model_service, resources, voice_auto, voicefx  # noqa: E402

SR = 48000


def _noop(*a: Any, **k: Any) -> None:
    return None


def _write(path: Path, y: np.ndarray, sr: int = SR) -> str:
    import soundfile as sf
    sf.write(str(path), np.asarray(y, dtype=np.float32), sr, subtype="PCM_16")
    return str(path)


def _clip(amp: float = 0.1, noise: float = 0.001, seconds: float = 8.0) -> np.ndarray:
    """Речь 0–2 с и 3–5 с (тон), остальное — тихий шум. Длина — `seconds`."""
    rng = np.random.default_rng(1)
    n = int(seconds * SR)
    y = (noise * rng.standard_normal(n)).astype(np.float32)
    t = np.arange(int(2 * SR)) / SR
    tone = (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    y[0:int(2 * SR)] += tone
    y[int(3 * SR):min(n, int(5 * SR))] += tone[:max(0, min(n, int(5 * SR)) - int(3 * SR))]
    return y


class FakeVad:
    def __init__(self, segments=None) -> None:
        self.calls = 0
        self.segments_ = segments if segments is not None else [(0.0, 2.0), (3.0, 5.0)]

    def __call__(self, wav: str) -> list[list[float]]:
        self.calls += 1
        return [[a, b] for a, b in self.segments_]


class FakeSquim:
    def __init__(self, pesq: float) -> None:
        self.pesq = pesq
        self.calls = 0

    def __call__(self, wav: str, windows: list[list[float]]) -> list[float]:
        self.calls += 1
        return [self.pesq for _ in windows]


class FakeSidon:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, wav: str, out: str) -> float:
        self.calls += 1
        import soundfile as sf
        y, sr = sf.read(wav, dtype="float32")
        sf.write(out, y * 0.5, sr, subtype="PCM_16")   # «восстановлено»: отличимо от входа
        return len(y) / float(sr)


@pytest.fixture
def quiet_lufs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Громкость без ffmpeg: значение задаёт тест (по умолчанию −23 LUFS)."""
    state = {"lufs": -23.0, "limit_calls": 0}

    def fake_lufs(path: str) -> float:
        return float(state["lufs"])

    def fake_limit(y: np.ndarray, sr: int, work: str) -> np.ndarray:
        state["limit_calls"] += 1
        return np.clip(y, -0.89, 0.89).astype(np.float32)

    monkeypatch.setattr(voice_auto, "measure_lufs", fake_lufs)
    monkeypatch.setattr(voice_auto, "_limit", fake_limit)
    return state


# --------------------------------------------------------------------------- #
# Правило брака
# --------------------------------------------------------------------------- #
def test_горячая_запись_брак() -> None:
    brak, why = voice_auto.is_brak({"peak": -0.5, "lufs": -15.0, "pesq": 3.9})
    assert brak and why == "горячая запись"


def test_низкий_pesq_брак() -> None:
    brak, why = voice_auto.is_brak({"peak": -8.0, "lufs": -23.0, "pesq": 3.1})
    assert brak and why == "PESQ 3.1"


def test_хороший_звук_не_брак() -> None:
    brak, why = voice_auto.is_brak({"peak": -8.0, "lufs": -23.0, "pesq": 3.7})
    assert not brak and why == ""


def test_пик_без_громкости_не_горячая() -> None:
    # Пик выше −1 дБ, но громкость в норме — лимитер камеры не давил, брака нет.
    brak, _ = voice_auto.is_brak({"peak": -0.5, "lufs": -20.0, "pesq": 3.7})
    assert not brak


# --------------------------------------------------------------------------- #
# Паузы
# --------------------------------------------------------------------------- #
def test_речь_не_глушится() -> None:
    mask = voice_auto.segments_mask([[1.0, 2.0]], SR * 4, SR)
    g = voice_auto.pause_envelope(mask, SR, depth_short=12.0)
    assert float(g[int(1.2 * SR):int(1.8 * SR)].min()) > 0.999


def test_короткая_пауза_на_глубине_короткой() -> None:
    # Пауза 0.7 с: запас 0.2 до и удержание 0.3 после покрывают не всё — центр паузы глушится.
    mask = voice_auto.segments_mask([[0.0, 1.0], [1.7, 3.0]], SR * 4, SR)
    g = voice_auto.pause_envelope(mask, SR, depth_short=12.0)
    centre = int(1.35 * SR)
    assert abs(20 * np.log10(g[centre]) + 12.0) < 0.5


def test_длинная_пауза_на_сорока() -> None:
    mask = voice_auto.segments_mask([[0.0, 1.0], [2.2, 3.0]], SR * 4, SR)
    g = voice_auto.pause_envelope(mask, SR, depth_short=12.0)
    centre = int(1.6 * SR)
    assert abs(20 * np.log10(g[centre]) + 40.0) < 0.5


def test_запас_до_речи_и_после() -> None:
    mask = voice_auto.segments_mask([[1.0, 2.0]], SR * 4, SR)
    g = voice_auto.pause_envelope(mask, SR, depth_short=18.0)
    # за 0.15 с до речи — почти не тронут (запас 0.2 с)
    assert float(g[int(1.0 * SR) - int(0.15 * SR)]) > 0.99
    # через 0.25 с после речи — ещё в удержании
    assert float(g[int(2.0 * SR) + int(0.25 * SR)]) > 0.99


# --------------------------------------------------------------------------- #
# Громкость и лимитер
# --------------------------------------------------------------------------- #
def test_лимитер_не_зовётся_без_пика(tmp_path: Path, quiet_lufs: dict[str, Any]) -> None:
    y = np.full(SR, 0.1, dtype=np.float32)    # пик −20 дБ → после +5 дБ ≈ −15: выше −1 не уходит
    out, gain = voice_auto.loudness(y, SR, -18.0, str(tmp_path))
    assert quiet_lufs["limit_calls"] == 0
    assert gain == pytest.approx(5.0)


def test_лимитер_зовётся_при_пике_выше_минус_один(tmp_path: Path, quiet_lufs: dict[str, Any]) -> None:
    # Громкость −23 → усиление +5 дБ: пик 0.9 → ~1.6, выше −1 дБ, лимитер обязан вызваться
    y = np.full(SR, 0.9, dtype=np.float32)
    voice_auto.loudness(y, SR, -18.0, str(tmp_path))
    assert quiet_lufs["limit_calls"] == 1


# --------------------------------------------------------------------------- #
# Диагноз и куски Sidon
# --------------------------------------------------------------------------- #
def test_куски_sidon_по_паузам_и_ровно_тридцать() -> None:
    segs = [[0.0, 10.0], [12.0, 20.0], [45.0, 50.0]]
    b = voice_auto.sidon_pieces(segs, 60.0)
    # первая граница — середина паузы 10–12 (11 с), не позже 30 с; дальше — пауза 20–45 (32.5 → не
    # позже 30 нет, значит ровно 30 с от 11), затем конец
    assert b[0] == 0.0 and b[1] == pytest.approx(11.0)
    assert b[-1] == 60.0
    assert all(b[i + 1] - b[i] <= voice_auto.SIDON_CHUNK_S + 1e-9 for i in range(len(b) - 1))


def test_без_пауз_куски_ровно_тридцать() -> None:
    b = voice_auto.sidon_pieces([[0.0, 100.0]], 100.0)
    assert b == [0.0, 30.0, 60.0, 90.0, 100.0]


def test_squim_окна_равномерны_и_не_больше_шести() -> None:
    w = voice_auto.squim_windows(600.0)
    assert len(w) == 6 and w[0][0] == 0.0 and w[-1][1] == pytest.approx(600.0)
    assert voice_auto.squim_windows(10.0) == [[0.0, 10.0]]


def test_диагноз_без_маски_в_результате(tmp_path: Path, quiet_lufs: dict[str, Any]) -> None:
    wav = _write(tmp_path / "c.wav", _clip())
    d = voice_auto.diagnose(wav, vad=FakeVad(), squim=FakeSquim(3.6))
    assert "mask" not in d
    assert d["pesq"] == pytest.approx(3.6)
    assert d["segments"] == [[0.0, 2.0], [3.0, 5.0]]


# --------------------------------------------------------------------------- #
# process: брак → Sidon, хороший → не трогаем; длина и кеш
# --------------------------------------------------------------------------- #
def test_process_брак_зовёт_sidon(tmp_path: Path, quiet_lufs: dict[str, Any]) -> None:
    src = _write(tmp_path / "in.wav", _clip(amp=0.95))
    quiet_lufs["lufs"] = -15.0                 # горячая запись
    sidon = FakeSidon()
    out = str(tmp_path / "out.wav")
    res = voice_auto.process(src, out, _noop, vad=FakeVad(), squim=FakeSquim(3.8), sidon=sidon)
    assert res["brak"] is True and res["reason"] == "горячая запись"
    assert sidon.calls == 1
    assert res["log"].startswith("звук: брак (горячая запись) → восстановление")


def test_process_хороший_не_зовёт_sidon(tmp_path: Path, quiet_lufs: dict[str, Any]) -> None:
    src = _write(tmp_path / "in.wav", _clip())
    sidon = FakeSidon()
    out = str(tmp_path / "out.wav")
    res = voice_auto.process(src, out, _noop, vad=FakeVad(), squim=FakeSquim(3.7), sidon=sidon)
    assert res["brak"] is False
    assert sidon.calls == 0
    assert res["log"].startswith("звук: в порядке")


def test_process_результат_той_же_длины(tmp_path: Path, quiet_lufs: dict[str, Any]) -> None:
    import soundfile as sf
    src = _write(tmp_path / "in.wav", _clip())
    out = str(tmp_path / "out.wav")
    voice_auto.process(src, out, _noop, vad=FakeVad(), squim=FakeSquim(3.7), sidon=FakeSidon())
    a, _ = sf.read(src)
    b, sr = sf.read(out)
    assert sr == SR and len(b) == len(a)


def test_process_пауза_при_шуме_выше_порога(tmp_path: Path, quiet_lufs: dict[str, Any]) -> None:
    # Шум −60 дБ + усиление +5 дБ → −55 дБ, это выше −65: паузы приглушаются, лог называет глубину.
    src = _write(tmp_path / "in.wav", _clip(noise=0.001))
    out = str(tmp_path / "out.wav")
    res = voice_auto.process(src, out, _noop, vad=FakeVad(), squim=FakeSquim(3.7), sidon=FakeSidon())
    assert res["pause_db"] is not None and 6.0 <= res["pause_db"] <= 18.0
    assert "паузы −" in res["log"]


def test_clip_кеш_второй_вызов_не_зовёт_сервис(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              quiet_lufs: dict[str, Any]) -> None:
    monkeypatch.setattr(voicefx, "VOICEFX_DIR", str(tmp_path / "vfx"))
    cam = _write(tmp_path / "cam.wav", _clip())

    def fake_extract(src: str, dst: str) -> None:
        Path(dst).write_bytes(Path(src).read_bytes())

    monkeypatch.setattr(voice_auto, "_extract_clip", fake_extract)
    vad, squim = FakeVad(), FakeSquim(3.7)
    first = voice_auto.clip_wav(cam, _noop, vad=vad, squim=squim, sidon=FakeSidon())
    assert vad.calls == 1
    second = voice_auto.clip_wav(cam, _noop, vad=vad, squim=squim, sidon=FakeSidon())
    assert first == second and vad.calls == 1
    assert voice_auto.cached_result(cam)["brak"] is False


# --------------------------------------------------------------------------- #
# Флаг auto в профиле и цепочка voicefx
# --------------------------------------------------------------------------- #
def test_normalize_и_voice_fx_on_с_auto() -> None:
    assert voicefx.normalize_fx({"auto": True})["auto"] is True
    assert voicefx.normalize_fx({"auto": "да"})["auto"] is True       # мусор — включён, как и отсутствие поля
    assert voicefx.normalize_fx({})["auto"] is True                   # профиль без поля — включён у всех
    assert voicefx.normalize_fx({"auto": False})["auto"] is False     # явное решение пользователя сохраняется
    assert voicefx.voice_fx_on({"auto": True}) is True
    assert voicefx.voice_fx_on({}) is True
    assert voicefx.voice_fx_on({"auto": False}) is False


def test_render_при_auto_зовёт_авто_шаг(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _write(tmp_path / "cam.wav", _clip())
    seen: dict[str, Any] = {}
    auto_file = _write(tmp_path / "auto.wav", _clip(amp=0.05))

    def fake_clip(path: str, emit: Any = None, **k: Any) -> str:
        seen["auto"] = path
        return auto_file

    def fake_track(path: str, dn: Any, *a: Any, **k: Any) -> str:
        seen["track"] = path
        return path

    monkeypatch.setattr(voice_auto, "clip_wav", fake_clip)
    monkeypatch.setattr(voicefx, "denoise_track", fake_track)
    out = str(tmp_path / "out.wav")
    voicefx.render(src, {"auto": True}, out, emit=_noop)
    assert seen["auto"] == src and seen["track"] == auto_file


def test_render_без_auto_не_зовёт_авто_шаг(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _write(tmp_path / "cam.wav", _clip())

    def boom(*a: Any, **k: Any) -> str:
        raise AssertionError("авто-шаг не должен зваться")

    monkeypatch.setattr(voice_auto, "clip_wav", boom)
    monkeypatch.setattr(voicefx, "denoise_track", lambda path, dn, *a, **k: path)
    voicefx.render(src, {"auto": False}, str(tmp_path / "out.wav"), emit=_noop)


def test_сбой_авто_шага_даёт_сырой_звук(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _write(tmp_path / "cam.wav", _clip())

    def broken(*a: Any, **k: Any) -> str:
        raise RuntimeError("модель упала")

    monkeypatch.setattr(voice_auto, "clip_wav", broken)
    assert voicefx._auto_source(src, {"auto": True}, _noop) == src


# --------------------------------------------------------------------------- #
# Сервис: команды vad / squim / sidon с подменной моделью
# --------------------------------------------------------------------------- #
_FAKE_AUTO = textwrap.dedent('''\
    """Подмена моделей автозвука для тестов сервиса (не продуктовый модуль).

    У Silero и у сессии Sidon — флаг «занят»: вход при поднятом флаге значит, что один экземпляр
    взят двумя вызовами разом, и это ошибка (в продукте так роняло процесс). Внутри — короткий
    сон, чтобы потоки пересеклись.
    """
    import threading
    import time

    import numpy as np

    _GUARD = threading.Lock()
    LOADS = {"vad": 0}

    class _Busy:
        def __init__(self):
            self._busy = False

        def _take(self):
            with _GUARD:
                if self._busy:
                    raise RuntimeError("один экземпляр в двух вызовах")
                self._busy = True

        def _give(self):
            with _GUARD:
                self._busy = False

    class _Vad(_Busy):
        def segments(self, y16):
            self._take()
            try:
                time.sleep(0.05)
                return [(0.0, 1.0)]
            finally:
                self._give()

    class _Squim:
        def pesq(self, y16):
            return 3.5

    class _SidonSession(_Busy):
        def reset(self):
            pass

        def restore(self, w16):
            self._take()
            try:
                time.sleep(0.05)
                return np.repeat(w16, 3).astype(np.float32)
            finally:
                self._give()

    class _Sidon:
        """Веса без состояния: reset/restore нет — их отдают только через session()."""
        def session(self):
            return _SidonSession()

    def load_model(kind):
        if kind == "vad":
            with _GUARD:
                LOADS["vad"] += 1
            return _Vad()
        return {"squim": _Squim, "sidon": _Sidon}[kind]()
''')


class _Conn:
    def __init__(self, cmd: str, payload: Any) -> None:
        self._msg = (cmd, payload)
        self.sent: list[Any] = []

    def recv(self) -> tuple[str, Any]:
        return self._msg

    def send(self, obj: Any) -> None:
        self.sent.append(obj)

    def close(self) -> None:
        pass


def _setup_auto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "fake_auto.py"
    fake.write_text(_FAKE_AUTO, encoding="utf-8")
    monkeypatch.setenv("REELSI_MODEL_SERVICE_SUBST_AUTO", str(fake))
    monkeypatch.setenv("REELSI_MODEL_SERVICE_DEVICE", "cpu")
    monkeypatch.setattr(model_service, "_service_device", lambda: "cpu")
    model_service.unload_models()


@pytest.fixture
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> model_service._Service:
    _setup_auto(tmp_path, monkeypatch)
    return model_service._Service(port=0, authkey=b"test", slots=1, emit=_noop)


@pytest.fixture
def svc4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> model_service._Service:
    """Четыре вызова разом: `slots=4` — число, которое планировщик не сжимает."""
    _setup_auto(tmp_path, monkeypatch)
    return model_service._Service(port=0, authkey=b"test", slots=4, emit=_noop)


def _call(svc: model_service._Service, cmd: str, payload: Any) -> dict[str, Any]:
    conn = _Conn(cmd, payload)
    svc.handle(conn)
    assert len(conn.sent) == 1
    return conn.sent[0]


def _parallel(svc: model_service._Service, jobs: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    """Все запросы разом, каждый в своём потоке — как у слушателя сервиса."""
    res: list[dict[str, Any]] = [{}] * len(jobs)

    def run(i: int, cmd: str, payload: Any) -> None:
        res[i] = _call(svc, cmd, payload)

    threads = [threading.Thread(target=run, args=(i, c, p)) for i, (c, p) in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "вызовы зависли"
    return res


def _auto_mod() -> Any:
    """Подменный модуль автозвука: тот же объект, что читает сервис (счётчик загрузок)."""
    return model_service._exec_module(os.environ["REELSI_MODEL_SERVICE_SUBST_AUTO"])


def test_сервис_vad_контракт(svc: model_service._Service, tmp_path: Path) -> None:
    wav = _write(tmp_path / "a.wav", _clip())
    resp = _call(svc, "vad", {"wav": wav})
    assert resp["ok"] is True and resp["segments"] == [[0.0, 1.0]]


def test_сервис_squim_контракт(svc: model_service._Service, tmp_path: Path) -> None:
    wav = _write(tmp_path / "a.wav", _clip())
    resp = _call(svc, "squim", {"wav": wav, "windows": [[0.0, 2.0], [3.0, 5.0]]})
    assert resp == {"ok": True, "pesq": [3.5, 3.5]}


def test_сервис_sidon_пишет_выход_48k(svc: model_service._Service, tmp_path: Path) -> None:
    import soundfile as sf
    wav = _write(tmp_path / "a.wav", _clip(seconds=3.0))
    out = str(tmp_path / "o.wav")
    resp = _call(svc, "sidon", {"wav": wav, "out": out})
    n = len(sf.read(wav)[0])
    assert resp["ok"] is True and resp["sec"] == pytest.approx(n / SR, abs=0.01)
    y, sr = sf.read(out)
    assert sr == SR and len(y) == n


def test_сервис_ошибка_модели_даёт_ok_false(svc: model_service._Service, tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(kind: str) -> Any:
        raise RuntimeError("веса не читаются")

    monkeypatch.setattr(model_service, "_load_auto_model", broken)
    model_service.unload_models()
    wav = _write(tmp_path / "a.wav", _clip())
    resp = _call(svc, "vad", {"wav": wav})
    assert resp["ok"] is False and "веса не читаются" in resp["error"]


def test_сервис_vad_четыре_вызова_разом(svc4: model_service._Service, tmp_path: Path) -> None:
    """Четыре Silero разом: у каждого вызова свой экземпляр. Мутация: дверь отдаёт всем один — красный."""
    wavs = [_write(tmp_path / f"v{i}.wav", _clip()) for i in range(4)]
    res = _parallel(svc4, [("vad", {"wav": w}) for w in wavs])
    assert all(r["ok"] is True for r in res), res
    assert all(r["segments"] == [[0.0, 1.0]] for r in res)


def test_сервис_sidon_четыре_вызова_разом(svc4: model_service._Service, tmp_path: Path) -> None:
    """Четыре Sidon разом: каждому — своя сессия и свой VAD. Мутация: отдать веса вместо session() — красный."""
    import soundfile as sf
    wavs = [_write(tmp_path / f"s{i}.wav", _clip(seconds=3.0)) for i in range(4)]
    outs = [str(tmp_path / f"o{i}.wav") for i in range(4)]
    res = _parallel(svc4, [("sidon", {"wav": w, "out": o}) for w, o in zip(wavs, outs)])
    assert all(r["ok"] is True for r in res), res
    for w, o in zip(wavs, outs):
        y, sr = sf.read(o)
        assert sr == SR and len(y) == len(sf.read(w)[0])


def test_пул_vad_подряд_читает_один_экземпляр(svc: model_service._Service, tmp_path: Path) -> None:
    wav = _write(tmp_path / "a.wav", _clip())
    model_service.unload_models()
    before = _auto_mod().LOADS["vad"]
    assert _call(svc, "vad", {"wav": wav})["ok"] is True
    assert _call(svc, "vad", {"wav": wav})["ok"] is True
    assert _auto_mod().LOADS["vad"] - before == 1


def test_пул_vad_разом_два_экземпляра(svc: model_service._Service) -> None:
    """`svc` здесь — ради подмены: без неё дверь читала бы настоящую модель."""
    model_service.unload_models()
    before = _auto_mod().LOADS["vad"]
    with model_service._auto_instance("vad") as a:
        with model_service._auto_instance("vad") as b:
            assert a is not b
    assert _auto_mod().LOADS["vad"] - before == 2


def test_выгрузка_не_возвращает_экземпляр_в_пул(svc: model_service._Service) -> None:
    """Экземпляр, выданный до `unload_models`, после неё в пул не попадает — следующий читается заново."""
    model_service.unload_models()
    before = _auto_mod().LOADS["vad"]
    with model_service._auto_instance("vad") as a:
        model_service.unload_models()
    assert model_service._auto_free["vad"] == []
    with model_service._auto_instance("vad") as b:
        assert b is not a
    assert _auto_mod().LOADS["vad"] - before == 2


def test_сессии_sidon_независимы() -> None:
    """Веса общие, состояние — своё у каждой сессии: `restore` в A не меняет `_cache` B."""
    torch = pytest.importorskip("torch")
    model = voice_auto._SidonModel.__new__(voice_auto._SidonModel)
    model._torch = torch
    model._dev = "cpu"
    # Заглушки энкодера и декодера на тензорах CPU: кадр = отсчёт, декодер — тождество.
    model._pre = lambda x, return_tensors="pt": {"input_features": x.reshape(1, -1, 1)}
    model._fe = lambda feats: {"last_hidden_state": feats}
    model._dec = lambda feat: feat
    assert not hasattr(model, "restore") and not hasattr(model, "reset")
    w_a = np.linspace(0.0, 1.0, 2000, dtype=np.float32)
    w_b = np.linspace(-1.0, 0.5, 2000, dtype=np.float32)
    sa, sb = model.session(), model.session()
    sa.restore(w_a)
    assert sa._cache is not None and sb._cache is None
    got_b = sb.restore(w_b)
    fresh = model.session().restore(w_b)
    assert np.array_equal(got_b, fresh)


def test_предел_sidon_из_профиля_и_перемычки(tmp_path: Path) -> None:
    """Предел счётов Sidon — предел планировщика по потребителю `sidon`: профиль, потолок.

    Константы цены куска больше нет: предел учит профиль машины, потолок (перемычка или
    `slots` сервиса) его сжимает. Мутация: вернуть общий предел слотов вместо профиля — краснеет.
    """
    prof = resources.Profile(str(tmp_path / "profile.json"), "test|cuda")
    prof.stats("sidon").limit = 2
    sched = resources.Scheduler(prof, device="cuda", free_vram=lambda: 10240,
                                free_ram=lambda: None)
    assert sched.effective_limit("sidon") == 2, "предел Sidon — из профиля машины"
    capped = resources.Scheduler(prof, device="cuda", free_vram=lambda: 10240,
                                 free_ram=lambda: None, cap=lambda c: 1)
    assert capped.effective_limit("sidon") == 1, "потолок сжимает предел профиля"


def test_предел_sidon_на_процессоре_по_ядрам(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """На процессоре предел Sidon — не больше половины логических ядер, как у всех."""
    prof = resources.Profile(str(tmp_path / "profile.json"), "test|cpu")
    prof.stats("sidon").limit = 8
    monkeypatch.setattr(resources.os, "cpu_count", lambda: 6)
    sched = resources.Scheduler(prof, device="cpu", free_vram=lambda: None,
                                free_ram=lambda: None)
    assert sched.effective_limit("sidon") == 3


# --------------------------------------------------------------------------- #
# Ход работы (STEP=) и интерфейс
# --------------------------------------------------------------------------- #
def test_step_печатает_служебную_строку(capsys: pytest.CaptureFixture[str]) -> None:
    voice_auto.step(voice_auto.STEP_CHECK)
    assert capsys.readouterr().out == "STEP=voice:check\n"


def test_все_коды_хода_в_белом_списке_очереди() -> None:
    codes = {voice_auto.STEP_CHECK, voice_auto.STEP_RESTORE, voice_auto.STEP_OK,
             voice_auto.STEP_PAUSES, voice_auto.STEP_CHAIN, voice_auto.STEP_DONE,
             voice_auto.STEP_OFF, voice_auto.STEP_ASR, voice_auto.STEP_BUILD}
    assert codes <= jobstate.ITEM_STEPS


def test_done_очищает_step() -> None:
    job: dict[str, Any] = {"results": [], "failed": [], "items": []}
    import threading
    lock = threading.Lock()
    jobstate.items_init(job, lock, ["c1"])
    jobstate.item_set(job, lock, "c1", stage="cut", step="voice:restore")
    assert job["items"][0]["step"] == "voice:restore"
    jobstate.item_done(job, lock, "c1", "/x.xml")
    assert job["items"][0]["step"] == ""


def test_интерфейс_галка_auto_и_словарь_шагов() -> None:
    styles = (ROOT / "static" / "app" / "95-styles.js").read_text(encoding="utf-8")
    assert 'data-vfx="auto"' in styles
    # Автозвук по умолчанию включён: снятая галка пишется явно, стоящая поля не требует.
    assert "...(auto?{}:{auto:false})" in styles and "f.auto!==false" in styles
    assert "f.auto===true" not in styles, "старое правило «авто только при auto:true» осталось"
    progress = (ROOT / "static" / "app" / "55-progress.js").read_text(encoding="utf-8")
    block = progress[progress.index("const PROGSTEP"):]
    block = block[:block.index("};")]
    keys = set(re.findall(r"'([a-z]+(?::[a-z]+)?)'\s*:", block))
    assert keys == set(jobstate.ITEM_STEPS)


def test_en_словарь_знает_подписи_автозвука() -> None:
    en = json.loads((ROOT / "static" / "i18n" / "en.json").read_text(encoding="utf-8"))
    assert en["Улучшать звук (авто)"] == "Improve audio (auto)"
    assert en["голос: восстановление (Sidon)"].startswith("voice:")


# --------------------------------------------------------------------------- #
# Отказ сервиса и пути: абсолютный путь, {ok: False} без запасного пути, обрыв — с запасным
# --------------------------------------------------------------------------- #
def _fake_call(answer: Any, seen: dict[str, Any] | None = None):
    def call(cmd: str, payload: Any = None, timeout: float = 0, ensure: bool = True,
             deadline: Any = None, raise_on_error: bool = True) -> Any:
        if seen is not None:
            seen["cmd"], seen["payload"], seen["raise_on_error"] = cmd, payload, raise_on_error
        if isinstance(answer, BaseException):
            raise answer
        return answer
    return call


def test_относительный_путь_уходит_в_сервис_абсолютным(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(model_service, "call", _fake_call({"ok": True, "segments": [[0.0, 1.0]]}, seen))
    model_service.vad_segments("jag.wav")
    assert seen["payload"]["wav"] == os.path.abspath("jag.wav")
    model_service.sidon_restore("jag.wav", "out.wav")
    assert Path(seen["payload"]["out"]).is_absolute() and Path(seen["payload"]["wav"]).is_absolute()


def test_ok_false_даёт_reelserror_и_локальная_модель_не_грузится(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.umsg import ReelsiError
    monkeypatch.setattr(model_service, "call", _fake_call({"ok": False, "error": "boom"}))

    def must_not_load(kind: str) -> Any:
        raise AssertionError("локальная модель %r не должна грузиться при ответе ok: false" % kind)

    monkeypatch.setattr(voice_auto, "load_model", must_not_load)
    with pytest.raises(ReelsiError) as ei:
        voice_auto._vad_any("a.wav", _noop)
    assert "boom" in str(ei.value)
    with pytest.raises(ReelsiError):
        voice_auto._sidon_any("a.wav", "b.wav", _noop)
    with pytest.raises(ReelsiError):
        voice_auto._squim_any("a.wav", [[0.0, 1.0]], _noop)


def test_обрыв_соединения_даёт_ReelsiError_и_модель_здесь_не_грузится(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Запасного пути нет (30.10): сервис не ответил — задача падает понятной ошибкой.

    Прежний путь грузил Silero/Squim/Sidon в процессе клиента; копия модели рядом с занятой картой
    вешала машину. Мутация: вернуть `load_model(...)` в обработчик любой из трёх обёрток — тест красный.
    """
    from core.umsg import ReelsiError
    wav = _write(tmp_path / "a.wav", _clip())
    monkeypatch.setattr(model_service, "call",
                        _fake_call(model_service.ServiceUnavailable("обрыв соединения")))
    loaded: list[str] = []

    def load(kind: str) -> Any:
        loaded.append(kind)
        raise AssertionError("модель %r грузится в процессе клиента — запасного пути быть не должно" % kind)

    monkeypatch.setattr(voice_auto, "load_model", load)
    with pytest.raises(ReelsiError) as ei:
        voice_auto._vad_any(wav, _noop)
    assert "обрыв соединения" in str(ei.value)
    assert "детектор речи" in str(ei.value)
    with pytest.raises(ReelsiError):
        voice_auto._squim_any(wav, [[0.0, 1.0]], _noop)
    with pytest.raises(ReelsiError):
        voice_auto._sidon_any(wav, str(tmp_path / "out.wav"), _noop)
    assert loaded == []


def test_файлы_состояния_сервиса_не_попадают_в_гит() -> None:
    """authkey сервиса лежит в `job.lock.modelsvc.json` — правило `job.lock*` обязано его ловить."""
    patterns = [ln.strip() for ln in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")]
    for name in ("job.lock", "job.lock.gpu", "job.lock.modelsvc.json"):
        assert any(fnmatch.fnmatch(name, pat) for pat in patterns), name


# --------------------------------------------------------------------------- #
# Брак → шумодав спикера выключается в профиле (один раз), core/voicefx.apply_cut_fx
# --------------------------------------------------------------------------- #
from core import speakers  # noqa: E402


@pytest.fixture
def auto_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Профиль спикера во tmp (боевые speakers/ не трогаем), диагноз и цепочка подменены."""
    sp_dir = tmp_path / "speakers"
    monkeypatch.setattr(speakers, "SPEAKER_DIR", str(sp_dir))
    monkeypatch.setattr(voicefx, "VOICEFX_DIR", str(tmp_path / "vfx"))
    state: dict[str, Any] = {"brak": True, "logs": [], "fx": None, "dir": sp_dir}

    def fake_clip(src: str, emit: Any = None, **k: Any) -> str:
        return src

    def fake_cached(src: str) -> dict[str, Any]:
        return {"brak": state["brak"], "reason": "горячая запись" if state["brak"] else ""}

    def fake_render(src: str, fx: Any, emit: Any = None, **k: Any) -> str:
        state["fx"] = fx
        return src

    def fake_analysis(full: str, dst: str, gain_db: float = 0.0, emit: Any = None) -> str:
        Path(dst).write_bytes(b"x")
        return dst

    def emit(text: str, **k: Any) -> None:
        state["logs"].append(text.format(**k) if k else text)

    monkeypatch.setattr(voice_auto, "clip_wav", fake_clip)
    monkeypatch.setattr(voice_auto, "cached_result", fake_cached)
    monkeypatch.setattr(voicefx, "render_cached", fake_render)
    monkeypatch.setattr(voicefx, "analysis_wav", fake_analysis)
    state["emit"] = emit
    return state


def _save_speaker(denoise: dict[str, Any]) -> str:
    key, _path = speakers.save("Иван", {"label": "Иван", "voice_fx": {
        "auto": True, "denoise": denoise, "vst": []}})
    return key


def _disk(key: str) -> dict[str, Any]:
    return json.loads((Path(speakers.SPEAKER_DIR) / (key + ".json")).read_text(encoding="utf-8"))


def test_брак_и_шумодав_вкл_выключает_шумодав_в_профиле(tmp_path: Path, auto_profile: dict[str, Any]) -> None:
    key = _save_speaker({"on": True, "engine": "deepfilter", "atten_db": 40, "mix": 50})
    wav0 = str(tmp_path / "wav0.wav")
    assert voicefx.apply_cut_fx(wav0, str(tmp_path / "cam.wav"), key, emit=auto_profile["emit"]) is True
    dn = _disk(key)["voice_fx"]["denoise"]
    assert dn["on"] is False and dn["auto_off"] is True
    # Клип резан без шумодава: цепочка получила уже выключенный шумодав.
    assert auto_profile["fx"]["denoise"]["on"] is False
    assert ("голос: шумодав спикера «Иван» выключен — голос восстановлен Sidon "
            "(включить обратно можно в профиле)") in auto_profile["logs"]


def test_включённый_обратно_шумодав_не_трогается(tmp_path: Path, auto_profile: dict[str, Any]) -> None:
    key = _save_speaker({"on": True, "engine": "deepfilter", "atten_db": 40, "mix": 50,
                         "auto_off": True})
    before = (Path(speakers.SPEAKER_DIR) / (key + ".json")).read_bytes()
    voicefx.apply_cut_fx(str(tmp_path / "wav0.wav"), str(tmp_path / "cam.wav"), key,
                         emit=auto_profile["emit"])
    assert (Path(speakers.SPEAKER_DIR) / (key + ".json")).read_bytes() == before
    assert auto_profile["fx"]["denoise"]["on"] is True          # шумодав работает поверх восстановления
    assert not any("выключен" in m for m in auto_profile["logs"])


def test_небрак_шумодав_не_трогается(tmp_path: Path, auto_profile: dict[str, Any]) -> None:
    auto_profile["brak"] = False
    key = _save_speaker({"on": True, "engine": "deepfilter", "atten_db": 40, "mix": 50})
    before = (Path(speakers.SPEAKER_DIR) / (key + ".json")).read_bytes()
    voicefx.apply_cut_fx(str(tmp_path / "wav0.wav"), str(tmp_path / "cam.wav"), key,
                         emit=auto_profile["emit"])
    assert (Path(speakers.SPEAKER_DIR) / (key + ".json")).read_bytes() == before
    assert auto_profile["fx"]["denoise"]["on"] is True


def test_normalize_хранит_auto_off_только_как_bool() -> None:
    assert voicefx.normalize_fx({"denoise": {"auto_off": True}})["denoise"]["auto_off"] is True
    assert "auto_off" not in voicefx.normalize_fx({"denoise": {"auto_off": "да"}})["denoise"]
    assert "auto_off" not in voicefx.normalize_fx({"denoise": {"auto_off": 1}})["denoise"]
    assert "auto_off" not in voicefx.normalize_fx({})["denoise"]
    with pytest.raises(ValueError):
        speakers.save("Иван", {"label": "Иван", "voice_fx": {"denoise": {"auto_off": "да"}}})


def test_save_сохраняет_auto_off_с_диска_и_auto_принимает(auto_profile: dict[str, Any]) -> None:
    # Флаг ставит автозвук; панель пишет профиль без него — флаг должен пережить запись.
    key = _save_speaker({"on": False, "engine": "deepfilter", "atten_db": 40, "mix": 50,
                         "auto_off": True})
    speakers.save(key, {"label": "Иван", "voice_fx": {"auto": True, "denoise": {
        "on": True, "engine": "deepfilter", "atten_db": 40, "mix": 50}, "vst": []}}, file_key=key)
    dn = _disk(key)["voice_fx"]["denoise"]
    assert dn["on"] is True and dn["auto_off"] is True
