# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""ИИ: профили провайдеров, ключи, модели и одиночные вызовы (жёлтые/вставки/интро).

Ключи наружу отдаются ТОЛЬКО маской `•••xxxx` (config.mask_ai_key), обратно принимаются
либо новые целиком, либо та же маска — тогда берётся сохранённый (config.unmask_ai_key).
Действия POST /api/ai_config — в core/aicut/config_actions.py: здесь только диспетчер.
"""
import os, json, threading, time
from typing import Any, cast
import urllib.request
from flask import Response, jsonify, request
from ._core import _ai_begin, _ai_end, bp, emit, umsg_err, jstr
from .inserts import _insert_dest
from core.umsg import ReelsiError, umsg
from core.app_meta import http_req, t
from core.applog import get_logger

log = get_logger(__name__)

# Маскирование ключей живёт в core/aicut/config.py: это логика
# безопасности, а не HTTP. Имена-алиасы оставлены ради соседних роутов этого модуля
# (/api/ai_test, /api/ai_models): реализация при этом одна на всех, а не копия в роуте.
# mask_ai_key зовёт _masked_stock (ключи стоков в ответе) — тоже алиасом: имя
# реализации обязано жить в одном месте.
from core.aicut.config import (mask_ai_key as _mask_ai_key,
                               masked_connections as _masked_connections,
                               masked_profiles as _masked_profiles,
                               saved_profile_for_masked as _saved_profile_for_masked,
                               unmask_ai_key as _unmask_ai_key)
from core.aicut.config import _prov as _profile_provider, normalize_base_url as _norm_base
from core.aicut.config import _conn_fields as _profile_fields
# Действия роута /api/ai_config: ветки переехали в core целиком.
from core.aicut.config_actions import ACTIONS






def _log_tag(xml_path: str, batch: str | None) -> str:
    """Префикс строки лога в пачке: «[имя XML] » — по нему фронт берёт хвост СВОЕГО клипа.

    Ролики пачки считаются параллельно и пишут в общий JOB-лог: без префикса строки разных
    клипов перемешивались в одной подписи прогресса. Тег — то же имя XML без расширения,
    что и на фронте (stem файла), поэтому сторонам не нужно согласовывать его отдельно.
    Без batch (одиночный вызов) префикса нет — как было.
    """
    if not batch:
        return ""
    return "[" + os.path.splitext(os.path.basename(xml_path))[0] + "] "


@bp.route("/api/ai_yellow", methods=["POST"])
def api_ai_yellow() -> Response:
    """Ask the local LM Studio model to pick yellow-highlight words for an edited
    sequence XML. Writes <stem>.yellow.json next to it and returns the indices so
    the UI can load them into the highlight chips right away."""
    d = request.get_json() or {}
    xml_path = jstr(d, "xml").strip().strip('"')
    try:
        if not os.path.isfile(xml_path):
            raise ReelsiError(umsg("file_not_found", f"Файл не найден: {xml_path}",
                                  path=xml_path))
        batch = jstr(d, "batch").strip()[:64] or None
        ep = _ai_begin("жёлтые", batch=batch, step="yellow")
        try:
            from core import aicut
            # В пачке строки лога принадлежат КОНКРЕТНОМУ клипу — помечаем их именем XML
            # (без расширения): параллельные ролики пишут в общий лог, и без префикса фронт
            # не мог отделить свой хвост от чужого. Без batch — как раньше, без префикса.
            def _emit(line: str = "", /, **vars: Any) -> None:
                emit((_log_tag(xml_path, batch) + line) if line else line, **vars)

            res = aicut.cmd_yellow(xml_path, model=(jstr(d, "model") or None),
                                   url=(jstr(d, "url") or None), emit=_emit)
            return jsonify(ok=True, yellow=res["yellow"], colored=res.get("colored", []),
                           total=res["total"])
        except (ReelsiError, SystemExit) as e:      # LM Studio недоступен / отказ модели
            return jsonify(**umsg_err(e))
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("yellow_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
        finally:
            _ai_end(ep)
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


@bp.route("/api/ai_inserts", methods=["POST"])
def api_ai_inserts() -> Response:
    """Local LLM предлагает вставки (10 фото + 3 видео) по субтитрам XML. Выгружает
    модель после. Возвращает список для меню вставок."""
    d = request.get_json() or {}
    xml_path = jstr(d, "xml").strip().strip('"')
    try:
        if not os.path.isfile(xml_path):
            raise ReelsiError(umsg("file_not_found", f"Файл не найден: {xml_path}",
                                  path=xml_path))
        batch = jstr(d, "batch").strip()[:64] or None
        ep = _ai_begin("вставки", batch=batch, step="inserts")
        unload = False
        try:
            from core import aicut
            notes = []                      # сдвиги таймингов/зон видны в UI-логе, а не глушатся
            def _emit(line: str = "", /, **vars: Any) -> None:
                s = t(line, **vars) if line else ""
                notes.append(s)             # notes — готовый текст ответа, он без служебного префикса
                emit((_log_tag(xml_path, batch) + line) if line else line,
                     **vars)                # в JOB-лог строка уходит с именем клипа

            speaker = jstr(d, "speaker") or None
            res = aicut.cmd_inserts(xml_path, model=(jstr(d, "model") or None),
                                    count=d.get("count"), avoid=d.get("avoid"),
                                    rejected=d.get("rejected"),
                                    emit=_emit,
                                    speaker=speaker)
            unload = True
            # ins_target — цель набора (из профиля спикера): фронт хранит её в
            # c.insTarget и по ней считает «добрать», не зашивая 13 в JS.
            return jsonify(ok=True, inserts=res["inserts"], insTarget=res["ins_target"],
                           log=notes)
        except (ReelsiError, SystemExit) as e:
            return jsonify(**umsg_err(e))
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("inserts_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
        finally:
            _ai_end(ep, unload=unload)
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


# ---- профили ИИ-провайдеров (шестерёнка в webui, как в Roo Code) ----------
# Маскирование ключей — в core/aicut/config.py, действия — в core/aicut/config_actions.py
# в HTTP-модуле от них остались только импорты выше и диспетчер ниже.
def _masked_stock(cfg: dict[str, Any]) -> dict[str, str]:
    """Ключи стоков (раздел `stock` ai_config.json) наружу — только маской «•••xxxx»,
    как ключи профилей: браузер не место для секрета. `env:VAR` не маскируется: это
    имя переменной окружения, значение подставит resolve_key уже на сервере.

    Список провайдеров — из самого стока (`core.stock.PROVIDERS`): новый сток
    появляется в ⚙ одной правкой, а не двумя. Поле ключа есть только у провайдера с
    `keyed=True` (как в core/aicut/config_actions.py): у Openverse ключа нет и поля
    в ответе не должно быть — иначе интерфейс нарисует ключ, которого стоку не нужно.

    `off` — список выключенных галкой провайдеров (у Openverse выключатель не ключ, а
    именно этот список): интерфейс по нему ставит галку «Искать на Openverse»."""
    from core import stock
    section = cfg.get("stock")
    section = section if isinstance(section, dict) else {}
    out: dict[str, Any] = {}
    for prov in stock.PROVIDERS:
        if not stock.PROVIDER_META[prov]["keyed"]:
            continue
        raw = section.get(prov + "_key")
        out[prov + "_key"] = _mask_ai_key(raw if isinstance(raw, str) else "")
    off = section.get("off")
    out["off"] = [p for p in off if isinstance(p, str)] if isinstance(off, list) else []
    return out


def _step_models(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Подключение и модель каждого шага: из его профиля (step_profile). Ключа здесь нет.
    Ссылка на удалённое подключение: connection остаётся именем (видно, что сломано),
    модель отдаётся как есть — без падения, поэтому strict=False."""
    from core import aicut
    out: dict[str, dict[str, Any]] = {}
    for k in aicut.STEP_REASONING_DEFAULT:
        p = (cfg.get("profiles") or {}).get(aicut.step_profile(k)) or {}
        fields = _profile_fields(cfg, p, strict=False)
        out[k] = {"connection": p.get("connection") or None,
                  "model": str(fields.get("model") or "")}
    return out


