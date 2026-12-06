# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Самообучение ступени «Голос» по правкам спикера.

Зачем. Владелец правит нарезку руками: `project.json`, который заметно новее `cuts.json`, — это его
итог. Сайдкар `<stem>.voicefeat.npz` (пишет `_voice_stage`) — признаки и куски, которые видела модель.
Из таких клипов учим модель своего спикера. Новая модель берётся, только если на отложенных клипах
этого спикера она не хуже текущей; иначе текущая остаётся. Вся работа — в `ensure_model`, её зовёт
`voice_keep.model_path(speaker)` перед решением.
"""
from __future__ import annotations

import contextlib
import datetime
import glob
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Generator, Sequence

import numpy as np

from core import paths, speakers
from core.app_meta import console_emit, env
from core.fileio import atomic_json_dump, json_load_soft
from core.project_file import read_project
from core.umsg import ReelsiError
from . import voice_keep

MIN_CLIPS = 3          # правленых клипов у спикера, чтобы учиться (и новых среди них — столько же)
HOLDOUT_SHARE = 0.3    # доля самых новых клипов, которые не идут в учебный набор (но идут в проверку)
SPEAKER_BOOST = 3.0    # вес строк учимого спикера относительно каждого другого (его сумма ×3)
SUBSAMPLE = 3          # строки кадров через один: клипы на минуты дают тысячи строк, учим не на всём
OLD_GAP_S = 60.0       # project.json новее cuts.json больше чем на это — ручная доводка (как train_breath)
TRASH = "_reelsi_trash"
FR = voice_keep.FR
N_FEAT = len(voice_keep.FEATURES)


@dataclass
class Clip:
    """Один правленый клип: признаки, куски решения, итог владельца и область учёбы."""
    cid: str                              # стем@время проекта: один и тот же клип после переноса в корзину
    speaker: str                          # ключ профиля, которому клип принадлежит
    mtime: float                          # время project.json
    X: np.ndarray                         # признаки [n, 14] float32 (из сайдкара)
    words: list[dict[str, Any]]
    pieces: list[tuple[float, float]]     # куски решения ДО extend, как в сайдкаре
    owner: list[tuple[float, float]]      # итог владельца, секунды (project.json keep)
    n: int
    R: np.ndarray                         # область учёбы (кадры)
    O: np.ndarray                         # метки владельца по кадрам


# --------------------------------------------------------------------------------------------------
# Пути: модели и состояние — в папке модели; базовый набор — отдельный файл.

def model_dir() -> str:
    """Папка моделей и состояний спикеров: `REELSI_VOICE_MODEL_DIR`, иначе корень репозитория."""
    return os.path.abspath(env("VOICE_MODEL_DIR") or paths.root())


def base_path() -> str:
    """Базовый набор (формат `voice_keep_dataset.npz`): `REELSI_VOICE_BASE` или файл в корне."""
    return os.path.abspath(env("VOICE_BASE") or paths.root("voice_keep_base.npz"))


def model_file(key: str) -> str:
    return os.path.join(model_dir(), "voice_keep_model.%s.json" % key)


def state_file(key: str) -> str:
    return os.path.join(model_dir(), "voice_keep_state.%s.json" % key)


def _current(key: str) -> str:
    """Модель, которой нарезаем сейчас: своя, если уже выучена, иначе общая."""
    path = model_file(key)
    return path if os.path.isfile(path) else voice_keep.GENERAL


# --------------------------------------------------------------------------------------------------
# Данные: правленые клипы всех профилей. Клип — сайдкар рядом с проектом, стем — общий для всех.

def _profile_keys(profiles: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Имя из проекта (`speaker` в project.json) → ключ профиля. Принимаем ключ файла, метку и `_key(метка)`."""
    names: dict[str, str] = {}
    for fk, prof in profiles.items():
        key = speakers._key(prof.get("label") or fk)
        for name in (fk, prof.get("label"), key):
            if name:
                names[str(name)] = key
    return names


def _stems(outdir: str) -> list[str]:
    """Стемы проектов папки результата и её корзины (`_reelsi_trash/<запись>/`)."""
    out = []
    for pat in (os.path.join(outdir, "*.project.json"),
                os.path.join(outdir, TRASH, "*", "*.project.json")):
        for p in sorted(glob.glob(pat)):
            out.append(p[:-len(".project.json")])
    return out


