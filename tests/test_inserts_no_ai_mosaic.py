# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""ИИ не включает мозаику на вставках (решение владельца 28.10).

Мозаику ставит человек — ручной галкой в интерфейсе. Модель раньше сама отмечала
небезопасные вставки (`mosaic=true`). Теперь: в схеме ответа поля `mosaic` нет, в промпте
о нём не говорится, а `cmd_inserts` сбрасывает `mosaic` в False у каждой вставки ответа —
даже если модель вернула его по старой памяти или вне схемы.

Запуск:  python -m pytest tests/test_inserts_no_ai_mosaic.py -q
"""
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

WORDS = [(k, f"слово{k}", float(k), k + 0.5) for k in range(20)]
ANSWER = {"analysis": "ок",
          "inserts": [
              {"phrase": "слово8 слово9", "type": "photo", "start_sec": 8.0,
               "duration_sec": 2.5, "prompt": "упаковка таблеток", "query": "pills",
               "mosaic": True},
              {"phrase": "слово12 слово13", "type": "video", "start_sec": 12.0,
               "duration_sec": 2.0, "prompt": "врач в халате", "query": "doctor in coat walks",
               "mosaic": True},
          ]}


@pytest.fixture
def stub(monkeypatch):
    from core.aicut import commands

    calls = []
    monkeypatch.setattr(commands, "_words_from_xml", lambda p: list(WORDS))

    def fake_ask(*args, **kwargs):
        calls.append(args)
        return json.loads(json.dumps(ANSWER))

    monkeypatch.setattr(commands, "_ask_json", fake_ask)
    return calls


def test_вставка_от_модели_выходит_без_мозаики(tmp_path, stub):
    """Модель вернула mosaic=true — на выходе каждая вставка с mosaic=False (и в сайдкаре)."""
    from core.aicut import commands

    res = commands.cmd_inserts(str(tmp_path / "clip.xml"), emit=lambda *a, **k: None)

    assert res["inserts"], "вставки не пришли"
    assert all(it["mosaic"] is False for it in res["inserts"]), res["inserts"]
    saved = json.loads((tmp_path / "clip.inserts.json").read_text(encoding="utf-8"))
    assert all(it["mosaic"] is False for it in saved["inserts"]), "сайдкар с мозаикой"


def test_схема_ответа_без_mosaic(stub):
    """Поля mosaic нет ни в свойствах, ни в required схемы ответа; в промпте о нём не сказано."""
    from core.aicut import prompts

    schema_json = json.dumps(prompts.INSERTS_SCHEMA, ensure_ascii=False)
    assert "mosaic" not in schema_json, "mosaic осталось в схеме ответа"
    assert "mosaic" not in prompts.INSERTS_SYSTEM, "mosaic осталось в инструкции вставок"


def test_ручная_мозаика_не_в_пути_ии(tmp_path, stub):
    """Сам вызов модели идёт со схемой без mosaic (второй двери через аргумент нет)."""
    from core.aicut import commands

    commands.cmd_inserts(str(tmp_path / "clip.xml"), emit=lambda *a, **k: None)
    assert stub, "_ask_json не вызывался"
    assert "mosaic" not in json.dumps(stub[0][2], ensure_ascii=False)
