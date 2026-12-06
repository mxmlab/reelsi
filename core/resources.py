# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Планировщик ресурсов: сколько вызовов какого потребителя пускать одновременно.

Зачем. Сервис моделей становится сервисом ресурсов: один процесс решает, сколько
вызовов модели, RVM или (позже) копий After Effects идут разом. Решение принимается
по ЖИВОЙ мере свободной видеопамяти и памяти и по ЦЕНЕ потребителя, замеренной на
этой машине. Констант цены в коде нет: на другой карте или драйвере числа меняются
сами, потому что профиль привязан к ключу машины и учится заново при его смене.

Правила допуска (см. Scheduler.admit):
- вызов идёт, только если он голова очереди (сначала выше приоритет, потом порядок
  прихода) и если после его цены останется запас памяти (VRAM_RESERVE_MIB,
  RAM_RESERVE_MIB). Голова, которой не хватает памяти, держит очередь: иначе
  рендер AE с высоким приоритетом обгоняли бы мелкие вызовы и не дождались бы никогда;
- незнакомый потребитель (ни одного замера) идёт один, без соседей: его цену ещё не
  знаем, а сосед съест память незамеченным;
- допущенный вызов память ещё не занял: его цена учитывается SETTLE_S секунд, иначе
  два вызова подряд влезли бы оба в одно и то же свободное место;
- замер цены — прирост видеопамяти СВОЕГО процесса за вызов (карта общая, чужая нарезка
  в цену не попадает); если своей памяти не измерить — падение свободной памяти карты;
  длительность и число вызовов того же потребителя, шедших одновременно. Замер больше всей
  карты в профиль не пишется, а цена больше карты не держит очередь вечно (Scheduler._fits).

Как учится предел потоков. У каждого потребителя есть `limit`, сначала 1. Набрав
MIN_SAMPLES замеров по одному, пробуем 2. Дальше сравниваем пропускную способность
(единиц работы в секунду суммарно) при k и k-1 одновременных вызовах: если k дал
прирост не меньше PROBE_GAIN — предел растёт; если меньше KEEP_GAIN — откат, и
потолок `ceiling` больше не даёт подниматься выше. Нехватка видеопамяти (OOM)
тоже снижает предел и ставит потолок: на Windows такая ситуация вешает машину,
честной ошибки не бывает, поэтому учимся на первом же признаке.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from typing import Any

from core import fileio
from core.applog import get_logger
from core.umsg import ReelsiError

log = get_logger(__name__)

# Версия формата файла профиля. Версия 1 мерила падение свободной памяти всей карты, а не
# прирост своего процесса: цены из неё не сравнимы с нынешней мерой (rembg держал весь объём
# карты и из-за этого шёл один). Файл другой версии читается как чужая машина — учимся заново.
PROFILE_VERSION = 2
# Запас видеопамяти: на Windows переполнение VRAM не даёт OOM, а вешает машину целиком.
VRAM_RESERVE_MIB = 1024
# Цена больше всей карты (см. Scheduler._fits): пускаем её одну, только когда карта почти пуста —
# свободно не меньше этой доли полного объёма.
OVERSIZE_FREE_SHARE = 0.85
# Запас оперативной памяти: подкачка изнашивает SSD, поэтому до неё не доводим.
RAM_RESERVE_MIB = 4096
# Сколько последних замеров помним на потребителя.
HISTORY = 20
# Замеров на уровень k, прежде чем судить о скорости.
MIN_SAMPLES = 3
# Предел поднимаем, если k потоков быстрее k-1 хотя бы на 15 %.
PROBE_GAIN = 1.15
# Предел откатываем, если k потоков быстрее k-1 меньше чем на 5 %.
KEEP_GAIN = 1.05
# Сколько секунд допущенный вызов считается «ещё не занявшим память».
SETTLE_S = 3.0
# Как часто ожидающие перепроверяют живую память, а фоновый замер — читает её.
POLL_S = 0.5
# Сколько билет может простоять в очереди, прежде чем о нём сообщат в журнал. Без
# этого зависшая очередь (карта занята чужим процессом) выглядела бы как зависание сервиса.
WAIT_REPORT_S = 30.0
# Не чаще раза в столько секунд просим выгрузить простаивающие модели. Выгрузка — это
# ещё и последующее чтение весов обратно: без паузы очередь, которой не хватает памяти,
# превращалась бы в непрерывную перезагрузку моделей.
EVICT_GAP_S = 5.0
# Сколько ждём выхода потока аренды в `close`: замер при выходе должен уже лечь в профиль.
CLOSE_WAIT_S = 5.0
PRIO_DEFAULT, PRIO_AE_BUILD, PRIO_AE_RENDER = 0, 50, 100


