# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Единый список ступеней нарезки, нормализация контракта stages и построение opts.

Единственный источник правды для бэкенда и интерфейса.
Каждая ступень описывает:
  key      - уникальный ключ ступени;
  label    - русское название для UI;
  hint     - текст для «!»-тултипа;
  default  - значение по умолчанию;
  needs    - список зависимостей (ключи ступеней, которые эта ступень включает принудительно);
  branches - ветки, в которых ступень доступна (сейчас одна — 'gigaam');
  replaces - ступени, которые гаснут, когда эта включена (необязательно).
"""
from typing import Any

STAGES: list[dict[str, Any]] = [
    {
        "key": "pauses",
        "label": "Паузы",
        "hint": "Вырезать паузы: по словам (speech) или отключить (off)",
        "default": "speech",
        "needs": [],
        "branches": ["gigaam"],
        "panel": True,
    },
    {
        "key": "asr",
        "label": "Распознавание речи",
        "hint": "Распознавание слов через ASR. Включается автоматически, если этого требуют другие ступени",
        "default": True,
        "needs": [],
        "branches": ["gigaam"],
        "panel": True,
    },
    {
        "key": "sense",
        "label": "Смысл (ИИ)",
        "hint": "ИИ-разметка смысловых кусков и удаление неудачных дублей через LLM",
        "default": True,
        "needs": ["asr"],
        "branches": ["gigaam"],
        "panel": True,
    },
    {
        "key": "dedupe",
        "label": "Правка нарезки кодом",
        "hint": "Код поверх решения ИИ: убирает повторы и оговорки, навязывает правило «оставить последний заход», возвращает вырезанное; нужен слабым моделям, с умной только портит (режет перечисления и ролевую речь)",
        "default": False,
        "needs": ["asr"],
        "branches": ["gigaam"],
        "panel": True,
    },
    {
        "key": "voice",
        "label": "Голос и паузы",
        "hint": "Решает по звуку и словам, где голос, а где паузы, вдохи и хвосты: вырезает лишнее и ставит края кусков. Учится на правках спикера. При включённой ступени «Подгон резов», «Вздохи» и «Края по звуку» не работают",
        "default": True,
        "needs": ["asr"],
        "branches": ["gigaam"],
        "panel": True,
        # Ступени, которые эта ступень заменяет: при её включении они гаснут (см. normalize).
        "replaces": ["refine", "breath", "edges"],
    },
    {
        "key": "refine",
        "label": "Подгон резов",
        "hint": "Точная подгонка точек реза по огибающей звука и границам слов",
        "default": True,
        "needs": [],
        "branches": ["gigaam"],
        "panel": True,
    },
    {
        "key": "breath",
        "label": "Вздохи",
        "hint": "Детекция и вырезание вздохов перед фразами",
        "default": True,
        "needs": ["asr"],
        "branches": ["gigaam"],
        "panel": True,
    },
    {
        "key": "edges",
        "label": "Края по звуку",
        "hint": "Подрезает края кусков и вдохи в паузах по звуку голоса — как режет владелец (выдох после фразы, воздух перед словом)",
        "default": True,
        "needs": [],
        "branches": ["gigaam"],
        "panel": True,
    },
    {
        "key": "draft",
        "label": "Черновик mp4",
        "hint": "Рендер быстрого чернового видео .draft.mp4 для предпросмотра нарезки (включается автоматически вместе с Omni-ревью, отдельной галки в интерфейсе нет)",
        "default": False,
        "needs": [],
        "branches": ["gigaam"],
        "panel": False,
    },
]

DEFAULTS: dict[str, Any] = {
    s["key"]: s["default"] for s in STAGES if s["key"] != "asr"
}


def normalize(raw: dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    """Нормализует словарь ступеней нарезки и возвращает (stages, branch).

    - ветка всегда 'gigaam' (классическая ветка по громкости убрана);
    - asr вычисляется: True, если pauses == 'speech' или включена хоть одна
      ступень с 'asr' в needs;
    - ступени, недоступные в выбранной ветке, гасятся (не присутствуют в словаре);
    - нормализация идемпотентна.
    """
    if raw is None or not isinstance(raw, dict):
        raw = {}

    pauses_val = raw.get("pauses", DEFAULTS["pauses"])
    if pauses_val is False:
        pauses_val = "off"
    elif pauses_val is True:
        pauses_val = "speech"
    elif pauses_val not in ("off", "speech", "loud"):
        pauses_val = "speech"
    # «loud» (пауза по громкости) убрана вместе с классической веткой, но значение лежит
    # в сохранённом состоянии: ui_state.json, localStorage, профили спикеров. Читаем его
    # молча как «speech» — это не ошибка, у людей оно просто сохранено.
    if pauses_val == "loud":
        pauses_val = "speech"

    branch = "gigaam"

    # Собираем разрешённые ступени для текущей ветки
    result: dict[str, Any] = {}
    for stage in STAGES:
        k = stage["key"]
        if branch not in stage["branches"]:
            continue
        if k == "pauses":
            result[k] = pauses_val
        elif k == "asr":
            continue  # вычисляется ниже
        else:
            default_val = stage.get("default", False)
            result[k] = bool(raw.get(k, default_val))

    # Ступень с `replaces` гасит заменяемые: список берём из данных (одно место), а не из кода.
    for stage in STAGES:
        if stage.get("replaces") and result.get(stage["key"]):
            for replaced in stage["replaces"]:
                if replaced in result:
                    result[replaced] = False

    # Вычисление asr: включено, если pauses == 'speech' или любая активная ступень ветки требует asr
    needs_asr = any(
        result.get(s["key"])
        for s in STAGES
        if "asr" in s.get("needs", []) and s["key"] in result
    )
    asr = (pauses_val == "speech") or needs_asr

    # Вставляем asr в порядке STAGES
    ordered_result: dict[str, Any] = {}
    for stage in STAGES:
        k = stage["key"]
        if k not in result and k != "asr":
            continue
        if k == "asr":
            if branch in stage["branches"]:
                ordered_result[k] = asr
        else:
            ordered_result[k] = result[k]

    return ordered_result, branch
