# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Распознавание субтитров и второго прохода нарезки — через сервис ресурсов (`asr_words`).

ЧТО ПРОВЕРЯЕМ И ПОЧЕМУ.

Whisper, GigaAM-субтитры и CTC раньше грузились заново на каждый ролик: Whisper — прямо в
процессе сервера под файловым замком `.gpu`, GigaAM и CTC — в отдельных подпроцессах. Теперь
счёт идёт в сервисе моделей ТЕМИ ЖЕ функциями, а сервис сам решает, сколько счётов идёт разом.
Тесты стерегут:

1. каждый вид (`whisper` / `gigaam` / `ctc`) отдаёт слова подменённой функции, параметры доходят,
   лишние опции (в том числе `model`, который перебил бы загруженную модель) не пускаются;
2. клиентские адаптеры (`asr_backends`) идут через сервис; без сервиса — прежний путь;
3. второй проход нарезки не берёт файловый замок на сервисном пути и берёт его на запасном;
   «Стоп» не глотается;
4. Whisper идёт по одному вызову (потолок корректности, даже при двух слотах), CTC — разом,
   когда слотов два;
5. «Стоп» снимает ждущий вызов: клиент получает `Cancelled`, а прежний путь не зовётся;
6. кэш CTC-модели: два вызова с одной моделью грузят её один раз; выгрузка сервиса гасит оба кэша;
7. отказ СЧЁТА — ошибка клиента, а не тихий запасной путь (тот же сбой в своём процессе
   повторился бы и занял видеопамять второй раз).

Сервис поднимается слушателем в ЭТОМ процессе, как в `tests/test_model_service.py`. Счёт
подменяется счётчиками: настоящие веса Whisper, GigaAM и CTC здесь не читаются и не нужны.
По умолчанию в тестах распознавание — «сервиса нет» (`conftest.no_asr_service_by_default`);
здесь настоящая функция возвращается явно, а запуск процесса сервиса запрещён.
"""
from __future__ import annotations

import copy
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pytest
import soundfile as sf

from core import aicut, asr_backends, ctc_asr, gigaam_cut, model_service, transcribe
from core.gigaam_cut import textpass
from core.xml2ae.parse import Cancelled

# Настоящая функция клиента: фикстура `conftest` подменяет `asr_words` заглушкой на каждый тест,
# а здесь проверяем сам путь через сервис. Берём её при импорте, до подмены.
_REAL_ASR_WORDS = model_service.asr_words

_TEST_KEY = b"asr-service-test-key"

_WHISPER_WORDS = [{"w": "Привет,", "start": 0.0, "end": 0.5}]
# Короткое слово (0.04 с, как у RNN-T): клиент обязан растянуть его `_widen`, и это видно в ответе.
_GIGAAM_WORDS = [{"w": "привет", "start": 0.0, "end": 0.04, "prob": 0.9}]
_CTC_WORDS = [{"w": "hallo", "start": 0.1, "end": 0.6, "prob": 0.8}]
_CTC_TEXT_WORDS = [{"w": "привет", "start": 0.0, "end": 0.5},
                   {"w": "мир", "start": 0.6, "end": 1.0}]


class _Counter:
    """Подмена счёта: запоминает вызовы, считает одновременные, умеет задержать или отказать."""

    def __init__(self, result: Any = None, delay: float = 0.0,
                 fail: BaseException | None = None) -> None:
        self.result = result
        self.delay = delay
        self.fail = fail
        # Сколько вызовов обязаны идти разом: ждём соседа по счёту, а не по секундам. Иначе
        # проверка потолка зависела бы от того, успел ли второй запрос прийти за время счёта
        # (второй клиент приходит с разницей в сотни миллисекунд, под нагрузкой и дольше).
        self.together = 1
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            self.calls.append((args, kwargs))
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            self._await_together()
            if self.delay:
                time.sleep(self.delay)
            if self.fail is not None:
                raise self.fail
            if callable(self.result):
                return self.result(args, kwargs)
            return copy.deepcopy(self.result)
        finally:
            with self._lock:
                self.in_flight -= 1

    def _await_together(self) -> None:
        """Дождаться `together` одновременных вызовов. Срок — страховка: сломанный потолок
        не сводит счёт, и тест краснеет по сроку, а не висит."""
        if self.together <= 1:
            return
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with self._lock:
                if self.in_flight >= self.together:
                    return
            time.sleep(0.005)


def _install(monkeypatch: pytest.MonkeyPatch, whisper: _Counter | None = None,
             gigaam: _Counter | None = None, ctc: _Counter | None = None) -> tuple[_Counter, _Counter, _Counter]:
    """Подменить три функции счёта — и в сервисе, и на запасном пути (они одни и те же)."""
    whisper = whisper or _Counter(_WHISPER_WORDS)
    gigaam = gigaam or _Counter(lambda _a, _k: ("", copy.deepcopy(_GIGAAM_WORDS)))
    ctc = ctc or _Counter(_CTC_WORDS)
    monkeypatch.setattr(transcribe, "transcribe", whisper)
    monkeypatch.setattr(gigaam_cut, "transcribe_words_whole", gigaam)
    monkeypatch.setattr(ctc_asr, "transcribe", ctc)
    return whisper, gigaam, ctc


@pytest.fixture(autouse=True)
def _real_asr_and_no_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Настоящий клиент распознавания; процесс сервиса без явной просьбы не заводим.

    Без `ensure_started` заглушкой тест «сервиса нет» завёл бы НАСТОЯЩИЙ процесс с настоящим
    faster-whisper. Здесь адреса нет — клиент обязан честно сказать «сервиса нет».
    """
    monkeypatch.setattr(model_service, "asr_words", _REAL_ASR_WORDS)
    monkeypatch.setattr(model_service, "ensure_started", lambda *a, **k: False)
    # Вызовы `aicut` (LM Studio) здесь не нужны: проверяем распознавание, а не выгрузку.
    monkeypatch.setattr(aicut, "unload_ours", lambda *a, **k: None)
    monkeypatch.setattr(aicut, "warn_foreign_models", lambda *a, **k: None)


