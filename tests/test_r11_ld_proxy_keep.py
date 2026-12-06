# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Защита прокси черновика и превью от авто-уборки _tmp.

В _tmp сосуществуют два кэша:
- pv_*.mp4 — превью-прокси плеера (build_preview_proxy);
- proxy_<hash>.mp4 — 720p-прокси черновика (_proxy_path).
Авто-очистка clean_tmp(outdir, proxies=False) перед новой нарезкой обязана беречь ЖИВЫЕ
прокси обоих видов (у них есть паспорт, и исходник на месте), иначе каждая нарезка сбрасывала
бы кэш черновика и замедляла последующие рендеры на десятки секунд. Сироты (без паспорта)
уходят — это и есть уборка. При ручной уборке clean_tmp(outdir, proxies=True) удаляются все.
Размер живых прокси — classify_tmp(outdir)["live"]["bytes"] (он включает паспорта).
"""
from core import draftrender


def _live_proxy(tdir, name, src, data):
    """Прокси с паспортом, как его пишет сборщик: иначе это сирота и тест проверял бы не то."""
    p = tdir / name
    p.write_bytes(data)
    draftrender._write_passport(str(p), str(src))
    return p


def _src(tmp_path):
    s = tmp_path / "cam.mp4"
    s.write_bytes(b"\0" * 1024)
    return s


def test_clean_tmp_keeps_both_proxy_types(tmp_path):
    """По умолчанию clean_tmp оставляет живые pv_*.mp4 и proxy_*.mp4 (и их паспорта), удаляя остальной мусор."""
    tdir = tmp_path / "_tmp"
    tdir.mkdir()
    src = _src(tmp_path)

    pv = _live_proxy(tdir, "pv_a.mp4", src, b"preview_data_123")  # 16 bytes

    draft = _live_proxy(tdir, "proxy_0123456789ab.mp4", src, b"draft_proxy_data_456")  # 20 bytes

    junk = tdir / "junk.wav"
    junk.write_bytes(b"junk_audio_bytes")  # 16 bytes

    freed = draftrender.clean_tmp(str(tmp_path), emit=lambda *a, **k: None, proxies=False)

    assert pv.is_file(), "pv_a.mp4 должен сохраниться"
    assert draft.is_file(), "proxy_*.mp4 должен сохраниться при авто-уборке"
    assert (tdir / "pv_a.mp4.src.json").is_file(), "паспорт живого прокси должен сохраниться"
    assert not junk.exists(), "junk.wav должен быть удалён"
    assert freed == 16


def test_clean_tmp_removes_all_proxies_when_proxies_true(tmp_path):
    """При явной уборке (proxies=True) удаляются оба вида прокси, их паспорта и весь _tmp."""
    tdir = tmp_path / "_tmp"
    tdir.mkdir()
    src = _src(tmp_path)

    pv = _live_proxy(tdir, "pv_a.mp4", src, b"preview_data_123")  # 16 bytes

    draft = _live_proxy(tdir, "proxy_0123456789ab.mp4", src, b"draft_proxy_data_456")  # 20 bytes

    junk = tdir / "junk.wav"
    junk.write_bytes(b"junk_audio_bytes")  # 16 bytes
    pp = sum((tdir / n).stat().st_size for n in ("pv_a.mp4.src.json", "proxy_0123456789ab.mp4.src.json"))

    freed = draftrender.clean_tmp(str(tmp_path), emit=lambda *a, **k: None, proxies=True)

    assert not pv.exists(), "pv_*.mp4 должен быть удалён при proxies=True"
    assert not draft.exists(), "proxy_*.mp4 должен быть удалён при proxies=True"
    assert not junk.exists(), "junk.wav должен быть удалён"
    assert not tdir.exists(), "папка _tmp должна быть очищена полностью"
    assert freed == 16 + 20 + 16 + pp


def test_live_size_counts_both_proxy_types(tmp_path):
    """Живые прокси обоих видов считаются вместе; сторонние файлы и сироты — нет."""
    tdir = tmp_path / "_tmp"
    tdir.mkdir()
    src = _src(tmp_path)

    _live_proxy(tdir, "pv_a.mp4", src, b"a" * 100)

    _live_proxy(tdir, "proxy_0123456789ab.mp4", src, b"b" * 250)

    (tdir / "junk.wav").write_bytes(b"c" * 500)
    (tdir / "pv_sirota.mp4").write_bytes(b"d" * 700)  # без паспорта — сирота, не живой
    pp = sum((tdir / n).stat().st_size for n in ("pv_a.mp4.src.json", "proxy_0123456789ab.mp4.src.json"))

    live = draftrender.classify_tmp(str(tmp_path))["live"]["bytes"]
    assert live == 350 + pp, f"живые прокси должны весить 350 + паспорта {pp}, а вышло {live}"
