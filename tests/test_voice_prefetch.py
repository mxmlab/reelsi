# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Прогрев моделей автозвука и старт фонового прогрева в сервере.

Сеть, веса и torch не трогаем: загрузчики подменены, кеш — временный файл. Проверяем
логику «что скачивать, что пропустить, что не роняет», а не сами загрузки.

Запуск:  py -3.10 -m pytest tests/test_voice_prefetch.py -q
"""
from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from core import voice_auto  # noqa: E402


def test_prefetch_зовёт_все_три_и_не_роняет_при_сбое() -> None:
    calls: list[str] = []
    msgs: list[str] = []

    def ok(name: str):
        return lambda: calls.append(name)

    def bad() -> None:
        raise OSError("сеть недоступна")

    res = voice_auto.prefetch(
        lambda m, **kw: msgs.append(m.format(**kw)),
        parts=(("silero", ok("silero")), ("squim", bad), ("sidon", ok("sidon"))),
    )
    assert calls == ["silero", "sidon"], "сбой одной модели остановил остальные"
    assert res == {"silero": "ok", "squim": "err: сеть недоступна", "sidon": "ok"}
    assert any("squim" in m and "сеть недоступна" in m for m in msgs), msgs


def test_prefetch_по_умолчанию_три_настоящих_загрузчика() -> None:
    assert [name for name, _ in voice_auto.PREFETCH_PARTS] == ["silero", "squim", "sidon"]


def test_уже_скачанное_не_качается_повторно(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Silero уже в кеше: до torch.hub дело не доходит (он тут не импортируется вовсе).
    monkeypatch.setattr(voice_auto, "_silero_cached", lambda: True)
    monkeypatch.setattr(voice_auto, "_hub_dir", lambda: str(tmp_path))
    # Squim уже в кеше: файл весов есть — `_download_asset` не зовём.
    squim = tmp_path / "squim.pth"
    squim.write_bytes(b"x")
    monkeypatch.setattr(voice_auto, "_squim_path", lambda: str(squim))
    voice_auto._fetch_silero()
    voice_auto._fetch_squim()


def _fake_hf_hub(monkeypatch: pytest.MonkeyPatch, **attrs: Any) -> None:
    """Подменяет пакет huggingface_hub ЦЕЛИКОМ: в CI его нет (он приезжает с transformers,
    которых там не ставят), и `import huggingface_hub` в тесте ронял его на Linux.
    Код импортирует пакет лениво внутри функций — подмена в sys.modules до вызова хватает."""
    fake = types.ModuleType("huggingface_hub")
    for name, value in attrs.items():
        setattr(fake, name, value)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake)


def test_hf_get_проверяет_кеш_без_сети(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    def fake(repo: str, filename: str, local_files_only: bool = False) -> str:
        seen.append(local_files_only)
        return "/cache/" + filename

    _fake_hf_hub(monkeypatch, hf_hub_download=fake)
    voice_auto._hf_get("r", "f.pt")
    assert seen == [True], "файл уже в кеше — качать не должны"


def test_hf_get_качает_только_то_чего_нет(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    def fake(repo: str, filename: str, local_files_only: bool = False) -> str:
        seen.append(local_files_only)
        if local_files_only:
            raise OSError("нет в кеше")
        return "/cache/" + filename

    _fake_hf_hub(monkeypatch, hf_hub_download=fake)
    voice_auto._hf_get("r", "f.pt")
    assert seen == [True, False]


def test_cached_status_ничего_не_качает(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_auto, "_silero_cached", lambda: False)
    monkeypatch.setattr(voice_auto, "_squim_path", lambda: "/нет/такого/файла.pth")

    def fake_cache(repo: str, filename: str) -> Any:
        return "/cache/x" if repo == voice_auto.SIDON_REPO else None

    _fake_hf_hub(monkeypatch, try_to_load_from_cache=fake_cache)
    st = voice_auto.cached_status()
    # Sidon: веса есть, а препроцессора (w2v-bert) нет — целиком не готов
    assert st == {"silero": False, "squim": False, "sidon": False}


def test_webui_прогрев_в_демон_потоке(monkeypatch: pytest.MonkeyPatch) -> None:
    import webui

    monkeypatch.delenv("REELSI_NO_PREFETCH", raising=False)
    ran: list[str] = []
    monkeypatch.setattr(voice_auto, "cached_status",
                        lambda: ran.append("status") or {"silero": True, "squim": True, "sidon": True})
    th = webui.start_voice_prefetch(None)
    assert th is not None and th.daemon is True, "прогрев должен идти в фоне и не держать процесс"
    th.join(10)
    assert not th.is_alive() and ran == ["status"]


def test_webui_докачивает_недостающее_и_говорит_об_ошибке(monkeypatch: pytest.MonkeyPatch) -> None:
    import webui

    monkeypatch.delenv("REELSI_NO_PREFETCH", raising=False)
    lines: list[str] = []
    monkeypatch.setattr(voice_auto, "cached_status",
                        lambda: {"silero": True, "squim": True, "sidon": False})
    monkeypatch.setattr(voice_auto, "prefetch",
                        lambda emit=None, parts=None: {"silero": "ok", "squim": "ok",
                                                       "sidon": "err: сеть недоступна"})
    th = webui.start_voice_prefetch(_FakeLog(lines))
    assert th is not None
    th.join(10)
    text = "\n".join(lines)
    assert "модели автозвука: проверяю…" in text
    assert "модели автозвука: докачиваю sidon (~2 ГБ)…" in text
    assert "не скачались" in text and "сеть недоступна" in text and "первом браке" in text


def test_webui_без_прогрева_при_REELSI_NO_PREFETCH(monkeypatch: pytest.MonkeyPatch) -> None:
    import webui

    monkeypatch.setenv("REELSI_NO_PREFETCH", "1")
    ran: list[str] = []
    monkeypatch.setattr(voice_auto, "cached_status", lambda: ran.append("status") or {})
    assert webui.start_voice_prefetch(None) is None
    assert ran == [], "при REELSI_NO_PREFETCH прогрев не должен даже проверять кеш"


def test_главная_зовёт_прогрев_перед_сервером() -> None:
    src = (ROOT / "webui.py").read_text(encoding="utf-8")
    body = src[src.index("def main()"):]
    assert "start_voice_prefetch(log)" in body
    assert body.index("start_voice_prefetch(log)") < body.index("app.run(")


def test_интерфейс_галка_auto_включена_без_поля() -> None:
    styles = (ROOT / "static" / "app" / "95-styles.js").read_text(encoding="utf-8")
    assert "(f.auto!==false?' checked':'')" in styles
    assert "(f.auto===true?' checked':'')" not in styles


def test_en_словарь_знает_новый_тултип() -> None:
    import json
    en = json.loads((ROOT / "static" / "i18n" / "en.json").read_text(encoding="utf-8"))
    key = [k for k in en if k.startswith("Сначала проверяет звук клипа")]
    assert len(key) == 1 and "On by default for everyone" in en[key[0]]


class _FakeLog:
    def __init__(self, sink: list[str]) -> None:
        self.sink = sink

    def info(self, msg: str) -> None:
        self.sink.append(msg)
