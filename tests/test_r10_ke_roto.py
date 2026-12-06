# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Тесты контрактов авто-ротоскопа: передача failures, точность ключа кэша и ReelsiError при сбоях."""

import json
import os
from typing import Any

import pytest

from core import roto
from core.xml2ae import Cancelled
from core.xml2ae.build import _roto_js
from core.umsg import ReelsiError


@pytest.fixture
def mock_roto_deps(monkeypatch):
    """Мокаем видео-зависимости (ffmpeg, GPU-модель) для изоляции модульных тестов.

    Сервис моделей здесь «считает» куски тем же счётом, что подменённый `alpha_for_video`:
    тесты проверяют разбор ответов (ошибка, OOM, пустая маска, «Стоп»). Настоящий сервис
    отсюда не поднимаем. Отказ сервиса проверяет отдельный тест ниже.
    """
    from core import model_service

    monkeypatch.setattr(roto, "_probe", lambda video: (1920, 1080, 25.0, 100.0))
    monkeypatch.setattr(roto, "_pick_device", lambda force=None: "cuda")
    monkeypatch.setattr(roto, "_has_frames", lambda mask: False)
    monkeypatch.setattr(roto, "release", lambda emit=None: None)

    def сервис_считает(video, mask, *, start, n_frames, bottom_pct, device, job=None, seq_chunk=None):
        return roto.alpha_for_video(video, mask, bottom_pct=bottom_pct, device=device,
                                    seq_chunk=seq_chunk, start=start, n_frames=n_frames)

    monkeypatch.setattr(model_service, "rvm_mask", сервис_считает)
    monkeypatch.setattr(model_service, "cancel_job", lambda job: None)


def test_alpha_for_ranges_segment_error(tmp_path, monkeypatch, mock_roto_deps):
    """Ошибка сегмента (не OOM) — этот кусок пишется в failures, цикл идёт дальше."""
    video = str(tmp_path / "cam1.mp4")
    with open(video, "wb") as f:
        f.write(b"video_dummy")

    def mock_alpha_for_video(vid, out_mask, **kwargs):
        s = kwargs.get("start", 0.0)
        if abs(s - 2.0) < 0.01:
            raise RuntimeError("boom")
        return (out_mask, 2.0)

    monkeypatch.setattr(roto, "alpha_for_video", mock_alpha_for_video)

    failures = []
    ranges = [(0.0, 2.0), (2.0, 4.0), (4.0, 6.0)]
    out_dir = str(tmp_path / "out")

    res = roto.alpha_for_ranges(video, ranges, out_dir, failures=failures)

    assert len(res) == 2
    assert [m["start"] for m in res] == [0.0, 4.0]
    assert len(failures) == 1
    assert failures[0]["start"] == 2.0
    assert failures[0]["end"] == 4.0
    assert "boom" in failures[0]["error"]


def test_alpha_for_ranges_oom_with_retry_failure(tmp_path, monkeypatch, mock_roto_deps):
    """OOM на втором куске и OOM на ретрае — в failures второй и все следующие (кроме микро), выход из цикла."""
    video = str(tmp_path / "cam1.mp4")
    with open(video, "wb") as f:
        f.write(b"video_dummy")

    def mock_alpha_for_video(vid, out_mask, **kwargs):
        s = kwargs.get("start", 0.0)
        if s >= 2.0:
            raise RuntimeError("CUDA out of memory")
        return (out_mask, 2.0)

    monkeypatch.setattr(roto, "alpha_for_video", mock_alpha_for_video)

    failures = []
    # Второй кусок (2.0-4.0), третий кусок микро (4.0-4.05 < 0.15), четвёртый (4.05-6.0)
    ranges = [(0.0, 2.0), (2.0, 4.0), (4.0, 4.05), (4.05, 6.0)]
    out_dir = str(tmp_path / "out")

    res = roto.alpha_for_ranges(video, ranges, out_dir, failures=failures)
    # Сервисный путь отдаёт куски по мере готовности: повтор OOM переставляет их, порядок не гарантирован.
    failures.sort(key=lambda f: f["start"])

    assert len(res) == 1
    assert res[0]["start"] == 0.0
    # Второй и четвёртый куски попали в failures; микро-кусок исключён
    assert len(failures) == 2
    assert failures[0]["start"] == 2.0
    assert failures[0]["end"] == 4.0
    assert failures[0]["error"] == "не хватает видеопамяти"
    assert failures[1]["start"] == 4.05
    assert failures[1]["end"] == 6.0
    assert failures[1]["error"] == "не хватает видеопамяти"


