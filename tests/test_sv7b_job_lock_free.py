# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""SV7b: межпроцессного лока задач больше нет — задания стартуют независимо.

Что проверяем (новое поведение):
  1. два процесса с ОДНИМ `REELSI_JOB_LOCK` стартуют задание одновременно (раньше второй
     получал отказ «Уже выполняется»);
  2. «Стоп» задания зовёт `model_service.cancel_job` с его меткой (`sched_tag`);
  3. поток задания несёт метку сервиса (`job_thread`), а `job_start` её заводит.

Лок-обвязка тестов прежних версий (захват/отпускание, отказ соседа) переписана в тех же
файлах: `test_gz_render_lock`, `test_api_podcast`, `test_hp_concurrency`, `test_model_service`
(«жду ресурсы»).

Запуск:  py -3.10 -m pytest tests/test_sv7b_job_lock_free.py -q
"""
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("REELSI_NO_BROWSER", "1")

# Дочерний процесс: стартует задание, держит его полсекунды и отдаёт результат старта.
# Два таких процесса с одним файлом лока раньше не могли работать оба: второй получал отказ.
_CHILD = r"""
import sys, time
sys.path.insert(0, {root!r})
from api import _core
ok = _core.job_start(kind="cut", label="проверка")
print(ok, flush=True)
time.sleep(2.0)
if ok:
    _core.job_finish()
"""


@pytest.fixture
def job_clean():
    from api import _core
    with _core.LOCK:
        _core.JOB.update(running=False, cancel=False, failed=[], results=[], label="",
                         sched_tag="")
    yield
    with _core.LOCK:
        _core.JOB.update(running=False, cancel=False, label="")


def test_два_процесса_с_одним_локом_стартуют_задание_оба(tmp_path):
    """Было: второй процесс с тем же REELSI_JOB_LOCK получал «Уже выполняется».

    Стало: лока задач нет, оба процесса стартуют задание и держат его одновременно —
    очередь за видеокартой у сервиса ресурсов, а не отказ здесь."""
    env = dict(os.environ)
    env["REELSI_JOB_LOCK"] = str(tmp_path / "job.lock")
    env["REELSI_JOB_STATE"] = str(tmp_path / "job_state.json")
    env["REELSI_NO_BROWSER"] = "1"
    code = _CHILD.format(root=str(ROOT))
    procs = [subprocess.Popen([sys.executable, "-c", code], cwd=str(ROOT), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(2)]
    outs = []
    for p in procs:
        out, _err = p.communicate(timeout=120)
        outs.append(out.strip().splitlines()[0] if out.strip() else "")
    assert outs == ["True", "True"], (
        "второй процесс не стартовал задание рядом с первым: %r" % (outs,))


def test_стоп_зовёт_cancel_job_с_меткой_задания(monkeypatch, job_clean):
    """«Стоп» (`/api/cancel`) снимает вызовы задания в сервисе ресурсов по его метке."""
    from flask import Flask
    import api
    from api import _core
    from core import model_service

    app = Flask(__name__)
    app.register_blueprint(api.bp)
    client = app.test_client()
    calls = []
    monkeypatch.setattr(model_service, "cancel_job", lambda tag: calls.append(tag) or 0)

    with _core.LOCK:
        _core.JOB.update(running=True, sched_tag="job-stop-1")
    client.post("/api/cancel")

    # Рядом с меткой нарезки «Стоп» снимает и метки рендера и подкаста, если они остались от
    # прошлых прогонов в этом процессе (render_kill / podcast_kill) — важно, что наша снята.
    assert "job-stop-1" in calls, calls


def test_job_start_заводит_метку_и_поток_её_несёт(job_clean):
    """`job_start` заводит метку задания; `job_thread` держит её в потоке задания.

    Без этого вызовы сервиса из потока нарезки уходили бы без метки, и «Стоп» их бы не нашёл.
    """
    from api import _core
    from core import model_service

    assert _core.job_start(kind="cut", label="проверка") is True
    try:
        tag = _core.job_tag()
        assert tag.startswith("job-"), tag
        seen = []

        def body() -> None:
            seen.append(model_service.current_job())

        t = threading.Thread(target=_core.job_thread(body))
        t.start()
        t.join(timeout=10)
        assert seen == [tag], seen
    finally:
        _core.job_finish()
