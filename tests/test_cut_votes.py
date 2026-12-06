# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Голосование прогонов решения нарезки (1–3 прогона, большинство).

ПОЧЕМУ этот тест существует: модель решения шумит от прогона к прогону. Замер на 70 клипах
показал, что большинство из трёх прогонов даёт ошибок на 12 % меньше. Правило голосования
и путь настройки легко сломать тихо (`>=` вместо `>`, забытый `votes` в пайплайне, поле
`votes` мимо команды), поэтому каждое звено проверяем отдельно:

1. `decide_markup_voted`: большинство по `votes_drop * 2 > n_ok`; упавший прогон не голосует;
   все упали — ошибка первого; N=1 — ровно один вызов без потоков; cutlog пересобран из итога.
2. `aicut.cut_votes()`: битое или чужое значение — 1, без исключения.
3. действие `set_cut_votes`: 2 записывается, 1 снимает ключ, 5 — отказ.
4. `/api/omnicut_run`: поле `votes` доходит до команды omni_cut как `--votes N`; без поля — нет.
5. `pipeline.run` → `_run` → `decide_markup_voted`: votes передаётся, None берёт настройку.

Запуск: python -m pytest tests/test_cut_votes.py -q
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("REELSI_NO_BROWSER", "1")

from core.gigaam_cut import decide  # noqa: E402
from core.gigaam_cut import pipeline  # noqa: E402
from core import model_service  # noqa: E402
from core.aicut import config as ai_config  # noqa: E402
from core.aicut import config_actions as ai_actions  # noqa: E402
from core.umsg import ReelsiError  # noqa: E402


def _words(n: int) -> list[dict[str, Any]]:
    """n слов по секунде каждое: тайминги нужны cutlog, текст — только для длины."""
    return [{"w": f"слово{i}", "start": float(i), "end": float(i) + 1.0,
             "prob": 0.99, "space_before": i > 0} for i in range(n)]


def _fake_runs(monkeypatch, outcomes: list[Any]) -> list[int]:
    """Подменяет decide_markup. outcomes — по одному исходу на вызов: кортеж результата
    либо исключение (его бросаем). Возвращает список вызовов (счётчик внутри)."""
    calls: list[int] = []
    lock = threading.Lock()
    pending = list(outcomes)

    def fake(words, full_text, model=None, emit=None, silence_bounds=None):
        with lock:
            calls.append(1)
            out = pending.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out

    monkeypatch.setattr(decide, "decide_markup", fake)
    return calls


def _res(drop: set[int], n: int, notes: str = "n") -> tuple:
    kept = set(range(n)) - drop
    return (kept, set(drop), notes, [{"stale": True}])


# ---------- 1. decide_markup_voted ----------

def test_majority_of_three_drops_word_seen_in_two(monkeypatch):
    """N=3: слово вырезано, если вырез проголосовал больше половины (>=2 из 3)."""
    words = _words(3)
    _fake_runs(monkeypatch, [_res({0, 1}, 3), _res({1, 2}, 3), _res({1}, 3)])
    kept, drop, _notes, _cl = decide.decide_markup_voted(words, "", votes=3)
    # слово 1 — три голоса, слово 0 и 2 — по одному: не дотягивают до большинства
    assert drop == {1}
    assert kept == {0, 2}


def test_two_runs_cut_only_what_both_cut(monkeypatch):
    """N=2 — «вырезать, только если оба вырезали»: общее режем, разное оставляем."""
    words = _words(3)
    _fake_runs(monkeypatch, [_res({0, 1}, 3), _res({1, 2}, 3)])
    _kept, drop, _n, _cl = decide.decide_markup_voted(words, "", votes=2)
    assert drop == {1}


def test_two_runs_one_vote_is_not_majority(monkeypatch):
    """N=2, одного голоса мало: 1*2 > 2 ложно. Мутация `>=` на этом покраснеет (M1)."""
    words = _words(2)
    _fake_runs(monkeypatch, [_res({0}, 2), _res(set(), 2)])
    _kept, drop, _n, _cl = decide.decide_markup_voted(words, "", votes=2)
    assert drop == set()