@pytest.fixture
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Сервис в этом процессе: слушатель в потоке, файл адреса и профиль — во временной папке."""
    settings = tmp_path / "job.lock.modelsvc.json"
    profile = tmp_path / "res.resprofile.json"
    wav = tmp_path / "clip.wav"
    sf.write(str(wav), np.zeros(16000, dtype="int16"), 16000, subtype="PCM_16")
    monkeypatch.setattr(model_service, "_settings_path", lambda: str(settings))
    monkeypatch.setattr(model_service, "profile_path", lambda lock_path=None: str(profile))
    monkeypatch.setattr(model_service, "PING_TIMEOUT_S", 10.0)
    model_service.unload_models()
    started: list[Any] = []

    def start(slots: int = 1) -> Any:
        port = model_service._pick_port()
        service = model_service._Service(port, _TEST_KEY, idle_s=600.0, slots=slots)
        # Слушатель открываем ДО адреса — как боевой путь (см. test_model_service._server).
        service.open_listener()
        model_service._write_settings(str(settings), {
            "version": model_service.SETTINGS_VERSION, "host": "127.0.0.1", "port": port,
            "pid": os.getpid(), "created": model_service._process_create_time(os.getpid()),
            "authkey": _TEST_KEY.hex(), "idle": service.idle_s,
            "build": model_service._code_fingerprint(), "device": model_service._service_device(),
        })
        service.start_thread()
        started.append(service)
        return service

    try:
        yield {"start": start, "wav": str(wav), "tmp": tmp_path}
    finally:
        for service in started:
            service.stop()
            service.wait_until_stopped(timeout=30)
        model_service.unload_models()


def _two_at_once(fn: Callable[[], Any]) -> list[Any]:
    """Два вызова одновременно; ошибки любого из них — провал теста."""
    results: list[Any] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(fn())
        except BaseException as ex:  # собираем, чтобы проверить после join
            errors.append(ex)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, f"вызовы упали: {errors}"
    return results


def _wait_for(condition: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False





def _quiet(*_a: Any, **_k: Any) -> None:
    """Пустой журнал для вызовов с `emit`."""


# --------------------------------------------------------------------------- #
# 1. Сервис отдаёт слова каждого вида; параметры доходят; лишнее не пускается
# --------------------------------------------------------------------------- #
def test_каждый_вид_отдаёт_слова_и_параметры_доходят(svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    whisper, gigaam, ctc = _install(monkeypatch)
    service = svc["start"]()
    try:
        w = model_service.asr_words(svc["wav"], "whisper", "small",
                                    {"lang": "ru", "model": "мусор", "emit": "мусор"})
        g = model_service.asr_words(svc["wav"], "gigaam", "v3_rnnt", {})
        c = model_service.asr_words(svc["wav"], "ctc", "org/ctc-x", {"device": "cpu"})
    finally:
        service.stop()
        service.wait_until_stopped(timeout=30)

    assert w == _WHISPER_WORDS
    assert g == _GIGAAM_WORDS, "GigaAM-слова должны сохранить вероятность (нужна самопроверке)"
    assert c == _CTC_WORDS
    wargs, wkw = whisper.calls[0]
    assert wkw.get("model_size") == "small" and wkw.get("lang") == "ru"
    assert wkw.get("model") is None, "опция `model` перебила бы загруженную модель — её не пускаем"
    assert gigaam.calls[0][1].get("model_name") == "v3_rnnt"
    assert ctc.calls[0][0] == (svc["wav"], "org/ctc-x")
    assert ctc.calls[0][1]["device"] == "cpu" and ctc.calls[0][1]["release"] is False, (
        "CTC-модель должна остаться в кэше сервиса: release=False")


def test_неизвестный_вид_и_пустая_модель_отказ(svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch)
    service = svc["start"]()
    try:
        with pytest.raises(RuntimeError, match="нужны wav"):
            model_service.asr_words(svc["wav"], "omni", "x", {})
        with pytest.raises(RuntimeError, match="нужны wav"):
            model_service.asr_words(svc["wav"], "whisper", "", {})
    finally:
        service.stop()
        service.wait_until_stopped(timeout=30)


# --------------------------------------------------------------------------- #
# 2. Адаптеры `asr_backends` идут через сервис; без сервиса — прежний путь
# --------------------------------------------------------------------------- #
def test_адаптеры_идут_через_сервис(svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    whisper, gigaam, ctc = _install(monkeypatch)

    def no_subprocess(*_a: Any, **_k: Any) -> None:
        raise AssertionError("при живом сервисе прежний путь (подпроцесс) не должен звать")

    monkeypatch.setattr(subprocess, "run", no_subprocess)
    service = svc["start"]()
    try:
        words_w = asr_backends.transcribe_words(svc["wav"], engine="whisper:small", use_terms=False)
        words_g = asr_backends.transcribe_words(svc["wav"], engine="gigaam:v3_rnnt", use_terms=False)
        words_c = asr_backends.transcribe_words(svc["wav"], engine="ctc:ru", use_terms=False)
    finally:
        service.stop()
        service.wait_until_stopped(timeout=30)

    assert words_w == _WHISPER_WORDS
    assert len(whisper.calls) == 1 and whisper.calls[0][1]["model_size"] == "small"
    assert len(gigaam.calls) == 1 and gigaam.calls[0][1]["model_name"] == "v3_rnnt"
    assert words_g[0]["w"] == "привет"
    assert words_g[0]["end"] - words_g[0]["start"] >= 0.14, "RNN-T-слово растягивает клиент (_widen)"
    assert words_c == _CTC_WORDS
    assert len(ctc.calls) == 1


def test_без_сервиса_ReelsiError_и_подпроцессов_нет(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервиса нет: whisper, gigaam и ctc — `ReelsiError`, а не запуск в этом процессе или подпроцессом.

    Запасного пути нет (решение владельца, 30.10): модель в обход сервиса не грузится вовсе.
    """
    from core.umsg import ReelsiError

    def no_subprocess(cmd: Any, **kw: Any) -> Any:
        raise AssertionError("модель запущена отдельным процессом в обход сервиса: %r" % (cmd,))

    monkeypatch.setattr(subprocess, "run", no_subprocess)
    wav = str(tmp_path / "clip.wav")
    for engine in ("whisper", "ctc:ru", "gigaam"):
        with pytest.raises(ReelsiError):
            asr_backends.transcribe_words(wav, engine=engine, use_terms=False)