def _load_clip(stem: str, names: dict[str, str]) -> Clip | None:
    """Клип, если он правленый и с сайдкаром VC; иначе None (без ошибки — таких клипов много)."""
    proj = stem + ".project.json"
    cuts = stem + ".cuts.json"
    vf = stem + ".voicefeat.npz"
    if not (os.path.isfile(cuts) and os.path.isfile(vf)):
        return None
    if os.path.getmtime(proj) - os.path.getmtime(cuts) <= OLD_GAP_S:
        return None
    pj = read_project(proj)
    if not pj:
        return None
    key = names.get(str(pj.get("speaker") or ""))
    owner = [(float(a), float(b)) for a, b in (pj.get("keep") or [])]
    if key is None or not owner:
        return None
    try:
        with np.load(vf, allow_pickle=False) as d:
            X = np.asarray(d["X"], dtype=np.float32)
            n = int(d["n"])
            pieces = [(float(a), float(b)) for a, b in np.asarray(d["pieces"]).reshape(-1, 2)]
            words = [{"w": str(t), "start": float(s), "end": float(e)}
                     for t, s, e in zip(d["words_text"], d["words_start"], d["words_end"])]
    except (OSError, ValueError, KeyError):
        return None                       # сайдкар не читается — клип пропускаем, не падаем
    if X.ndim != 2 or X.shape != (n, N_FEAT):
        return None
    R, O = voice_keep.region(words, pieces, owner, n)
    mtime = os.path.getmtime(proj)
    return Clip(cid="%s@%d" % (os.path.basename(stem), int(mtime)), speaker=key, mtime=mtime,
                X=X, words=words, pieces=pieces, owner=owner, n=n, R=R, O=O)


def _scan(profiles: dict[str, dict[str, Any]]) -> list[Clip]:
    """Все правленые клипы всех профилей (по одному разу, даже если папка общая)."""
    names = _profile_keys(profiles)
    seen_dirs: set[str] = set()
    clips: list[Clip] = []
    for prof in profiles.values():
        outdir = str(prof.get("outdir") or "").strip()
        if not outdir or outdir in seen_dirs or not os.path.isdir(outdir):
            continue
        seen_dirs.add(outdir)
        for stem in _stems(outdir):
            clip = _load_clip(stem, names)
            if clip is not None:
                clips.append(clip)
    return clips


def _rows(clip: Clip) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Строки для обучения: кадры области учёбы через один."""
    X = clip.X[clip.R][::SUBSAMPLE]
    y = clip.O[clip.R][::SUBSAMPLE].astype(np.int64)
    return X, y, np.full(len(y), clip.speaker, dtype=object)


def _base_rows() -> list[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Базовый набор владельца, если он лежит на месте (формат `voice_keep_dataset.npz`)."""
    path = base_path()
    if not os.path.isfile(path):
        return []
    with np.load(path, allow_pickle=False) as d:
        X = np.asarray(d["X"], dtype=np.float32)[::SUBSAMPLE]
        y = np.asarray(d["y"]).astype(np.int64)[::SUBSAMPLE]
        spk = np.asarray(d["speaker"]).astype(object)[::SUBSAMPLE]
    return [(X, y, spk)]


