"""Add an entry to a list in autoloop.toml as text, because the standard library can't write TOML."""

from __future__ import annotations

import re
import tomllib

_SPACE_AND_COMMENTS = re.compile(r"(?:[ \t\r\n]|#[^\n]*)*")
_STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"' r"|'[^'\n]*'")


def _append_string(text: str, start: int, entry: str) -> str | None:
    """Append *entry* to the list of strings whose content begins at text[start], in its style.

    Returns None if the list holds anything but plain strings, commas and comments.
    """
    last = comma = None
    pos = _SPACE_AND_COMMENTS.match(text, start).end()
    while text[pos : pos + 1] != "]":
        if text[pos : pos + 1] == "," and last and comma is None:
            comma, pos = pos, pos + 1
        elif (string := _STRING.match(text, pos)) and (last is None or comma is not None):
            last, comma, pos = string, None, string.end()
        else:
            return None
        pos = _SPACE_AND_COMMENTS.match(text, pos).end()

    if last is None:
        if "\n" not in text[start:pos]:
            return f'{text[:start]}"{entry}"{text[pos:]}'
        newline = "\r\n" if "\r\n" in text[start:pos] else "\n"
        key_line = text[text.rfind("\n", 0, start) + 1 : start]
        indent = re.match(r"[ \t]*", key_line)[0] + "    "
        return f'{text[:start]}{newline}{indent}"{entry}",{text[start:]}'

    quote = last[0][0]
    new = f"{quote}{entry}{quote}"
    indent = text[text.rfind("\n", 0, last.start()) + 1 : last.start()]
    after = last.end() if comma is None else comma + 1
    line_end = text.find("\n", after, pos)
    if indent.strip(" \t") or line_end < 0 or "\n" in text[last.end() : after]:
        # The last entry shares its line with something else.
        return f"{text[: last.end()]}, {new}{text[last.end() :]}"
    newline = "\r\n" if text[line_end - 1] == "\r" else "\n"
    # Keep the comment after the last entry on that entry's line.
    head = text[: line_end + 1]
    if comma is None:
        head = f"{text[: last.end()]},{text[last.end() : line_end + 1]}"
        return f"{head}{indent}{new}{newline}{text[line_end + 1 :]}"
    return f"{head}{indent}{new},{newline}{text[line_end + 1 :]}"


def add_to_toml_list(text: str, key: str, entry: str) -> str:
    """Return the TOML *text* with *entry* appended to the top-level list of strings at *key*.

    Everything else stays as it is. Raises ValueError if the list has a shape that can't be
    edited safely: the result must parse, and differ from the original in that entry only.
    """
    before = tomllib.loads(text)
    if not isinstance(before.get(key), list):
        raise ValueError(f"`{key}` is not a list")
    expected = {**before, key: [*before[key], entry]}
    name = re.escape(key)
    # The pattern may also match inside a table or a multi-line string; the check rules that out.
    for match in re.finditer(rf"^[ \t]*(?:{name}|\"{name}\"|'{name}')[ \t]*=[ \t]*\[", text, re.M):
        edited = _append_string(text, match.end(), entry)
        if edited is None:
            continue
        try:
            if tomllib.loads(edited) == expected:
                return edited
        except tomllib.TOMLDecodeError:
            continue
    raise ValueError(f"`{key}` is not written as a plain list of strings")
