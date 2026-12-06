# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Инфраструктура бэкенда: Blueprint, состояние джоба, локи, общие пути.

Всё, что нужно ВСЕМ группам роутов и не относится ни к одной из них. Модули роутов
импортируют отсюда `bp` и вешают на него свои @bp.route.

Механика состояния задания (лог, журнал, очередь этапов, разбор пользовательских ошибок)
уехала в `core/jobstate.py`: она не трогает Flask и
нужна ещё и оркестрации рендера (`core/render_job.py`). Имена перенесённого
импортируются сюда и раздаются модулям роутов как раньше — те не правятся.
ЭКЗЕМПЛЯРЫ состояния (JOB, LOCK, их джобы) остаются здесь: у них один владелец.
"""
import functools, glob, os, threading, time, traceback, uuid
from typing import Any, Callable

from core import jobstate, model_service, paths

# HERE — корень репозитория: личные файлы пользователя (job.lock, ui_state.json)
# лежат там, а не в пакете. Корень считает ровно один модуль — core/paths.py,
# поэтому и sys.path тут больше не правится: пакет импортируется из корня.
HERE = paths.ROOT
from flask import Blueprint, Response, request, jsonify
from werkzeug.exceptions import HTTPException
from core.cams import DEFAULT_BASE
from core.umsg import ReelsiError, umsg
from core.applog import get_logger

# Перенесённое в core/jobstate.py — под прежними именами для модулей роутов.
# JOB_LOCK_PATH, _JOB_LOCK_FH, JOB_STATE_PATH НЕ реэкспортируются: они перепривязываются
# или подменяются в тестах — реэкспорт приводил бы к устареванию копии в api._core.
from core.jobstate import (  # noqa: F401
    _JOURNAL_BOUND, _JOB_INTERRUPTED,
    JOURNAL_LOCK,
    item_done, item_fail, item_set, items_init, journal_bind, journal_boot,
    journal_finish, journal_interrupted, journal_touch, journal_write, kill_tree,
    log_entry, sysexit_text, task_popen_kwargs, umsg_err)

log = get_logger(__name__)


def jstr(d: Any, key: str, default: str = "") -> str:
    """Строковое значение поля JSON-тела запроса.

    Если d — словарь и значение по ключу key является строкой (str), возвращает
    его. В противном случае (ключа нет, значение None, число, список, словарь
    или d не dict) возвращает default (пустую строку). Защищает роуты от
    AttributeError при вызове .strip() на нестроковых типах.
    """
    if isinstance(d, dict):
        v = d.get(key)
        if isinstance(v, str):
            return v
    return default


# APP_NAME / APP_REFERER / app_out_dir самому _core не нужны — он их ПЕРЕЭКСПОРТИРУЕТ
# модулям роутов, чтобы у тех не расползался этот импорт по всему пакету.
# Запасной ветки `from reelsi.app_meta import …` тут больше нет: она
# осталась от времён, когда ядро лежало в пакете `reelsi/`, и сработать уже не могла —
# `reelsi` это модуль CLI, а не пакет. Заодно api/ больше не импортирует CLI вовсе.
from core.app_meta import (APP_REFERER, APP_NAME, env,   # noqa: F401
                           out_dir as app_out_dir)

bp = Blueprint("api", __name__)


# --------------------------------------------------------------------------- #
# Необработанное исключение в роуте — JSON, а не HTML-страница
# --------------------------------------------------------------------------- #
@bp.errorhandler(ReelsiError)
def _json_reelsi_error(e: ReelsiError) -> Response:
    """Пользовательская ошибка из роута, который её не поймал, — JSON, а не 500.

    Такой роут раньше обрывал запрос вовсе: SystemExit — не Exception, и Flask его
    не ловил, а фронт на сетевой ошибке не показывал ни текста, ни кода. Отдаём
    ровно тот же ответ, что роут отдал бы сам через `umsg_err` (и тот же код 200,
    что у соседних роутов с `jsonify(**umsg_err(e))`): это ошибка пользователя, а
    не сбой сервера, — в `internal_error` её заворачивать нельзя."""
    return jsonify(**umsg_err(e))


@bp.errorhandler(Exception)
def _json_error(e: Exception) -> Response | tuple[Response, int]:
    """Роут упал необработанным исключением — отдать JSON в форме umsg_err.

    Фронт на любой ответ делает `.json()` и читает {error, err, err_vars}
    (static/app/00-core.js, errText): на HTML-500 разбор падал исключением, и
    пользователь не видел НИЧЕГО — ни текста, ни кода. HTTPException (404/405 из
    недр роута) сохраняет свой код, всё остальное — 500 с кодом internal_error.
    Причина по-прежнему печатается в stderr сервера: кроме трейсбека её видеть
    негде (в лог джоба исключение роута не попадает).
    """
    if isinstance(e, HTTPException):
        code = getattr(e, "code", None) or 500
        return jsonify(**umsg_err(ReelsiError(umsg("http_error", f"Ошибка запроса ({code})",
                                                   code=code)))), code
    traceback.print_exc()
    err = f"{type(e).__name__}: {e}"
    return jsonify(**umsg_err(ReelsiError(umsg("internal_error",
                                               f"Внутренняя ошибка сервера: {err}",
                                               err=err)))), 500


# --------------------------------------------------------------------------- #
# Защита от DNS rebinding (Host) и CSRF (Origin/Sec-Fetch-Site)
# --------------------------------------------------------------------------- #
# Сервер слушает только 127.0.0.1 и авторизации не имеет — это осознанно, локальный
# однопользовательский инструмент (см. .github/SECURITY.md). Но одна дыра из этого всё же
# следует: любая страница, открытая в браузере юзера, может резолвить свой домен в
# 127.0.0.1 и обратиться к нашему API уже «со своего origin» — CORS в этом случае не
# мешает. А `/api/media` по замыслу отдаёт ЛЮБОЙ файл с диска, в том числе
# ai_config.json с ключами провайдеров.
#
# Лечится проверкой Host: настоящий локальный клиент всегда приходит с localhost или
# 127.0.0.1, подставной домен — нет. Ходить по имени машины или LAN-адресу всё равно
# нельзя: сервер на этих адресах не слушает.
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
DEFAULT_UI_PORT = 5001             # порт, на котором поднимается UI (webui.main)


def local_ui_port() -> int:
    """Порт, на котором реально поднят этот сервер: `PORT` webui, иначе умолчание.

    Порт читается в момент вызова, а не зашивается: изолированный профиль (5098) и
    копия на другом порту — тот же код, и «свой» порт для них свой."""
    try:
        import webui
        return int(getattr(webui, "PORT", 0) or DEFAULT_UI_PORT)
    # webui не импортируется (CLI, тесты): порт берём из PORT или из умолчания, на котором webui поднимается
    except Exception:
        try:
            return int(os.environ.get("PORT") or DEFAULT_UI_PORT)
        except (TypeError, ValueError):
            return DEFAULT_UI_PORT


def local_host() -> str:
    """Адрес этого сервера (`127.0.0.1:<свой порт>`) для внутренних запросов к себе.

    Собран из СВОЕГО порта, а не из `request.host`: заголовок подставляет кто угодно,
    и запрос уехал бы на чужой адрес."""
    return f"127.0.0.1:{local_ui_port()}"


def _own_ports() -> set[int]:
    """Порты, на которых нас можно слушать: порт, о котором мы знаем сами.

    Именно СВОЙ порт (`PORT` webui), а не `SERVER_PORT` из окружения запроса: его
    собирает HTTP-сервер из того же заголовка `Host`, и сверка Host с ним сравнивала
    бы заголовок с самим собой — то есть ничего не проверяла бы.
    """
    return {local_ui_port()}


def _host_is_local(host: str) -> bool:
    """Host — наш? Сравниваются И имя, И порт (если порт в Host назван).

    Имени мало: `127.0.0.1:5999` — тоже локальное имя, но чужая дверь на этой
    машине, и «локальный» Host с чужим портом означает, что запрос пришёл не от
    нашего интерфейса. Голое имя без порта — свой клиент: порт тогда по умолчанию
    для схемы, и `localhost` без него — это мы же.
    """
    if not host:
        return False                     # HTTP/1.1 без Host — не браузер и не наш UI
    h = host.strip().lower()
    if h in _LOCAL_HOSTS:
        return True
    if h.startswith("["):                # IPv6: порт идёт после закрывающей скобки
        name, _, port = h.partition("]")
        name += "]"
        port = port[1:] if port.startswith(":") else ""
    else:
        name, _, port = h.rpartition(":")
        if not name:
            return False
    if name not in _LOCAL_HOSTS:
        return False
    if not port:
        return True
    try:
        return int(port) in _own_ports()
    except ValueError:
        return False                     # «127.0.0.1:порт» — порт не число


# --------------------------------------------------------------------------- #
# CSRF: изменяющий запрос с чужого origin
# --------------------------------------------------------------------------- #
# Проверки Host мало. При атаке из браузера Host как раз 127.0.0.1:5001, а «простой»
# POST (без preflight) чужая открытая страница отправить может — и /api/cancel,
# /api/video_cancel, /api/ai_stop или любой эндпоинт, терпящий пустое тело,
# выполнится (.github/SECURITY.md относит это к уязвимостям). Браузер САМ проставляет
# Sec-Fetch-Site (страница его подделать не может), поэтому смотрим на него, а если
# его нет — на Origin. У curl/CLI/тестового клиента Flask нет ни того, ни другого:
# их не блокируем, иначе сломается весь внешний вызов API.
_MUTATING_METHODS = ("POST", "PUT", "PATCH", "DELETE")
_SITE_SAME = {"same-origin", "none"}

# GET-роуты с ПОБОЧНЫМ действием: открывают диалог выбора файла
# (Tk-подпроцесс, /api/pick*) или пишут кэш волны РЯДОМ с файлом (/api/waveform).
# Чужой странице хватало <img src> или <script src> на такой адрес — ответ ей не
# прочитать, но диалог уже открылся, а файл на диске появился. Sec-Fetch-Site их и
# так закрывал, а вот Origin проверялся только у изменяющих методов: браузер,
# отправивший простой GET с Origin и без Sec-Fetch-Site, проходил. Поэтому у этих
# путей Origin проверяется ровно как у POST. Остальные GET (статусы, списки) — как
# раньше: чтение чужой странице ничего не даёт, а сломать его легко.
_SIDE_EFFECT_GETS = ("/api/pickmedia", "/api/pickfiles", "/api/pickone",
                     "/api/pickaudio", "/api/pickdir", "/api/waveform")


def _origin_check_required() -> bool:
    """Проверять ли Origin у этого запроса: он обязателен у изменяющих методов и у
    побочных GET (см. _SIDE_EFFECT_GETS)."""
    if request.method in _MUTATING_METHODS:
        return True
    return request.method == "GET" and request.path in _SIDE_EFFECT_GETS


def _origin_is_local(origin: str) -> bool:
    """Origin (`схема://хост:порт`) — наш интерфейс? Сравниваем ХОСТ: схема и порт
    к локальности не относятся (тестовый профиль живёт на 5098)."""
    if not origin:
        return False
    from urllib.parse import urlsplit
    try:
        h = urlsplit(origin).hostname
    except ValueError:            # битый Origin (например «http://[») — не наш
        return False
    if not h:                     # схема без хоста («file:///») — не наш origin
        return False
    return h.strip().lower() in _LOCAL_HOSTS


def _forbidden_origin() -> tuple[Response, int]:
    r = umsg_err(ReelsiError(umsg("forbidden_origin", "запрос пришёл с чужого сайта")))
    return jsonify(**r), 403


@bp.before_request
def _block_dns_rebinding() -> Response | tuple[Response, int] | None:
    if not _host_is_local(request.host):
        r = umsg_err(ReelsiError(umsg("localhost_only", "только с localhost")))
        return jsonify(**r), 403
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None:
        if site.strip().lower() not in _SITE_SAME:
            return _forbidden_origin()
    elif _origin_check_required():
        origin = request.headers.get("Origin")
        if origin is not None and not _origin_is_local(origin):
            return _forbidden_origin()
    return None          # «не блокируем» — у before_request это и есть None


@bp.after_app_request
def _block_clickjacking(response: Response) -> Response:
    """Защита от clickjacking: запрет встраивания страницы во фрейм.

    Клики пользователя внутри <iframe> на чужом сайте идут с заголовком
    Sec-Fetch-Site: same-origin — проверка _block_dns_rebinding их пропускает
    (опасные действия: удаление клипов, clean_tmp, delstyle, delete_profile).
    Заголовки ставятся на все ответы приложения, не перетирая уже установленные.
    """
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    return response


@bp.before_request
def _check_json_body() -> tuple[Response, int] | None:
    """Тело запроса обязано быть JSON-объектом.

    Тела-массивы (`[1, 2]`), строки (`"x"`), числа (`5`) роняли 18 роутов в 500:
    каждый роут ждёт словарь и делает `d.get(...)`. Пустые тела и не-JSON не
    трогаем — роуты сами решают, допускать ли их.
    """
    if request.method in ("POST", "PUT", "PATCH") and request.path.startswith("/api/"):
        data = None
        if request.is_json:
            data = request.get_json(silent=True)
        elif request.data and request.data.strip():
            try:
                import json
                data = json.loads(request.data)
            except ReelsiError: raise
            # тело не разобралось как JSON: это не ошибка этого слоя, data=None, роут сам решает, что с телом делать
            except Exception:
                data = None
        if data is not None and not isinstance(data, dict):
            r = umsg_err(ReelsiError(umsg("bad_body", "Тело запроса должно быть JSON-объектом")))
            return jsonify(**r), 400
    return None          # тело не проверяем — «пропускаем запрос», как и раньше


# Файлы, которые /api/media не отдаёт никогда. Он умеет отдать что угодно с диска —
# это нужно для превью материала, лежащего где попало, — но секреты через него утекать
# не должны ни при каком стечении обстоятельств. Список — только УЧЁТНЫЕ ДАННЫЕ: медиа
# лежит где попало, и запрещать «личное» вообще значит запрещать половину диска.
_NEVER_SERVE = ("ai_config.json", "ai_config.test.json", "rclone.conf")


def _never_serve(path: str) -> bool:
    """Секрет ли это. Помимо имён из _NEVER_SERVE сверяем РЕАЛЬНЫЙ путь конфига rclone:
    он переезжает переменной REELSI_RCLONE_CONF (изолированный профиль на 5098), и там
    лежат токены гугл-диска — по одному имени такой файл не поймать.

    Сверяем basename и присланного пути, и его os.path.realpath: симлинк с
    безобидным именем (например, harmless.png -> ai_config.json) иначе обходит денилист
    секретов. Сегодня сервер и так слушает только localhost (см. _block_dns_rebinding),
    но эта проверка — последний рубеж, который переживёт вынос интерфейса наружу (REMOTE_PLAN).

    Сравнение через os.path.samefile с известными существующими секретами:
    жёсткая ссылка (os.link) оставляет безобидное имя (clip.mp4) и не раскрывается через
    os.path.realpath (указывает напрямую на тот же inode/file index ФС). Сравнение
    по samefile ловит и симлинки, и жёсткие ссылки. Любое OSError при проверке означает,
    что по этому признаку файл секретом не является (имя и realpath проверены ранее)."""
    if not path:
        return False
    if os.path.basename(path).lower() in _NEVER_SERVE:
        return True
    try:
        real = os.path.realpath(path)
    except ReelsiError: raise
    # realpath не получился: имя исходного пути уже проверено выше, ссылки ловит samefile ниже
    except Exception:
        real = path
    if os.path.basename(real).lower() in _NEVER_SERVE:
        return True
    rc_conf: str | None = None
    try:
        from core.rclone import rclone_conf
        rc_conf = rclone_conf()
        if rc_conf and real == os.path.realpath(rc_conf):
            return True
    except ReelsiError: raise
    except Exception:      # конфига нет / путь не разрешается — имени выше достаточно
        pass  # конфига rclone нет / путь не разрешается — проверки по имени выше хватило
    try:
        if os.path.exists(path):
            candidates: list[str] = []
            try:
                import core.aicut.config as _ai_config
                ai_cfg = getattr(_ai_config, "AI_CONFIG_PATH", None)
                if ai_cfg:
                    candidates.append(ai_cfg)
            except ReelsiError: raise
            except Exception:
                pass  # модуль конфига ИИ не импортировался — путь добавят следующие строки
            try:
                candidates.append(paths.root("ai_config.json"))
                candidates.append(paths.root("ai_config.test.json"))
            except ReelsiError: raise
            except Exception:
                pass  # путь конфига не построился — в списке секретов его просто не будет
            if rc_conf:
                candidates.append(rc_conf)
            for secret in candidates:
                try:
                    if secret and os.path.exists(secret) and os.path.samefile(path, secret):
                        return True
                except OSError:
                    continue
    except OSError:
        pass  # сравнить пути не удалось — считаем, что это не секрет
    return False


def sidecar_path(base: str, suffix: str) -> str:
    """Путь к сайдкару рядом с базовым файлом и проверка его безопасности.

    Строит путь `<stem><suffix>` рядом с `base` (или `<base><suffix>`, если у
    `base` нет расширения).

    Отказывает (ReelsiError), если сайдкар — секрет по `_never_serve` или
    ссылка (симлинк/жёсткая ссылка), уводящая из каталога базового файла
    (realpath сайдкара не в том же каталоге, что realpath базы).
    Обычный файл или отсутствие файла — путь возвращается как есть.
    """
    if not base or not isinstance(base, str) or not base.strip():
        return ""
    clean_base = base.strip().strip('"')
    stem = os.path.splitext(clean_base)[0]
    target = (stem + suffix) if suffix else clean_base

    if _never_serve(target):
        raise ReelsiError(umsg("forbidden_sidecar", f"Недопустимый сайдкар: {target}", path=target))

    if os.path.lexists(target):
        # realpath не получился — отказ, а не сравнение по abspath: abspath не раскрывает
        # ссылки, и проверка выхода из папки стала бы слабее обычной (симлинк обошёл бы её).
        try:
            real_base = os.path.realpath(clean_base)
            real_base_dir = os.path.normcase(os.path.dirname(real_base))
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("forbidden_sidecar", f"Недопустимый сайдкар: {target}", path=target)) from e

        try:
            real_target = os.path.realpath(target)
            real_target_dir = os.path.normcase(os.path.dirname(real_target))
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("forbidden_sidecar", f"Недопустимый сайдкар: {target}", path=target)) from e

        if real_base_dir != real_target_dir:
            raise ReelsiError(umsg("forbidden_sidecar", f"Недопустимый сайдкар: {target}", path=target))

    return target


def is_reelsi_target(path: Any, kind: str) -> bool:
    """Своя ли цель у роута, который по ней УДАЛЯЕТ: нарезка (`kind="cut"`) или папка вывода (`kind="outdir"`).

    ПОЧЕМУ отдельная функция: путь приезжает в ТЕЛЕ ЗАПРОСА, то есть это данные
    снаружи, а роут по нему сносит файлы. `/api/clip_delete` считал stem от любого
    имени и удалял всё `<stem>.*` рядом — тело `{"xml": ".../Documents/notes.txt"}`
    уносило notes.txt и notes.<что угодно> (внешнее ревью 2026-09-22, P0-2).
    `/api/clean_tmp` отдавал присланный каталог в `draftrender.clean_tmp` и в
    `shutil.rmtree` по `roto/_cache`, то есть чистил чужую папку (P0-3). Последним
    рубежом оставались только localhost и проверка Origin — это защита от чужой
    страницы, а не проверка цели: опечатка в теле, старый клиент или свой скрипт на
    той же машине проходили насквозь. Следующий удаляющий роут должен брать готовое
    отсюда, а не писать заново.

    `cut` — цель обязана быть файлом `.xml` (ровно; регистр не важен), файл
    существует, и это выход нарезки: рядом лежит `<stem>.project.json` ЛИБО корень
    самого XML — `xmeml` (не разобрался ElementTree — не нарезка).

    `outdir` — цель обязана быть каталогом и либо совпадать с папкой вывода
    приложения (`app_out_dir`, как её берут соседние роуты) или лежать ВНУТРИ неё,
    либо содержать хоть один `*.project.json`. Чужая папка под это не подходит, а
    своя пустая (свежая `Reelsi_out` без нарезок) — подходит по пути.

    Функция только отвечает «можно ли трогать»: ничего не удаляет и не бросает
    исключений на кривом пути. Текст ошибки и её umsg-код (`not_a_cut` /
    `not_out_dir`) — дело роута, чтобы сухой прогон и удаление отбивались одинаково.
    """
    if not isinstance(path, str) or not path.strip():
        return False
    if kind == "cut":
        try:
            if os.path.splitext(path)[1].lower() != ".xml" or not os.path.isfile(path):
                return False
            try:
                proj_path = sidecar_path(path, ".project.json")
                if proj_path and os.path.isfile(proj_path):
                    return True
            except ReelsiError:
                pass  # сайдкар-секрет/ссылка наружу → не считаем проектным признаком, дальше решаем по самому XML
            import xml.etree.ElementTree as ET
            # Локальное имя тега: `{ns}xmeml` — всё ещё xmeml, а любая другая
            # ошибка разбора означает мусор, а не нарезку.
            tag = str(ET.parse(path).getroot().tag).split("}")[-1]
        except ReelsiError: raise
        # любой сбой разбора XML (битый или не-XML файл) означает «не нарезка», а не отказ запроса
        except Exception:
            return False
        return tag.strip().lower() == "xmeml"
    if kind == "outdir":
        if not os.path.isdir(path):
            return False
        try:
            real = os.path.normcase(os.path.realpath(path))
            own = os.path.normcase(os.path.realpath(app_out_dir(DEFAULT_BASE)))
        except (OSError, ValueError):
            real = own = ""
        if own and (real == own or real.startswith(own + os.sep)):
            return True
        return bool(glob.glob(os.path.join(path, "*.project.json")))
    return False

JOB: dict[str, Any] = {
    "running": False, "log": [], "results": [], "failed": [], "done": False, "cancel": False,
    "log_base": 0,   # log_base = сколько строк срезано с начала (для ?since=)
    "kind": "", "label": "", "progress": None,  # kind: cut|draft|build; progress: {"i","n"}
    "stalled": False}   # процесс нарезки молчит дольше CUT_STALL_S
LOCK = threading.Lock()
LOG_CAP = 4000          # ИИ-нарезка стримит тысячи строк — без кэпа лог растёт бесконечно


def job_log_add(state: dict[str, Any], lock: threading.Lock, line: Any,
                vars: dict[str, Any] | None = None) -> None:
    """Строка в лог джоба: запись через log_entry (перевод шаблона и формат чисел на клиенте)
    и потолок LOG_CAP со сдвигом log_base (для ?since=). Общая для всех джобов с логом."""
    with lock:
        state["log"].append(log_entry(str(line), vars))
        over = len(state["log"]) - LOG_CAP
        if over > 0:
            del state["log"][:over]
            state["log_base"] += over


def job_log_since(state: dict[str, Any], since: int) -> tuple[list[Any], int]:
    """Срез лога для ?since=: (строки после since, общее число строк). Вызывать под замком джоба."""
    start = max(0, since - state["log_base"])
    return state["log"][start:], state["log_base"] + len(state["log"])


def emit(line: str, /, **vars: Any) -> None:
    job_log_add(JOB, LOCK, line, vars)


# --- одиночные и параллельные ИИ-вызовы (жёлтые / вставки / интро) -----------------
# «Стоп» и перезагрузка страницы рвут fetch у клиента, но поток сервера ещё сидит в
# стриме провайдера. Считаем живые потоки и контролируем лимит одновременных вызовов
# (одиночные — строго по одному, пачки одного запуска — до concurrency шага).
AI_ACTIVE = 0
AI_ACTIVE_BY: dict[tuple[str, str | None] | str | None, int] = {}
AI_BATCH_BY_EP: dict[int, tuple[str, str | None] | str | None] = {}
AI_WAIT_SEC = 25


def _ai_begin(label: str = "", batch: str | None = None, step: str | None = None) -> int:
    """Занять ИИ-вызов (одиночный или в составе пачки batch).
    Одиночный отменяет предыдущий (по epoch) и ждёт освобождения.
    Пачка вызовов ждёт завершения чужих вызовов и соблюдает concurrency шага."""
    global AI_ACTIVE
    from core import aicut
    if batch is None:
        ep = aicut.begin_call()          # старый поток увидит чужой epoch и выйдет сам
        t0 = time.time()
        warned = False
        while True:
            with LOCK:
                if AI_ACTIVE == 0:
                    AI_ACTIVE += 1
                    AI_ACTIVE_BY[None] = AI_ACTIVE_BY.get(None, 0) + 1
                    AI_BATCH_BY_EP[ep] = None
                    return ep
                if time.time() - t0 >= AI_WAIT_SEC:
                    AI_ACTIVE += 1
                    AI_ACTIVE_BY[None] = AI_ACTIVE_BY.get(None, 0) + 1
                    AI_BATCH_BY_EP[ep] = None
                    break
            if not warned:
                warned = True
                if label:
                    emit("⏳ жду завершения предыдущего ИИ-вызова ({label})…", label=label)
                else:
                    emit("⏳ жду завершения предыдущего ИИ-вызова…")
            time.sleep(0.25)
        emit("! предыдущий ИИ-вызов не отпустил провайдера за {sec}с — стартую поверх него", sec=AI_WAIT_SEC)
        return ep

    limit = aicut.step_concurrency(step) if step else 1
    ep = aicut.begin_call(batch)
    t0 = time.time()
    warned = False
    waited_foreign = False
    slot_key: tuple[str, str | None] = (batch, step)
    while True:
        if aicut.cancelled():
            aicut.end_call(ep)
            raise ReelsiError(aicut.cancel_reason())
        with LOCK:
            other_active = sum(
                cnt for k, cnt in AI_ACTIVE_BY.items()
                if (k[0] if isinstance(k, tuple) else k) != batch and cnt > 0
            )
            foreign_clear = (other_active == 0)
            if not foreign_clear and not waited_foreign:
                if time.time() - t0 >= AI_WAIT_SEC:
                    waited_foreign = True
            if foreign_clear or waited_foreign:
                if AI_ACTIVE_BY.get(slot_key, 0) < limit:
                    AI_ACTIVE += 1
                    AI_ACTIVE_BY[slot_key] = AI_ACTIVE_BY.get(slot_key, 0) + 1
                    AI_BATCH_BY_EP[ep] = slot_key
                    if waited_foreign:
                        emit("! предыдущий ИИ-вызов не отпустил провайдера за {sec}с — стартую поверх него", sec=AI_WAIT_SEC)
                    return ep
        if not foreign_clear and not waited_foreign:
            if not warned:
                warned = True
                if label:
                    emit("⏳ жду завершения предыдущего ИИ-вызова ({label})…", label=label)
                else:
                    emit("⏳ жду завершения предыдущего ИИ-вызова…")
        time.sleep(0.1)


def _ai_end(ep: int, unload: bool = False) -> None:
    """Освободить вызов. Выгружаем модель ТОЛЬКО если вызов всё ещё актуален
    и нет других живых вызовов — модель выгружает последний вызов пачки,
    а не первый закончивший."""
    global AI_ACTIVE
    from core import aicut
    with LOCK:
        batch_key = AI_BATCH_BY_EP.pop(ep, None)
        AI_ACTIVE = max(0, AI_ACTIVE - 1)
        if batch_key in AI_ACTIVE_BY:
            AI_ACTIVE_BY[batch_key] = max(0, AI_ACTIVE_BY[batch_key] - 1)
            if AI_ACTIVE_BY[batch_key] == 0:
                AI_ACTIVE_BY.pop(batch_key, None)
    try:
        if unload and aicut.is_current(ep) and not aicut.others_live(ep):
            try:
                aicut.unload_ours()      # освободить VRAM после генерации (только наши модели)
            except ReelsiError: raise
            except Exception as ex:
                log.warning("модели ИИ не выгрузились после генерации: %s — "
                            "видеопамять остаётся занятой", ex)
    finally:
        aicut.end_call(ep)


# Журнал заданий (job_state.json) переехал в core/jobstate.py: им пользуются и роуты (через
# этот модуль), и оркестрация рендера. Импорт и имена — в шапке файла; здесь остаётся то,
# что привязано к ЭКЗЕМПЛЯРАМ состояния этого модуля (JOB, LOCK) — их владелец один.
# Межпроцессного лока задач больше нет (SV7b): задания не ждут друг друга, очередь за
# ресурсом ведёт сервис ресурсов (см. «Сервис ресурсов» в docs/ARCHITECTURE.md).


def job_finish() -> None:
    """Джоб закончился: снять running. Метку задания для сервиса снимает поток задания —
    `job_thread` держит её на всё время своего тела."""
    with LOCK:
        JOB["running"] = False
        JOB["done"] = True
    journal_finish(JOB)          # закрытая запись в журнале: «не оборвано»


def job_busy_text(fallback: str) -> str:
    """Текст отказа «JOB уже занят» — двойной клик по СВОЕМУ держателю (нарезка/сборка/черновик).

    Раньше отказ шёл и от соседней копии интерфейса («Уже выполняется: <задача>»), теперь
    другие задания не мешают — отказ остаётся только при повторном нажатии в этом же
    держателе, и называть задачу имеет смысл: её прогресс виден в Логах."""
    with LOCK:
        label = str(JOB.get("label") or "")
    if label:
        return f"Уже выполняется: {label} — прогресс в Логах"
    return fallback


def job_tag() -> str:
    """Метка задания для сервиса ресурсов: по ней «Стоп» снимает его вызовы (`cancel_job`)."""
    return str(JOB.get("sched_tag") or "")


def job_thread(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Тело потока задания — в его метке (`job_tag`) и с приёмником журнала.

    Метка — контекстная переменная, а новый поток стартует с ПУСТЫМ контекстом: без этой
    обёртки вызовы сервиса из потока нарезки уходили бы без метки, и «Стоп» (`cancel_job`)
    их не нашёл бы. Приёмник — строка «жду ресурсы» в журнал задания, когда его вызов стоит
    в очереди сервиса. Метку берём в момент обёртки: поток создаётся сразу после job_start."""
    tag = job_tag()

    @functools.wraps(fn)     # имя цели потока — прежнее: по нему тесты и журнал видят задание
    def _run(*args: Any, **kwargs: Any) -> Any:
        with model_service.job_scope(tag, emit=emit):
            return fn(*args, **kwargs)
    return _run


