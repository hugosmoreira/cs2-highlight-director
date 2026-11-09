"""Minimal reader for Valve's text KeyValues format (libraryfolders.vdf, loginusers.vdf, overviews)."""

from __future__ import annotations

import re

_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|//[^\n]*|[{}]|[^\s{}"]+')


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), text)


def parse_vdf(text: str) -> dict:
    """Parse KeyValues text into nested dicts. Duplicate keys: the last one wins."""
    root: dict = {}
    stack = [root]
    key: str | None = None
    for match in _TOKEN.finditer(text):
        token = match.group(0)
        if token.startswith("//"):
            continue
        if token == "{":
            child: dict = {}
            if key is not None:
                stack[-1][key] = child
            stack.append(child)
            key = None
        elif token == "}":
            if len(stack) > 1:
                stack.pop()
            key = None
        else:
            value = _unescape(match.group(1)) if token.startswith('"') else token
            if key is None:
                key = value
            else:
                stack[-1][key] = value
                key = None
    return root
