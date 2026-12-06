# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Действия над ai_config.json: по функции на действие POST /api/ai_config.

Роут был на триста строк со ста с лишним ветвлениями и вложенностью до шестнадцати —
это не HTTP-логика, а диспетчер по полю `act`. Диспетчер живёт здесь: одна функция на
действие, одна сигнатура `(cfg, d) -> None`. Функция меняет `cfg` на месте или бросает
тот же `ReelsiError(umsg(…))`, что бросал роут, — тот же код ошибки и те же переменные
(интерфейс переводит их по коду). Роут остаётся тонким: GET — ответ, POST — найти
действие в `ACTIONS`, выполнить, сохранить, ответить.

Побочные действия (проверка «слушает ли модель звук» у omni-профиля, валидация
ASR-движка по каталогу) остались ровно там же, где были в ветках, — ДО сохранения
конфига и в том же порядке относительно него.

`d` — тело запроса как есть: чужие поля не читаются, а нестроковое значение строкового
поля даёт пустую строку (контракт `api._core.jstr`; здесь своя копия `_s`, потому что
core не имеет права зависеть от api — api импортирует core, а не наоборот).
"""
import copy
import json
import re
import urllib.request
from typing import Any

from core.app_meta import APP_NAME, APP_REFERER, http_req
from core.umsg import ReelsiError, umsg
from core import encoders
from core import device as _device

from . import catalog
from .config import (GLITCH_GLOW_MODES, OMNI_LOCAL, OMNI_LOCAL_ENGINES, REASONING_LEVELS,
                     STEP_REASONING_DEFAULT, _conn_fields, _prov, normalize_base_url,
                     parse_headers_text, step_profile, unmask_ai_key, unmask_headers,
                     unmask_key_value)
from .images import IMAGE_OFF, REMBG_MODELS
from .video import VIDEO_OFF, video_caps, video_model_cfg


def _s(d: Any, key: str) -> str:
    """Строковое поле тела запроса: значение-не-строка или нет ключа -> ""."""
    v = d.get(key) if isinstance(d, dict) else None
    return v if isinstance(v, str) else ""


def _omni_audio_check(prof: dict[str, Any]) -> str | None:
    """Умеет ли модель профиля СЛУШАТЬ звук — проверка ПРИ ВЫБОРЕ Omni-профиля, а не
    через 5 минут нарезки. Для OpenRouter модальности берём из их публичного /models
    (architecture.input_modalities). Оффлайн/не нашли модель -> не блокируем (None)."""
    if (prof.get("provider") or "") != "openrouter":
        return None                                       # свой сервер — не знаем, не блокируем
    mid = (prof.get("model") or "").split(":")[0].strip()
    if not mid:
        return None
    # чистые ASR-модели (работают через /audio/transcriptions, а не /chat) — не блокируем:
    # у них аудио может не значиться во входных модальностях chat-эндпоинта
    if any(k in mid.lower() for k in ("asr", "parakeet", "whisper", "transcri", "-stt", "speech")):
        return None
    try:
        req = http_req("https://openrouter.ai/api/v1/models",
                       headers={"X-Title": APP_NAME, "HTTP-Referer": APP_REFERER})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.load(r)
        for m in data.get("data", []):
            if (m.get("id") or "").split(":")[0] == mid:
                mods = ((m.get("architecture") or {}).get("input_modalities")) or []
                if "audio" not in mods:
                    return (f"Модель «{mid}» текстовая — звук не принимает "
                            f"(вход: {', '.join(mods) or '?'}). Для Omni нужна аудио-модель, "
                            f"например google/gemini-2.5-flash")
                return None
    except ReelsiError: raise
    except Exception:
        pass                                              # сеть недоступна — не блокируем выбор
    return None


def set_reasoning_step(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Уровень «ума» ОТДЕЛЬНО на каждый шаг: нарезке думать надо, жёлтым/вставкам/интро —
    нет (там reasoning жёг весь бюджет впустую). Принимаем и уровни из каталога
    (max/xhigh/minimal у разных моделей), иначе выбор «max» в селекте упал бы на валидации."""
    step, lvl = _s(d, "step"), _s(d, "level")
    if step not in STEP_REASONING_DEFAULT:
        raise ReelsiError(umsg("unknown_step", f"Неизвестный шаг «{step}»", step=step))
    valid = lvl in REASONING_LEVELS
    if not valid:
        prof = step_profile(step)
        pp = (cfg.get("profiles") or {}).get(prof) or {}
        valid = catalog.valid_level(_prov(cfg, pp), pp.get("model"), lvl)
    if not valid:
        raise ReelsiError(umsg("unknown_reasoning_level", f"Неизвестный уровень «{lvl}»",
                              lvl=lvl))
    cfg.setdefault("reasoning_steps", {})[step] = lvl
    # Память уровня НА МОДЕЛЬ (задание по UI-состояниям): сменил модель у шага —
    # увидишь уровень, который выбирал ДЛЯ НЕЁ. Ключ — id модели профиля шага
    # как есть, без нормализации. Модель не определилась (битый конфиг) —
    # пишем только в reasoning_steps, как раньше.
    model = (cfg.get("profiles") or {}).get(step_profile(step), {}).get("model")
    if model:
        cfg.setdefault("reasoning_by_model", {}).setdefault(model, {})[step] = lvl