def job_start(kind: str = "", label: str = "", **extra: Any) -> bool:
    """Атомарно занять JOB (защита от двойного клика). True = заняли, False = уже идёт.
    kind/label — структурный тип задачи для клиента (никакого сниффинга лога).

    Межпроцессного лока нет (SV7b): задание стартует сразу, даже если рендер или другая
    копия интерфейса уже работают. Тяжёлый вызов, которому не хватает памяти, встанет в
    очередь сервиса ресурсов, а журнал задания скажет, что он ждёт."""
    with LOCK:
        if JOB["running"]:
            return False
        JOB.update(running=True, log=[], results=[], failed=[], done=False, cancel=False,
                   log_base=0, kind=kind, label=label, progress=None, insmoved={},
                   items=[], stalled=False, sched_tag="job-" + uuid.uuid4().hex, **extra)
    try:
        from core import aicut
        aicut.clear_cancel()   # прошлый «Стоп» не должен убивать ИИ-шаги нового джоба
    except ReelsiError: raise
    except Exception as ex:
        log.warning("прошлый «Стоп» не сбросился (%s) — новый джоб "
                    "может прерваться на первом ИИ-шаге", ex)
    # Журнал заданий: снимок «что запущено» — сразу, до первого клипа.
    # После перезапуска сервера по нему видно, что задание было и на чём оборвалось.
    journal_bind(JOB, kind=kind or "cut", label=label)
    return True


