# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Maxim Si
"""Сторож имён фронта: static/app/*.js грузятся без модулей, все в ОДИН общий скоуп.

Ловит три тихие поломки, которых не видят ни node --check, ни тесты по одному файлу:

1. function с одним именем объявлена в двух местах: вторая молча перекрывает первую.
2. let/const/var с одним именем в двух файлах: второй файл при загрузке падает с
   SyntaxError «Identifier has already been declared» и не грузится целиком.
3. Разметка зовёт onclick="f(...)", а f переименовали или удалили: клик молча не
   работает, ошибка видна только в консоли.

Пункты 1 и 2 проверяет test_toplevel_names_unique, пункт 3 — test_inline_handlers_call_declared_functions.
templates/render.html сюда не входит: у него свои <script>, он не в общем скоупе.
"""
import glob
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "static", "app")
INDEX_HTML = os.path.join(ROOT, "templates", "index.html")

# Объявления верхнего уровня: строка начинается с первой колонки.
FUNC_RE = re.compile(r"^(?:async\s+)?function(?:\s*\*\s*|\s+)([A-Za-z_$][\w$]*)\s*\(")
CLASS_RE = re.compile(r"^class\s+([A-Za-z_$][\w$]*)")
VAR_STMT_RE = re.compile(r"^\s*(const|let|var)\b(.*)$")
DESTRUCT_RE = re.compile(r"^\s*[\[{]")
IDENT_RE = re.compile(r"^\s*([A-Za-z_$][\w$]*)")

# Атрибут-обработчик onclick="..." и его тело в кавычках.
HANDLER_RE = re.compile(r"\bon[a-z]+\s*=\s*([\"'])(.*?)\1", re.DOTALL)
# Голый вызов имени: перед именем не стоят точка, знак $ или буква/цифра/_.
CALL_RE = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)[ \t]*\(")
WINDOW_ASSIGN_RE = re.compile(r"\bwindow\.([A-Za-z_$][\w$]*)\s*=(?!=)")

JS_KEYWORDS = {"if", "return", "for", "while", "switch", "function", "typeof", "new", "catch"}
# встроенные браузера — добавлять по мере появления
BROWSER_BUILTINS = {"parseInt"}


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _rel(path):
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def _js_files():
    files = sorted(glob.glob(os.path.join(APP_DIR, "*.js")))
    assert files, f"Файлы static/app/*.js не найдены в {APP_DIR}"
    return files


def _split_depth0(text, seps):
    """Режет text по символам seps на глубине скобок 0, вне строк и вне // комментария.

    Строки '…', "…", `…` (с учётом экранирования обратной косой чертой) скобками и
    разделителями не считаются. // вне строки обрывает текст: дальше идёт комментарий.
    Запятые внутри скобок (тело объекта, продолжающееся на следующих строках) не режутся.
    """
    parts = []
    cur = []
    depth = 0
    quote = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and i + 1 < len(text):
                cur.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
            cur.append(ch)
        elif text.startswith("//", i):
            break
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth = max(depth - 1, 0)
            cur.append(ch)
        elif depth == 0 and ch in seps:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return parts


def _add(decls, name, rel, line_no, kind):
    decls.setdefault(name, []).append((rel, line_no, kind))


def _scan_toplevel():
    """Словарь имя -> [(файл, строка, вид)] по всем объявлениям верхнего уровня.

    function и class берутся из начала строки. const/let/var — из каждой инструкции
    строки верхнего уровня: в одной строке их бывает несколько (`const A=1;const B={};`),
    и все имена должны попасть в словарь.
    """
    decls = {}
    for path in _js_files():
        rel = _rel(path)
        for line_no, line in enumerate(_read(path).split("\n"), 1):
            if not line or line[0] in " \t":
                continue
            m = FUNC_RE.match(line)
            if m:
                _add(decls, m.group(1), rel, line_no, "function")
            m = CLASS_RE.match(line)
            if m:
                _add(decls, m.group(1), rel, line_no, "class")
            for stmt in _split_depth0(line, ";"):
                m = VAR_STMT_RE.match(stmt)
                if not m:
                    continue
                kind, rest = m.group(1), m.group(2)
                if DESTRUCT_RE.match(rest):
                    raise AssertionError(
                        "разбор не понимает деструктуризацию на верхнем уровне: "
                        f"{rel}:{line_no}, объяви имена по одному"
                    )
                for chunk in _split_depth0(rest, ","):
                    im = IDENT_RE.match(chunk)
                    if im:
                        _add(decls, im.group(1), rel, line_no, kind)
    return decls


def test_toplevel_names_unique():
    decls = _scan_toplevel()
    assert len(decls) > 1500, (
        f"разбор нашёл {len(decls)} имён верхнего уровня, ждём больше 1500: "
        "разбор сломан, тест ничего не проверяет"
    )
    dups = {name: locs for name, locs in decls.items() if len(locs) > 1}
    assert not dups, (
        "Имена верхнего уровня объявлены больше одного раза в общем скоупе static/app/*.js "
        "(второе объявление перекрывает первое или роняет файл с SyntaxError):\n"
        + "\n".join(
            f"  {name}: " + ", ".join(f"{rel}:{ln} ({kind})" for rel, ln, kind in dups[name])
            for name in sorted(dups)
        )
    )


def test_inline_handlers_call_declared_functions():
    declared = set(_scan_toplevel())
    assigned = set()
    for path in _js_files():
        assigned.update(WINDOW_ASSIGN_RE.findall(_read(path)))
    known = declared | assigned | JS_KEYWORDS | BROWSER_BUILTINS

    attrs = 0
    called = set()
    missing = {}
    for path in [INDEX_HTML] + _js_files():
        rel = _rel(path)
        text = _read(path)
        for m in HANDLER_RE.finditer(text):
            attrs += 1
            line_no = text.count("\n", 0, m.start()) + 1
            for call in CALL_RE.finditer(m.group(2)):
                name = call.group(1)
                called.add(name)
                if name not in known:
                    missing.setdefault(name, []).append(f"{rel}:{line_no}")

    assert attrs > 300, (
        f"разбор нашёл {attrs} атрибутов-обработчиков, ждём больше 300: разбор сломан"
    )
    assert len(called) > 200, (
        f"разбор нашёл {len(called)} разных имён в обработчиках, ждём больше 200: разбор сломан"
    )
    assert not missing, (
        "Разметка зовёт функции, которых нет в общем скоупе static/app/*.js:\n"
        + "\n".join(
            f"  {name}: зовётся в {', '.join(sorted(set(where)))}"
            for name, where in sorted(missing.items())
        )
        + "\nФункцию переименовали или удалили, а разметка зовёт старое имя — "
        "клик молча не сработает (ошибка видна только в консоли браузера)."
    )