def set_step_profile(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """МОДЕЛЬ (ИИ-профиль) ОТДЕЛЬНО на каждый шаг (нарезка/жёлтые/вставки/интро):
    шагам нужны разные модели. Пустое имя = «как общий active» (сброс)."""
    step, name = _s(d, "step"), _s(d, "name")
    if step not in STEP_REASONING_DEFAULT:
        raise ReelsiError(umsg("unknown_step", f"Неизвестный шаг «{step}»", step=step))
    sp = cfg.setdefault("step_profiles", {})
    if name and name not in cfg["profiles"]:
        raise ReelsiError(umsg("no_profile", f"Нет профиля «{name}»", name=name))
    if name:
        sp[step] = name
    else:
        sp.pop(step, None)          # сброс на общий active


def _step_profile_name(cfg: dict[str, Any], base: str, conn: str) -> str:
    """Свободное имя профиля для шага: «gemini-3.8-flash», при занятом — « (<подключение>)»,
    затем « 2», « 3». Чужое имя не перезаписываем никогда."""
    profiles = cfg.get("profiles") or {}
    if base not in profiles:
        return base
    name = f"{base} ({conn})"
    i = 2
    while name in profiles:
        name, i = f"{base} ({conn}) {i}", i + 1
    return name


def set_step_model(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Модель шага выбирается ПРЯМО из списка провайдера (подключение + модель): профиль
    заводится сам. Есть профиль с тем же подключением и моделью — переиспользуем его;
    нет — создаём `<последняя часть id модели>` и привязываем шаг к нему. Чужие профили
    (их могут делить другие шаги, картинки, видео, omni) не меняются никогда."""
    step, conn = _s(d, "step"), _s(d, "connection").strip()
    model = _s(d, "model").strip()
    if step not in STEP_REASONING_DEFAULT:
        raise ReelsiError(umsg("unknown_step", f"Неизвестный шаг «{step}»", step=step))
    if not conn or conn not in (cfg.get("connections") or {}):
        raise ReelsiError(umsg("no_connection",
            f"Подключение «{conn}» не найдено — выбери его в ⚙ «Подключения»", conn=conn))
    if not model:
        raise ReelsiError(umsg("empty_model", "Не выбрана модель"))
    profiles = cfg.setdefault("profiles", {})
    found = next((n for n, p in profiles.items()
                  if isinstance(p, dict) and p.get("connection") == conn
                  and p.get("model") == model), None)
    if found is None:
        base = model.rsplit("/", 1)[-1].strip() or model
        found = _step_profile_name(cfg, base, conn)
        profiles[found] = {"connection": conn, "model": model}
    cfg.setdefault("step_profiles", {})[step] = found


def set_model_device(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """«Где считать модели» (сервис моделей): авто / видеокарта / процессор.

    Настройка МАШИННАЯ, как видеокодек: она про железо этой машины, а не про ролик.
    Сервис читает её при старте и при каждом запросе клиента (ключ устройства в файле
    адреса) — смена гасит работающий сервис и поднимает новый, уже на другом
    устройстве. Значение проверяет `core.device` (`DEVICE_CHOICES`): в конфиг не должно
    попасть слово, которого `pick_device` не знает, — иначе сервис молча остался бы
    на прежнем устройстве, а настройка врала бы.
    """
    val = _s(d, "value") or _device.DEVICE_AUTO
    if val not in _device.DEVICE_CHOICES:
        # Код и текст — ОДНОЙ строкой: словарь перевода ищет `umsg("код"` в исходниках
        # (tests/test_i18n.py), и перенос вызова на строку выше оставил бы
        # ERR_model_device_invalid в словаре «висящим без дела».
        err = umsg("model_device_invalid", "Недопустимое устройство моделей: {value}", value=val)
        raise ReelsiError(err)
    cfg["model_device"] = val


def set_step_concurrency(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Сколько роликов шаг гонит ОДНОВРЕМЕННО — настройка НА ШАГЕ (вкладки
    «Нарезка»/«Разметка»), поверх числа из профиля модели (см. step_concurrency).
    Пусто/None — снять переопределение: шаг снова живёт по профилю (умолчание)."""
    step = _s(d, "step")
    if step not in STEP_REASONING_DEFAULT:
        raise ReelsiError(umsg("unknown_step", f"Неизвестный шаг «{step}»", step=step))
    raw = d.get("value")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        ov = cfg.get("step_concurrency_override")
        if isinstance(ov, dict):
            ov.pop(step, None)
            if not ov:
                cfg.pop("step_concurrency_override", None)   # пустой словарь в конфиге не нужен
        return
    # bool — не число: True прошёл бы как 1 и молча поставил «по одному»
    # (та же проверка, что у поля concurrency профиля).
    if isinstance(raw, bool):
        raise ReelsiError(umsg("bad_concurrency", "Одновременных запросов: число от 1 до 16"))
    try:
        val = int(raw if isinstance(raw, int) else str(raw).strip())
        if not 1 <= val <= 16:
            raise ValueError()
    except (ValueError, TypeError):
        raise ReelsiError(umsg("bad_concurrency", "Одновременных запросов: число от 1 до 16"))
    cfg.setdefault("step_concurrency_override", {})[step] = val


def set_cut_votes(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Прогонов решения нарезки: 1 (выключено), 2 или 3 — голосование большинством.

    Настройка МАШИННАЯ: она про этот конфиг, а не про ролик. Пусто и 1 — убрать ключ,
    как с переопределением шага: умолчание «один прогон» в файле не хранится.
    Всё прочее — отказ: иначе `cut_votes()` молча вернул бы 1, а настройка бы врала.
    """
    raw = d.get("value")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        cfg.pop("cut_votes", None)
        return
    # bool — не число: True прошёл бы как 1 и молча снял бы голосование
    if isinstance(raw, bool):
        raise ReelsiError(umsg("cut_votes_invalid", "Прогонов решения: 1, 2 или 3"))
    try:
        val = int(raw if isinstance(raw, int) else str(raw).strip())
    except (ValueError, TypeError):
        raise ReelsiError(umsg("cut_votes_invalid", "Прогонов решения: 1, 2 или 3"))
    if val not in (1, 2, 3):
        raise ReelsiError(umsg("cut_votes_invalid", "Прогонов решения: 1, 2 или 3"))
    if val == 1:
        cfg.pop("cut_votes", None)
        return
    cfg["cut_votes"] = val


def set_cut_audio_tags(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Слушать звук при решении нарезки: True (умолчание, ключ убираем) или False.

    Только настоящий bool: строка «false» или 0 молча выключили бы метки, поэтому отказ.
    """
    raw = d.get("value")
    if not isinstance(raw, bool):
        raise ReelsiError(umsg("cut_audio_tags_invalid", "Слушать звук при решении: вкл или выкл"))
    if raw:
        cfg.pop("cut_audio_tags", None)
        return
    cfg["cut_audio_tags"] = False


def set_cut_path(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Путь решения нарезки: "text" или "audio" — оба пишутся в ключ ЯВНО.

    Умолчание теперь «звук», и отсутствие ключа значит «по умолчанию», а не «текст»;
    явный выбор отличается от умолчания (см. `cut_path_effective`), поэтому ключ не убираем.
    Строго одно из двух: опечатка не должна молча выбрать путь, который шлёт ролик провайдеру.
    """
    raw = d.get("value")
    if not isinstance(raw, str) or raw not in ("text", "audio"):
        raise ReelsiError(umsg("cut_path_invalid", "Путь решения нарезки: текст или звук"))
    cfg["cut_path"] = raw


def set_active(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Общий активный профиль: модель по умолчанию для всех шагов."""
    name = _s(d, "name")
    if name not in cfg["profiles"]:
        raise ReelsiError(umsg("no_profile", f"Нет профиля «{name}»", name=name))
    cfg["active"] = name


def set_active_omni(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Кто СЛУШАЕТ звук: "__local__" = локальная Qwen2.5-Omni, иначе имя профиля
    (облачный = аудио-чанки уходят провайдеру; anthropic звук не принимает)."""
    name = _s(d, "name") or OMNI_LOCAL
    if name not in OMNI_LOCAL_ENGINES:      # локальные движки (qwen/gigaam) — ок
        if name not in cfg["profiles"]:
            raise ReelsiError(umsg("no_profile", f"Нет профиля «{name}»", name=name))
        # провайдер — из подключения профиля (ключ и адрес живут там, а не в профиле)
        prof = _conn_fields(cfg, cfg["profiles"][name], name=name)
        if (prof.get("provider") or "") == "anthropic":
            raise ReelsiError(umsg("claude_no_audio",
                "Claude API не принимает аудио — выбери аудио-модель "
                "(например Gemini на OpenRouter) или «Локально»"))
        err = _omni_audio_check(prof)
        if err:
            raise ReelsiError(umsg("omni_audio_unsupported", err, err=err))
    cfg["active_omni"] = name


def set_active_cut_asr(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Кто СЛУШАЕТ звук при нарезке (пословные тайминги): дефолт "gigaam",
    валидируется по флагу cut в каталоге asr_backends."""
    name = _s(d, "name") or "gigaam"
    from core import asr_backends
    meta = asr_backends.engine_meta(name)
    if not meta or not meta.get("cut"):
        raise ReelsiError(umsg("invalid_cut_asr", f"Движок «{name}» не годен для нарезки",
                              name=name))
    cfg["active_cut_asr"] = name


def set_active_cut_text_asr(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Второй движок «на текст» при нарезке: пусто = выключено (дефолт), иначе id
    движка из каталога с kind == whisper. CTC-движок сюда не годится: он даёт тайминги,
    а не написание, и править им написание бессмысленно."""
    name = _s(d, "name")
    if not name:
        cfg["active_cut_text_asr"] = ""
        return
    from core import asr_backends
    meta = asr_backends.engine_meta(name)
    if not meta or meta.get("kind") != "whisper":
        raise ReelsiError(umsg("invalid_cut_text_asr",
                              f"Движок «{name}» не подходит для текста нарезки", name=name))
    cfg["active_cut_text_asr"] = name


def set_active_podcast_asr(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Кто РАСШИФРОВЫВАЕТ подкаст (слова с таймингами). В отличие от нарезки годится любой
    движок каталога: подкаст часто не русский, и Whisper там нужен, а он cut не помечен.
    Дефолт "whisper"; неизвестное имя отказываем — иначе расшифровка молча упала бы."""
    name = _s(d, "name") or "whisper"
    from core import asr_backends
    if not asr_backends.engine_meta(name):
        raise ReelsiError(umsg("invalid_podcast_asr", f"Движок «{name}» не найден в каталоге",
                              name=name))
    cfg["active_podcast_asr"] = name


# Код языка подкаста: «auto» или 2–5 латинских букв/дефис. Строже не нужно, а свободная строка
# уходит дальше в движок расшифровки как есть — там её и принимать незачем.
_PODCAST_LANG_RE = re.compile(r"[a-zA-Z-]{2,5}")


def set_podcast_lang(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Язык расшифровки подкаста: "auto" (определит whisper) или код языка."""
    lang = _s(d, "lang")
    if lang != "auto" and not _PODCAST_LANG_RE.fullmatch(lang):
        raise ReelsiError(umsg("invalid_podcast_lang",
                              f"Некорректный код языка подкаста: «{lang}»", lang=lang))
    cfg["podcast_lang"] = lang


def set_active_image(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Кто ГЕНЕРИТ картинки-вставки: "__off__" = выключено, иначе имя профиля
    с image-моделью (Nano Banana); anthropic/lmstudio не умеют."""
    name = _s(d, "name") or IMAGE_OFF
    if name != IMAGE_OFF:
        if name not in cfg["profiles"]:
            raise ReelsiError(umsg("no_profile", f"Нет профиля «{name}»", name=name))
        if (_prov(cfg, cfg["profiles"][name]) or "") in ("anthropic", "lmstudio"):
            raise ReelsiError(umsg("provider_no_images",
                "Этот провайдер не генерит картинки — нужен "
                "OpenRouter/OpenAI-совместимый с image-моделью", provider=name))
    cfg["active_image"] = name


def set_active_video(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Кто ГЕНЕРИТ видео: "__off__" = выключено, иначе имя профиля с видео-
    моделью (Seedance 2 на OpenRouter); anthropic/lmstudio не умеют."""
    name = _s(d, "name") or VIDEO_OFF
    if name != VIDEO_OFF:
        if name not in cfg["profiles"]:
            raise ReelsiError(umsg("no_profile", f"Нет профиля «{name}»", name=name))
        if (_prov(cfg, cfg["profiles"][name]) or "") in ("anthropic", "lmstudio"):
            raise ReelsiError(umsg("provider_no_video",
                "Этот провайдер не генерит видео — нужен "
                "OpenRouter/совместимый с видео-моделью", provider=name))
    cfg["active_video"] = name


def set_video_model(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Модель видео выбирается в общей секции ⚙ «Разметка и AE», а не в профиле:
    у Seedance/Veo/Hailuo/Kling разные возможности. Профиль остаётся «провайдер + ключ»
    для вкладки Видео и карточек вставок. Смена модели АТОМАРНО сбрасывает устаревшее
    разрешение: старое может оказаться несовместимым с возможностями новой (известной)
    модели, и иначе запрос улетел бы с невалидным size. Неизвестную модель не трогаем —
    провайдер сам решит."""
    new_model = _s(d, "model").strip()
    old_model = video_model_cfg()
    cfg["video_model"] = new_model
    saved = str(cfg.get("video_resolution") or "").strip()
    if saved and new_model and new_model.lower() != old_model.lower():
        caps = video_caps(new_model)
        if caps is not None and caps.get("resolutions"):
            if saved.lower() not in {str(r).lower() for r in caps["resolutions"]}:
                cfg["video_resolution"] = ""


def set_video_resolution(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Общее разрешение генерации видео (в ⚙ «Разметка и AE»). Пусто = провайдер решает
    сам. Для известной модели с caps непустое значение проверяем на поддержку ДО записи:
    устаревшее/несуществующее не сохраняем (structured error), иначе оно разъехалось бы
    с резолвером и молча не отправилось бы."""
    res = _s(d, "resolution").strip()
    model = video_model_cfg()
    caps = video_caps(model)
    if res and caps is not None and caps.get("resolutions"):
        low = {str(r).lower() for r in caps["resolutions"]}
        if res.lower() not in low:
            raise ReelsiError(umsg("video_resolution_unsupported",
                f"Модель «{model}» не поддерживает разрешение «{res}» — можно: "
                + ", ".join(caps["resolutions"]),
                model=model, resolution=res, list=", ".join(caps["resolutions"])))
    cfg["video_resolution"] = res


def set_image_rembg(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Убирать ли фон у сгенерённого (rembg): картинка ложится в базу уже с альфой."""
    cfg["image_rembg"] = bool(d.get("value"))


def set_rembg_model(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Модель вырезания фона: u2net (дефолт, быстрая) или birefnet-general (чище края).
    Чужое значение — отказ, а не молчаливый откат: иначе настройка врала бы о модели."""
    val = d.get("value")
    if val not in REMBG_MODELS:
        raise ReelsiError(umsg("rembg_model_invalid",
            f"Недопустимая модель вырезания фона «{val}» — можно: " + ", ".join(REMBG_MODELS),
            value=val, list=", ".join(REMBG_MODELS)))
    cfg["rembg_model"] = val


def set_glitch_glow(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Режим свечения жёлтого глитча интро: встроенные эффекты или Deep Glow 2."""
    val = d.get("value")
    if val not in GLITCH_GLOW_MODES:
        raise ReelsiError(umsg("glitch_glow_mode_invalid",
            f"Недопустимый режим свечения глитча «{val}» — можно: "
            + ", ".join(GLITCH_GLOW_MODES),
            mode=val, list=", ".join(GLITCH_GLOW_MODES)))
    cfg["glitch_glow"] = val


def set_ae_build_workers(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Число процессов AfterFX для параллельной сборки AE: 'auto' или 1..16."""
    val = d.get("value")
    if val is None or val == "" or str(val).strip().lower() == "auto":
        cfg["ae_build_workers"] = "auto"
        return
    try:
        n = int(val)
        if 1 <= n <= 16:
            cfg["ae_build_workers"] = n
            return
    except (ValueError, TypeError):
        pass  # не число или вне диапазона — ниже уйдёт в ошибку ae_build_workers_invalid
    raise ReelsiError(umsg("ae_build_workers_invalid",
        f"Недопустимое число процессов «{val}» — можно 'auto' или число от 1 до 16",
        val=val))


def set_video_encoder(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Чем кодировать видео, которое Reelsi пишет САМ (черновой рендер и видео камер
    с прожжённым LUT): «auto» или имя семейства кодеков (core.encoders.SETTINGS).

    Настройка машинная, а не спикера: она про железо этой машины, а не про ролик.
    Пробой значение не проверяем нарочно: выбранное, но нерабочее семейство encoders
    сам заменяет авто с предупреждением в лог — иначе смена железа запирала бы рендер.

    Смена настройки тут же ЗАБЫВАЕТ всё, что зависело от прежнего выбора: пробы
    кодека у черновика (`draftrender.reset_cache`) и списки живых семейств у
    `encoders` (`reset_cache`: `_PROBE_CACHE` и `_AVAILABLE`). Без этого выбор
    держался до конца процесса сервера: первый черновик после старта запоминал
    NVENC, и переключение на «Intel Quick Sync»/«Процессор» не меняло ни кодека,
    ни декода (`-hwaccel cuda` включается от выбранного семейства) — «выбрал
    Quick Sync, а всё равно грузит NVIDIA». Сброс идёт ПОСЛЕ записи значения в
    `cfg`: конфиг сохраняет роут уже после действия, и проба, случившаяся в этот
    момент, обязана прочитать новое значение, а не прежнее."""
    val = d.get("value")
    if val not in encoders.SETTINGS:
        raise ReelsiError(umsg("video_encoder_invalid",
            f"Недопустимый видеокодек «{val}» — можно: " + ", ".join(encoders.SETTINGS),
            value=val, list=", ".join(encoders.SETTINGS)))
    cfg["video_encoder"] = val
    encoders.reset_cache()
    from core import draftrender          # ленивый: тянет xml2ae и медиа — не нужны на каждый вызов
    draftrender.reset_cache()


def _rename_profile(cfg: dict[str, Any], old_name: str | None, name: str) -> None:
    """Переименование профиля: привязки к старому имени переезжают на новое. Без этого
    переименованный профиль молча отключал бы генерацию картинки/видео и шаги."""
    if old_name and old_name != name and old_name in cfg["profiles"]:
        del cfg["profiles"][old_name]          # переименование
        if cfg.get("active") == old_name:
            cfg["active"] = name
        # активные привязки к старому имени переезжают на новое (без этого
        # переименованный профиль молча отключал генерацию картинки/видео)
        for k in ("active_omni", "active_image", "active_video"):
            if cfg.get(k) == old_name:
                cfg[k] = name
        # пошаговые привязки к старому имени переезжают на новое
        sp = cfg.get("step_profiles") or {}
        for k, v in list(sp.items()):
            if v == old_name:
                sp[k] = name


def _parse_concurrency(raw_c: Any) -> int | None:
    """Поле «одновременных запросов» профиля/подключения: пусто -> None, иначе 1..16."""
    if raw_c is None or (isinstance(raw_c, str) and raw_c.strip() == ""):
        return None
    if isinstance(raw_c, bool):
        raise ReelsiError(umsg("bad_concurrency", "Одновременных запросов: число от 1 до 16"))
    try:
        c_val = int(raw_c if isinstance(raw_c, int) else str(raw_c).strip())
        if 1 <= c_val <= 16:
            return c_val
        raise ValueError()
    except (ValueError, TypeError):
        raise ReelsiError(umsg("bad_concurrency", "Одновременных запросов: число от 1 до 16"))


def save_profile(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Профиль: подключение + модель (новый формат) или старая форма «провайдер, адрес,
    ключ» (без `connection`, для старых клиентов). Новый формат — основной путь: ключ
    живёт в подключении, профиль его не хранит."""
    p = d.get("profile")
    conn_name = _s(p, "connection").strip() if isinstance(p, dict) else ""
    if not conn_name:
        _save_profile_legacy(cfg, d)
        return
    name = _s(d, "name").strip()
    if not name:
        raise ReelsiError(umsg("empty_profile_name", "Пустое имя профиля"))
    conns = cfg.get("connections") or {}
    if conn_name not in conns:
        raise ReelsiError(umsg("no_connection",
            f"Подключение «{conn_name}» не найдено — выбери его в ⚙ «Подключения»",
            conn=conn_name))
    old_name = _s(d, "old_name") or None
    old = cfg["profiles"].get(old_name or name) or {}
    newp: dict[str, Any] = {"connection": conn_name, "model": _s(p, "model").strip()}
    c_val = _parse_concurrency((p or {}).get("concurrency"))
    if c_val is not None:
        newp["concurrency"] = c_val
    # «Ум» в профиле не редактируется (переехал на страницы), но старое значение не затираем
    if old.get("reasoning"):
        newp["reasoning"] = old["reasoning"]
    _rename_profile(cfg, old_name, name)
    cfg["profiles"][name] = newp
    if d.get("set_active") or cfg.get("active") not in cfg["profiles"]:
        cfg["active"] = name


def save_connection(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Подключение из формы: провайдер, адрес, ключ, свои заголовки. Ключ вводится один раз.

    Ключ-маска «•••…» значит «ключ не менял», но адрес и провайдер приходят из тела: как и
    у профиля, сохранённый ключ к чужому адресу не подставляется (`key_mask_address_changed`).
    Переименование переводит на новое имя все профили, которые ссылались на старое."""
    name = _s(d, "name").strip()
    if not name:
        raise ReelsiError(umsg("empty_connection_name", "Пустое имя подключения"))
    c = d.get("connection")
    if not isinstance(c, dict):
        raise ReelsiError(umsg("bad_connection", "Поле connection должно быть объектом"))
    old_name = _s(d, "old_name") or None
    conns: dict[str, Any] = cfg.setdefault("connections", {})
    saved = conns.get(old_name or name) or {}
    provider = _s(c, "provider") or "lmstudio"
    base_url = normalize_base_url(_s(c, "base_url"))
    saved_url = normalize_base_url(_s(saved, "base_url"))
    key_in = _s(c, "api_key").strip()
    if (key_in.startswith("•••") and saved
            and (base_url != saved_url or provider != (saved.get("provider") or "lmstudio"))):
        raise ReelsiError(umsg("key_mask_address_changed",
            "Сменился адрес или провайдер — введи ключ заново: сохранённый ключ "
            "к новому адресу не подставляется"))
    newc: dict[str, Any] = {"provider": provider, "base_url": base_url,
                            "api_key": unmask_key_value(key_in, saved.get("api_key"))}
    hdrs = (c.get("headers") if isinstance(c.get("headers"), dict)
            else parse_headers_text(_s(c, "headers_text")))
    if hdrs:
        newc["headers"] = unmask_headers(hdrs, saved.get("headers"))
    if old_name and old_name != name and old_name in conns:
        if name in conns:
            raise ReelsiError(umsg("connection_exists",
                f"Подключение «{name}» уже есть — выбери другое имя", name=name))
        del conns[old_name]                    # переименование: профили переезжают
        for p in (cfg.get("profiles") or {}).values():
            if isinstance(p, dict) and p.get("connection") == old_name:
                p["connection"] = name
    conns[name] = newc


def delete_connection(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Удаление подключения. Занятое профилями не удаляем: иначе они молча остались бы
    без адреса и ключа — сначала пусть перейдут на другое подключение."""
    name = _s(d, "name")
    conns = cfg.get("connections") or {}
    if name not in conns:
        raise ReelsiError(umsg("no_connection",
            f"Подключение «{name}» не найдено — выбери его в ⚙ «Подключения»", conn=name))
    users = [n for n, p in (cfg.get("profiles") or {}).items()
             if isinstance(p, dict) and p.get("connection") == name]
    if users:
        raise ReelsiError(umsg("connection_in_use",
            f"Подключение «{name}» используют профили: {', '.join(users)} — "
            "сначала переведи их на другое",
            name=name, profiles=", ".join(users)))
    del conns[name]


def _save_profile_legacy(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Профиль из формы: провайдер, адрес, ключ, модель, свои заголовки (старый формат).

    Ключ-маска «•••…» значит «ключ не менял». Но base_url и provider приходят из ТЕЛА
    запроса: подставить к ним настоящий сохранённый ключ — это увести ключ прежнего
    провайдера на чужой адрес. Штатный сценарий был именно такой:
    сменил провайдера в списке (aiSetProv меняет URL, маска остаётся), сохранил — и
    ключ уехал на новый адрес."""
    name = _s(d, "name").strip()
    if not name:
        raise ReelsiError(umsg("empty_profile_name", "Пустое имя профиля"))
    p = d.get("profile")
    if p is not None and not isinstance(p, dict):
        raise ReelsiError(umsg("bad_profile", "Поле profile должно быть объектом"))
    p = p or {}
    old_name = _s(d, "old_name") or None
    # сохранённый профиль — уже с ключом и адресом своего подключения (если он на подключении)
    saved_prof = _conn_fields(cfg, cfg["profiles"].get(old_name or name) or {},
                              name=old_name or name, strict=False)
    provider = _s(p, "provider") or "lmstudio"
    base_url = normalize_base_url(_s(p, "base_url"))
    saved_url = normalize_base_url(_s(saved_prof, "base_url"))
    key_in = _s(p, "api_key").strip()
    if (key_in.startswith("•••") and saved_prof
            and (base_url != saved_url
                 or provider != (saved_prof.get("provider") or "lmstudio"))):
        raise ReelsiError(umsg("key_mask_address_changed",
            "Сменился адрес или провайдер — введи ключ заново: сохранённый ключ "
            "к новому адресу не подставляется"))
    newp: dict[str, Any] = {"provider": provider,
            "base_url": base_url,
            "api_key": unmask_ai_key(key_in, old_name or name),
            "model": _s(p, "model").strip()}
    hdrs = (p.get("headers") if isinstance(p.get("headers"), dict)
            else parse_headers_text(_s(p, "headers_text")))
    if hdrs:
        # Значения заголовков в форме — маска «•••xxxx» (их закрывает GET /api/ai_config):
        # записать маску значит потерять токен, поэтому маска подменяется сохранённой.
        newp["headers"] = unmask_headers(hdrs, saved_prof.get("headers"))
    raw_c = p.get("concurrency")
    if raw_c is not None and not (isinstance(raw_c, str) and raw_c.strip() == ""):
        if isinstance(raw_c, bool):
            raise ReelsiError(umsg("bad_concurrency", "Одновременных запросов: число от 1 до 16"))
        try:
            c_val = int(raw_c if isinstance(raw_c, int) else str(raw_c).strip())
            if 1 <= c_val <= 16:
                newp["concurrency"] = c_val
            else:
                raise ValueError()
        except (ValueError, TypeError):
            raise ReelsiError(umsg("bad_concurrency", "Одновременных запросов: число от 1 до 16"))
    # «Ум» в профиле больше не редактируется (переехал на страницы, по шагам),
    # но старое значение не затираем: вдруг вернёмся к профильному уровню
    _old = cfg["profiles"].get(old_name or name) or {}
    if _old.get("reasoning"):
        newp["reasoning"] = _old["reasoning"]
    _rename_profile(cfg, old_name, name)
    cfg["profiles"][name] = newp
    if d.get("set_active") or cfg.get("active") not in cfg["profiles"]:
        cfg["active"] = name


def clone_profile(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Копия профиля под новым именем: ключи и заголовки переносятся как есть."""
    name = _s(d, "name").strip()
    new_name = _s(d, "new_name").strip()
    if not name:
        raise ReelsiError(umsg("empty_profile_name", "Пустое имя профиля"))
    if not new_name:
        raise ReelsiError(umsg("empty_clone_name", "Пустое имя для копии профиля"))
    if name not in cfg.get("profiles", {}):
        raise ReelsiError(umsg("no_profile", f"Нет профиля «{name}»", name=name))
    if new_name in cfg.get("profiles", {}):
        raise ReelsiError(umsg("profile_exists", f"Профиль «{new_name}» уже существует",
                              name=new_name))
    cfg["profiles"][new_name] = copy.deepcopy(cfg["profiles"][name])


def set_stock_keys(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Ключи стоков (раздел `stock` ai_config.json) — по провайдеру.

    Список провайдеров берём у самого стока (`core.stock.PROVIDERS`), а не пишем
    здесь второй раз: новый сток — это правка стока, а не ещё одного места в UI.
    Openverse ключа не требует и поля в конфиге не заводит; Coverr ключ принимает,
    хотя и включается отдельным флагом.

    Как у ключей профилей: маска «•••…» значит «не менял» (в поле показана маска
    уже сохранённого ключа — записать её вместо ключа означало бы потерять ключ),
    а пустая строка — «ключа нет»: провайдер молча выключается, и поиск идёт по
    остальным. Поля нет в теле — не трогаем вовсе. Поле `openverse_on` (bool) — галка
    Openverse: False кладёт его в `stock.off`, True убирает оттуда."""
    from core import stock            # ленивый импорт: ядро не тянем на импорте роута
    st = cfg.get("stock")
    if not isinstance(st, dict):
        st = {}
        cfg["stock"] = st
    for prov in stock.PROVIDERS:
        field = prov + "_key"
        if field not in d or not stock.PROVIDER_META[prov]["keyed"]:
            continue
        val = _s(d, field).strip()
        if val.startswith("•••"):
            continue                     # маска = «ключ не менял»
        if val:
            st[field] = val
        else:
            st.pop(field, None)          # пустая строка — ключа нет
    # Openverse ключа не имеет, поэтому выключается списком `off` (галка в ⚙), а не пустым
    # полем: пустое поле у него означало бы «ключа нет», а не «выключен». Поля в теле нет —
    # список не трогаем.
    if "openverse_on" in d:
        old = st.get("off")
        off = [p for p in (old if isinstance(old, list) else [])
               if isinstance(p, str) and p != "openverse"]
        if not bool(d.get("openverse_on")):
            off.append("openverse")
        if off:
            st["off"] = off
        else:
            st.pop("off", None)          # пустой список — не пишем вовсе


def delete_profile(cfg: dict[str, Any], d: dict[str, Any]) -> None:
    """Удаление профиля: привязки (общий active, шаги, omni, картинки, видео) не должны
    остаться на несуществующем имени — иначе шаг молча падал бы на пустом профиле."""
    name = _s(d, "name")
    if name not in cfg["profiles"]:
        raise ReelsiError(umsg("no_profile", f"Нет профиля «{name}»", name=name))
    if len(cfg["profiles"]) <= 1:
        raise ReelsiError(umsg("last_profile", "Нельзя удалить последний профиль"))
    del cfg["profiles"][name]
    if cfg.get("active") == name:
        cfg["active"] = next(iter(cfg["profiles"]))
    if cfg.get("active_omni") == name:
        cfg["active_omni"] = OMNI_LOCAL   # слух вернулся на локальную Omni
    if cfg.get("active_image") == name:
        cfg["active_image"] = IMAGE_OFF   # генерация картинок выключилась
    if cfg.get("active_video") == name:
        cfg["active_video"] = VIDEO_OFF   # генерация видео выключилась
    sp = cfg.get("step_profiles") or {}         # пошаговые привязки к удалённому
    for k in [k for k, v in sp.items() if v == name]:
        sp.pop(k, None)                          # -> откат шага на active


# Действия POST /api/ai_config: ключ — значение поля `action` в теле запроса. Таблица —
# единственный диспетчер: неизвестное действие роут отбивает той же ошибкой, что и
# раньше (unknown_action с именем действия в переменных).
ACTIONS = {
    "set_reasoning_step": set_reasoning_step,
    "set_step_profile": set_step_profile,
    "set_step_model": set_step_model,
    "set_step_concurrency": set_step_concurrency,
    "set_cut_votes": set_cut_votes,
    "set_cut_audio_tags": set_cut_audio_tags,
    "set_cut_path": set_cut_path,
    "set_model_device": set_model_device,
    "set_active": set_active,
    "set_active_omni": set_active_omni,
    "set_active_cut_asr": set_active_cut_asr,
    "set_active_cut_text_asr": set_active_cut_text_asr,
    "set_active_podcast_asr": set_active_podcast_asr,
    "set_podcast_lang": set_podcast_lang,
    "set_active_image": set_active_image,
    "set_active_video": set_active_video,
    "set_video_model": set_video_model,
    "set_video_resolution": set_video_resolution,
    "set_image_rembg": set_image_rembg,
    "set_rembg_model": set_rembg_model,
    "set_glitch_glow": set_glitch_glow,
    "set_ae_build_workers": set_ae_build_workers,
    "set_video_encoder": set_video_encoder,
    "set_stock_keys": set_stock_keys,
    "save_profile": save_profile,
    "clone_profile": clone_profile,
    "delete_profile": delete_profile,
    "save_connection": save_connection,
    "delete_connection": delete_connection,
}