def test_alpha_for_ranges_empty_mask(tmp_path, monkeypatch, mock_roto_deps):
    """alpha_for_video вернул None (кадров нет) — кусок попадает в failures с 'маска пустая'."""
    video = str(tmp_path / "cam1.mp4")
    with open(video, "wb") as f:
        f.write(b"video_dummy")

    monkeypatch.setattr(roto, "alpha_for_video", lambda *a, **k: None)

    failures = []
    ranges = [(0.0, 2.0)]
    out_dir = str(tmp_path / "out")

    res = roto.alpha_for_ranges(video, ranges, out_dir, failures=failures)

    assert len(res) == 0
    assert len(failures) == 1
    assert failures[0]["start"] == 0.0
    assert failures[0]["end"] == 2.0
    assert failures[0]["error"] == "маска пустая"


def test_alpha_for_ranges_cancel(tmp_path, monkeypatch, mock_roto_deps):
    """«Стоп» между кусками локального пути — посчитанное остаётся, failures пуст, цикл прерван.

    «Стоп» нажат ПОСЛЕ первого посчитанного куска: тогда второй кусок уже не начинается.
    Сервис здесь недоступен, и куски идут тем самым последовательным путём.
    """
    video = str(tmp_path / "cam1.mp4")
    with open(video, "wb") as f:
        f.write(b"video_dummy")

    counted = [0]

    def mock_alpha(vid, mask, **kw):
        counted[0] += 1
        return (mask, 2.0)

    monkeypatch.setattr(roto, "alpha_for_video", mock_alpha)

    def cancel():
        return counted[0] >= 1

    failures = []
    ranges = [(0.0, 2.0), (2.0, 4.0), (4.0, 6.0)]
    out_dir = str(tmp_path / "out")

    res = roto.alpha_for_ranges(video, ranges, out_dir, cancel=cancel, failures=failures)

    assert len(res) == 1
    assert failures == []


def test_сервиса_нет_ReelsiError_и_маску_здесь_не_считаем(tmp_path, monkeypatch, mock_roto_deps):
    """Сервис недоступен: `ReelsiError` с причиной, локальный RVM (`alpha_for_video`) не зовётся (30.10).

    Мутация: вернуть локальный счёт на отказе сервиса в `_alpha_service` — `calls` станет непустым, тест красный.
    """
    from core import model_service

    video = str(tmp_path / "v.mp4")
    open(video, "wb").close()

    def недоступен(*args, **kwargs):
        raise model_service.ServiceUnavailable("тест: сервиса моделей нет")

    calls: list[Any] = []
    monkeypatch.setattr(model_service, "rvm_mask", недоступен)
    monkeypatch.setattr(roto, "alpha_for_video", lambda *a, **k: calls.append(a) or None)
    with pytest.raises(ReelsiError) as ei:
        roto.alpha_for_ranges(video, [(0.0, 4.0)], str(tmp_path / "out"))
    assert "маска рото не посчитана" in str(ei.value)
    assert "тест: сервиса моделей нет" in str(ei.value)
    assert calls == [], "локальный RVM в этом процессе не должен считать маску"


def test_mask_key_precision_and_size(tmp_path):
    """Два файла с одинаковым путём и секундой mtime, но разным st_mtime_ns или размером -> разные ключи."""
    f = tmp_path / "video.mp4"
    f.write_bytes(b"sample_content_v1")

    base_sec = 1_700_000_000
    ns1 = base_sec * 1_000_000_000 + 100_000
    os.utime(str(f), ns=(ns1, ns1))
    k1 = roto._mask_key(str(f), 0.0, 2.0, 0.0, 2.0)

    # Меняем только наносекунды (та же целая секунда mtime)
    ns2 = base_sec * 1_000_000_000 + 500_000
    os.utime(str(f), ns=(ns2, ns2))
    k2 = roto._mask_key(str(f), 0.0, 2.0, 0.0, 2.0)
    assert k1 != k2, "Разные наносекунды mtime должны давать разные ключи маски"

    # Меняем размер файла при тех же наносекундах mtime
    f.write_bytes(b"sample_content_v1_extended_size")
    os.utime(str(f), ns=(ns1, ns1))
    k3 = roto._mask_key(str(f), 0.0, 2.0, 0.0, 2.0)
    assert k1 != k3, "Разный размер файла должен давать разные ключи маски"


