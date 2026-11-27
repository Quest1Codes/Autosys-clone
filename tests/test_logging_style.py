"""
Guard: loguru log calls must use ``{}`` placeholders, never ``%s``.

loguru formats with ``str.format``. A message written ``"... %s", value`` is
printed with the literal ``%s`` and the value silently dropped, which is how
the QA review found unformatted placeholders in the logs. ``db/migrations.py``
uses the standard ``logging`` module, where ``%s`` is correct, so only files
that import ``loguru`` are checked.
"""
from __future__ import annotations

import ast
import re
import string
from pathlib import Path

from loguru import logger

AUTOSYS_ROOT = Path(__file__).resolve().parent.parent / "autosys"
LEVELS = {"debug", "info", "warning", "error", "critical", "exception", "success", "trace"}
PRINTF_SPEC = re.compile(r"%[-+ #0-9.]*[rsdfi]")


def _loguru_calls():
    for path in sorted(AUTOSYS_ROOT.rglob("*.py")):
        source = path.read_text()
        if "from loguru import logger" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in LEVELS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logger"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                yield path.relative_to(AUTOSYS_ROOT.parent), node


def test_no_printf_placeholders_in_loguru_calls():
    bad = [
        f"{path}:{node.lineno}: {node.args[0].value!r}"
        for path, node in _loguru_calls()
        if PRINTF_SPEC.search(node.args[0].value)
    ]
    assert not bad, "printf-style placeholders in loguru calls (use {} instead):\n" + "\n".join(bad)


def test_placeholder_count_matches_argument_count():
    bad = []
    for path, node in _loguru_calls():
        if any(isinstance(a, ast.Starred) for a in node.args):
            continue
        fields = [f for _, f, _, _ in string.Formatter().parse(node.args[0].value) if f is not None]
        if len(node.args) > 1 and len(fields) != len(node.args) - 1:
            bad.append(f"{path}:{node.lineno}: {len(fields)} placeholders, {len(node.args) - 1} arguments")
    assert not bad, "\n".join(bad)


def test_loguru_substitutes_values():
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), format="{message}")
    try:
        logger.info("job {!r} finished in {:.1f}s on {}", "load_sales", 2.345, "etl-01")
    finally:
        logger.remove(sink)
    assert seen == ["job 'load_sales' finished in 2.3s on etl-01\n"]