class Cancelled(Exception):
    """Вызов снят «Стопом» своего задания."""


@dataclass
class Sample:
    """Замер одного вызова: сколько он занял памяти и сколько шёл."""

    vram_mib: float  # прирост занятой видеопамяти за вызов, >= 0
    ram_mib: float   # то же для оперативной памяти
    sec: float       # длительность вызова
    units: float     # объём работы (кадры, секунды звука); по умолчанию один вызов
    k: int           # сколько вызовов этого потребителя шло одновременно, включая этот


def p95(values: Iterable[float]) -> float | None:
    """95-й перцентиль по методу «ceil(0.95·n)-го» без numpy; пусто — None.

    Индекс считаем целочисленно: (95·n + 99) // 100 это ceil(0.95·n). Через float
    0.95·n на границе (n=20) можно получить 19.000000000000004 и сдвинуть индекс."""
    vals = sorted(values)
    n = len(vals)
    if n == 0:
        return None
    return vals[(95 * n + 99) // 100 - 1]


def p75(values: Iterable[float]) -> float | None:
    """75-й перцентиль по той же схеме, что p95 («ceil(0.75·n)-го»); пусто — None."""
    vals = sorted(values)
    n = len(vals)
    if n == 0:
        return None
    return vals[(75 * n + 99) // 100 - 1]


@dataclass
class ConsumerStats:
    """Всё, что известно о потребителе: замеры, цена, предел потоков."""

    samples: deque[Sample] = field(default_factory=lambda: deque(maxlen=HISTORY))
    # Замеры ЗАГРУЗКИ весов — отдельно от вызовов (см. Ticket.mark_load): иначе разовая
    # загрузка раздула бы цену каждого вызова.
    load_vram: deque[float] = field(default_factory=lambda: deque(maxlen=HISTORY))
    load_ram: deque[float] = field(default_factory=lambda: deque(maxlen=HISTORY))
    limit: int = 1
    ceiling: int | None = None

    def cost_vram(self) -> float | None:
        """Цена вызова по видеопамяти: p95 замеров. None — замеров ещё нет."""
        return p95([s.vram_mib for s in self.samples])

    def cost_ram(self) -> float | None:
        """Цена вызова по оперативной памяти: p95 замеров. None — замеров ещё нет."""
        return p95([s.ram_mib for s in self.samples])

    def load_cost_vram(self) -> float:
        """Разовая цена загрузки весов по видеопамяти: p75 замеров загрузки, пусто — 0.

        p75, а не максимум: сервис — один процесс на все модели, и в прирост его памяти за загрузку
        попадают соседние вызовы (19.11: whisper 14 062 МБ при обычных 4 100 — очередь встала на час).
        """
        v = p75(self.load_vram)
        return 0.0 if v is None else v

    def load_cost_ram(self) -> float:
        """Разовая цена загрузки весов по оперативной памяти: максимум замеров загрузки."""
        return max(self.load_ram, default=0.0)

    def throughput(self, k: int) -> float | None:
        """Пропускная способность при k одновременных вызовах: единиц работы в секунду.

        Считаем суммарно: k вызовов по `units` за `sec` секунд дают k·units/sec.
        Замеры с sec <= 0 пропускаем (деление на ноль и мусор в профиле). Меньше
        MIN_SAMPLES подходящих замеров — None, судить не о чем."""
        rates = [k * s.units / s.sec for s in self.samples if s.k == k and s.sec > 0]
        if len(rates) < MIN_SAMPLES:
            return None
        return sum(rates) / len(rates)

    def to_json(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "ceiling": self.ceiling,
            "samples": [asdict(s) for s in self.samples],
            "load_vram": list(self.load_vram),
            "load_ram": list(self.load_ram),
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> ConsumerStats:
        ceiling = d.get("ceiling")
        st = cls(limit=max(1, int(d.get("limit", 1))),
                 ceiling=None if ceiling is None else int(ceiling))
        for x in d.get("samples", []):
            st.samples.append(Sample(float(x["vram_mib"]), float(x["ram_mib"]),
                                     float(x["sec"]), float(x["units"]), int(x["k"])))
        st.load_vram.extend(float(v) for v in d.get("load_vram", []))
        st.load_ram.extend(float(v) for v in d.get("load_ram", []))
        return st


def machine_key(device: str) -> str:
    """Ключ машины: при смене карты, драйвера или устройства профиль устаревает.

    Для CUDA читаем имя, драйвер и объём первой карты через nvidia-smi. Нет утилиты
    или ошибка — «cuda|unknown»: тогда профиль всё равно привязан к устройству, просто
    менее точно. Остальные устройства — по числу ядер процессора."""
    if device == "cuda":
        try:
            r = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,driver_version,memory.total",
                 "--format=csv,noheader"],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0:
                first = (r.stdout or "").strip().splitlines()
                parts = [p.strip() for p in first[0].split(",")] if first else []
                if len(parts) == 3 and all(parts):
                    return "cuda|" + "|".join(parts)
        except (OSError, subprocess.SubprocessError):
            pass  # нет nvidia-smi или она зависла — ключ останется «unknown»
        return "cuda|unknown"
    return f"{device}|{os.cpu_count()}"


def _drop_oversize(st: ConsumerStats, max_mib: float | None) -> ConsumerStats:
    """Выбросить замеры больше всей карты (см. Profile.load). `max_mib` None — не трогаем.

    Замер 30.10 (16 680 МБ на карте 16 376) лежал в профиле на диске и переживал перезапуски:
    без этого фильтра правило «цена больше карты» снова встречало бы его при каждом старте.
    """
    if max_mib is None:
        return st
    st.samples = deque((s for s in st.samples if s.vram_mib <= max_mib), maxlen=HISTORY)
    pairs = [(v, r) for v, r in zip(st.load_vram, st.load_ram) if v <= max_mib]
    st.load_vram = deque((v for v, _ in pairs), maxlen=HISTORY)
    st.load_ram = deque((r for _, r in pairs), maxlen=HISTORY)
    return st


class Profile:
    """Профиль машины на диске: цена и предел каждого потребителя.

    Файл привязан к ключу машины: если ключ в файле другой, профиль пустой и учится
    заново. Все методы под одним замком — их зовут из потоков сервиса. Ошибка записи
    не роняет вызывающего: профиль просто не сохранится до следующего замера."""

    def __init__(self, path: str, key: str):
        self._path = path
        self._key = key
        self._lock = threading.Lock()
        self._stats: dict[str, ConsumerStats] = {}

    def load(self, max_mib: float | None = None) -> None:
        """Прочитать профиль с диска. Нет файла, битый файл или чужой ключ — пустой профиль.

        `max_mib` — полный объём карты: замеры больше неё отбрасываются (см. `_drop_oversize`).
        """
        data = fileio.json_load_soft(self._path, {})
        stats: dict[str, ConsumerStats] = {}
        # Версия проверяется вместе с ключом: старый файл (другой мерой цены) — как чужая машина.
        if isinstance(data, dict) and data.get("key") == self._key and data.get("v") == PROFILE_VERSION:
            cons = data.get("consumers")
            if isinstance(cons, dict):
                for name, d in cons.items():
                    try:
                        stats[name] = _drop_oversize(ConsumerStats.from_json(d), max_mib)
                    except ReelsiError:
                        raise
                    except Exception as e:
                        log.warning("профиль ресурсов: потребитель %s не читается (%s)", name, e)
        elif isinstance(data, dict) and data:
            log.info("профиль ресурсов чужой машины или старого формата — учимся заново")
        with self._lock:
            self._stats = stats

    def stats(self, consumer: str) -> ConsumerStats:
        """Статистика потребителя; при первом обращении создаётся пустая."""
        with self._lock:
            return self._stats.setdefault(consumer, ConsumerStats())

    def record(self, consumer: str, sample: Sample) -> None:
        """Дописать замер вызова, подвинуть предел и сохранить профиль."""
        with self._lock:
            s = self._stats.setdefault(consumer, ConsumerStats())
            s.samples.append(sample)
            _adapt(s)
            self._save_locked()

    def record_load(self, consumer: str, vram_mib: float, ram_mib: float) -> None:
        """Дописать замер загрузки весов (цена вызова при этом не меняется)."""
        with self._lock:
            s = self._stats.setdefault(consumer, ConsumerStats())
            s.load_vram.append(vram_mib)
            s.load_ram.append(ram_mib)
            self._save_locked()

    def record_oom(self, consumer: str) -> None:
        """Нехватка памяти: предел на шаг ниже, и выше этого уровня больше не пробуем."""
        with self._lock:
            s = self._stats.setdefault(consumer, ConsumerStats())
            s.limit = max(1, s.limit - 1)
            s.ceiling = s.limit
            self._save_locked()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Сводка для интерфейса и тестов."""
        with self._lock:
            return {
                name: {
                    "limit": s.limit,
                    "ceiling": s.ceiling,
                    "cost_vram": s.cost_vram(),
                    "cost_ram": s.cost_ram(),
                    "load_vram": s.load_cost_vram(),
                    "n": len(s.samples),
                }
                for name, s in self._stats.items()
            }

    def _save_locked(self) -> None:
        # Вызывается под замком. Сбой записи — предупреждение, а не падение: данные
        # в памяти верны, на диске они догонят следующий замер.
        try:
            fileio.atomic_json_dump(self._path, {
                "key": self._key,
                "v": PROFILE_VERSION,
                "consumers": {n: s.to_json() for n, s in self._stats.items()},
            }, indent=1)
        except ReelsiError:
            raise
        except Exception as e:
            log.warning("профиль ресурсов не записан (%s)", e)


def _adapt(s: ConsumerStats) -> None:
    """Подвинуть предел потоков по свежим замерам (вызывать под замком профиля)."""
    if s.limit == 1:
        # Проба: набрали замеры по одному — пробуем два одновременных. Потолок 1 — это
        # уже откат, его повторно не пробуем.
        n1 = sum(1 for x in s.samples if x.k == 1)
        if n1 >= MIN_SAMPLES and s.ceiling != 1:
            s.limit = 2
        return
    t_k = s.throughput(s.limit)
    t_prev = s.throughput(s.limit - 1)
    if t_k is None or t_prev is None:
        return
    if t_k >= PROBE_GAIN * t_prev and (s.ceiling is None or s.limit < s.ceiling):
        s.limit += 1
    elif t_k < KEEP_GAIN * t_prev:
        s.ceiling = s.limit - 1
        s.limit = max(1, s.limit - 1)


@dataclass(eq=False)
class Ticket:
    """Билет вызова: место в очереди и состояние на время работы."""

    consumer: str
    job: str
    priority: int
    units: float
    seq: int  # номер по порядку прихода
    admitted_at: float | None = None
    k_at_admit: int = 0
    vram0: float | None = None   # свободная видеопамять в момент допуска
    ram0: float | None = None    # свободная память в момент допуска
    vmin: float | None = None    # минимум свободной видеопамяти, виденный во время вызова
    rmin: float | None = None    # то же для памяти
    own0: float | None = None    # видеопамять СВОЕГО процесса в момент допуска (None — меры нет)
    omax: float | None = None    # максимум видеопамяти своего процесса за время вызова
    _cancel: threading.Event = field(default_factory=threading.Event)
    _loading: bool = False
    # Для аренды (`Scheduler.open`): аренду отпустили (`close`) и поток аренды вышел.
    _released: threading.Event = field(default_factory=threading.Event)
    _left: threading.Event = field(default_factory=threading.Event)
    # Флаг «клиент ушёл» (сервис моделей, `Scheduler.admit(abort=...)`): поднят — билет снят так же,
    # как `cancel_job`. Нужен, потому что вызов, чей клиент отключился, иначе стоял бы в очереди
    # и досчитывал бы впустую. У аренд флага нет.
    abort: threading.Event | None = None

    def state(self) -> str:
        """Состояние аренды: waiting — ждёт допуска, granted — выдана, closed — отпущена,
        cancelled — снята (в том числе отпущенная ещё ждущей и «Стоп» задания).

        Без замка планировщика: все поля здесь только взводятся (флаги, момент допуска), поэтому
        поздний снимок может отстать на один опрос, но переходы не откатываются назад.
        """
        if self._cancel.is_set():
            return "cancelled"
        if self._released.is_set():
            return "closed"
        return "waiting" if self.admitted_at is None else "granted"

    def cancelled(self) -> bool:
        return self._cancel.is_set() or (self.abort is not None and self.abort.is_set())

    def raise_if_cancelled(self) -> None:
        if self.cancelled():
            raise Cancelled()

    def mark_load(self) -> None:
        """Сказать планировщику, что этот вызов грузит веса: замер уйдёт в загрузку, а не в цену."""
        self._loading = True


def _is_oom(ex: BaseException) -> bool:
    return "out of memory" in str(ex).lower() or "OutOfMemory" in type(ex).__name__


def _grew(start: float | None, low: float | None) -> float:
    """Сколько памяти занято за вызов: падение свободной от старта до минимума."""
    if start is None or low is None:
        return 0.0
    return max(0.0, start - low)


def _safe(fn: Callable[[], int | None]) -> int | None:
    """Прочитать свободную память для фонового замера: сбой чтения — «не знаем».

    Фоновый поток не должен умирать от одного неудачного опроса nvidia-smi: иначе
    минимум перестанет обновляться, и вызов запишется без расхода памяти."""
    try:
        return fn()
    except Exception:  # сбой опроса памяти — «не знаем» (None): минимум на этом шаге просто не обновится
        return None


class Scheduler:
    """Очередь вызовов с допуском по живой памяти и пределу потребителя.

    Всё состояние под одним Condition. Замеры пишутся под тем же замком: чтение цены
    (fits) и запись замера не должны идти одновременно по одному и тому же deque."""

    def __init__(self, profile: Profile, *, device: str,
                 free_vram: Callable[[], int | None], free_ram: Callable[[], int | None],
                 loaded: Callable[[str], bool] = lambda c: True,
                 cap: Callable[[str], int | None] = lambda c: None,
                 clock: Callable[[], float] = time.monotonic,
                 on_wait: Callable[[Ticket, float], None] | None = None,
                 evict: Callable[[str], None] | None = None,
                 own_vram: Callable[[], int | None] | None = None,
                 total_vram: Callable[[], int | None] | None = None):
        self._profile = profile
        # Видеопамять СВОЕГО процесса (`core.device.own_vram_mib`). Цена вызова — её прирост, а не
        # падение свободной памяти карты: та общая, и чужая нарезка попадала в цену (30.10: 7776 МБ
        # записаны на снятие фона). Не отвечает (None) — прежний замер по карте.
        self._own_vram = own_vram
        # Полный объём карты: граница «цена больше карты» (`_fits`) и отсев замеров (`_leave`).
        # Читается один раз, пока не станет известен — карта не меняется за время работы.
        self._total_fn = total_vram
        self._total: int | None = None
        # Потребители, для которых уже записано «цена больше карты»: журнал — один раз на потребителя.
        self._oversize_logged: set[str] = set()
        # Потребители, для которых уже записано «пускаю одного при почти пустой карте» (см. `_lone_ok`).
        self._lone_logged: set[str] = set()
        self._device = device
        self._free_vram = free_vram
        self._free_ram = free_ram
        self._loaded = loaded
        self._cap = cap
        self._clock = clock
        # Зовётся ОДИН раз на билет, когда он прождал дольше WAIT_REPORT_S. Вызывается под
        # замком планировщика: передавать сюда функцию, которая сама зовёт планировщик, нельзя.
        self._on_wait = on_wait
        # Выгрузка простаивающих моделей, когда голова очереди не влезает и бегущих нет (см.
        # `_maybe_evict`). Получает имя потребителя головы — для журнала. Зовётся под замком,
        # поэтому внутри неё нельзя звать этот планировщик.
        self._evict = evict
        self._last_evict: float | None = None
        self._cond = threading.Condition(threading.Lock())
        self._waiting: list[Ticket] = []
        self._running: list[Ticket] = []
        self._seq = 0
        self._sampler: threading.Thread | None = None

    @contextlib.contextmanager
    def admit(self, consumer: str, *, job: str = "", priority: int = PRIO_DEFAULT,
              units: float = 1.0, abort: threading.Event | None = None) -> Iterator[Ticket]:
        """Дождаться допуска и выполнить вызов; замер пишется при выходе из блока.

        `abort` — флаг «клиент ушёл»: поднятый, он снимает ждущий билет с Cancelled (без замера) и
        бегущий делает `cancelled()` истинным. Без него вызов отключившегося клиента стоял бы в
        очереди до допуска и считался бы впустую: 30.10 мёртвые запросы держали очередь сервиса.
        """
        t = self._enqueue(consumer, job, priority, units, abort)
        self._await(t)
        try:
            yield t
        except BaseException as ex:
            self._leave(t, ex)
            raise
        self._leave(t, None)

    def open(self, consumer: str, *, job: str = "", priority: int = PRIO_DEFAULT,
             units: float = 1.0) -> Ticket:
        """Аренда: билет, который держат до `close`. НЕ блокирует вызывающего.

        ЗАЧЕМ. Аренду под After Effects нельзя держать в `admit`: задание рендера одним циклом
        следит за процессами AE и опрашивает свои аренды, а не сидит в ожидании. Поэтому
        ожидание и держание уходят в поток-демон билета (`_lease_run`), а вызывающий получает
        билет сразу и смотрит `Ticket.state()`. Допуск, очередь и замер те же, что у `admit`.
        """
        t = self._enqueue(consumer, job, priority, units)
        threading.Thread(target=self._lease_run, args=(t,), name="lease-" + consumer,
                         daemon=True).start()
        return t

    def close(self, t: Ticket, timeout: float = CLOSE_WAIT_S) -> None:
        """Отпустить аренду; если она ещё ждёт допуска — отменить. Только для билетов `open`.

        Ждёт выхода потока аренды не дольше `timeout`: к возврату замер уже в профиле, и
        тот, кто закрыл аренду, может сразу читать профиль. Под замком ждать нельзя — поток
        аренды для выхода сам берёт этот замер.
        """
        with self._cond:
            if t.admitted_at is None:
                t._cancel.set()         # ещё ждущую аренду отпустили — это отмена, не выдача
            t._released.set()
            self._cond.notify_all()
        t._left.wait(timeout)

    def _enqueue(self, consumer: str, job: str, priority: int, units: float,
                 abort: threading.Event | None = None) -> Ticket:
        """Завести билет в очередь — общая часть `admit` и `open`."""
        with self._cond:
            self._seq += 1
            t = Ticket(consumer, job, priority, units, self._seq, abort=abort)
            self._waiting.append(t)
        return t

    def _lease_run(self, t: Ticket) -> None:
        """Поток аренды: дождаться допуска, держать до `close` или снятия, выйти с замером."""
        try:
            self._await(t)
        except BaseException:
            t._left.set()               # `_await` уже снял билет из очереди: снят или упал
            return
        ex: BaseException | None = None
        try:
            while not t._released.wait(POLL_S):
                if t.cancelled():
                    # Снятая «Стопом» аренда замера не даёт: прерванный счёт портил бы цену.
                    ex = Cancelled()
                    break
        finally:
            self._leave(t, ex)
            t._left.set()

    def cancel_job(self, job: str) -> int:
        """Снять все билеты задания: ждущие уйдут с Cancelled, бегущие увидят cancelled()."""
        if not job:
            return 0  # пустое имя задания не должно снимать чужие вызовы
        with self._cond:
            hit = [t for t in self._waiting + self._running if t.job == job]
            for t in hit:
                t._cancel.set()
            self._cond.notify_all()
        return len(hit)

    def cancel_all(self) -> int:
        """Снять все билеты: ждущие уйдут с Cancelled, бегущие увидят cancelled().

        ЗАЧЕМ. Сервис гаснет, потому что его владелец-сервер ушёл: его запросы не должны
        ни ждать карту, ни досчитываться. Здесь задание не важно — снимаем всё, что стоит на сервисе.
        """
        with self._cond:
            hit = self._waiting + self._running
            for t in hit:
                t._cancel.set()
            self._cond.notify_all()
        return len(hit)

    def status(self) -> dict[str, list[dict[str, Any]]]:
        with self._cond:
            now = self._clock()
            return {
                "running": [
                    {"consumer": t.consumer, "job": t.job, "priority": t.priority,
                     "sec": now - (t.admitted_at or now)}
                    for t in self._running
                ],
                "waiting": [
                    {"consumer": t.consumer, "job": t.job, "priority": t.priority}
                    for t in sorted(self._waiting, key=lambda x: (-x.priority, x.seq))
                ],
            }

    def idle(self, below_priority: int | None = None) -> bool:
        """Нет ни бегущих, ни ждущих билетов; при below_priority считаем только приоритетом ниже."""
        with self._cond:
            tickets = self._running + self._waiting
            if below_priority is not None:
                tickets = [t for t in tickets if t.priority < below_priority]
            return not tickets

    # -- внутреннее: всё ниже вызывается либо под self._cond, либо явно отмечено --

    def effective_limit(self, consumer: str) -> int:
        """Сколько вызовов потребителя идёт разом сейчас.

        Перемычка (`cap`) — ЧИСЛО, а не потолок для обучения: задана — ровно столько разом,
        без ожидания замеров и без сжатия по процессору. Иначе «два вызова разом» ждали бы
        трёх замеров на одном уровне, а явно заданное число урезал бы процессор. Не задана —
        предел профиля, на процессоре не больше половины логических ядер.
        """
        cap = self._cap(consumer)
        if cap is not None:
            return max(1, int(cap))
        lim = self._profile.stats(consumer).limit
        if self._device == "cpu":
            # На процессоре вызовы делят те же ядра: больше половины не даём, иначе
            # параллельные вызовы только мешают друг другу.
            lim = min(lim, max(1, (os.cpu_count() or 2) // 2))
        return lim

    def _running_count(self, consumer: str) -> int:
        return sum(1 for r in self._running if r.consumer == consumer)

    def _head(self) -> Ticket | None:
        """Голова очереди: первый ждущий по (приоритет, порядок), чей потребитель не на пределе."""
        for t in sorted(self._waiting, key=lambda x: (-x.priority, x.seq)):
            if self._running_count(t.consumer) < self.effective_limit(t.consumer):
                return t
        return None

    def _unknown(self, consumer: str) -> bool:
        return self._profile.stats(consumer).cost_vram() is None

    def _need(self, consumer: str) -> tuple[float, float]:
        """Цена вызова (видеопамять, память): с разовой загрузкой, если весов в памяти нет."""
        st = self._profile.stats(consumer)
        cv, cr = st.cost_vram(), st.cost_ram()
        if cv is None or cr is None:
            cv, cr = 0.0, 0.0  # незнакомый: цены нет, учитываем только загрузку
        if self._loaded(consumer):
            return cv, cr
        return cv + st.load_cost_vram(), cr + st.load_cost_ram()

    def _total_mib(self) -> int | None:
        """Полный объём карты, МиБ; None — неизвестен. Мера берётся один раз, пока не получена."""
        if self._total is None and self._total_fn is not None:
            self._total = _safe(self._total_fn)
        return self._total

    def _over_card(self, vram_mib: float) -> bool:
        """Больше ли величина всей карты. Такой замер — чужая память или сбой меры: в профиль нельзя."""
        total = self._total_mib()
        return self._device != "cpu" and total is not None and vram_mib > total

    def _vram_cost(self, t: Ticket) -> float:
        """Прирост видеопамяти за вызов: своя память процесса, если её измерили, иначе прежний замер.

        Прежний замер — падение свободной памяти карты — годится, только когда своей памяти нет:
        карта общая, и чужой процесс за время вызова попадает в цену.
        """
        if t.own0 is not None and t.omax is not None:
            return max(0.0, t.omax - t.own0)
        return _grew(t.vram0, t.vmin)

    def _log_oversize(self, consumer: str, need_v: float, total: int) -> None:
        """Одна строка на потребителя: цена больше карты, пускаем одного на пустую карту."""
        if consumer in self._oversize_logged:
            return
        self._oversize_logged.add(consumer)
        log.warning("цена %s %d МБ больше карты %d МБ — пускаю одного на пустую карту",
                    consumer, int(need_v), total)

    def _fits(self, t: Ticket) -> bool:
        """Хватит ли памяти на вызов t с учётом ещё не занятой памяти допущенных недавно."""
        unknown = self._unknown(t.consumer)
        if unknown and self._running:
            return False  # незнакомый идёт один
        if not unknown and any(self._unknown(r.consumer) for r in self._running):
            # Сосед-незнакомец: его память ещё не видна в живой мере, и цены у него нет.
            return False
        need_v, need_r = self._need(t.consumer)
        now = self._clock()
        pend_v = pend_r = 0.0
        for r in self._running:
            if r.admitted_at is not None and now - r.admitted_at < SETTLE_S:
                rv, rr = self._need(r.consumer)
                pend_v += rv
                pend_r += rr
        if self._device != "cpu":
            free_v = self._free_vram()
            total = self._total_mib()
            if total is not None and need_v + VRAM_RESERVE_MIB > total:
                # Цена больше всей карты: на пустой карте она тоже не влезет, и голова стояла бы
                # вечно (30.10: 7776 + 8904 МБ при карте 16 376, ни ошибки, ни выхода). Пускаем её
                # одну, когда бегущих нет и карта почти пуста; иначе ждём, как любую.
                if self._running:
                    return False
                if free_v is not None and free_v < OVERSIZE_FREE_SHARE * total:
                    return False
                self._log_oversize(t.consumer, need_v, total)
            elif free_v is not None and free_v - pend_v - need_v < VRAM_RESERVE_MIB:
                return False
        free_r = self._free_ram()
        if free_r is not None and free_r - pend_r - need_r < RAM_RESERVE_MIB:
            return False
        return True

    def _lone_ok(self, t: Ticket) -> bool:
        """Пустить голову ОДНУ, хотя её цена по памяти не влезает: карта почти пуста, бегущих нет.

        Цена, завышенная замерами (19.11: whisper, загрузка 14 ГБ при обычных 4 ГБ), на пустой карте
        тоже не влезет, и голова держала бы очередь вечно: памяти там не прибавится. Поэтому при почти
        пустой карте и без бегущих одного пускаем; если и тогда не влезает — ждать нечего.
        """
        if self._device == "cpu" or self._running:
            return False
        total = self._total_mib()
        if total is None:
            return False
        free_v = self._free_vram()
        if free_v is None or free_v < OVERSIZE_FREE_SHARE * total:
            return False
        need_v, need_r = self._need(t.consumer)
        free_r = self._free_ram()
        if free_r is not None and free_r - need_r < RAM_RESERVE_MIB:
            return False
        if t.consumer not in self._lone_logged:
            self._lone_logged.add(t.consumer)
            log.warning("цена %s %d МБ не влезает, но карта почти пуста и бегущих нет — пускаю одного",
                        t.consumer, int(need_v))
        return True

    def _await(self, t: Ticket) -> None:
        """Ждать, пока t станет головой и влезет; потом перевести в бегущие."""
        with self._cond:
            try:
                waited_from = self._clock()
                reported = False
                while True:
                    if t.cancelled():
                        raise Cancelled()
                    head = self._head()
                    fits = head is not None and self._fits(head)
                    if head is not None and not fits and not self._running:
                        # Голова не влезает, а бегущих нет: держат память только простаивающие
                        # модели, и без их выгрузки ожидание продлилось бы навсегда.
                        self._maybe_evict(head.consumer)
                        # Выгрузка уже попрошена (синхронно). Если и после неё не влезает при почти
                        # пустой карте — цена завышена, ждать нечего (19.11, whisper: 78 минут).
                        fits = self._fits(head) or self._lone_ok(head)
                    if head is t and fits:
                        break
                    waited = self._clock() - waited_from
                    if not reported and self._on_wait is not None and waited >= WAIT_REPORT_S:
                        # Один раз на билет: иначе журнал засыпало бы строкой каждые POLL_S.
                        reported = True
                        self._report_wait(t, waited)
                    self._cond.wait(POLL_S)
                v0 = self._free_vram()
                r0 = self._free_ram()
                o0 = _safe(self._own_vram) if self._own_vram is not None else None
            except BaseException:
                # Снятый или упавший билет не должен остаться в очереди и держать всех.
                self._waiting.remove(t)
                self._cond.notify_all()
                raise
            self._waiting.remove(t)
            self._running.append(t)
            t.admitted_at = self._clock()
            t.k_at_admit = self._running_count(t.consumer)
            t.vram0 = t.vmin = None if v0 is None else float(v0)
            t.ram0 = t.rmin = None if r0 is None else float(r0)
            t.own0 = t.omax = None if o0 is None else float(o0)
            self._ensure_sampler()
            self._cond.notify_all()

    def _maybe_evict(self, consumer: str) -> None:
        """Попросить выгрузить простаивающие веса — не чаще EVICT_GAP_S (вызывать под замком).

        Под замком — нарочно: решение «бегущих нет» и выгрузка должны видеть одно состояние
        очереди. Функция выгрузки в сервисе быстрая, поэтому держать замок на время её вызова
        терпимо. Сбой выгрузки — предупреждение: допуск от этого не должен рушиться.
        """
        if self._evict is None:
            return
        now = self._clock()
        if self._last_evict is not None and now - self._last_evict < EVICT_GAP_S:
            return
        self._last_evict = now
        try:
            self._evict(consumer)
        except Exception as ex:
            log.warning("планировщик: выгрузка простаивающих моделей не удалась (%s)", ex)

    def _report_wait(self, t: Ticket, waited: float) -> None:
        """Передать отчёт о долгом ожидании; сбой отчёта не должен срывать допуск."""
        cb = self._on_wait
        if cb is None:
            return
        try:
            cb(t, waited)
        except Exception as ex:
            log.warning("планировщик: отчёт об ожидании не записан (%s)", ex)

    def _ensure_sampler(self) -> None:
        """Поднять фоновый замер памяти, если он ещё не работает (вызывать под замком)."""
        if self._sampler is None:
            self._sampler = threading.Thread(target=self._sample_loop,
                                             name="resources-sampler", daemon=True)
            self._sampler.start()

    def _sample_loop(self) -> None:
        # Пока есть бегущие билеты, раз в POLL_S запоминаем минимум свободной памяти:
        # пик расхода виден только во время вызова, после него память уже освобождена.
        while True:
            with self._cond:
                if not self._running:
                    self._sampler = None  # следующий допуск поднимет новый поток
                    return
            v = _safe(self._free_vram)
            r = _safe(self._free_ram)
            o = _safe(self._own_vram) if self._own_vram is not None else None
            with self._cond:
                for t in self._running:
                    if v is not None:
                        t.vmin = v if t.vmin is None else min(t.vmin, v)
                    if r is not None:
                        t.rmin = r if t.rmin is None else min(t.rmin, r)
                    if o is not None and t.omax is not None:
                        t.omax = max(t.omax, float(o))
            time.sleep(POLL_S)

    def _leave(self, t: Ticket, ex: BaseException | None) -> None:
        """Убрать билет из бегущих и записать итог: замер, загрузку, либо нехватку памяти."""
        with self._cond:
            self._running.remove(t)
            self._cond.notify_all()
            if ex is None:
                dv = self._vram_cost(t)
                dr = _grew(t.ram0, t.rmin)
                if self._over_card(dv):
                    # Больше всей карты — чужая память в замере или сбой меры. В профиль не пишем:
                    # такая цена не влезет никогда и повесила бы очередь.
                    log.warning("замер %s %d МБ больше карты — в профиль не записан",
                                t.consumer, int(dv))
                elif t._loading:
                    self._profile.record_load(t.consumer, dv, dr)
                else:
                    sec = self._clock() - (t.admitted_at or 0.0)
                    self._profile.record(t.consumer,
                                         Sample(dv, dr, sec, t.units, t.k_at_admit))
            elif _is_oom(ex):
                self._profile.record_oom(t.consumer)
            # Любое другое исключение (в т.ч. Cancelled) замера не даёт: цену портить нельзя.