def test_mask_key_posix_case_sensitivity():
    """На POSIX (os.name != 'nt') пути A.mp4 и a.mp4 дают разные ключи."""
    if os.name == "nt":
        pytest.skip("На Windows normcase приводит путь к нижнему регистру (case-insensitive)")
    k_upper = roto._mask_key("/tmp/A.mp4", 0.0, 2.0, 0.0, 2.0)
    k_lower = roto._mask_key("/tmp/a.mp4", 0.0, 2.0, 0.0, 2.0)
    assert k_upper != k_lower


def test_roto_js_missing_mask_raises(tmp_path, monkeypatch):
    """_roto_js: одна маска из двух кусков -> ReelsiError, текст содержит «1 из 2»."""
    from core import roto as _roto

    plan = {
        "cams": [{"path": str(tmp_path / "cam1.mp4")}],
        "roto": [
            {"ci": 0, "src_start": 0.0, "src_end": 2.0, "ts": 0.0, "te": 2.0, "scale": 100},
            {"ci": 0, "src_start": 3.0, "src_end": 5.0, "ts": 3.0, "te": 5.0, "scale": 100},
        ],
    }

    def mock_alpha_for_ranges(video, ranges, out_dir, **kw):
        fail_list = kw.get("failures")
        if fail_list is not None:
            fail_list.append({"start": 3.0, "end": 5.0, "error": "маска пустая"})
        return [{"start": 0.0, "end": 2.0, "mask": "/cache/m1.mp4", "f": 2.0}]

    monkeypatch.setattr(_roto, "alpha_for_ranges", mock_alpha_for_ranges)
    monkeypatch.setattr(_roto, "release", lambda emit=None: None)

    kw = {"roto": True, "base": str(tmp_path)}
    with pytest.raises(ReelsiError) as exc:
        _roto_js(plan, str(tmp_path / "test.xml"), kw, emit=lambda *a, **k: None, cancel=lambda: False)

    assert "1 из 2" in str(exc.value)
    assert "маска пустая" in str(exc.value)


def test_roto_js_all_masks_present(tmp_path, monkeypatch):
    """_roto_js: все маски есть -> валидный JSON с двумя записями."""
    from core import roto as _roto

    plan = {
        "cams": [{"path": str(tmp_path / "cam1.mp4")}],
        "roto": [
            {"ci": 0, "src_start": 0.0, "src_end": 2.0, "ts": 0.0, "te": 2.0, "scale": 100},
            {"ci": 0, "src_start": 3.0, "src_end": 5.0, "ts": 3.0, "te": 5.0, "scale": 100},
        ],
    }

    def mock_alpha_for_ranges(video, ranges, out_dir, **kw):
        return [
            {"start": 0.0, "end": 2.0, "mask": "/cache/m1.mp4", "f": 2.0},
            {"start": 3.0, "end": 5.0, "mask": "/cache/m2.mp4", "f": 2.0},
        ]

    monkeypatch.setattr(_roto, "alpha_for_ranges", mock_alpha_for_ranges)
    monkeypatch.setattr(_roto, "release", lambda emit=None: None)

    kw = {"roto": True, "base": str(tmp_path)}
    res = _roto_js(plan, str(tmp_path / "test.xml"), kw, emit=lambda *a, **k: None, cancel=lambda: False)

    data = json.loads(res)
    assert len(data) == 2
    assert data[0]["mask"] == "/cache/m1.mp4"
    assert data[1]["mask"] == "/cache/m2.mp4"


