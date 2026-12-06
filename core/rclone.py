# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""rclone: конфиг, разбор ссылок гугл-диска, сборка команды и разбор её вывода.

ПОЧЕМУ модуль есть (инверсия слоёв). Всё это жило в `api/gdrive.py` —
модуле HTTP-слоя, хотя состояния тут нет вовсе: чистые функции от строки к строке.
Теперь они в ядре, а в `api/gdrive.py` остались джоб (GDJOB), процесс rclone,
его сторож простоя и роуты.

Своя качалка на requests тут невозможна: гугл на файлах крупнее ~100 МБ отдаёт
страницу-предупреждение о проверке на вирусы вместо файла, и наивная загрузка
молча сохранит HTML вместо видео. rclone не тянет заново уже скачанное, а недокачанный
`*.partial` сам не докачивает — это делает `core/rclone_resume.py` (дописка `rclone cat --offset`).

Авторизацию настраивает ПОЛЬЗОВАТЕЛЬ (rclone config открывает браузер и входит в
аккаунт сам): этот модуль только читает его конфиг и собирает уже настроенный
rclone. Секреты живут в конфиге rclone, в наши файлы ничего не пишется.
"""
import os
import re
from typing import Any

# Путь к конфигу rclone. По умолчанию — стандартное место rclone на платформе;
# REELSI_RCLONE_CONF (старое имя AUTOCUT_RCLONE_CONF) переопределяет — например,
# для изолированного тестового профиля на 5098.
CONF_ENV = "REELSI_RCLONE_CONF"
REMOTE_ENV = "REELSI_RCLONE_REMOTE"


def rclone_conf() -> str:
    p = os.environ.get(CONF_ENV) or os.environ.get("AUTOCUT_RCLONE_CONF")
    if p:
        return p
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                            "rclone", "rclone.conf")
    return os.path.expanduser("~/.config/rclone/rclone.conf")


# Ссылки гугл-диска бывают трёх видов: /file/d/<id>, /open?id=<id> и
# /drive/folders/<id> (со старыми ссылками-шерингом ещё и ?resourcekey=…).
_FOLDER_RE = re.compile(r"drive\.google\.com/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]{8,})")
_FILE_RE = re.compile(r"drive\.google\.com/(?:file/d/|(?:open|uc)\?(?:[^&#]*&)*id=)([A-Za-z0-9_-]{8,})")
_RESKEY_RE = re.compile(r"resourcekey=([A-Za-z0-9_-]+)")


def parse_gdrive_link(url: str) -> dict[str, Any] | None:
    """Ссылка гугл-диска → {kind:'file'|'folder', id, resource_key} или None.

    Не похоже на ссылку гугл-диска — вернуть None и дать внятную ошибку: молча
    тащить непонятное через rclone нельзя, там путь из ссылки уходит в аргументы
    процесса.
    """
    if not url:
        return None
    for kind, pat in (("folder", _FOLDER_RE), ("file", _FILE_RE)):
        m = pat.search(url)
        if m:
            rk = _RESKEY_RE.search(url)
            return {"kind": kind, "id": m.group(1),
                    "resource_key": rk.group(1) if rk else None}
    return None


def rclone_remotes(conf: str | None = None) -> list[str]:
    """Имена drive-remote из конфига rclone. Конфиг — простой INI: секции [имя]
    с ключами; нашим ремоутом секция становится, если в ней `type = drive`."""
    conf = conf or rclone_conf()
    if not os.path.isfile(conf):
        return []
    out: list[str] = []
    cur: str | None = None
    is_drive = False
    with open(conf, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            m = re.match(r"\[(.+)\]$", line)
            if m:
                if cur and is_drive:
                    out.append(cur)
                cur, is_drive = m.group(1), False
            elif cur and re.match(r"type\s*=\s*drive$", line, re.I):
                is_drive = True
    if cur and is_drive:
        out.append(cur)
    return out


def rclone_remote(conf: str | None = None) -> str:
    """Имя drive-remote для скачивания. Явное (REELSI_RCLONE_REMOTE) приоритетнее,
    иначе — единственный drive-remote в конфиге. Ноль или несколько — внятная
    ошибка с тем, что делать."""
    name = os.environ.get(REMOTE_ENV) or os.environ.get("AUTOCUT_RCLONE_REMOTE")
    if name:
        return name
    remotes = rclone_remotes(conf)
    if len(remotes) == 1:
        return remotes[0]
    if not remotes:
        raise RuntimeError("rclone не настроен на гугл-диск: в конфиге нет "
                           "remote с type=drive. Запусти rclone config и добавь")
    raise RuntimeError(f"в rclone-конфиге несколько гугл-дисков "
                       f"({', '.join(remotes)}) — задай имя через {REMOTE_ENV}")


def rclone_list_cmd(remote: str, url: str, hashes: bool = False) -> list[str]:
    """Аргументы `rclone lsjson` для ССЫЛКИ НА ПАПКУ: все файлы с путями, чтобы до
    скачивания увидеть, какие подпапки лежат в ссылке. Для ссылки на файл списывать
    нечего — ValueError.

    `--files-only`: пустые подпапки в список не попадают, выбирать из них нечего.
    `hashes=True` добавляет `--hash`: нужен докачке, чтобы сверить недокачанное с md5 диска.
    `--` перед удалённым путём — та же защита разбора, что у `rclone_cmd`.
    """
    spec = parse_gdrive_link(url)
    if not spec:
        raise ValueError("не ссылка гугл-диска: " + str(url)[:80])
    if spec["kind"] != "folder":
        raise ValueError("список подпапок есть только у ссылки на папку")
    args = ["rclone", "--config", rclone_conf(), "lsjson", "-R", "--files-only"]
    if hashes:
        args.append("--hash")
    args += ["--drive-root-folder-id", spec["id"]]
    if spec["resource_key"]:
        args += ["--drive-resource-key", spec["resource_key"]]
    return args + ["--", remote + ":"]


def resume_cat_cmd(remote: str, url: str, remote_path: str, offset: int) -> list[str]:
    """Аргументы `rclone cat --offset`: данные файла с байта `offset` в stdout.

    Докачка недокачанного `*.partial` (см. `core/rclone_resume.py`) дописывает хвост
    этой командой. Только для ссылки на ПАПКУ: `rclone cat` по ссылке на отдельный файл
    не находит корень («directory not found»), поэтому у ссылки на файл докачки нет.
    `remote_path` — путь файла от корня ссылки через «/»; `--` перед ним — та же защита
    разбора, что у `rclone_cmd`, а отбор по `..` и пустым кускам не даёт выйти за корень.
    Статистика идёт в stderr, данные — в stdout (см. `core/jobproc.run_watched`).
    """
    spec = parse_gdrive_link(url)
    if not spec:
        raise ValueError("не ссылка гугл-диска: " + str(url)[:80])
    if spec["kind"] != "folder":
        raise ValueError("докачка есть только у ссылки на папку")
    if offset < 0:
        raise ValueError("смещение докачки не может быть отрицательным: " + str(offset))
    if (not remote_path or remote_path.startswith(("/", "-"))
            or any(part in ("", "..") for part in remote_path.split("/"))):
        raise ValueError("путь файла для докачки не может быть пустым, начинаться с «/» или «-» "
                         "и содержать пустые куски и «..»: " + remote_path[:80])
    args = ["rclone", "-v", "--config", rclone_conf(), "--stats", "2s", "cat",
            "--drive-root-folder-id", spec["id"]]
    if spec["resource_key"]:
        args += ["--drive-resource-key", spec["resource_key"]]
    return args + ["--offset", str(offset), "--", remote + ":" + remote_path]


def _natural_key(name: str) -> list[Any]:
    """Ключ естественного порядка: «Камера 2» раньше «Камера 10» (цифровые куски — числами)."""
    return [int(p) if p.isdecimal() else p.casefold() for p in re.split(r"(\d+)", name)]


def top_folders(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Ответ `rclone lsjson` → подпапки верхнего уровня и файлы самой ссылки.

    Группировка по первой части пути: «Камера 1/IMG.MOV» относит файл к папке
    «Камера 1», а вложенность глубже (…/sub/x.mov) уходит в ту же верхнюю папку.
    Файлы без папки отделены в root_files/root_bytes и в root (по имени, в естественном
    порядке): иначе файл из корня уехал бы в чью-то камеру. Размер -1 (документы
    Google) считаем нулём.
    """
    dirs: dict[str, list[int]] = {}
    root: list[dict[str, Any]] = []
    for it in items or []:
        if not isinstance(it, dict) or it.get("IsDir"):
            continue
        # rclone пишет пути через «/» всегда; «\» в имени файла — обычный символ
        parts = [p for p in str(it.get("Path") or "").split("/") if p]
        if not parts:
            continue
        size = max(0, int(it.get("Size") or 0))
        if len(parts) == 1:
            root.append({"name": parts[0], "bytes": size})
        else:
            acc = dirs.setdefault(parts[0], [0, 0])
            acc[0] += 1
            acc[1] += size
    root.sort(key=lambda f: (_natural_key(f["name"]), f["name"]))
    ordered = sorted(dirs.items(), key=lambda kv: (_natural_key(kv[0]), kv[0]))
    return {"dirs": [{"name": k, "files": v[0], "bytes": v[1]} for k, v in ordered],
            "root_files": len(root), "root_bytes": sum(f["bytes"] for f in root),
            "root": root}