def _ai_config_answer(cfg: dict[str, Any], full: bool = False) -> dict[str, Any]:
    """Ответ /api/ai_config — ОДНА функция на обе ветки: набор полей у них общий.

    Раньше этот набор был продублирован в GET- и POST-ветках дословно, и правка
    одной ветки молча расходилась с другой, хотя интерфейс читает ответ действия тем же
    кодом, что и ответ загрузки. `full` — то, что отдавал ТОЛЬКО GET: подсказки моделей,
    каталог возможностей (models.dev) и пресеты провайдеров, нужные вкладке «ИИ» при
    загрузке. Набор полей каждой ветки при этом не изменился.
    """
    from core import aicut, encoders
    step_conc: dict[str, int] = {}
    for k in aicut.STEP_REASONING_DEFAULT:
        try:
            step_conc[k] = aicut.step_concurrency(k)
        except ReelsiError: raise
        except Exception as e:
            log.warning("Параллельность шага %s не определилась, беру 1: %s", k, e)
            step_conc[k] = 1
    ans: dict[str, Any] = {
        "active": cfg.get("active"),
        "profiles": _masked_profiles(cfg),
        # Подключения (провайдер, адрес, ключ) — маской; ключ вводится здесь один раз
        "connections": _masked_connections(cfg),
        "active_omni": cfg.get("active_omni") or aicut.OMNI_LOCAL,
        "active_cut_asr": cfg.get("active_cut_asr") or "gigaam",
        "active_cut_text_asr": cfg.get("active_cut_text_asr") or "",
        # подкаст: движок расшифровки (любой из каталога) и язык ("auto" — определит сам)
        "active_podcast_asr": cfg.get("active_podcast_asr") or "whisper",
        "podcast_lang": cfg.get("podcast_lang") or "auto",
        "active_image": cfg.get("active_image") or aicut.IMAGE_OFF,
        "active_video": cfg.get("active_video") or aicut.VIDEO_OFF,
        "video_model": aicut.video_model_cfg(),
        "video_resolution": aicut.video_resolution_cfg(aicut.video_model_cfg()),
        "image_rembg": bool(cfg.get("image_rembg", True)),
        "rembg_model": aicut.rembg_model(),
        # режим мог остаться от старой версии — наружу отдаём только известный
        "glitch_glow": (cfg.get("glitch_glow")
                        if cfg.get("glitch_glow") in aicut.GLITCH_GLOW_MODES else "builtin"),
        "ae_build_workers": cfg.get("ae_build_workers", "auto"),
        "reasoning_steps": {k: aicut.step_reasoning(k)
                            for k in aicut.STEP_REASONING_DEFAULT},
        # Что РЕАЛЬНО уйдёт в API (после понижения невалидного уровня
        # под модель из каталога) — единственное, что показывает интерфейс.
        "reasoning_effective": {k: aicut.effective_step_reasoning(k)
                                for k in aicut.STEP_REASONING_DEFAULT},
        "step_profiles": {k: aicut.step_profile(k)
                          for k in aicut.STEP_REASONING_DEFAULT},
        # Подключение и модель КАЖДОГО шага — для выбора в настройках шага (подключение +
        # модель из списка провайдера). Профиль старого формата: connection = null.
        "step_models": _step_models(cfg),
        "step_local": {k: aicut.step_is_local(k)
                       for k in aicut.STEP_REASONING_DEFAULT},
        "step_concurrency": step_conc,
        # Переопределения НА ШАГЕ (вкладки «Нарезка»/«Разметка»): словарь как в
        # конфиге — интерфейсу нужно СВОЁ число шага, а не только итоговое.
        "step_concurrency_override": (dict(cfg["step_concurrency_override"])
                                      if isinstance(cfg.get("step_concurrency_override"), dict)
                                      else {}),
        # Ключи стоков — маской, как ключи профилей (вкладка «Генерация» → «Стоки»)
        "stock": _masked_stock(cfg),
        # Чем кодировать видео, которое Reelsi пишет сам (⚙ → Инструменты → «Видеокодек»):
        # "auto" или семейство (nvidia/intel/amd/apple/cpu) — настройка МАШИННАЯ.
        "video_encoder": encoders.video_encoder_cfg(),
        # Где считать модели сервиса (⚙ → «Нарезка» → «Где считать модели»): "auto",
        # "cuda" или "cpu". Настройка МАШИННАЯ, как видеокодек, — она про железо этой
        # машины. Здесь она затем, чтобы интерфейс показал СОХРАНЁННЫЙ выбор сразу с
        # загрузкой настроек; сколько при этом слотов, отвечает /api/model_cap.
        "model_device": aicut.model_device_cfg(),
        # Прогонов решения нарезки, 1..3 (⚙ → «Нарезка» → «Прогонов решения»): голосование
        # большинством. Машинная настройка, как model_device, — отдаём сохранённое сразу.
        "cut_votes": aicut.cut_votes(),
        # Слушать звук при решении (⚙ → «Нарезка»): метки эмоции/громкости/тона к фразам.
        # Машинная настройка, рядом с cut_votes — отдаём сохранённое сразу.
        "cut_audio_tags": aicut.cut_audio_tags(),
        # Путь решения нарезки («text» | «audio») — вкладка «Нарезка» показывает сохранённый выбор сразу.
        "cut_path": aicut.cut_path(),
        # Путь, которым нарезка пойдёт на самом деле: «звук» по умолчанию с неслышащей моделью
        # идёт текстом, и сводка с настройками обязаны показывать то, что шлём.
        "cut_path_effective": aicut.cut_path_effective(),
    }
    # Живые кодеки этой машины. Проба — микро-энкод (секунды), поэтому поля нет, пока
    # список не посчитан: GET /api/ai_config зовётся часто и обязан отвечать сразу.
    # Не посчитан — фронт сходит за ним отдельным запросом (/api/encoders).
    live = encoders.cached_available("master")
    if live is not None:
        ans["video_encoders"] = {"available": live, "auto": encoders.auto_family("master")}
    if not full:
        return ans
    # Возможности моделей профилей из каталога models.dev: по ним
    # фронт показывает в селекте «Ум» уровни из каталога, а рядом с моделью —
    # контекст, потолок вывода и цену. Каталога нет/модель неизвестна — пусто,
    # фронт живёт по своим фолбэкам.
    model_caps = {}
    for p in (cfg.get("profiles") or {}).values():
        mid = (p.get("model") or "").strip()
        if not mid:
            continue
        model_caps[mid.lower()] = aicut.catalog.caps(_profile_provider(cfg, p), mid)
    ans.update(image_model_hints=aicut.IMAGE_MODEL_HINTS,
               video_model_hints=aicut.VIDEO_MODEL_HINTS,
               video_models=aicut.video_model_list(),
               video_resolutions=list(aicut.VIDEO_RESOLUTIONS),
               video_aspects=list(aicut.VIDEO_ASPECTS),
               presets=aicut.PROVIDER_PRESETS,
               reasoning_levels=list(aicut.REASONING_LEVELS),
               reasoning_step_titles=aicut.STEP_TITLES,
               reasoning_models=list(aicut.REASONING_MODELS),
               reasoning_examples=list(aicut.REASONING_EXAMPLES),
               reasoning_defaults={k: v.get("default") for k, v in model_caps.items()
                                   if v.get("default") is not None},
               model_caps=model_caps)
    return ans