def test_failed_run_gives_no_vote(monkeypatch):
    """Упавший прогон голоса не даёт: из двух удачных (оба за) вырез остаётся."""
    words = _words(2)
    _fake_runs(monkeypatch, [ReelsiError("ответ модели не про этот ролик"), _res({0}, 2), _res({0}, 2)])
    _kept, drop, _n, _cl = decide.decide_markup_voted(words, "", votes=3)
    assert drop == {0}


def test_single_surviving_run_decides_for_two(monkeypatch):
    """N=2, второй упал: удачный один — его голос и есть большинство (1*2 > 1)."""
    words = _words(2)
    _fake_runs(monkeypatch, [_res({0}, 2), ReelsiError("сбой")])
    _kept, drop, _n, _cl = decide.decide_markup_voted(words, "", votes=2)
    assert drop == {0}


def test_all_runs_failed_raises_first_error(monkeypatch):
    """Все упали — пробрасываем ошибку, а не пустой результат (иначе «резать нечего»)."""
    words = _words(2)
    _fake_runs(monkeypatch, [ReelsiError("первый"), ReelsiError("второй")])
    with pytest.raises(ReelsiError) as ei:
        decide.decide_markup_voted(words, "", votes=2)
    assert "первый" in str(ei.value) or "второй" in str(ei.value)


def test_votes_one_is_single_call_without_threads(monkeypatch):
    """N=1 — ровно нынешнее поведение: один вызов decide_markup, итог — его результат."""
    words = _words(2)
    calls = _fake_runs(monkeypatch, [_res({1}, 2, notes="один")])
    kept, drop, notes, cutlog = decide.decide_markup_voted(words, "", votes=1)
    assert len(calls) == 1
    assert drop == {1} and kept == {0}
    assert notes == "один"
    # без голосования cutlog — тот, что отдал decide_markup (не пересобран)
    assert cutlog == [{"stale": True}]


def test_cutlog_rebuilt_from_final_drop(monkeypatch):
    """cutlog пересобирается из ИТОГОВОГО drop тем же способом, что в decide_markup:
    у прогонов он был «stale», в итоге — настоящий диапазон слов 1..2."""
    words = _words(4)
    _fake_runs(monkeypatch, [_res({1, 2}, 4), _res({1, 2}, 4), _res({1, 2}, 4)])
    _kept, drop, _n, cutlog = decide.decide_markup_voted(words, "", votes=3)
    assert drop == {1, 2}
    assert len(cutlog) == 1
    assert cutlog[0]["t0"] == 1.0 and cutlog[0]["t1"] == 3.0
    assert cutlog[0]["source"] == "27b (разметка)"
    assert cutlog[0]["reason"] == "слова (GigaAM + 27b, разметка)"


def test_vote_line_is_logged_for_several_runs(monkeypatch):
    """Строка «голосование: …» — только при N>1; при N=1 лог не трогаем."""
    words = _words(2)
    _fake_runs(monkeypatch, [_res({0}, 2), _res({0}, 2)])
    logs: list[str] = []
    decide.decide_markup_voted(words, "", emit=lambda *a, **k: logs.append(str(a[0])), votes=2)
    assert any(m.startswith("голосование:") for m in logs), logs


# ---------- 2. aicut.cut_votes() ----------

@pytest.mark.parametrize("cfg, want", [
    ({}, 1),
    ({"cut_votes": 3}, 3),
    ({"cut_votes": "3"}, 3),
    ({"cut_votes": 2}, 2),
    ({"cut_votes": 7}, 1),
    ({"cut_votes": "abc"}, 1),
    ({"cut_votes": True}, 1),
    ({"cut_votes": None}, 1),
])
def test_cut_votes_reads_setting_and_falls_back_to_one(monkeypatch, cfg, want):
    monkeypatch.setattr(ai_config, "load_ai_config", lambda: cfg)
    assert ai_config.cut_votes() == want