def test_roto_js_micro_chunk_skipped_without_error(tmp_path, monkeypatch):
    """_roto_js: микро-кусок (< MIN_SEG_SEC) без маски -> ошибки нет."""
    from core import roto as _roto

    plan = {
        "cams": [{"path": str(tmp_path / "cam1.mp4")}],
        "roto": [
            {"ci": 0, "src_start": 0.0, "src_end": 2.0, "ts": 0.0, "te": 2.0, "scale": 100},
            {"ci": 0, "src_start": 2.5, "src_end": 2.55, "ts": 2.5, "te": 2.55, "scale": 100},
        ],
    }

    def mock_alpha_for_ranges(video, ranges, out_dir, **kw):
        # Возвращаем маску только для полноразмерного куска
        return [{"start": 0.0, "end": 2.0, "mask": "/cache/m1.mp4", "f": 2.0}]

    monkeypatch.setattr(_roto, "alpha_for_ranges", mock_alpha_for_ranges)
    monkeypatch.setattr(_roto, "release", lambda emit=None: None)

    kw = {"roto": True, "base": str(tmp_path)}
    res = _roto_js(plan, str(tmp_path / "test.xml"), kw, emit=lambda *a, **k: None, cancel=lambda: False)

    data = json.loads(res)
    assert len(data) == 1
    assert data[0]["mask"] == "/cache/m1.mp4"


def test_roto_js_import_error_raises_roto_failed(tmp_path, monkeypatch):
    """_roto_js: alpha_for_ranges бросает исключение -> ReelsiError с «рото не удалось»."""
    from core import roto as _roto

    plan = {
        "cams": [{"path": str(tmp_path / "cam1.mp4")}],
        "roto": [
            {"ci": 0, "src_start": 0.0, "src_end": 2.0, "ts": 0.0, "te": 2.0, "scale": 100},
        ],
    }

    def mock_alpha_for_ranges(video, ranges, out_dir, **kw):
        raise ImportError("No module named torch")

    monkeypatch.setattr(_roto, "alpha_for_ranges", mock_alpha_for_ranges)
    monkeypatch.setattr(_roto, "release", lambda emit=None: None)

    kw = {"roto": True, "base": str(tmp_path)}
    with pytest.raises(ReelsiError) as exc:
        _roto_js(plan, str(tmp_path / "test.xml"), kw, emit=lambda *a, **k: None, cancel=lambda: False)

    assert "рото не удалось" in str(exc.value)


def test_roto_js_cancelled_propagates(tmp_path, monkeypatch):
    """_roto_js: Cancelled пробрасывается напрямую."""
    from core import roto as _roto

    plan = {
        "cams": [{"path": str(tmp_path / "cam1.mp4")}],
        "roto": [
            {"ci": 0, "src_start": 0.0, "src_end": 2.0, "ts": 0.0, "te": 2.0, "scale": 100},
        ],
    }

    def mock_alpha_for_ranges(video, ranges, out_dir, **kw):
        raise Cancelled("Пользователь нажал Стоп")

    monkeypatch.setattr(_roto, "alpha_for_ranges", mock_alpha_for_ranges)
    monkeypatch.setattr(_roto, "release", lambda emit=None: None)

    kw = {"roto": True, "base": str(tmp_path)}
    with pytest.raises(Cancelled):
        _roto_js(plan, str(tmp_path / "test.xml"), kw, emit=lambda *a, **k: None, cancel=lambda: False)


def test_roto_probe_refuses_unreadable_video(tmp_path, monkeypatch):
    """_probe: ffprobe не запустился/не ответил — отказ с понятным текстом, а не заглушка 0×0."""
    video = str(tmp_path / "cam.mp4")

    def boom(*a, **k):
        raise FileNotFoundError("ffprobe")

    monkeypatch.setattr(roto.subprocess, "run", boom)
    with pytest.raises(ReelsiError) as ei:
        roto._probe(video)
    assert ei.value.code == "roto_probe_failed"
    assert "не удалось прочитать видео камеры для рото" in str(ei.value)
    assert video in str(ei.value)


def test_roto_probe_refuses_stream_without_size(tmp_path, monkeypatch):
    """ffprobe ответил, но размеров нет (не видео): 0×0 дальше не пойдёт — тоже отказ."""
    video = str(tmp_path / "cam.mp4")

    class _Out:
        stdout = "r_frame_rate=25/1\n"

    monkeypatch.setattr(roto.subprocess, "run", lambda *a, **k: _Out())
    with pytest.raises(ReelsiError) as ei:
        roto._probe(video)
    assert ei.value.code == "roto_probe_no_video"


def test_roto_probe_reads_size_and_fps(tmp_path, monkeypatch):
    """Обычный путь не изменился: размеры и частота из ffprobe."""
    video = str(tmp_path / "cam.mp4")

    class _Out:
        stdout = "width=1920\nheight=1080\nr_frame_rate=50/1\n"

    monkeypatch.setattr(roto.subprocess, "run", lambda *a, **k: _Out())
    assert roto._probe(video) == (1920, 1080, 50.0, "50/1")