@bp.route("/api/ai_config", methods=["GET", "POST"])
def api_ai_config() -> Response:
    """Профили ИИ-провайдеров. GET — {active, profiles(ключи маскированы), presets}.
    POST {action}: действия и их поля — в core/aicut/config_actions.ACTIONS (set_active
    {name} · save_profile {name, old_name?, profile, set_active?} · delete_profile
    {name} и прочие). Ключи живут ТОЛЬКО в ai_config.json на сервере (файл в
    .gitignore)."""
    from core import aicut
    if request.method == "GET":
        return jsonify(**_ai_config_answer(aicut.load_ai_config(), full=True))
    d = request.get_json() or {}
    act = d.get("action")
    cfg = aicut.load_ai_config()
    try:
        action = ACTIONS.get(cast(str, act))
        if action is None:
            raise ReelsiError(umsg("unknown_action", f"Неизвестное действие: {act}", act=act))
        action(cfg, d)
        aicut.save_ai_config(cfg)
        return jsonify(ok=True, **_ai_config_answer(cfg))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))
    except ReelsiError: raise
    # сбой уходит в ответ (umsg_err): панель ИИ показывает текст ошибки, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("ai_config_failed", f"{type(e).__name__}: {e}",
                                                  err=f"{type(e).__name__}: {e}"))))