def test_cut_votes_survives_broken_config(monkeypatch):
    def boom():
        raise ValueError("битый json")
    monkeypatch.setattr(ai_config, "load_ai_config", boom)
    assert ai_config.cut_votes() == 1


# ---------- 3. действие set_cut_votes ----------

def test_set_cut_votes_writes_two_and_three():
    cfg: dict[str, Any] = {}
    ai_actions.set_cut_votes(cfg, {"value": 2})
    assert cfg["cut_votes"] == 2
    ai_actions.set_cut_votes(cfg, {"value": "3"})
    assert cfg["cut_votes"] == 3


def test_set_cut_votes_one_removes_key():
    cfg: dict[str, Any] = {"cut_votes": 3}
    ai_actions.set_cut_votes(cfg, {"value": 1})
    assert "cut_votes" not in cfg


def test_set_cut_votes_empty_removes_key():
    cfg: dict[str, Any] = {"cut_votes": 2}
    ai_actions.set_cut_votes(cfg, {"value": None})
    assert "cut_votes" not in cfg


@pytest.mark.parametrize("bad", [5, 0, True, "abc", -1])
def test_set_cut_votes_rejects_out_of_range(bad):
    with pytest.raises(ReelsiError):
        ai_actions.set_cut_votes({}, {"value": bad})


def test_set_cut_votes_is_registered():
    assert ai_actions.ACTIONS["set_cut_votes"] is ai_actions.set_cut_votes


# ---------- 4. /api/omnicut_run -> команда omni_cut ----------

@pytest.fixture
def api_client():
    from flask import Flask
    import api
    app = Flask(__name__)
    app.register_blueprint(api.bp)
    app.config["TESTING"] = True
    return app.test_client()


@pytest.fixture
def clean_job(tmp_path, monkeypatch):
    """Чистое состояние JOB — как в test_hm_thread_start (межзадачного лока больше нет, SV7b)."""
    from api import _core

    with _core.LOCK:
        _core.JOB.update(running=False, cancel=False, failed=[], results=[])
    yield
    with _core.LOCK:
        _core.JOB["running"] = False
        _core.JOB["cancel"] = False


def _run_route(api_client, tmp_path, monkeypatch, body_extra: dict[str, Any]) -> list[str]:
    """Гонит /api/omnicut_run целиком: настоящий run_omnicut_job в потоке, подменена только
    сборка команды. Возвращает команду, которую собрал бы сервер."""
    import api.jobs as jobs
    from api import _core

    cam1 = tmp_path / "camera1"
    cam1.mkdir(exist_ok=True)
    (cam1 / "01.mp4").write_bytes(b"video")
    seen: list[list[str]] = []

    def fake_module_cmd(mod, *args):
        # Сервер дописывает флаги в ТУ ЖЕ список (`cmd += [...]`), поэтому запоминаем сам
        # объект, а не копию: к моменту ожидания в нём уже есть --votes, если он нужен.
        cmd = [sys.executable, "-c", "pass", mod, *args]
        seen.append(cmd)
        return cmd

    monkeypatch.setattr(jobs, "module_cmd", fake_module_cmd)
    body = {"outdir": str(tmp_path / "out"), "camdirs": [str(cam1)], "pairs": [["01.mp4"]]}
    body.update(body_extra)
    r = api_client.post("/api/omnicut_run", json=body)
    assert r.get_json().get("ok") is True, r.get_json()
    deadline = time.time() + 15
    while time.time() < deadline:
        with _core.LOCK:
            if seen and _core.JOB["running"] is False:
                break
        time.sleep(0.05)
    assert seen, "команда omni_cut не собрана"
    return seen[0]