# --------------------------------------------------------------------------- #
# 3. Второй проход: только сервис, отказ сервиса — ReelsiError, «Стоп» не глотается
# --------------------------------------------------------------------------- #
def test_второй_проход_на_сервисе(svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Второй проход через сервис отрабатывает; файлового замка здесь нет вовсе (он убран вместе с запасным путём)."""
    whisper, _g, _c = _install(monkeypatch)
    service = svc["start"]()
    try:
        _cut, sub = textpass.text_pass(svc["wav"], _CTC_TEXT_WORDS, "whisper:large-v3", _quiet)
    finally:
        service.stop()
        service.wait_until_stopped(timeout=30)
    assert sub is not None, "второй проход должен отработать, а не откатиться на CTC"
    assert len(whisper.calls) == 1


def test_второй_проход_без_сервиса_ReelsiError(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервиса нет: второй проход не откатывается к тексту CTC молча и Whisper здесь не грузится — `ReelsiError`."""
    from core.umsg import ReelsiError

    whisper, _g, _c = _install(monkeypatch)
    with pytest.raises(ReelsiError):
        textpass.text_pass("clip.wav", _CTC_TEXT_WORDS, "whisper:large-v3", _quiet)
    assert whisper.calls == [], "Whisper в процессе клиента не грузится"


def test_стоп_во_втором_проходе_не_глотается(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Стоп» — не ошибка движка: текст от CTC тихо не подменяем, нарезка должна остановиться."""
    _install(monkeypatch)

    def stopped(*_a: Any, **_k: Any) -> Any:
        raise Cancelled()

    monkeypatch.setattr(model_service, "asr_words", stopped)
    with pytest.raises(Cancelled):
        textpass.text_pass("clip.wav", _CTC_TEXT_WORDS, "whisper:large-v3", _quiet)


# --------------------------------------------------------------------------- #
# 4. Потолок: Whisper по одному даже при двух слотах; CTC разом при двух слотах
# --------------------------------------------------------------------------- #
def test_whisper_по_одному_даже_при_двух_слотах(svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """faster-whisper из двух потоков разом на одной модели — путь не проверенный: потолок 1.

    Модель считаем «загруженной» (подмена), чтобы вызов давал замер цены: иначе незнакомый
    потребитель шёл бы один по другой причине, и тест ничего бы не доказал. Счёт длится 2 с:
    второй запрос успевает прийти в это окно, иначе потолок не проверялся бы вовсе.
    """
    whisper = _Counter(_WHISPER_WORDS, delay=2.0)
    _install(monkeypatch, whisper=whisper)
    monkeypatch.setattr(transcribe, "model_loaded", lambda _size: True)
    service = svc["start"](slots=2)
    try:
        assert model_service.asr_words(svc["wav"], "whisper", "large-v3", {}), "замер цены не прошёл"
        whisper.max_in_flight = 0
        _two_at_once(lambda: model_service.asr_words(svc["wav"], "whisper", "large-v3", {}))
    finally:
        service.stop()
        service.wait_until_stopped(timeout=30)
    assert whisper.max_in_flight == 1, f"whisper шёл {whisper.max_in_flight} вызова разом"


def test_ctc_разом_при_двух_слотах(svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """При двух слотах два вызова CTC обязаны идти разом: подмена ждёт соседа по счёту."""
    ctc = _Counter(_CTC_WORDS)
    _install(monkeypatch, ctc=ctc)
    monkeypatch.setattr(ctc_asr, "model_loaded", lambda _mid: True)
    service = svc["start"](slots=2)
    try:
        assert model_service.asr_words(svc["wav"], "ctc", "org/ctc-x", {"device": "cpu"}), (
            "замер цены не прошёл")
        ctc.max_in_flight = 0
        ctc.together = 2               # после замера: прогрев одиночным вызовом не ждёт соседа
        _two_at_once(lambda: model_service.asr_words(svc["wav"], "ctc", "org/ctc-x", {"device": "cpu"}))
    finally:
        service.stop()
        service.wait_until_stopped(timeout=30)
    assert ctc.max_in_flight == 2, f"при двух слотах CTC шёл {ctc.max_in_flight} вызова(ов) разом"


def test_потолок_whisper_не_сдвигает_перемычка_слотов(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REELSI_MODEL_SERVICE_SLOTS", "4")
    assert model_service._consumer_cap("whisper:large-v3") == model_service.WHISPER_CAP == 1
    assert model_service._consumer_cap("ctc:org/x") == 4


def test_gigaam_subs_делит_кэш_головы_с_asr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Субтитры GigaAM берут голову из общего кэша `_models`, как `asr:`: загружена — вызов дешёвый."""
    monkeypatch.delitem(model_service._models, "v3_ctc", raising=False)
    assert model_service._consumer_loaded("gigaam_subs:v3_ctc") is False
    monkeypatch.setitem(model_service._models, "v3_ctc", object())
    assert model_service._consumer_loaded("gigaam_subs:v3_ctc") is True
    assert model_service._consumer_loaded("asr:v3_ctc") is True


def test_субтитры_gigaam_грузят_голову_один_раз(svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Два вызова субтитров с одной головой — ОДНА загрузка весов: модель живёт в кэше сервиса.

    Раньше `transcribe_words_whole` грузил и выгружал голову на каждый вызов: сервис платил
    чтение весов за каждый ролик, а планировщик считал вызов незнакомым.
    """
    import core.gigaam_cut.asr as gigaam_asr
    loads: list[str] = []

    class _Model:
        pass

    fake = types.ModuleType("gigaam")

    def load_model(head: str, download_root: Any = None) -> _Model:
        loads.append(head)
        return _Model()

    fake.load_model = load_model  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gigaam", fake)
    # Общая подмена конфтеста встала бы поверх нашей модели: её здесь не ставим.
    monkeypatch.setattr(model_service, "_install_subst_from_env", lambda: None)
    # Счёт слов модели не нужен: проверяем загрузку, а не распознавание.
    monkeypatch.setattr(gigaam_asr, "transcribe_loaded",
                        lambda model, wav, emit=None: [{"w": "привет", "start": 0.0, "end": 0.5}])
    service = svc["start"]()
    try:
        g1 = model_service.asr_words(svc["wav"], "gigaam", "v3_ctc", {})
        g2 = model_service.asr_words(svc["wav"], "gigaam", "v3_ctc", {})
    finally:
        service.stop()
        service.wait_until_stopped(timeout=30)
        model_service.unload_models()
    assert loads == ["v3_ctc"], f"веса головы прочитаны {len(loads)} раз вместо одного"
    assert g1 == g2 and len(g1) == 1, (g1, g2)


# --------------------------------------------------------------------------- #
# 5. «Стоп» снимает ждущий вызов; прежний путь при этом не зовётся
# --------------------------------------------------------------------------- #
def test_стоп_снимает_ждущий_вызов_и_прежний_путь_не_зван(svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    whisper = _Counter(_WHISPER_WORDS, delay=1.5)
    _install(monkeypatch, whisper=whisper)
    service = svc["start"](slots=1)
    results: dict[str, Any] = {}

    def run_a() -> None:
        with model_service.job_scope("A"):
            results["A"] = model_service.asr_words(svc["wav"], "whisper", "small", {})

    def run_b() -> None:
        # Клиентский адаптер: если бы «Стоп» ушёл на запасной путь, whisper посчитался бы ещё раз.
        with model_service.job_scope("B"):
            try:
                results["B"] = asr_backends._whisper(svc["wav"], model_size="small")
            except Cancelled:
                results["B"] = "cancelled"

    ta = threading.Thread(target=run_a)
    ta.start()
    try:
        assert _wait_for(lambda: any(r["job"] == "A" for r in
                                     (model_service.service_status() or {}).get("running", []))), (
            "вызов A не занял слот")
        tb = threading.Thread(target=run_b)
        tb.start()
        assert _wait_for(lambda: any(w["job"] == "B" for w in
                                     (model_service.service_status() or {}).get("waiting", []))), (
            "вызов B не встал в очередь")
        assert model_service.cancel_job("B") == 1, "«Стоп» B должен снять ровно один вызов"
        tb.join(timeout=20)
        ta.join(timeout=20)
    finally:
        service.stop()
        service.wait_until_stopped(timeout=30)

    assert results.get("B") == "cancelled", results.get("B")
    assert results.get("A") == _WHISPER_WORDS
    assert len(whisper.calls) == 1, "после «Стопа» whisper посчитался ещё раз — прежний путь был зван"


# --------------------------------------------------------------------------- #
# 6. Кэш CTC-модели; выгрузка сервиса гасит оба кэша
# --------------------------------------------------------------------------- #
def test_ctc_модель_грузится_один_раз_на_два_вызова(monkeypatch: pytest.MonkeyPatch,
                                                    tmp_path: Path) -> None:
    pytest.importorskip("torch")          # `get_model` импортирует torch сам
    loads: list[str] = []

    def make(tag: str) -> Any:
        class _Fake:
            @classmethod
            def from_pretrained(cls, model_id: str, *_a: Any, **_k: Any) -> "_Fake":
                if tag == "model":
                    loads.append(model_id)
                return cls()

            def to(self, _device: str) -> "_Fake":
                return self

            def eval(self) -> "_Fake":
                return self
        return _Fake

    # Подмена модулем целиком: `transformers` — ленивый модуль, и подмена его атрибута
    # `from transformers import ...` внутри `get_model` не видит. Веса тест не читает.
    fake_transformers = types.ModuleType("transformers")
    fake_transformers.AutoModelForCTC = make("model")  # type: ignore[attr-defined]
    fake_transformers.AutoProcessor = make("proc")  # type: ignore[attr-defined]
    fake_transformers.Wav2Vec2Processor = make("proc")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    monkeypatch.setattr(ctc_asr, "_MODEL", None)
    monkeypatch.setattr(ctc_asr, "_load_audio", lambda _p: np.zeros(16000, dtype=np.float32))
    monkeypatch.setattr(ctc_asr, "_decode_window", lambda *_a, **_k: [])
    try:
        ctc_asr.transcribe("a.wav", "org/x", device="cpu", release=False)
        ctc_asr.transcribe("a.wav", "org/x", device="cpu", release=False)
        assert loads == ["org/x"], f"веса прочитаны {len(loads)} раз вместо одного"
        assert ctc_asr.model_loaded("org/x")
        ctc_asr.transcribe("a.wav", "org/x", device="cpu", release=True)
        assert not ctc_asr.model_loaded("org/x"), "release=True обязан выгрузить модель"
    finally:
        ctc_asr.release_model()


def test_выгрузка_сервиса_гасит_whisper_и_ctc(monkeypatch: pytest.MonkeyPatch) -> None:
    freed: list[str] = []
    monkeypatch.setattr(transcribe, "release_model", lambda: freed.append("whisper") or True)
    monkeypatch.setattr(ctc_asr, "release_model", lambda: freed.append("ctc") or True)
    model_service.unload_models()
    assert "whisper" in freed and "ctc" in freed, f"выгрузка не дошла до: {freed}"


# --------------------------------------------------------------------------- #
# 7. Отказ счёта — ошибка клиента, а не тихий запасной путь
# --------------------------------------------------------------------------- #
def test_отказ_счёта_не_уходит_на_запасной_путь(svc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    whisper = _Counter(None, fail=ValueError("битый звук"))
    _install(monkeypatch, whisper=whisper)
    service = svc["start"]()
    try:
        with pytest.raises(RuntimeError, match="битый звук"):
            asr_backends._whisper(svc["wav"], model_size="small")
    finally:
        service.stop()
        service.wait_until_stopped(timeout=30)
    assert len(whisper.calls) == 1, "после отказа счёта whisper не должен пересчитываться здесь"
