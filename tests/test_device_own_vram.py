# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Видеопамять СВОЕГО процесса: `core.device.own_vram_mib`.

Настоящий PDH и видеокарта здесь не трогаются: платформа, читатель PDH и pynvml подменяются.
Контракт: любой сбой меры — None, а не исключение.
"""
import ctypes
import os
import sys

import pytest

from core import device


@pytest.fixture(autouse=True)
def fresh_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    # Кэш читателей — глобальный: каждый тест начинает с пустого.
    monkeypatch.setattr(device, "_OWN_VRAM_READERS", {})


def test_not_windows_without_pynvml_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Не Windows и pynvml нет — меры нет: None, а не ноль (ноль занизил бы цену вызова)."""
    monkeypatch.setattr(device.platform, "system", lambda: "Linux")
    monkeypatch.setitem(sys.modules, "pynvml", None)   # `import pynvml` даёт ImportError
    assert device.own_vram_mib() is None


def test_pdh_failure_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой чтения PDH — None, исключение наружу не уходит."""
    monkeypatch.setattr(device.platform, "system", lambda: "Windows")

    def boom(pid: int) -> int | None:
        raise OSError("счётчик PDH недоступен")

    monkeypatch.setattr(device, "_pdh_own_vram_mib", boom)
    assert device.own_vram_mib(1) is None      # публичная функция превращает сбой в None


def test_pdh_counter_not_added_is_none_and_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """Счётчик не добавился — None, и читатель не кэшируется: на следующем вызове попробуем снова."""
    monkeypatch.setattr(device.platform, "system", lambda: "Windows")
    calls: list[int] = []

    def refuse(pid: int):
        calls.append(pid)
        return None

    monkeypatch.setattr(device, "_open_pdh_reader", refuse)
    assert device.own_vram_mib(4242) is None
    assert device.own_vram_mib(4242) is None
    assert calls == [4242, 4242], "неудачное открытие закэшировано"
    assert 4242 not in device._OWN_VRAM_READERS


def test_reader_is_opened_once_per_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Запрос PDH открывается один раз на процесс и переиспользуется; по умолчанию — свой PID."""
    monkeypatch.setattr(device.platform, "system", lambda: "Windows")
    opened: list[int] = []

    def fake_open(pid: int):
        opened.append(pid)
        return lambda: 512

    monkeypatch.setattr(device, "_open_pdh_reader", fake_open)
    assert device.own_vram_mib(7) == 512
    assert device.own_vram_mib(7) == 512
    assert opened == [7]
    assert device.own_vram_mib() == 512
    assert opened == [7, os.getpid()]


class _FakePdh:
    """Подмена библиотеки PDH: коды, которые отдают сбор данных и чтение массива счётчика."""

    def __init__(self, collect: int = 0, array: int = device._PDH_NO_DATA) -> None:
        self.collect = collect
        self.array = array

    def PdhOpenQueryW(self, src, ds, ref) -> int:
        return 0

    def PdhAddEnglishCounterW(self, query, path, ud, ref) -> int:
        return 0  # счётчик добавлен: дальше читаем его

    def PdhCollectQueryData(self, query) -> int:
        return self.collect

    def PdhGetFormattedCounterArrayW(self, counter, fmt, size, count, buf) -> int:
        return self.array

    def PdhCloseQuery(self, query) -> int:
        return 0


def _use_fake_pdh(monkeypatch: pytest.MonkeyPatch, fake: _FakePdh) -> None:
    monkeypatch.setattr(device.platform, "system", lambda: "Windows")
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: fake, raising=False)


def test_pdh_no_data_on_read_is_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """PDH_NO_DATA при чтении массива — процесс ещё не занимал видеопамять: 0, а не «меры нет».

    Иначе первая загрузка весов (до неё у процесса нет видеопамяти) мерилась бы по всей карте.
    Мутация: вернуть None в ветке `r == _PDH_NO_DATA` чтения массива — тест краснеет.
    """
    _use_fake_pdh(monkeypatch, _FakePdh(collect=0, array=device._PDH_NO_DATA))
    assert device.own_vram_mib(55) == 0


def test_pdh_no_data_on_collect_is_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """PDH_NO_DATA от сбора данных при успешно добавленном счётчике — тоже 0."""
    _use_fake_pdh(monkeypatch, _FakePdh(collect=device._PDH_NO_DATA))
    assert device.own_vram_mib(55) == 0


def test_pdh_other_code_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Любой другой код PDH — сбой меры: None, а не ноль (ноль занизил бы цену вызова)."""
    _use_fake_pdh(monkeypatch, _FakePdh(collect=0, array=0xC0000BBA))
    assert device.own_vram_mib(55) is None
    _use_fake_pdh(monkeypatch, _FakePdh(collect=0xC0000BBA))
    assert device.own_vram_mib(56) is None
