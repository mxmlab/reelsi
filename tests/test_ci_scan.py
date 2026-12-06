# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
r"""Сторож CI: torch ставится в чистом окружении, история и зависимости сканируются.

1. В ci.yml нет подмены индекса PyPI (одиночный index-url): подмена отдаёт PyPI
   целиком в пользу индекса pytorch, а там typing-extensions есть только исходником,
   и его сборка требует flit_core, которого в индексе нет — в чистом окружении
   установка падает. Рабочий вариант — дополнение (extra-index-url). Сейчас джоба
   зелена только за счёт кэша pip у setup-python, поэтому откат обязан её ронять.
2. Джоба `scan` ищет секреты во всей истории (gitleaks) и уязвимые зависимости
   (pip-audit); от джобы `test` она не зависит и идёт с ней параллельно.
3. Чекаут джобы `scan` — с `fetch-depth: 0`: с глубиной по умолчанию gitleaks видит
   один коммит, и проверка секретов вырождается в пустую.
4. `.gitleaks.toml` не глушит правило generic-api-key целиком: исключения — только по
   путям трёх файлов с разобранными ложными срабатываниями.
5. У pip-audit есть исключения (`--ignore-vuln`): 89 ID в трёх пакетах — pillow 12.3.0
   (42, исправлено в 13.0.0), filelock 4.1.0 (44, исправлено в 4.2.1–4.3.0) и rembg 2.0.69
   (3, исправлено в 2.0.75/2.0.82; все — во встроенном HTTP-сервере rembg, Reelsi его не
   поднимает). На PyPI на 2026-12-05 исправленных версий для python 3.10 нет; исключения
   снимаются, когда они выйдут. Список закрытый и
   поимённый: ID в ci.yml и в PIP_AUDIT_IGNORES совпадают по порядку, причина — строкой
   в джобе scan; новое исключение — осознанная правка этого теста, а не тихий пропуск.
   Шаг `pip-audit` в `tools/slice_check.py` читает ту же строку ci.yml — иначе срез зелёный,
   а CI красный (или наоборот, уязвимость пропущена молча).

ci.yml читаем текстом: yaml в тестовой джобе CI не ставится, а проверяем мы ровно те
строки, которые правят руками.

Запуск: python -m pytest tests/test_ci_scan.py -q
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CI_YML = os.path.join(ROOT, ".github", "workflows", "ci.yml")
GITLEAKS_TOML = os.path.join(ROOT, ".gitleaks.toml")

# Исключения pip-audit на 2026-12-05: 89 ID — pillow 12.3.0 (42), filelock 4.1.0 (44) и rembg 2.0.69
# (3). Исправленных версий (pillow 13.0.0, filelock 4.2.1–4.3.0, rembg 2.0.75/2.0.82) на PyPI для
# python 3.10 нет, поэтому исключения стоят поимённо; снимаются, когда выйдут исправления — правкой
# ci.yml, этого кортежа и пина в constraints.txt.
# Порядок — как в строке pip-audit в ci.yml: сравнивается кортеж, а не множество.
# Новое исключение — осознанная правка этого теста с причиной рядом со строкой в ci.yml,
# а не тихий пропуск.
PIP_AUDIT_IGNORES = (
    # pillow 12.3.0 (42)
    "CVE-2026-112895", "CVE-2026-112400", "CVE-2026-112397", "CVE-2026-112896", "CVE-2026-112897",
    "CVE-2026-112395", "CVE-2026-112404", "CVE-2026-112899", "CVE-2026-112402", "CVE-2026-112900",
    "CVE-2026-112893", "CVE-2026-112392", "CVE-2026-112891", "CVE-2026-112405", "CVE-2026-112390",
    "CVE-2026-112401", "CVE-2026-112901", "CVE-2026-112391", "CVE-2026-112894", "CVE-2026-112406",
    "CVE-2026-112399", "CVE-2026-112892", "CVE-2026-112393", "CVE-2026-112396", "CVE-2026-96638",
    "CVE-2026-96641", "CVE-2026-96640", "CVE-2026-96642", "CVE-2026-96639", "CVE-2026-96643",
    "CVE-2026-96637", "CVE-2026-96644", "CVE-2026-96778", "CVE-2026-96636", "GHSA-78g4-xqwv-q3g8",
    "CVE-2026-114501", "CVE-2026-112398", "PYSEC-2026-4327", "PYSEC-2026-4332", "PYSEC-2026-4363",
    "CVE-2026-128067", "CVE-2026-128066",
    # filelock 4.1.0 (44): исправлено в 4.2.1 (17), 4.2.12 (1), 4.3.0 (26)
    "CVE-2026-112906", "CVE-2026-112940", "CVE-2026-112914", "CVE-2026-112913", "CVE-2026-112937",
    "CVE-2026-112907", "CVE-2026-112938", "CVE-2026-112910", "CVE-2026-112934", "CVE-2026-112909",
    "CVE-2026-112911", "CVE-2026-112939", "CVE-2026-112915", "CVE-2026-112935", "CVE-2026-112912",
    "CVE-2026-112908", "CVE-2026-112941", "CVE-2026-144352", "CVE-2026-144336", "CVE-2026-144404",
    "CVE-2026-144391", "CVE-2026-144393", "CVE-2026-144386", "CVE-2026-144385", "CVE-2026-144333",
    "CVE-2026-144382", "CVE-2026-144335", "CVE-2026-144342", "CVE-2026-144395", "CVE-2026-144403",
    "CVE-2026-144353", "CVE-2026-144394", "CVE-2026-144340", "CVE-2026-144387", "CVE-2026-144405",
    "CVE-2026-144383", "CVE-2026-144384", "CVE-2026-144389", "CVE-2026-144392", "CVE-2026-144339",
    "CVE-2026-144334", "CVE-2026-144338", "CVE-2026-144381", "CVE-2026-144388",
    # rembg 2.0.69 (3): встроенный HTTP-сервер rembg, Reelsi его не поднимает
    "PYSEC-2026-2274", "GHSA-55v6-g8pm-pw4c", "CVE-2026-115924",
)
PIP_AUDIT_LINE_PREFIX = "pip-audit -r constraints.txt"


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _job_block(text, job):
    """Строки джобы `job` из ci.yml: от её заголовка до заголовка следующей джобы."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.rstrip() == "  " + job + ":":
            start = i + 1
            break
    assert start is not None, f"в .github/workflows/ci.yml нет джобы {job}"
    block = []
    for line in lines[start:]:
        if line.strip() and not line.startswith("    "):
            break  # заголовок следующей джобы — отступ в два пробела
        block.append(line)
    return block


