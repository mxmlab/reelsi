# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Второй сервер интерфейса на занятый порт не стартует.

ЧТО ПРОВЕРЯЕМ И ПОЧЕМУ. 30.10 на порту 5001 работали ДВА сервера: второй запуск не заметил первого.
Windows пускает второй процесс на занятый порт (`SO_REUSEADDR` ставит http.server), ошибки bind нет.
Поэтому `webui.main` спрашивает порт прямо: если на соединение кто-то ответил, печатает причину и
выходит с кодом 1, а свой сервер не поднимает (`app.run` не зовётся).

Порт занимаем сами (`port=0`) и подменяем `webui.PORT`. Остальной `main` не должен выполниться вовсе:
проверка стоит ПЕРВОЙ, и подмена `app.run` ловит нарушение, если она съехала.
"""
from __future__ import annotations

import os
import socket
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("REELSI_NO_BROWSER", "1")

import webui  # noqa: E402


def test_занятый_порт_второй_сервер_не_стартует(monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    port = busy.getsockname()[1]
    try:
        monkeypatch.setattr(webui, "PORT", port)
        monkeypatch.setattr(sys, "argv", ["webui.py"])
        monkeypatch.setenv("REELSI_NO_BROWSER", "1")
        app_run: list[tuple[object, ...]] = []
        monkeypatch.setattr(webui.app, "run", lambda *a, **k: app_run.append(a))
        with pytest.raises(SystemExit) as info:
            webui.main()
        assert info.value.code == 1
        assert app_run == [], "второй сервер поднял app.run на занятом порту"
        out = capsys.readouterr().out
        assert "уже запущен" in out
        assert "127.0.0.1:%d" % port in out
    finally:
        busy.close()