def _снятие_задания_шпион(monkeypatch):
    """Подменяет `cancel_job` и пишет, по каким меткам он звал. Сервис не трогаем."""
    from core import model_service

    снято: list[str] = []
    monkeypatch.setattr(model_service, "cancel_job", lambda job: снято.append(job) or 1)
    return снято


def test_сбой_одного_веера_не_снимает_чужие_куски(monkeypatch):
    """Кусок 1 упал на `ServiceUnavailable`, кусок 2 уже ушёл в сервис и должен досчитаться.

    Метка задания общая на весь рендер: `cancel_job` по сбою одного веера снимал билеты чужих
    клипов (30.10). Снимаем только по «Стопу». Кусок 2 успевает стартовать до падения куска 1,
    иначе его снял бы `abort` самой конструкцией веера, и тест проверял бы не то.
    Мутация: вернуть `cancel_job(job)` по `abort` без проверки `cancel()` — `снято` непусто, тест красный.
    """
    import threading
    import time

    from core import model_service

    снято = _снятие_задания_шпион(monkeypatch)
    второй_начался = threading.Event()
    посчитано: list[Any] = []

    def send(item):
        if item == 1:
            второй_начался.wait(5)
            raise model_service.ServiceUnavailable("тест: сервис моделей не ответил")
        второй_начался.set()
        time.sleep(1.0)              # дольше тика сторожа (0.5 с): кусок 2 ещё в полёте, когда кусок 1 упал
        return item * 10

    left = roto.fan_out_service([1, 2], send, job="J", cancel=lambda: False,
                                on_done=lambda item, got: посчитано.append((item, got)),
                                on_error=lambda item, ex: pytest.fail(f"лишний отказ: {ex}"))
    assert посчитано == [(2, 20)], "второй кусок должен досчитаться"
    assert left == [1], "упавший кусок уходит в возврат"
    assert снято == [], "сбой одного веера не снимает метку задания"


def test_стоп_снимает_задание(monkeypatch):
    """«Стоп» снимает задание через `cancel_job`, кусок в сервис не уходит.

    Мутация: убрать `cancel_job` из ветки «Стоп» сторожа — `снято` останется пустым, тест красный.
    """
    снято = _снятие_задания_шпион(monkeypatch)
    отправлено: list[Any] = []

    left = roto.fan_out_service([1, 2], lambda item: отправлено.append(item) or item,
                                job="J", cancel=lambda: True,
                                on_done=lambda item, got: None,
                                on_error=lambda item, ex: None)
    assert снято == ["J"]
    assert отправлено == []
    assert left == []


def test_два_веера_одной_метки_второй_досчитывается_после_сбоя_первого(monkeypatch):
    """Регрессия 30.10: два веера с ОДНОЙ меткой job. Первый падает на `ServiceUnavailable` — второй досчитывается.

    Сервис держит метку снятой после `cancel_job`: каждый её вызов отвечает `Cancelled`. Со старым
    кодом сбой первого веера снимал метку, и второй веер терял все свои куски.
    Мутация: `cancel_job(job)` по `abort` — второй веер вернёт `[2, 3]` в возврат, тест красный.
    """
    import time

    from core import model_service

    снятые: set[str] = set()
    monkeypatch.setattr(model_service, "cancel_job", lambda job: снятые.add(job) or 1)

    def send_первый(item):
        if item == 1:
            raise model_service.ServiceUnavailable("тест: сервиса нет")
        time.sleep(1.0)              # кусок 9 ещё в полёте, когда кусок 1 упал — как в рендере
        return item

    def send_второй(item):
        if "J" in снятые:
            raise Cancelled()
        return item

    left1 = roto.fan_out_service([1, 9], send_первый, job="J", cancel=lambda: False,
                                 on_done=lambda item, got: None,
                                 on_error=lambda item, ex: None)
    assert left1 == [1]

    посчитано: list[Any] = []
    left2 = roto.fan_out_service([2, 3], send_второй, job="J", cancel=lambda: False,
                                 on_done=lambda item, got: посчитано.append(item),
                                 on_error=lambda item, ex: pytest.fail(f"лишний отказ: {ex}"))
    assert sorted(посчитано) == [2, 3]
    assert left2 == []
