# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Трек положения головы спикера по маске человека RVM.

Использует Robust Video Matting (core.roto) на участках показа Камеры 1:
на каждом кадре находит центр верхней полосы (12% высоты) силуэта человека.
Результат кэшируется в сайдкар <стем>.head.json рядом с XML.
"""
from __future__ import annotations
import contextlib
import contextvars
import json
import os
import subprocess
import uuid
from typing import TYPE_CHECKING, Any, Callable, Iterator, Sequence, Mapping

if TYPE_CHECKING:  # только для аннотации hx_from_mask: numpy здесь грузится лениво
    import numpy as np

from core import fileio, model_service, roto
from core.app_meta import wrap_emit
from core.xml2ae.parse import Cancelled
from core.umsg import ReelsiError, umsg
from core.applog import get_logger

log = get_logger(__name__)


def cam1_ranges(cams: Sequence[Mapping[str, Any]], fps: float | int | None, cam: int = 1) -> list[tuple[float, float]]:
    """Участки исходника Камеры cam (1 или 2), реально показываемые в монтаже (сек): [(in_s, out_s), ...]."""
    idx = cam - 1
    if not cams or len(cams) <= idx or not cams[idx].get("clips"):
        return []
    fps0 = float(fps or 60)
    ranges = []
    for cl in cams[idx].get("clips", []):
        if len(cl) > 4 and cl[4] and cl[1] > cl[0]:
            in_s = cl[2] / fps0
            dur_s = (cl[1] - cl[0]) / fps0
            ranges.append((in_s, in_s + dur_s))
    return ranges



def merge_ranges(ranges: Sequence[Any]) -> list[tuple[float, float]]:
    """Слить перекрывающиеся и смежные диапазоны [(a, b), ...]."""
    if not ranges:
        return []
    cleaned = [(float(a), float(b)) for a, b in ranges if float(b) > float(a)]
    if not cleaned:
        return []
    sorted_r = sorted(cleaned, key=lambda r: (r[0], r[1]))
    merged = [list(sorted_r[0])]
    for cur_a, cur_b in sorted_r[1:]:
        if cur_a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], cur_b)
        else:
            merged.append([cur_a, cur_b])
    return [(r[0], r[1]) for r in merged]


def ranges_cover(cached_ranges: Sequence[Any], requested_ranges: Sequence[Any], eps: float = 0.05) -> bool:
    """Проверить, что cached_ranges полностью покрывают requested_ranges."""
    merged_cached = merge_ranges(cached_ranges)
    merged_req = merge_ranges(requested_ranges)
    for req_a, req_b in merged_req:
        covered = False
        for c_a, c_b in merged_cached:
            if c_a <= req_a + eps and c_b >= req_b - eps:
                covered = True
                break
        if not covered:
            return False
    return True


# Ширина головы, если в разборе её нет (старые cams.json и треки без третьего числа).
# Замер 2026-10-11 на подкасте владельца: лицо в общем плане ≈ 0.045 ширины кадра.
HEAD_HW_DEFAULT = 0.045


def head_hw(head: Any) -> float:
    """Ширина головы (доля ширины кадра) из [hx, top, hw]; у двухэлементной головы — запасное значение."""
    if len(head) >= 3 and head[2] is not None:
        return float(head[2])
    return HEAD_HW_DEFAULT


def heads_from_mask(mask: Any, min_sep: float = 0.08, min_prom: float = 0.04, smooth: float = 0.02) -> list[list[float]]:
    """Головы по профилю верхней кромки маски: [[hx, top, hw], ...] в долях кадра, слева направо.

    Фигуры, сидящие рядом, часто сливаются в одно пятно маски (общее тело-стол снизу),
    поэтому компоненты связности тут не годятся: берём профиль — для каждого столбца
    индекс самой верхней строки маски (h, если столбец пуст), сглаженный скользящим
    средним. Головы — локальные минимумы профиля («макушки»). Макушка засчитывается,
    если выступает над седловиной не меньше min_prom*h: выступ = меньший из двух
    подъёмов профиля от макушки до более высокой точки (или до края кадра) по обе
    стороны. Одностороннее «ребро» (шум в пиксель над плечом) проходит только один
    подъём и отсеивается. Две макушки ближе min_sep*w друг к другу — остаётся более высокая.
    Центр головы — середина плато: непрерывного участка, где профиль не ниже
    вершины на 0.03*h.

    Ширина hw — ширина связного отрезка маски, который содержит центр головы, в строке
    top + 0.04*h (чуть ниже макушки, где голова самая широкая). Окно лица для рта строится
    по ней, а не по расстоянию между головами: иначе в общем плане окно захватывает руки
    и грудь соседа (замер 2026-10-11, 1920×1080: правильное окно 0.045·W давало разделение,
    окно 0.06·W — нет). Если в строке нет маски, берётся HEAD_HW_DEFAULT.
    """
    import numpy as np

    m = np.asarray(mask).astype(bool)
    if m.ndim != 2 or m.size == 0 or not m.any():
        return []
    h, w = m.shape
    top = np.where(m.any(axis=0), np.argmax(m, axis=0), h).astype(float)
    k = max(1, int(smooth * w))
    pad_l = k // 2
    q = np.convolve(np.pad(top, (pad_l, k - 1 - pad_l), mode="edge"), np.ones(k) / k, mode="valid")
    q = np.round(q, 6)

    # Вершины: плато локальных минимумов q (вершина — там, где профиль идёт вверх по
    # обе стороны). Край кадра вершину не закрывает; ровный профиль без подъёмов — не вершина.
    cands = []
    i = 0
    while i < w:
        j = i
        while j + 1 < w and q[j + 1] == q[i]:
            j += 1
        if not (i == 0 and j == w - 1):
            left_ok = i == 0 or q[i - 1] > q[i]
            right_ok = j == w - 1 or q[j + 1] > q[i]
            if left_ok and right_ok:
                cands.append((i + j) // 2)
        i = j + 1

    def prom(c: int) -> float:
        # По каждой стороне — подъём профиля от вершины до первой более высокой точки
        # (или до края); берём меньший. Сторона, пустая из-за края, не считается.
        qc = q[c]
        best = float("inf")
        for step in (-1, 1):
            i = c + step
            if not 0 <= i < w:
                continue
            saddle = qc
            while 0 <= i < w and q[i] >= qc:
                saddle = max(saddle, q[i])
                i += step
            best = min(best, saddle - qc)
        return best

    thr = min_prom * h
    order = sorted((c for c in cands if prom(c) >= thr), key=lambda c: (q[c], c))
    sep = min_sep * w
    kept: list[int] = []
    for c in order:
        if all(abs(c - o) >= sep for o in kept):
            kept.append(c)

    out: list[list[float]] = []
    for c in kept:
        lo = hi = c
        while lo - 1 >= 0 and q[lo - 1] <= q[c] + 0.03 * h:
            lo -= 1
        while hi + 1 < w and q[hi + 1] <= q[c] + 0.03 * h:
            hi += 1
        mid = int(round((lo + hi) / 2.0))
        hw = _mask_head_width(m, int(top[c]) + int(round(0.04 * h)), mid)
        out.append([round((lo + hi) / 2.0 / w, 4), round(float(top[c]) / h, 4), round(hw, 4)])
    out.sort(key=lambda p: p[0])
    return out


def _mask_head_width(m: Any, row: int, col: int) -> float:
    """Ширина связного отрезка маски в строке row, содержащего col (доля ширины кадра).

    col не в маске — берётся ближайший пиксель маски в той же строке. Если строка пуста —
    HEAD_HW_DEFAULT: голова без ширины не должна превращаться в окно нулевой ширины."""
    import numpy as np

    h, w = m.shape
    if not 0 <= row < h:
        row = min(max(row, 0), h - 1)
    line = m[row]
    xs = np.flatnonzero(line)
    if xs.size == 0:
        return HEAD_HW_DEFAULT
    j = int(xs[np.argmin(np.abs(xs - col))])
    left = right = j
    while left - 1 >= 0 and line[left - 1]:
        left -= 1
    while right + 1 < w and line[right + 1]:
        right += 1
    return (right - left + 1) / float(w)


def hx_from_mask(mask: "np.ndarray") -> float | None:
    """Позиция головы (доля ширины) по булевой маске кадра: центр верхней полосы 12 % высоты силуэта.

    Вынесено из track() в функцию, чтобы метрику головы можно было сверить с масками рото
    без трекинга (стенд tools/bench_render_pre.py). Логика и округление — побайтово прежние:
    на них держится формат .head.json.
    """
    import numpy as np

    if not np.any(mask):
        return None
    oh, ow = mask.shape
    ys, xs = np.where(mask)
    top = int(ys.min())
    stripe = (ys >= top) & (ys < top + 0.12 * oh)
    stripe_xs = xs[stripe]
    if len(stripe_xs) == 0:
        return None
    return round(float(np.mean(stripe_xs)) / ow, 4)


def track(video: str, ranges: Sequence[Any], emit: Callable[..., Any] | None = None, cancel: Callable[[], bool] | None = None, fps: int = 10, heads: bool = False, release: bool = True, device: str | None = None) -> dict[str, Any]:
    """RVM-трекинг головы спикера по участкам исходника ranges ([(a, b), ...]).

    На кадр: alpha > 0.5, верхняя строка силуэта top, полоса [top, top + 0.12*h),
    hx = среднее X пикселей полосы / w. Нет человека — hx = None.
    Ответ: {"v": 1, "fps": 10, "w": w_src, "h": h_src, "pts": [[t_src, hx], ...]}.
    heads=True: каждая точка — [t_src, hx, heads_from_mask(маска)], в ответе "heads": True.
    Без heads ответ и формат точек прежние (на них держится кэш .head.json).
    release=False — модель не выгружать по окончании: её делит сервис моделей между
    параллельными вызовами, и выгрузка одного вызова выбила бы её у остальных.
    device — устройство RVM ('cuda'|'cpu'|None = как в настройках).
    """
    emit = wrap_emit(emit)
    video = os.path.abspath(video)
    w_src, h_src, _, _ = roto._probe(video)
    if not w_src or not h_src:
        raise RuntimeError(f"ffprobe не отдал размеры видео: {video}")

    if cancel and cancel():
        raise Cancelled()

    merged = merge_ranges(ranges)
    extra: dict[str, Any] = {"heads": True} if heads else {}
    if not merged:
        return {"v": 1, "fps": fps, "w": w_src, "h": h_src, "pts": [], **extra}

    import numpy as np
    import torch

    ow = 432
    oh = int(round((h_src * 432.0 / w_src) / 2.0)) * 2
    frame_bytes = ow * oh * 3

    model, dev, dtype = roto._load(device)
    downsample_ratio = 0.5
    chunk = 8 if dev == "cuda" else 2
    pts = []

    try:
        with torch.inference_mode():
            for a, b in merged:
                if cancel and cancel():
                    raise Cancelled()
                rec = [None] * 4
                dec = ["ffmpeg", "-v", "error"]
                if dev == "cuda" and roto._nvdec_ok(video):
                    dec += ["-hwaccel", "cuda"]
                dec += [
                    "-ss", f"{a:.3f}",
                    "-to", f"{b:.3f}",
                    "-i", video,
                    "-vf", f"fps={fps},scale=432:-2",
                    "-f", "rawvideo",
                    "-pix_fmt", "rgb24",
                    "pipe:1",
                ]
                p_dec = subprocess.Popen(dec, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         bufsize=frame_bytes * (chunk + 1))
                frame_idx = 0
                try:
                    for batch in roto.iter_frames(p_dec.stdout, frame_bytes, chunk):
                        if cancel and cancel():
                            raise Cancelled()
                        frames = [np.frombuffer(raw, np.uint8).reshape(oh, ow, 3) for raw in batch]
                        src = torch.from_numpy(np.stack(frames)).to(dev)
                        src = src.permute(0, 3, 1, 2).unsqueeze(0).to(dtype).div_(255)
                        _fgr, pha, *rec = model(src, *rec, downsample_ratio)
                        alphas = (pha[0, :, 0] > 0.5).cpu().numpy()
                        for t_idx in range(len(frames)):
                            mask = alphas[t_idx]
                            t_src = round(a + (frame_idx + t_idx) / float(fps), 4)
                            hx = hx_from_mask(mask)
                            if heads:
                                pts.append([t_src, hx, heads_from_mask(mask)])
                            else:
                                pts.append([t_src, hx])
                        frame_idx += len(frames)
                finally:
                    try:
                        if p_dec.poll() is None:
                            p_dec.kill()
                        p_dec.wait(timeout=5)
                    except ReelsiError: raise
                    except Exception:
                        pass  # декодер уже мёртв — wait не нужен
                    if p_dec.stdout:
                        try:
                            p_dec.stdout.close()
                        except ReelsiError: raise
                        except OSError:
                            pass  # поток уже закрыт
    finally:
        if release:
            try:
                roto.release(emit=emit)
            except ReelsiError: raise
            except Exception as ex:
                log.warning("RVM не выгрузился после трекинга головы: %s — "
                            "видеопамять остаётся занятой", ex)

    return {"v": 1, "fps": fps, "w": w_src, "h": h_src, "pts": pts, **extra}


def head_cache_path(xml_path: str, cam: int = 1) -> str:
    """Путь к сайдкару трека головы: .head.json для Камеры 1, .head{cam}.json для остальных."""
    suffix = ".head.json" if cam == 1 else f".head{cam}.json"
    return os.path.splitext(xml_path)[0] + suffix


def load_cached(xml_path: str | None, video: str, ranges: Sequence[Any] | None = None, cam: int = 1) -> dict[str, Any] | None:
    """Проверить валидность сайдкара трека головы и вернуть данные или None.

    Годен, если файл существует, v == 1, путь, размер и mtime видео совпадают.
    Если переданы ranges — кэш годен, только если cached['ranges'] покрывают ranges.
    """
    if not xml_path or not video:
        return None
    video = os.path.abspath(video)
    if not os.path.isfile(video):
        return None
    head_path = head_cache_path(xml_path, cam)
    if not os.path.isfile(head_path):
        return None
    data = fileio.json_load_soft(head_path)
    if (
        isinstance(data, dict)
        and data.get("v") == 1
        and os.path.abspath(data.get("video", "")) == video
        and data.get("size") == os.path.getsize(video)
        and abs(data.get("mtime", 0) - os.path.getmtime(video)) < 1e-4
    ):
        if ranges is not None:
            if not ranges_cover(data.get("ranges", []), ranges):
                return None
        return data
    return None


def _track_via_service(video: str, merged: Sequence[tuple[float, float]], fps: int,
                       cancel: Callable[[], bool], emit: Callable[..., Any],
                       heads: bool = False) -> dict[str, Any]:
    """Трек головы через сервис моделей: каждый слитый участок — отдельным вызовом, разом.

    Сервис сам решает, сколько участков считать одновременно. Склейка `pts` в порядке участков
    даёт тот же результат, что один последовательный `track()`: там рекуррентное состояние RVM
    обнуляется на каждом участке. Сервис недоступен — `ReelsiError` с причиной: запасного пути нет
    (решение владельца, 30.10), `track()` в процессе клиента не зовётся (он грузит RVM сюда).
    Пустой `merged` сюда не передают: вызывающие берут пустой трек через `track()` сами.
    `heads` — как у `track(heads=...)`: макушки в точках, для голов подкаста.
    """
    job = model_service.current_job() or "rvm-" + uuid.uuid4().hex[:12]
    items = [(k, a, b) for k, (a, b) in enumerate(merged)]
    got: dict[int, dict[str, Any]] = {}
    reasons: list[str] = []      # причина отказа сервиса — в текст ошибки задачи

    def send(item: tuple[int, float, float]) -> dict[str, Any]:
        _k, a, b = item
        try:
            return model_service.rvm_head(video, [(a, b)], fps, None, job, heads=heads)
        except model_service.ServiceUnavailable as ex:
            reasons.append(str(ex))
            raise

    def on_done(item: tuple[int, float, float], track_res: dict[str, Any]) -> None:
        got[item[0]] = track_res

    def on_error(_item: tuple[int, float, float], ex: BaseException) -> None:
        raise ex                       # отказ счёта — как у локального `track`: наверх

    roto.fan_out_service(items, send, job=job, cancel=cancel, on_done=on_done, on_error=on_error)
    if len(got) < len(merged):         # не все участки посчитаны: «Стоп» или сервис недоступен
        if cancel():
            raise Cancelled()          # «Стоп» — не «сервиса нет»: считать здесь нельзя
        # Без причины и без «Стопа» — вызов снят веером из-за другого участка, а не «не ответил».
        why = reasons[0] if reasons else "вызов снят, сервис моделей отказал другому участку"
        raise ReelsiError(umsg("head_no_service",
                               "сервис моделей не запустился: {why} — трек головы не посчитан",
                               why=why))
    pts: list[Any] = []
    for k in range(len(merged)):
        pts.extend(got[k]["pts"])
    return {**got[0], "pts": pts}


# Приёмник хода счёта для очереди заданий: сборка рендера ставит его на время своей сборки, а
# трек сообщает, что считает голову ("head") и что закончил (""). Контекстная переменная, а не
# аргумент: трек зовут и через превью, и через сборку, тащить приёмник через все сигнатуры незачем.
# Сборка идёт в одном потоке, поэтому переменная доходит до самого счёта.
_STEP_SINK: contextvars.ContextVar[Callable[[str], Any] | None] = contextvars.ContextVar(
    "reelsi_head_step_sink", default=None)


@contextlib.contextmanager
def step_scope(sink: Callable[[str], Any] | None) -> Iterator[None]:
    """Приёмник хода счёта на время одной сборки клипа (см. `_STEP_SINK`)."""
    token = _STEP_SINK.set(sink)
    try:
        yield
    finally:
        _STEP_SINK.reset(token)


def _report_step(code: str) -> None:
    """Сообщить приёмнику ход счёта; без приёмника (подкаст, CLI) — молча."""
    sink = _STEP_SINK.get()
    if sink is not None:
        sink(code)


def load_or_track(xml_path: str | None, video: str, ranges: Sequence[Any], emit: Callable[..., Any] | None = None, cancel: Callable[[], bool] | None = None, fps: int = 10, cam: int = 1) -> dict[str, Any]:
    """Загрузить трек из сайдкара или посчитать заново и сохранить.

    Ход в очередь сообщаем только при счёте: из кэша считать нечего, и подпись «считаю трекинг»
    там врала бы. Сообщение «конец» уходит и при сбое счёта, иначе подпись осталась бы навсегда.
    """
    emit = wrap_emit(emit)
    video = os.path.abspath(video)
    if not os.path.isfile(video):
        raise FileNotFoundError(f"Видео не найдено: {video}")
    size = os.path.getsize(video)
    mtime = os.path.getmtime(video)
    head_path = head_cache_path(xml_path, cam) if xml_path else None
    merged_ranges = merge_ranges(ranges)

    cached = load_cached(xml_path, video, ranges=merged_ranges, cam=cam)
    if cached is not None:
        if head_path:
            emit("  · трек головы: из кэша {path}", path=os.path.basename(head_path))
        return cached

    emit(f"  · трек головы Камеры {cam} (RVM)...")
    _report_step("head")
    try:
        if merged_ranges:
            res = _track_via_service(video, merged_ranges, fps, cancel or (lambda: False), emit)
        else:
            # Пусто — нечего считать: `track` вернёт пустой трек раньше загрузки модели.
            res = track(video, merged_ranges, emit=emit, cancel=cancel, fps=fps)
    finally:
        _report_step("")
    data = dict(res)
    data["video"] = video
    data["size"] = size
    data["mtime"] = mtime
    data["ranges"] = [list(r) for r in merged_ranges]

    if head_path:
        # Битый сайдкар (load_cached выше отдал None) откладываем, а не затираем: молчаливая
        # перезапись убрала бы файл, по которому видно, что с ним было не так.
        bad = fileio.quarantine_unreadable(head_path, valid=lambda d: isinstance(d, dict))
        if bad:
            log.warning("трек головы не прочитан — отложен в %s", bad)
        fileio.atomic_text_write(head_path, json.dumps(data, ensure_ascii=False, indent=2))
        emit("  · сохранён трек головы {path}", path=os.path.basename(head_path))
    return data


def head_at(pts: Sequence[Any], t: float) -> float | None:
    """Линейная интерполяция, провалы (None) перешагиваются, за краями — ближайшее значение."""
    if not pts:
        return None
    valid = [(float(p[0]), float(p[1])) for p in pts if len(p) >= 2 and p[1] is not None]
    if not valid:
        return None
    if t <= valid[0][0]:
        return valid[0][1]
    if t >= valid[-1][0]:
        return valid[-1][1]
    lo, hi = 0, len(valid) - 1
    while lo < hi - 1:
        mid = (lo + hi) // 2
        if valid[mid][0] <= t:
            lo = mid
        else:
            hi = mid
    t0, v0 = valid[lo]
    t1, v1 = valid[hi]
    if t1 <= t0:
        return v0
    return v0 + (v1 - v0) * (t - t0) / (t1 - t0)