def _rule_blocks(text):
    """Тела секций `[[rules]]` из .gitleaks.toml — по строке на блок."""
    blocks = []
    body = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            body = [] if s == "[[rules]]" else None
            if body is not None:
                blocks.append(body)
        elif body is not None:
            body.append(line)
    return ["\n".join(b) for b in blocks]


def test_индекс_pytorch_дополняет_pypi_а_не_заменяет():
    """Подмена индекса роняет установку torch в чистом окружении (нет flit_core)."""
    text = _read(CI_YML)
    bad = [f"{i}: {line.strip()}" for i, line in enumerate(text.splitlines(), 1)
           if "--index-url" in line]
    assert not bad, (
        "PyPI подменён индексом pytorch (`--index-url` заменяет его целиком, а не\n"
        "дополняет). В индексе pytorch typing-extensions есть только исходником, его\n"
        "сборка требует flit_core, которого в индексе нет:\n"
        "  ERROR: Could not find a version that satisfies the requirement flit_core<4,>=3.11\n"
        "В чистом окружении установка падает; зелено сейчас только за счёт кэша pip\n"
        "у setup-python. Нужно дополнение (`--extra-index-url`). Строки:\n" + "\n".join(bad)
    )
    torch_lines = [line for line in text.splitlines() if "install torch" in line]
    assert len(torch_lines) == 2, f"torch ставится не в двух джобах: {torch_lines}"
    for line in torch_lines:
        assert "--extra-index-url" in line, f"torch ставится без дополнения к PyPI: {line.strip()}"


def test_джоба_scan_ищет_секреты_и_уязвимости():
    """`scan` есть в ci.yml, и в ней оба сканера."""
    block = "\n".join(_job_block(_read(CI_YML), "scan"))
    assert "gitleaks" in block, "в джобе scan нет gitleaks — секреты в истории не проверяются"
    assert "pip-audit" in block, "в джобе scan нет pip-audit — уязвимые зависимости не проверяются"


def test_чекаут_scan_читает_всю_историю():
    """Без `fetch-depth: 0` gitleaks видит один коммит — проверка секретов пустая."""
    block = _job_block(_read(CI_YML), "scan")
    checkout = next((i for i, line in enumerate(block) if "actions/checkout" in line), None)
    assert checkout is not None, "в джобе scan нет чекаута"
    step = []
    for line in block[checkout + 1:]:
        if line.strip().startswith("- "):
            break  # началась следующая ступень
        step.append(line)
    assert any("fetch-depth: 0" in line for line in step), (
        "чекаут джобы scan без `fetch-depth: 0`: gitleaks читает один коммит,\n"
        "и проверка секретов в истории ничего не значит"
    )


