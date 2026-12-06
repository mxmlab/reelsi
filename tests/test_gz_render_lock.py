# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Задание GZ, пункт C (переписано в SV7b): рендер НЕ занимает общий лок задач.

Что было. `/api/render_run` занимал межпроцессный `job.lock`, который делили нарезка,
сборка и рендер: рендер ждал нарезку (отказ «Уже выполняется»), а нарезка получала отказ
от рендера. Тест проверял именно этот отказ и «лок занят, пока идёт рендер».

Что поменялось и почему. Решение владельца (28.10): задания не получают отказ от соседа,
а ждут своей очереди за ресурсом в сервисе ресурсов. Лок задач снят, поэтому рендер и
нарезка идут независимо. Двойной клик внутри самого рендера по-прежнему отказ —
`RJOB["running"]`.

Запуск:  python -m pytest tests -q
"""
import os
import sys
import threading
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("REELSI_NO_BROWSER", "1")


@pytest.fixture
def client():
    from flask import Flask
    import api
    app = Flask(__name__)
    app.register_blueprint(api.bp)
    app.config["TESTING"] = True
    return app.test_client()


@pytest.fixture
def clean_state():
    """Чистое состояние JOB/RJOB на входе и на выходе."""
    from api import _core, render
    with _core.LOCK:
        _core.JOB.update(running=False, cancel=False, failed=[], results=[])
    with render.RLOCK:
        render.RJOB.update(running=False, done=False, cancel=False, result=[], failed=[],
                           items=[])
    yield
    with _core.LOCK:
        _core.JOB["running"] = False
    with render.RLOCK:
        render.RJOB.update(running=False, done=False, cancel=False)


def _post_render(client, tmp_path, jobs=1):
    """Набор рендера как его шлёт интерфейс: ключ `xml` и файл, который существует.
    api_render_run нормализует набор ДО ответа, поэтому «xml_path» из
    тела запроса до диспетчера уже не доходит."""
    xs = []
    for i in range(jobs):
        p = tmp_path / f"clip{i}.xml"
        p.write_text("<xml/>", encoding="utf-8")
        xs.append({"xml": str(p)})
    return client.post("/api/render_run", json={
        "jobs": xs, "render_dir": str(tmp_path / "out")})


def test_рендер_стартует_при_идущей_нарезке(client, tmp_path, monkeypatch, clean_state):
    """Было: нарезка идёт — рендер получал отказ `busy_wait`.

    Стало: рендер стартует рядом с нарезкой, каждый со своим JOB/RJOB. Очередь за видеокартой
    у сервиса ресурсов, а не отказ здесь. Нарезка при этом не сбивается: её JOB остаётся
    занятым, а рендер не трогает его состояние."""
    from api import _core, render
    from core import render_job

    started = threading.Event()
    monkeypatch.setattr(render_job, "run_render_job", lambda *a, **k: started.set())
    assert _core.job_start(kind="cut", label="Нарезка") is True
    try:
        r = _post_render(client, tmp_path)
        assert started.wait(timeout=10), "рендер не стартовал рядом с нарезкой"
        d = r.get_json()
        assert d.get("ok") is True, d
        with _core.LOCK:
            assert _core.JOB["running"] is True, "рендер сбил состояние нарезки"
    finally:
        _core.job_finish()
    with render.RLOCK:
        render.RJOB["running"] = False


def test_двойной_клик_по_рендеру_отказ(client, tmp_path, monkeypatch, clean_state):
    """Двойной клик по самому рендеру по-прежнему отказ `render_busy` — это защита своего
    держателя (RJOB), а не межзадачный лок. Тело поток не запускает (фейк не сбрасывает
    running), значит второй запрос видит идущий рендер."""
    from api import render
    from core import render_job

    monkeypatch.setattr(render_job, "run_render_job", lambda *a, **k: None)
    assert _post_render(client, tmp_path).get_json().get("ok") is True
    d = _post_render(client, tmp_path).get_json()
    assert d.get("err") == "render_busy", d
    with render.RLOCK:
        render.RJOB["running"] = False


def test_рендер_не_держит_лок_нарезке(client, tmp_path, monkeypatch, clean_state):
    """Было: пока рендер идёт, `job_start` нарезки получал отказ (лок занят).

    Стало: `job_start` нарезки проходит, даже пока рендер идёт (JOB свободен — он не занят
    рендером). Нарезка стартует и её можно остановить штатно."""
    from api import _core, render
    from core import render_job

    started = threading.Event()
    release = threading.Event()

    def fake_run(*a, **k):
        started.set()
        release.wait(timeout=10)            # рендер «идёт», пока тест не отпустит

    monkeypatch.setattr(render_job, "run_render_job", fake_run)
    _post_render(client, tmp_path)
    assert started.wait(timeout=10), "рендер не стартовал"
    try:
        assert _core.job_start(kind="cut", label="Нарезка") is True, \
            "нарезка получила отказ от рендера — лок задач должен быть снят"
        _core.job_finish()
    finally:
        release.set()
    with render.RLOCK:
        render.RJOB["running"] = False


def test_после_рендера_состояние_свободно(tmp_path, monkeypatch, clean_state):
    """Три исхода рендера (нормальный выход / ошибка / «Стоп») — во всех RJOB свободен.

    Раньше здесь же проверялся лок задач; лока больше нет, поэтому проверяем состояние
    держателя: после диспетчера рендер не «running», и следующая нарезка может стартовать."""
    from api import _core, render
    from core import render_job

    def _free_after_run(job_fn):
        render_job.run_render_job(render.RJOB, job_fn, "", str(tmp_path))
        with render.RLOCK:
            assert render.RJOB["running"] is False
        assert _core.job_start(kind="cut", label="Нарезка") is True, \
            "после рендера нарезка получила отказ"
        _core.job_finish()

    # 1. Нормальный выход
    monkeypatch.setattr(render_job, "run_render_single", lambda *a: None)
    _free_after_run([{"xml_path": str(tmp_path / "clip.xml")}])

    # 2. _run_render_single бросает (ошибка в рендере)
    def fake_crash(*a, **k):
        raise RuntimeError("сбой рендера")

    monkeypatch.setattr(render_job, "run_render_single", fake_crash)
    _free_after_run([{"xml_path": str(tmp_path / "clip.xml")}])

    # 3. «Стоп» на наборе из двух файлов: до работы не доходит, диспетчер выходит сам
    two_jobs = [{"xml_path": str(tmp_path / "a.xml")},
                {"xml_path": str(tmp_path / "b.xml")}]
    with render.RLOCK:
        render.RJOB["cancel"] = True
    _free_after_run(two_jobs)
    with render.RLOCK:
        render.RJOB["cancel"] = False


def test_кривой_набор_в_render_run_отказ(client, tmp_path, clean_state):
    """Несуществующий файл или пустой набор — api_render_run отдаёт ошибку, рендер не
    стартует. Раньше проверялось, что лок задач при этом не взят; лока больше нет, поэтому
    проверяем, что состояние рендера не изменилось."""
    from api import render

    r = client.post("/api/render_run", json={"jobs": [{"xml": str(tmp_path / "nonexistent.xml")}]})
    assert r.status_code == 200
    assert r.get_json().get("err") == "file_not_found"
    with render.RLOCK:
        assert render.RJOB["running"] is False

    r = client.post("/api/render_run", json={"jobs": []})
    assert r.status_code == 200
    assert r.get_json().get("err") == "set_empty"
    with render.RLOCK:
        assert render.RJOB["running"] is False