@bp.route("/api/encoders", methods=["GET"])
def api_encoders() -> Response:
    """Что реально работает на этой машине для кодека МАСТЕРА (⚙ → Инструменты → «Видеокодек»).

    Проба — микро-энкод каждого семейства: первый заход занимает секунды, дальше ответ
    берётся из кэша процесса (core.encoders). Поэтому и отдельный роут: GET /api/ai_config
    зовётся часто и ждать пробы ему нельзя. `auto` — то, что выберет «Авто», `available` —
    всё живое в порядке предпочтения (по ним интерфейс гасит недоступные пункты)."""
    from core import encoders
    try:
        return jsonify(ok=True, available=encoders.available("master"),
                       auto=encoders.auto_family("master"))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


def _connection_from_body(d: dict[str, Any]) -> dict[str, Any] | None:
    """Подключение из тела `{"connection": "<имя>"}` — его СОХРАНЁННЫЕ ключ, адрес и
    заголовки пойдут в запрос; значения тела для них не читаются (как у маски профиля).
    None — в теле подключения нет, работает прежняя форма."""
    cname = jstr(d, "connection").strip()
    if not cname:
        return None
    from core import aicut
    conn = (aicut.load_ai_config().get("connections") or {}).get(cname)
    if not isinstance(conn, dict):
        raise ReelsiError(umsg("no_connection",
            f"Подключение «{cname}» не найдено — выбери его в ⚙ «Подключения»", conn=cname))
    return conn


def _prof_from_connection(conn: dict[str, Any], d: dict[str, Any], p: Any) -> dict[str, Any]:
    """Профиль для мини-вызова из подключения: провайдер, адрес, ключ и заголовки — от
    подключения, модель — из тела (та, что стоит в форме профиля)."""
    from core import aicut
    provider = conn.get("provider") or "lmstudio"
    base = (_norm_base(conn.get("base_url") or "")
            or aicut.PROVIDER_PRESETS.get(provider, {}).get("base_url") or "")
    prof: dict[str, Any] = {
        "provider": provider,
        "base_url": _norm_base(base),
        "api_key": aicut.resolve_key(conn.get("api_key") or ""),
        "model": (jstr(p or {}, "model") or jstr(d, "model")).strip(),
        "reasoning": "off",
        "name": jstr(d, "name") or "(тест)"}
    if isinstance(conn.get("headers"), dict) and conn["headers"]:
        prof["headers"] = dict(conn["headers"])
    return prof