def _name_prefix(name: str) -> str:
    """Приставка имени — текст основы (без расширения) до первой цифры:
    «IMG_1234.mov» → «IMG_», «C1653.MP4» → «C», «clip2.mp4» и «clip.mp4» → «clip».

    Расширение в приставку не входит: в «.mp4» есть цифра, и без отрезания расширения
    «clip.mp4» дал бы приставку «clip.mp». Основа, не начинающаяся с буквы («2024-10-01 12.mp4»,
    «001.mov»), приставки не имеет — prefix "". Основа без цифр целиком становится своей
    приставкой: отрезать ей нечего, и это один файл в группе.
    """
    base = os.path.splitext(name)[0]
    if not base[:1].isalpha():
        return ""
    m = re.search(r"\d", base)
    return base[:m.start()] if m else base


def root_groups(root: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Файлы корня (`top_folders` → root) → группы по приставке имени.

    У каждой камеры свой набор имён (C…, DSC_…, GX…), поэтому группа ≈ камера: окно
    раскладки предлагает группу целиком, а не файл за файлом. Сравнение приставок — без
    учёта регистра (одна камера пишет «C1.MP4», другая — «c2.mp4»); показываем приставку
    первого файла группы. Группы идут по первому файлу в естественном порядке.
    Вернёт список {prefix, files: [имена], bytes}.
    """
    groups: dict[str, dict[str, Any]] = {}
    for f in sorted(root or [], key=lambda f: (_natural_key(f["name"]), f["name"])):
        pre = _name_prefix(f["name"])
        g = groups.setdefault(pre.casefold(), {"prefix": pre, "files": [], "bytes": 0})
        g["files"].append(f["name"])
        g["bytes"] += int(f.get("bytes") or 0)
    return list(groups.values())


def _sub_name(sub: str) -> str:
    """Имя подпапки ссылки — одно имя, не путь. «-» в начале rclone принял бы за опцию,
    «..» и разделители вывели бы источник за корень ссылки. Проверка та же, что у `dest`."""
    if not sub or sub.startswith(("-", "..")) or "/" in sub or "\\" in sub:
        raise ValueError("имя подпапки не может начинаться с «-» или «..» и содержать "
                         "разделители пути: " + sub[:80])
    return sub


_GLOB_SPECIAL = re.compile(r"[\\*?\[\]{}]")


def _glob_escape(name: str) -> str:
    """Имя файла → текст шаблона rclone, который совпадает именно с этим именем.

    У `--include` имя читается как шаблон: `[A] x.mp4` без экранирования — это класс
    символов «A» плюс « x.mp4», и файла с таким именем он не найдёт (или найдёт чужой).
    Поэтому спецсимволы шаблона (\\ * ? [ ] { }) получают обратную косую.
    """
    return _GLOB_SPECIAL.sub(lambda m: "\\" + m.group(0), name)


def rclone_cmd(remote: str, url: str, dest: str, sub: str | None = None,
               root_only: bool = False, files: list[str] | None = None) -> list[str]:
    """Аргументы rclone для ссылки. Файл — backend copyid (документированный
    доступ по ID), папка — copy с --drive-root-folder-id (то же по-другому:
    папка становится корнем remote). Список, без shell: путь из ссылки не может
    стать аргументом оболочки.

    sub — имя подпапки ссылки: качаем только её (источник remote:sub).
    root_only — только файлы самой ссылки, без подпапок (--max-depth 1).
    files — только эти файлы корня (группа по приставке имени). Без root_only и на
    ссылке на файл — отказ; пустой список тоже отказ: без фильтра rclone скачал бы
    все файлы корня, а не ни одного.
    Оба — только для ссылки на папку.
    """
    spec = parse_gdrive_link(url)
    if not spec:
        raise ValueError("не ссылка гугл-диска: " + str(url)[:80])
    dest = str(dest)
    # Путь назначения приходит из запроса, а значение, начинающееся с «-», rclone
    # разберёт как ОПЦИЮ: `--config=<чужой конфиг>` увёл бы скачивание на чужие
    # токены, `--dry-run` сделал бы вид, что скачали. Отказываем до всякого rclone.
    if dest.startswith("-"):
        raise ValueError("путь назначения не может начинаться с «-»: " + dest[:80])
    if spec["kind"] == "file" and (sub is not None or root_only or files is not None):
        raise ValueError("подпапки и файлы корня есть только у ссылки на папку")
    if files is not None:
        if not root_only:
            raise ValueError("список файлов задаётся только вместе с root_only")
        if not files:
            raise ValueError("пустой список файлов: без фильтра скачалось бы всё в корне")
        for f in files:
            # имя с «/» — путь, а не имя файла: якорь «/» у --include не даст его найти
            if not f or "/" in f:
                raise ValueError("имя файла корня не может быть пустым или содержать «/»: "
                                 + str(f)[:80])
    # -v обязателен. rclone логирует статистику на уровне INFO (--stats-log-level,
    # по умолчанию INFO), а порог вывода по умолчанию — NOTICE, то есть с одним
    # --stats в лог не попадёт НИ ОДНОЙ строки прогресса и скачивание гигабайтов
    # выглядит как зависшее. С -v строки идут, заодно видно, что именно скачалось.
    # --stats 2s, а не 5s: статистика — единственный источник живого статуса на
    # странице, и раз в 5 секунд он выглядит подвисающим. Лог от этого не пухнет:
    # прогресс уходит в поля статуса, а в лог дублируется раз в 10%.
    args = ["rclone", "-v", "--config", rclone_conf(), "--stats", "2s"]
    # `--` перед первым позиционным аргументом: после него для
    # rclone всё — значения, а не опции. Без него id из ссылки (маска допускает
    # ведущий дефис) и путь назначения управляли бы разбором аргументов.
    # У file-ветки первый позиционный — подкоманда `copyid`; у folder `--` идёт
    # после опций, иначе --drive-root-folder-id сам стал бы позиционным и папка
    # скачалась бы в корень remote, а не по id.
    if spec["kind"] == "file":
        d = dest.replace("\\", "/").rstrip("/") + "/"
        args += ["backend", "--", "copyid", remote + ":", spec["id"], d]
    else:
        args += ["copy", "--drive-root-folder-id", spec["id"]]
        if spec["resource_key"]:
            args += ["--drive-resource-key", spec["resource_key"]]
        if root_only:
            args += ["--max-depth", "1"]          # только файлы корня, подпапки — мимо
        for f in files or []:
            # «/» в начале — якорь к корню источника: файл с тем же именем в подпапке
            # в группу не попадёт. Экранирование — в _glob_escape (имя `[A] x.mp4`).
            args += ["--include", "/" + _glob_escape(f)]
        src = (remote + ":" + _sub_name(sub)) if sub is not None else (remote + ":")
        args += ["--", src, dest]
    return args


_STATS = re.compile(r"Transferred:\s*(\d+(?:\.\d+)?\s?[A-Za-z]+)\s*/\s*(\d+(?:\.\d+)?\s?[A-Za-z]+),\s*(\d+)%")


def progress_line(line: str) -> str | None:
    """Строка rclone → прогресс для лога или None, если это не прогресс.
    Вынесено отдельно, чтобы тесты стерегли разбор без живого rclone."""
    m = _STATS.search(line)
    return f"скачивание: {m.group(1)} из {m.group(2)} ({m.group(3)}%)" if m else None


# Остальные строки блока статистики. Блок печатается КАЖДЫЕ --stats секунд целиком
# (счётчик файлов, проверки, время, список текущих передач), первую строку мы уже
# превратили в прогресс — остальные забивают лог, а наружу отдаются последние 40
# строк, и в них не осталось бы ничего, кроме статистики.
_NOISE = re.compile(r"^(Checks|Deleted|Renamed|Transferred|Elapsed time|Errors|"
                    r"Server Side (?:Copies|Moves)|Transferring|\*\s)", re.I)


# Строка, от которой после clean_line ничего не осталось (дата и уровень без текста), — тоже шум.
# Первая строка блока статистики rclone как раз такая: «2026/10/24 17:05:29 INFO  : ».
# Раньше её считали живым событием: в лог уходила ПУСТАЯ строка, и сторож простоя каждые
# 2 секунды видел «активность» — вставшая передача не снималась никогда.
def is_noise(line: str) -> bool:
    return not clean_line(line) or bool(_NOISE.match(line.strip()))


# Тот же блок статистики, но разобранный по полям — для живого статуса на странице.
# Нужные строки различаются только формой:
#   Transferred:   0.512 GiB / 1.234 GiB, 41%, 12.5 MiB/s, ETA 1m2s   ← байты
#   Transferred:            2 / 5, 40%                                ← счётчик файлов
#    *  IMG_6753.MOV: 41% /1.234Gi, 12.345Mi/s, 1m2s                  ← что качается сейчас
_FILES = re.compile(r"^Transferred:\s*(\d+)\s*/\s*(\d+),\s*\d+%\s*$")
_BYTES = re.compile(r"^Transferred:\s*(\d+(?:\.\d+)?\s?[A-Za-z]+)\s*/\s*"
                    r"(\d+(?:\.\d+)?\s?[A-Za-z]+),\s*(\d+)%"
                    r"(?:,\s*(\d+(?:\.\d+)?\s?[A-Za-z/]+))?(?:,\s*ETA\s*(\S+))?")
_CURFILE = re.compile(r"^\*\s+(.+?):\s*(\d+)%\s*/")


def stats_fields(line: str) -> dict[str, Any] | None:
    """Строка статистики rclone → поля статуса для страницы, или None.

    Отдельно от `progress_line`: пока прогресс жил только в логе джоба (а лог
    наружу не отдавался вовсе), в статусе до самого конца висело «запуск
    rclone…» — по нему нельзя отличить работу от повисшего процесса, и на
    многогигабайтном файле это выглядит как «ничего не происходит». Забираем
    всё, что rclone печатает: сколько скачано, скорость, остаток времени,
    счётчик файлов и имя текущего файла.
    """
    s = line.strip()
    m = _FILES.match(s)          # счётчик файлов проверяем первым: у него нет единиц
    if m:
        return {"i": int(m.group(1)), "n": int(m.group(2))}
    m = _BYTES.match(s)
    if m:
        return {"bytes": m.group(1), "total": m.group(2), "pct": int(m.group(3)),
                "speed": m.group(4) or "", "eta": m.group(5) or ""}
    m = _CURFILE.match(s)
    if m:
        return {"file": m.group(1), "file_pct": int(m.group(2))}
    return None


_CHECKS = re.compile(r"^Checks:\s*(\d+)\s*/\s*(\d+)", re.I)


def checks_fields(line: str) -> dict[str, Any] | None:
    """Строка проверок rclone (Checks: i / n) → поля прогресса или None.

    В статус страницы (stat) идти не обязан, но считается живым прогрессом
    для сторожа простоя: когда байты дошли до 100%, rclone
    проверяет хеши файлов, и здоровая проверка не должна сниматься сторожем.
    """
    s = line.strip()
    m = _CHECKS.match(s)
    if m:
        return {"ci": int(m.group(1)), "cn": int(m.group(2))}
    return None


# Дата и уровень в начале строки rclone: в узком логе страницы это половина
# ширины, а время там своё.
_TS = re.compile(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d\s+"
                 r"(?:DEBUG|INFO|NOTICE|WARNING|ERROR)\s*:\s*")


def clean_line(line: str) -> str:
    return _TS.sub("", line.strip())
