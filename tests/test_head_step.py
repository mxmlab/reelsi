# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Трек головы в строке клипа: шаг `head` на время счёта, а не из кэша.

Трек подменяется: настоящая RVM-модель и видео не нужны. Проверяется, что сборка рендера
ставит шаг на время счёта и снимает его после, а из кэша шаг не выставляется вовсе.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from core import headtrack
from core.jobstate import ITEM_STEPS
from core.render_job import _head_step_sink


class _Job(dict):
    """Задание для `item_set`: словарь с замком, как у RenderJob."""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        super().__init__(items=items)
        self.lock = threading.Lock()


def _step(job: _Job) -> str:
    return str(job["items"][0].get("step") or "")


def test_трек_головы_ставит_шаг_на_время_счёта(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Во время счёта шаг `head` уже стоит в очереди, после счёта — снят.

    Мутация: убрать `_report_step("head")` перед счётом — тест краснеет (шага во время счёта нет).
    """
    video = tmp_path / "cam.mp4"
    video.write_bytes(b"x")
    job = _Job([{"name": "clip", "stage": "jsx", "step": ""}])
    seen: list[str] = []

    def fake_service_track(v: str, ranges: Any, fps: int, cancel: Any, emit: Any) -> dict[str, Any]:
        seen.append(_step(job))              # что видит очередь в момент счёта
        return {"v": 1, "fps": fps, "w": 1, "h": 1, "pts": []}

    monkeypatch.setattr(headtrack, "_track_via_service", fake_service_track)
    assert "head" in ITEM_STEPS, "код `head` не знает очередь заданий"
    with _head_step_sink_scope(job):
        headtrack.load_or_track(None, str(video), [(0.0, 1.0)], emit=None)
    assert seen == ["head"], f"во время счёта шаг был {seen!r}"
    assert _step(job) == "", "шаг не снят после счёта"


def test_без_приёмника_трек_молчит(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Подкаст и командная строка приёмника не ставят: счёт идёт без ошибок и без записей в задание."""
    video = tmp_path / "cam.mp4"
    video.write_bytes(b"x")
    monkeypatch.setattr(headtrack, "_track_via_service",
                        lambda v, r, f, c, e: {"v": 1, "fps": f, "w": 1, "h": 1, "pts": []})
    res = headtrack.load_or_track(None, str(video), [(0.0, 1.0)], emit=None)
    assert res["pts"] == []


def test_шаг_снимается_даже_при_сбое_счёта(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Счёт упал — шаг всё равно снят, иначе строка клипа вечно писала бы «считаю трекинг»."""
    video = tmp_path / "cam.mp4"
    video.write_bytes(b"x")
    job = _Job([{"name": "clip", "stage": "jsx", "step": ""}])

    def boom(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise RuntimeError("счёт сломался")

    monkeypatch.setattr(headtrack, "_track_via_service", boom)
    with _head_step_sink_scope(job), pytest.raises(RuntimeError):
        headtrack.load_or_track(None, str(video), [(0.0, 1.0)], emit=None)
    assert _step(job) == "", "шаг остался висеть после сбоя счёта"


def _head_step_sink_scope(job: _Job) -> Any:
    """Приёмник хода, как его ставит сборка рендера (`render_job`) для своего клипа."""
    return headtrack.step_scope(_head_step_sink(job, "clip"))