def test_route_votes_three_reaches_command(api_client, tmp_path, clean_job, monkeypatch):
    cmd = _run_route(api_client, tmp_path, monkeypatch, {"votes": 3})
    i = cmd.index("--votes")
    assert cmd[i + 1] == "3", cmd


def test_route_without_votes_has_no_flag(api_client, tmp_path, clean_job, monkeypatch):
    cmd = _run_route(api_client, tmp_path, monkeypatch, {})
    assert "--votes" not in cmd, cmd


@pytest.mark.parametrize("bad", [True, 0, 4, "abc", None])
def test_route_bad_votes_is_ignored(api_client, tmp_path, clean_job, monkeypatch, bad):
    cmd = _run_route(api_client, tmp_path, monkeypatch, {"votes": bad})
    assert "--votes" not in cmd, cmd


# ---------- 5. pipeline: votes -> decide_markup_voted ----------

@pytest.fixture
def pipe_env(monkeypatch):
    """Внешние зависимости пайплайна — заглушки (как в test_pipeline_stages)."""
    # Голова GigaAM и CED идут в сервис моделей (запасного пути нет): в тестах отвечают заранее.
    monkeypatch.setattr(model_service, "transcribe", lambda wav, head: pipeline.transcribe_words_whole(wav)[1])
    monkeypatch.setattr(model_service, "preload_breath", lambda: None)
    monkeypatch.setattr(pipeline.aicut, "unload_ours", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.aicut, "warn_foreign_models", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.xmlbuild, "build", lambda *a, **k: {"total_s": 10.0, "segments": 1})
    monkeypatch.setattr(pipeline.draftrender, "clean_tmp", lambda *a, **k: None)
    orig_dedupe = pipeline.tune.DEDUPE
    yield
    pipeline.tune.DEDUPE = orig_dedupe


def _run_pipeline(monkeypatch, tmp_path, votes_kw: dict[str, Any]) -> list[Any]:
    words = _words(3)
    text = " ".join(w["w"] for w in words)
    monkeypatch.setattr(pipeline, "transcribe_words_whole", lambda *a, **k: (text, words))
    monkeypatch.setattr(pipeline, "refine_keep", lambda k, *a, **kw: (k, list(range(len(k)))))
    monkeypatch.setattr(pipeline, "_cut_breaths", lambda k, a, *args, **kw: (k, a, []))
    got: list[Any] = []

    def fake_voted(*args, **kwargs):
        got.append(kwargs.get("votes"))
        return set(range(len(words))), set(), "", []

    monkeypatch.setattr(pipeline, "decide_markup_voted", fake_voted)
    stages = {"voice": False, "pauses": "speech", "asr": True, "sense": True, "dedupe": True,
              "refine": True, "breath": False, "draft": False}
    pipeline._run("dummy.wav", ["cam1.mp4"], [0.0], str(tmp_path / "out.xml"), 50.4,
                  stages=stages, emit=lambda *a, **k: None, **votes_kw)
    return got


def test_pipeline_run_passes_explicit_votes(monkeypatch, tmp_path, pipe_env):
    assert _run_pipeline(monkeypatch, tmp_path, {"votes": 3}) == [3]


def test_pipeline_run_none_takes_setting(monkeypatch, tmp_path, pipe_env):
    monkeypatch.setattr(pipeline.aicut, "cut_votes", lambda: 2)
    assert _run_pipeline(monkeypatch, tmp_path, {}) == [2]


def test_pipeline_run_forwards_votes_to_inner(monkeypatch, tmp_path):
    """run() отдаёт votes в _run (не теряет по дороге)."""
    seen: list[Any] = []

    def fake_inner(*args, **kwargs):
        seen.append(kwargs.get("votes"))
        return None, None, None, None

    monkeypatch.setattr(pipeline, "_run", fake_inner)
    pipeline.run("dummy.wav", ["cam1.mp4"], [0.0], str(tmp_path / "o.xml"), 50.4, votes=2,
                 stages={"draft": True, "voice": False})
    assert seen == [2]