@bp.route("/api/ai_test", methods=["POST"])
def api_ai_test() -> Response:
    """Кнопка «Проверить»: мини-вызов через выбранный бэкенд. Тестирует данные из
    формы (body.profile, ключ-маска подменяется сохранённым) или активный профиль."""
    from core import aicut
    import time as _t
    d = request.get_json() or {}
    p = d.get("profile")
    if p is not None and not isinstance(p, dict):
        return jsonify(**umsg_err(ReelsiError(umsg("bad_profile",
                                                  "Поле profile должно быть объектом"))))
    try:
        conn = _connection_from_body(d)
        if conn is not None:
            # Подключение из формы профиля: ключ и адрес — сохранённые у подключения
            prof = _prof_from_connection(conn, d, p)
        elif p:
            # Ключ-маска: ключ, адрес и заголовки берём из сохранённого профиля ЦЕЛИКОМ,
            # значения формы для них игнорируем (см. _saved_profile_for_masked) — иначе
            # чужой base_url в теле уводил настоящий ключ на свой адрес.
            saved = _saved_profile_for_masked(p, jstr(d, "name"))
            if saved:
                raw_key = saved.get("api_key")
                raw_base = saved.get("base_url")
                hdrs = saved.get("headers") if isinstance(saved.get("headers"), dict) else None
            else:
                # профиля нет (маска при чужом имени) — прежнее поведение: ключ из формы,
                # а маска остаётся пустым ключом, а не уезжает провайдеру как есть.
                # Заголовки из формы могли прийти маской (их закрывает GET /api/ai_config):
                # отправить «•••xxxx» провайдеру — сломать проверку на ровном месте.
                raw_key = _unmask_ai_key(p.get("api_key"), jstr(d, "name"))
                raw_base = p.get("base_url")
                hdrs = p.get("headers") if isinstance(p.get("headers"), dict) else aicut.parse_headers_text(p.get("headers_text"))
                hdrs = aicut.resolve_header_mask(hdrs, jstr(d, "name"))
            prof = {"provider": p.get("provider") or "lmstudio",
                    "base_url": aicut.normalize_base_url(raw_base or ""),
                    "api_key": aicut.resolve_key(raw_key),
                    "model": (p.get("model") or "").strip(),
                    "reasoning": (p.get("reasoning") or "off"),
                    "name": jstr(d, "name") or "(тест)"}
            if hdrs:
                prof["headers"] = hdrs
        else:
            prof = aicut.resolve_profile()
        if not prof["model"]:
            raise ReelsiError(umsg("model_not_set", "Не указана модель"))
        aicut.clear_cancel()
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}},
                  "required": ["ok"], "additionalProperties": False}
        t0 = _t.time()
        ask = aicut._ask_anthropic if prof["provider"] == "anthropic" else aicut._ask_openai
        res = ask(prof, "Ты — проверка связи.", 'Ответь ровно {"ok": true}', schema,
                  max_tokens=2000, emit=lambda *a, **k: None, retries=0)
        return jsonify(ok=bool(res.get("ok")), ms=int((_t.time() - t0) * 1000))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))
    except ReelsiError: raise
    # сбой уходит в ответ (umsg_err): панель ИИ показывает текст ошибки, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("ai_test_failed", f"{type(e).__name__}: {e}",
                                                  err=f"{type(e).__name__}: {e}"))))