def set_progress(i: int, n: int, name: str | None = None) -> None:
    """Структурный прогресс джоба (клип i из n) — клиент рисует бар по нему.

    name — имя обрабатываемого файла: без него в оверлее видно «клип i из n», но не
    видно, над каким клипом идёт работа (задание «единый прогресс»). Старые вызовы с
    двумя аргументами работают как раньше: ключа name в прогрессе просто нет.

    Обёртка: сама запись живёт в core/jobstate.py, а словарь JOB и его замок —
    здесь, и владелец у них один.
    """
    jobstate.set_progress(JOB, LOCK, i, n, name)


def set_stalled(flag: bool) -> None:
    """Флаг «процесс нарезки молчит дольше CUT_STALL_S».

    Процесс при этом НЕ убивается: долгая ASR молчит законно. Клиент показывает
    флаг в статусе, чтобы зависшая нарезка была видна, а не выглядела работой.

    Обёртка: запись — в core/jobstate.py, словарь JOB и замок — здесь.
    """
    jobstate.set_stalled(JOB, LOCK, flag)


# Файл состояния UI. Переопределяется через REELSI_UI_STATE — иначе ЛЮБОЙ второй
# инстанс (например тестовый профиль launch.json на 5098) пишет в боевое
# состояние: открыл тестовую страницу, что-то тронул — затёр набор/очередь рабочего.
UI_STATE_PATH = env("UI_STATE") or paths.root("ui_state.json")
