# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Обучение общей модели ступени «Голос» -> data/voice_keep_model.json.

Вход — набор признаков стенда (`X`, `y`, `speaker`, `features`), он личный и в git не
кладётся. Веса: каждый спикер весит одинаково (w = 1 / строк спикера), иначе самый
говорливый спикер выдавил бы остальных.

    python tools/train_voice_keep.py --data <voice_keep_dataset.npz> [--out <json>]

Печатает число строк и спикеров, время обучения и размер JSON. JSON больше 3 МБ — стоп:
модель в git не кладём, решает владелец.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import paths  # noqa: E402
from core.fileio import atomic_json_dump  # noqa: E402
from core.gigaam_cut import voice_keep as vk  # noqa: E402
from core.umsg import ReelsiError  # noqa: E402

MAX_JSON_BYTES = 3 * 1024 * 1024


def main(argv: list[str] | None = None) -> int:
    try:  # консоль Windows — cp1252: строки на русском упали бы на первом print
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass  # поток без reconfigure (перенаправлен): печатаем как есть
    ap = argparse.ArgumentParser(description="Обучить общую модель ступени «Голос».")
    ap.add_argument("--data", required=True, help="npz с X, y, speaker, features")
    ap.add_argument("--out", default=paths.data("voice_keep_model.json"))
    args = ap.parse_args(argv)

    d = np.load(args.data, allow_pickle=False)
    feats = [str(f) for f in d["features"]]
    if feats != vk.FEATURES:
        raise ReelsiError("voice_keep: признаки набора не совпадают с FEATURES — пересобери набор")
    X, y, spk = d["X"], d["y"], d["speaker"]
    _, inv, counts = np.unique(spk, return_inverse=True, return_counts=True)
    w = 1.0 / counts[inv]
    print("строк: %d, спикеров: %d" % (len(X), len(counts)), flush=True)

    t0 = time.time()
    mdl = vk.train(X, y, w)
    print("обучение: %.1f с" % (time.time() - t0), flush=True)

    atomic_json_dump(args.out, mdl, separators=(",", ":"))
    size = os.path.getsize(args.out)
    print("модель: %s, %.2f МБ, деревьев %d" % (args.out, size / 1048576, len(mdl["trees"])), flush=True)
    if size > MAX_JSON_BYTES:
        print("СТОП: JSON больше 3 МБ — модель не для git, решает владелец", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ReelsiError as e:
        from core.umsg import cli_error
        cli_error(e)