@bp.route("/api/ai_models", methods=["POST"])
def api_ai_models() -> Response:
    """Кнопка «Обновить список»: модели провайдера. OpenAI-совместимые — GET
    {base}/models (работает у LM Studio и OpenRouter); Anthropic — Models API."""
    from core import aicut
    d = request.get_json() or {}
    p = d.get("profile")
    if p is not None and not isinstance(p, dict):
        return jsonify(**umsg_err(ReelsiError(umsg("bad_profile",
                                                  "Поле profile должно быть объектом"))))
    p = p or {}
    provider = jstr(p, "provider") or "lmstudio"
    # Ключ-маска: адрес и заголовки — тоже из сохранённого профиля (см.
    # _saved_profile_for_masked): иначе запрос со НАСТОЯЩИМ ключом уходил на
    # base_url из тела.
    try:
        conn = _connection_from_body(d)
        saved = _saved_profile_for_masked(p, jstr(d, "name")) if conn is None else None
    except ReelsiError as e:                     # подключения нет — отказ тем же ответом, что у остальных
        return jsonify(**umsg_err(e))
    if conn is not None:
        # подключение из формы профиля: ключ, адрес и заголовки — сохранённые у него
        provider = conn.get("provider") or "lmstudio"
        key = aicut.resolve_key(conn.get("api_key") or "")
        raw_base = ((conn.get("base_url") or "").strip()
                or aicut.PROVIDER_PRESETS.get(provider, {}).get("base_url") or "")
        hdrs = conn.get("headers") if isinstance(conn.get("headers"), dict) else None
    elif saved:
        key = aicut.resolve_key(saved.get("api_key"))
        raw_base = ((saved.get("base_url") or "").strip()
                or aicut.PROVIDER_PRESETS.get(provider, {}).get("base_url") or "")
        hdrs = saved.get("headers") if isinstance(saved.get("headers"), dict) else None
    else:
        key = aicut.resolve_key(_unmask_ai_key(p.get("api_key"), jstr(d, "name")))
        raw_base = ((p.get("base_url") or "").strip()
                or aicut.PROVIDER_PRESETS.get(provider, {}).get("base_url") or "")
        hdrs = p.get("headers") if isinstance(p.get("headers"), dict) else aicut.parse_headers_text(p.get("headers_text"))
        hdrs = aicut.resolve_header_mask(hdrs, jstr(d, "name"))
    base = aicut.normalize_base_url(raw_base)
    try:
        if not base:
            raise ReelsiError(umsg("base_url_not_set", "Не задан Base URL"))
        if provider == "anthropic":
            import anthropic
            client_kwargs = dict(api_key=key or None, base_url=base)
            anthropic_hdrs = aicut.apply_profile_headers({}, {"headers": hdrs})
            if anthropic_hdrs:
                client_kwargs["default_headers"] = anthropic_hdrs
            client = anthropic.Anthropic(**client_kwargs)
            ids = [m.id for m in client.models.list()]
            return jsonify(ok=True, models=sorted(ids), base_url=base)
        headers = {"Authorization": "Bearer " + key} if key else {}
        headers = aicut.apply_profile_headers(headers, {"headers": hdrs})
        data: Any = None
        probe_err = None
        try:
            req = http_req(base + "/models", headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
        except ReelsiError: raise
        except Exception as e:
            probe_err = e
            is_404 = isinstance(e, urllib.error.HTTPError) and e.code == 404
            is_json_err = isinstance(e, (json.JSONDecodeError, ValueError))
            if (is_404 or is_json_err) and not base.endswith("/v1"):
                try:
                    req_v1 = http_req(base + "/v1/models", headers=headers)
                    with urllib.request.urlopen(req_v1, timeout=20) as r:
                        data = json.load(r)
                    base = base + "/v1"
                    probe_err = None
                except ReelsiError: raise
                except Exception:
                    pass  # пробник /v1 не прошёл — причину поднимет probe_err ниже
        if data is None and probe_err is not None:
            raise probe_err
        models = [m.get("id") for m in (data.get("data") or []) if m.get("id")]
        # Возможности моделей — из каталога models.dev, а не из
        # supported_parameters ответа провайдера: это единственный источник правды.
        # Кнопка «Обновить список» заодно обновляет и каталог (force).
        # quick (шаговый выбор модели): каталог — из кэша, без принудительного
        # обновления, и без двух доп. запросов (картинки/видео) — иначе список
        # грузится по ~20 с и выглядит как поломка.
        quick = d.get("quick") is True
        efforts = {}
        default_enabled = {}
        caps = {}
        aicut.catalog.ensure_catalog(force=not quick, emit=emit)
        for mid in models:
            c = aicut.catalog.caps(provider, mid)
            if c.get("efforts"):
                efforts[(mid or "").lower()] = c["efforts"]
            if c.get("default") is not None:
                default_enabled[(mid or "").lower()] = c["default"]
            caps[(mid or "").lower()] = {
                k: c.get(k) for k in ("ctx_limit", "out_limit", "cost", "default",
                                      "audio_in", "reasoning")}
        # Выделенный Image API — отдельный каталог (/images/models): FLUX и прочие
        # чисто-картиночные модели в общий /models не попадают, а через
        # /chat/completions отвечают 404. Подмешиваем их в подсказки поля «Модель»,
        # чтобы профиль «Картинки» вообще можно было настроить, и запоминаем
        # supported_parameters (по ним gen_image решает, что можно слать).
        image: list[Any] = []
        if provider != "anthropic" and not quick:
            try:
                req = http_req(base + "/images/models", headers=headers)
                with urllib.request.urlopen(req, timeout=20) as r:
                    idata = json.load(r)
                aicut.images.IMAGE_MODELS = {
                    (m.get("id") or "").lower(): (m.get("supported_parameters") or {})
                    for m in (idata.get("data") or []) if m.get("id")}
                image = [m.get("id") for m in (idata.get("data") or []) if m.get("id")]
                models = sorted(set(models) | set(image))
            except ReelsiError: raise
            except Exception:
                pass                              # каталог картинок не отдался — не блокируем
        # Видео-модели — тоже отдельный каталог (/videos/models): Seedance/Veo/Kling в
        # общий /models не попадают, поэтому в подсказках поля «Модель» их не было.
        # Подмешиваем и запоминаем записи (по ним video_caps фильтрует запрос).
        video: list[Any] = []
        if provider != "anthropic" and not quick:
            try:
                req = http_req(base + "/videos/models", headers=headers)
                with urllib.request.urlopen(req, timeout=20) as r:
                    vdata = json.load(r)
                ventries = vdata.get("data") or vdata.get("models") or []
                vkey = aicut.video._catalog_key({"provider": provider, "base_url": base})
                aicut.video.set_video_catalog(vkey, ventries)
                video = [m.get("id") or m.get("slug") for m in ventries
                         if (m.get("id") or m.get("slug"))]
                models = sorted(set(models) | set(video))
            except ReelsiError: raise
            except Exception:
                pass                              # каталог видео не отдался — не блокируем
        # Модели с reasoning (пометка «· reasoning» в дата-листе) — по каталогу.
        # efforts отдельно — там те, у кого каталог перечислил УРОВНИ усилий.
        reasoning = [mid for mid in models
                     if aicut.catalog.caps(provider, mid).get("reasoning") is True]
        return jsonify(ok=True, models=sorted(models), base_url=base, reasoning_models=reasoning,
                       efforts=efforts,
                       default_enabled=default_enabled,
                       caps=caps,
                       image_models=image, video_models=video)
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))
    except ReelsiError: raise
    # сбой уходит в ответ (umsg_err): панель ИИ показывает текст ошибки, журнал не дублируем
    except Exception as e:
        return jsonify(**umsg_err(ReelsiError(umsg("ai_models_failed", f"{type(e).__name__}: {e}",
                                                  err=f"{type(e).__name__}: {e}"))))