def test_gitleaks_конфиг_не_глушит_правило_целиком():
    """Исключения — по путям ложных срабатываний, а не отключение правила."""
    assert os.path.exists(GITLEAKS_TOML), (
        ".gitleaks.toml нет: прогон по истории падает на ложных срабатываниях\n"
        "generic-api-key (имена полей схемы стиля и фикстуры тестов)"
    )
    text = _read(GITLEAKS_TOML)
    assert re.search(r"^\s*useDefault\s*=\s*true\s*$", text, re.M), (
        "в .gitleaks.toml нет `useDefault = true` — набор правил по умолчанию не наследуется"
    )

    for body in _rule_blocks(text):
        if not re.search(r"""\bid\s*=\s*["']generic-api-key["']""", body):
            continue
        assert not re.search(r"""^\s*regex\s*=\s*["']\s*["']\s*$""", body, re.M), (
            "правило generic-api-key переопределено с пустым regex — оно выключено целиком"
        )
        assert not re.search(r"^\s*stopwords\s*=", body, re.M), (
            "у правила generic-api-key заданы stopwords — оно выключено целиком"
        )

    # Исключение с `*` накрыло бы и остальные файлы: правило стало бы мёртвым.
    wildcards = [line.strip() for line in text.splitlines() if "*" in line.split("#", 1)[0]]
    assert not wildcards, (
        "исключение с `*` накрывает не только ложные срабатывания — правило мертво:\n"
        + "\n".join(wildcards)
    )


# --------------------------------------------------------------------------- #
# 5. pip-audit: исключения уязвимостей — поимённо, с причиной и те же в slice_check
# --------------------------------------------------------------------------- #


def _pip_audit_line():
    """Строка запуска pip-audit в джобе scan (её же повторяет шаг slice_check)."""
    block = _job_block(_read(CI_YML), "scan")
    lines = [line.strip() for line in block if line.strip().startswith("pip-audit -r")]
    assert len(lines) == 1, f"в джобе scan не ровно одна строка pip-audit: {lines}"
    return lines[0]


def _load_slice_check():
    """`tools/slice_check.py` импортом: сравниваем его команду со строкой ci.yml."""
    tools_dir = os.path.join(ROOT, "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import slice_check

    return slice_check


def test_исключения_pip_audit_перечислены_поимённо_и_с_причиной():
    """У каждого `--ignore-vuln` — свой ID и строка-причина рядом со строкой запуска.

    Исключение без причины — это «шаг зелёный, потому что мы перестали смотреть».
    Список закрытый: правка набора исключений правит и этот тест.
    """
    block = _job_block(_read(CI_YML), "scan")
    line = _pip_audit_line()

    found = tuple(re.findall(r"--ignore-vuln\s+(\S+)", line))
    assert found == PIP_AUDIT_IGNORES, (
        "набор исключений pip-audit изменился: ожидался "
        f"{PIP_AUDIT_IGNORES}, в ci.yml {found}. Новый ID — не молчаливая правка "
        "списка, а причина рядом и такая же правка этого теста"
    )

    comments = [line for line in block if line.strip().startswith("#")]
    for vuln in found:
        assert any(vuln in comment for comment in comments), (
            f"у {vuln} нет строки-причины в джобе scan: не сказано, почему уязвимый "
            "код в дереве не вызывается"
        )


def test_шаг_pip_audit_в_slice_check_повторяет_строку_ci():
    """`tools/slice_check.py` шлёт в pip-audit ровно аргументы из строки ci.yml.

    Своя копия списка исключений в slice_check — это либо красный CI после зелёного
    среза, либо тихо пропущенная уязвимость (шаг среза проверял бы не то, что CI).
    """
    sc = _load_slice_check()

    args, err = sc.extract_ci_pip_audit_args(ROOT)
    assert err == "", err
    # Пустые аргументы — норма (исключений нет); отсутствие строки ловит `err` выше.
    assert args is not None, "в ci.yml нет строки pip-audit"

    cmd = sc.pip_audit_command(args)
    assert cmd[1:5] == ["-m", "pip_audit", "-r", "constraints.txt"], cmd
    assert cmd[5:] == args.split(), (
        f"аргументы из ci.yml не дошли до команды slice_check: {cmd}"
    )