def _stack(parts: Sequence[tuple[np.ndarray, np.ndarray, np.ndarray]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    X = np.concatenate([p[0] for p in parts])
    y = np.concatenate([p[1] for p in parts])
    g = np.concatenate([p[2] for p in parts])
    return X, y, g


def _weights(groups: np.ndarray, target: str) -> np.ndarray:
    """Каждый спикер в сумме весит поровну; учимый спикер — ×SPEAKER_BOOST (его сумма — втрое больше).

    Веса нормирует сам `voice_keep.train`; здесь важно только соотношение между группами.
    """
    keys, inv, counts = np.unique(groups, return_inverse=True, return_counts=True)
    w = 1.0 / counts[inv]
    return np.where(groups == target, w * SPEAKER_BOOST, w)


# --------------------------------------------------------------------------------------------------
# Оценка: цена ошибок на отложенных клипах — та же мера, что у стенда (`voice_keep.cost`).

def _cost(mdl: dict[str, Any], clips: Sequence[Clip]) -> float:
    total = np.zeros(5)
    for c in clips:
        p = voice_keep.predict(c.X, mdl)
        ext = voice_keep.extend(c.pieces, c.words, c.n * FR)
        s0, e0 = voice_keep.runs(voice_keep.mask(ext, c.n))
        kept = voice_keep.post(p >= voice_keep.POST[0], list(zip(s0.tolist(), e0.tolist())),
                               voice_keep.POST[2], voice_keep.POST[3], voice_keep.POST[1], c.n)
        total = total + voice_keep.errors(kept, c.O, c.R, c.words, c.n)
    return voice_keep.cost(total)


# --------------------------------------------------------------------------------------------------
# Замок на спикера: две нарезки одного спикера разом — вторая ждёт и берёт готовую модель.
# Образец — `core/gpulock.gpu_lock` (тот не трогаем): открыть файл, неблокирующая блокировка, ожидание 0.5 с.

@contextlib.contextmanager
def _speaker_lock(key: str, emit: Callable[..., Any]) -> Generator[None, None, None]:
    folder = model_dir()
    os.makedirs(folder, exist_ok=True)
    fh = open(os.path.join(folder, "voice_learn.%s.lock" % key), "a+b")
    waited = 0.0
    warned = False
    try:
        while True:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    getattr(msvcrt, "locking")(fh.fileno(), getattr(msvcrt, "LK_NBLCK"), 1)
                else:
                    import fcntl
                    getattr(fcntl, "flock")(fh.fileno(), getattr(fcntl, "LOCK_EX") | getattr(fcntl, "LOCK_NB"))
                break
            except OSError:                # замок держит другая нарезка этого спикера — ждём
                time.sleep(0.5)
                waited += 0.5
                if waited > 1.0 and not warned:
                    warned = True
                    emit("  голос: жду, пока другая нарезка этого спикера обучит модель")
        yield
    finally:
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                getattr(msvcrt, "locking")(fh.fileno(), getattr(msvcrt, "LK_UNLCK"), 1)
            else:
                import fcntl
                getattr(fcntl, "flock")(fh.fileno(), getattr(fcntl, "LOCK_UN"))
        except OSError:
            pass                           # замок снимется вместе с файлом, если разблокировка не вышла
        fh.close()


# --------------------------------------------------------------------------------------------------
# Обучение и решение «не хуже».

def _read_state(key: str) -> dict[str, Any]:
    st = json_load_soft(state_file(key), {})
    return st if isinstance(st, dict) else {}


def _learn(key: str, label: str, mine: list[Clip], clips: list[Clip],
           emit: Callable[..., Any]) -> str:
    """Учиться по правкам спикера. Возвращает путь к модели, которой нарезаем дальше."""
    t0 = time.time()
    own = sorted(mine, key=lambda c: c.mtime)                  # от старых к новым
    h = max(1, round(HOLDOUT_SHARE * len(own)))
    hold, train_own = own[-h:], own[:-h]
    others = [c for c in clips if c.speaker != key]
    base = _base_rows()

    # Кандидат — на учебном наборе (без отложенных своих клипов), затем сравнение на отложенных.
    parts = [_rows(c) for c in train_own + others] + base
    if not parts or sum(len(p[1]) for p in parts) < 50:
        return _current(key)
    X, y, g = _stack(parts)
    candidate = voice_keep.train(X, y, _weights(g, key))
    current = voice_keep.load_model(_current(key))
    old_cost = _cost(current, hold)
    new_cost = _cost(candidate, hold)
    accepted = new_cost <= old_cost                             # «не хуже»: при равенстве берём новую

    today = datetime.date.today().isoformat()
    if accepted:
        # Итоговая модель — на всех правленых клипах (с отложенными). Записываем через core/fileio.
        X, y, g = _stack([_rows(c) for c in own + others] + base)
        final = voice_keep.train(X, y, _weights(g, key))
        final["meta"] = {"clips": [c.cid for c in own], "cost": [old_cost, new_cost], "date": today}
        atomic_json_dump(model_file(key), final, separators=(",", ":"))
    path = model_file(key) if accepted else _current(key)

    dt = time.time() - t0
    atomic_json_dump(state_file(key), {
        "seen": sorted(c.cid for c in own), "decision": "принята" if accepted else "осталась прежняя",
        "date": today, "cost_old": old_cost, "cost_new": new_cost, "clips": len(own)},
        indent=1)
    emit("  голос: модель спикера {name} — {verdict}: цена на отложенных {old:.2f} → {new:.2f} "
         "({k} клипов, {t:.0f} с)",
         name=label, verdict="принята" if accepted else "осталась прежняя",
         old=old_cost, new=new_cost, k=len(own), t=dt)
    return path


def ensure_model(speaker: str | None, emit: Callable[..., Any] = console_emit) -> str:
    """Путь к модели ступени для спикера: выученная (если есть новые правленые клипы) или текущая.

    Без спикера или без профиля — общая модель. Учиться — только когда у спикера ≥ MIN_CLIPS правленых
    клипов и ≥ MIN_CLIPS среди них не учтённых раньше (`seen` в состоянии). Сбой обучения не валит
    нарезку: берём текущую модель и пишем причину в журнал.
    """
    if not speaker:
        return voice_keep.GENERAL
    prof = speakers.load(speaker)
    if prof is None:
        return voice_keep.GENERAL
    label = str(prof.get("label") or speaker)
    key = speakers._key(label)
    with _speaker_lock(key, emit):
        clips = _scan(speakers.all_speakers())
        mine = [c for c in clips if c.speaker == key]
        seen = set(_read_state(key).get("seen") or [])
        new = [c for c in mine if c.cid not in seen]
        if len(mine) < MIN_CLIPS or len(new) < MIN_CLIPS:
            return _current(key)
        try:
            return _learn(key, label, mine, clips, emit)
        except ReelsiError:
            raise
        except Exception as ex:           # обучение не удалось — нарезка идёт на текущей модели
            emit("  голос: самообучение не выполнено ({err}), берём текущую модель", err=type(ex).__name__)
            return _current(key)