@bp.route("/api/ai_genimage", methods=["POST"])
def api_ai_genimage() -> Response:
    """Сгенерить картинку-вставку по query (модель профиля «Картинки»).
    Сохраняется в <dest|insert_library>/generated/ + сразу в индекс insertlib
    (следующие ролики найдут её автоподбором бесплатно).
    Цена/скорость: FLUX Klein ~5с/$0.014, FLUX Pro ~15с/$0.030, Nano Banana ~3с/$0.034."""
    from core import aicut
    from core import insertlib
    d = request.get_json() or {}
    query = jstr(d, "query").strip()
    dest = _insert_dest(d)
    slot = jstr(d, "slot") or "a"                        # какая из двух приписок (кнопки 1/2)
    speaker = jstr(d, "speaker") or None                 # профиль спикера
    try:
        if not query:
            raise ReelsiError(umsg("empty_query", "Пустой запрос — у вставки нет query"))
        if slot not in aicut.IMAGE_PROMPT_SLOTS:
            raise ReelsiError(umsg("unknown_prompt_slot", f"Неизвестный слот промпта «{slot}»",
                                  slot=slot))
        prompt = aicut.build_image_prompt(query, slot=slot, speaker=speaker)
        # приписка стиля отдельно от собранного промпта — в базу картинка ложится с
        # полем look, и подбор отдаёт её спикерам в их стиле
        look = aicut.resolve_image_prompt_cfg(slot, speaker=speaker)["extra"]
        try:
            aicut.clear_cancel()
            _t = time.time()
            # **k обязателен: aicut зовёт emit структурно — emit("… {model}", model=…),
            # и глушилка без kwargs роняла УЖЕ СГЕНЕРЁННУЮ картинку на строчке лога
            # о цене (TypeError: unexpected keyword argument 'model') — деньги за
            # запрос списаны, результат выброшен.
            png = aicut.gen_image(prompt, emit=lambda *a, **k: None)
            _dt_gen = time.time() - _t
            # фон долой ДО сохранения — в базу картинка ложится уже прозрачной, как стоковые
            nobg, warn = True, ""
            _dt_rembg = 0.0
            if aicut.image_rembg_on():
                try:
                    _t = time.time()
                    png = insertlib.remove_bg(png)
                    _dt_rembg = time.time() - _t
                except ReelsiError: raise
                except Exception as e:                       # нет rembg / модель не скачалась
                    nobg, warn = False, f"фон не убран: {e}"
            else:
                nobg = False
            _t = time.time()
            path = insertlib.add_generated(png, query, dest, ru=jstr(d, "prompt"),
                                           look=look)
            _dt_add = time.time() - _t
            thumb = insertlib._thumb_b64(path)
            print(f"[ai_genimage] slot={slot} prompt={prompt!r} gen={_dt_gen:.1f}s "
                  f"rembg={_dt_rembg:.1f}s add={_dt_add:.1f}s", flush=True)
            return jsonify(ok=True, path=path, thumb=thumb, nobg=nobg, warn=warn)
        except (ReelsiError, SystemExit) as e:
            return jsonify(**umsg_err(e))
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("genimage_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


@bp.route("/api/rembg", methods=["POST"])
def api_rembg() -> Response:
    """«Убрать фон» у уже выбранного файла-вставки (кнопка на карточке) — как
    Remove Background в фотошопе. Прозрачный <имя>-nobg.png кладём сразу в базу
    (<dest>/photos) и вносим в индекс с описанием=запрос; исходник цел."""
    from core import insertlib
    d = request.get_json() or {}
    path = jstr(d, "path").strip()
    dest = _insert_dest(d)
    try:
        if not path or not os.path.exists(path):
            raise ReelsiError(umsg("file_missing", "Файл не найден"))
        try:
            out = insertlib.strip_bg_file(path, dest_dir=dest)
            changed = os.path.abspath(out) != os.path.abspath(path)
            if changed:                                  # в индекс, чтобы нашлась в след. роликах
                insertlib.adopt([{"path": out, "desc": jstr(d, "query"),
                                  "ru": jstr(d, "prompt")}], dest)
            return jsonify(ok=True, path=out, changed=changed)
        except (ReelsiError, SystemExit) as e:
            return jsonify(**umsg_err(e))
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("rembg_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


@bp.route("/api/ai_intro", methods=["POST"])
def api_ai_intro() -> Response:
    """ИИ-разметка интро + акценты посреди ролика (local LM Studio). Выгружает модель после."""
    d = request.get_json() or {}
    xml_path = jstr(d, "xml").strip().strip('"')
    try:
        if not os.path.isfile(xml_path):
            raise ReelsiError(umsg("file_not_found", f"Файл не найден: {xml_path}",
                                  path=xml_path))
        batch = jstr(d, "batch").strip()[:64] or None
        ep = _ai_begin("интро", batch=batch, step="intro")
        unload = False
        try:
            from core import aicut
            notes = []                      # прогресс стрима и переносы строк — в UI-лог, не в /dev/null
            def _emit(line: str = "", /, **vars: Any) -> None:
                s = t(line, **vars) if line else ""
                notes.append(s)             # notes — готовый текст ответа, он без служебного префикса
                emit((_log_tag(xml_path, batch) + line) if line else line,
                     **vars)                # в JOB-лог строка уходит с именем клипа

            # inserts из UI (если фронт держит актуальный список) — акценты встанут туда,
            # где вставок нет; иначе cmd_intro подхватит сайдкар .inserts.json
            # style — СТИЛЬ КЛИПА, то же значение, что уходит в сборку (styleForJob на фронте):
            # из него длина строки интро (intro_row_max). Нет стиля — BASE.
            st = d.get("style")
            style = st if isinstance(st, (str, dict)) and st else None
            res = aicut.cmd_intro(xml_path, model=(jstr(d, "model") or None), emit=_emit,
                                  inserts=(d.get("inserts") if isinstance(d.get("inserts"), list)
                                           else None),
                                  style=style)
            unload = True
            return jsonify(ok=True, intro_rows=res["intro_rows"], mid_groups=res["mid_groups"],
                           log=notes)
        except (ReelsiError, SystemExit) as e:
            return jsonify(**umsg_err(e))
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("intro_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
        finally:
            _ai_end(ep, unload=unload)
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))


@bp.route("/api/ai_stop", methods=["POST"])
def api_ai_stop() -> Response:
    """Стоп одиночного ИИ-вызова (интро/жёлтые/вставки): флаг CANCEL рвёт ретраи
    _ask_json, выгрузка модели обрывает текущую генерацию LM Studio и освобождает
    VRAM. Клиент к этому моменту уже abort-нул свой fetch."""
    try:
        try:
            from core import aicut
            ep = aicut.cancel_call()      # CANCEL + смена epoch: старый поток выйдет сам
            def _unload() -> None:
                # выгрузка отложена в поток — но если к этому моменту уже стартовал НОВЫЙ
                # вызов (юзер сменил reasoning и запустил заново), модель трогать нельзя
                if aicut.idle_since(ep):
                    aicut.unload_ours()
                    aicut.unsloth_cancel_ours()
            threading.Thread(target=_unload, daemon=True).start()
        except ReelsiError: raise
        except Exception as e:
            raise ReelsiError(umsg("ai_stop_failed", f"{type(e).__name__}: {e}",
                                  err=f"{type(e).__name__}: {e}"))
    except (ReelsiError, SystemExit) as e:
        return jsonify(**umsg_err(e))
    return jsonify(ok=True)


@bp.route("/api/ai_stats", methods=["GET"])
def api_ai_stats() -> Response:
    """Сводка ИИ-вызовов для модалки настроек: кто сколько думает и стоит.

    Читает ai_calls.jsonl и группирует по тройке (модель, шаг, уровень ума).
    Медианы, а не средние: один сорвавшийся вызов на 200k токенов перекашивает
    среднее. rt% — доля размышлений в выводе (медиана rt / медиана out): если она
    близка к 100%, модель думает на весь бюджет — ровно то, из-за чего была
    заведена эта таблица. Ошибки считаются отдельно и в медианы не попадают."""
    from core import aicut
    import statistics
    f: Any
    rows = []
    try:
        with open(aicut.AI_LOG_PATH, encoding="utf-8") as f:
            rows = [json.loads(l) for l in f if l.strip()]
    except ReelsiError: raise
    except Exception:
        pass                                            # файла нет — пустая сводка
    groups: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        if r.get("ok") is None:
            continue                                    # стартовая запись, токенов ещё нет
        key = (r.get("model") or "-", r.get("step") or "-",
               r.get("reasoning") or "off")
        g = groups.setdefault(key, {"in": [], "out": [], "rt": [], "ms": [], "err": 0})
        if r.get("ok") is False:
            g["err"] += 1
            continue
        for f in ("in", "out", "rt", "ms"):
            v = r.get(f)
            if isinstance(v, (int, float)) and v is not None:
                g[f].append(v)
    out = []
    for (model, step, lvl), g in groups.items():
        med = {k: (round(statistics.median(g[k]), 1) if g[k] else 0) for k in ("in", "out", "rt", "ms")}
        out.append({
            "model": model, "step": step, "lvl": lvl,
            "n": len(g["out"]), "in": med["in"], "out": med["out"], "rt": med["rt"],
            "rtpct": round(med["rt"] / med["out"] * 100) if med["out"] else 0,
            "sec": med["ms"] / 1000 if med["ms"] else 0, "err": g["err"],
        })
    out.sort(key=lambda g: (g["model"], g["step"], g["lvl"]))
    return jsonify(ok=True, groups=out)
