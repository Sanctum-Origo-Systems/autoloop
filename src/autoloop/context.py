"""Resolve `path#section` context references against the `context_paths` allow-list."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import NamedTuple

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


class ResolvedSection(NamedTuple):
    """Section text on success, or a warning (with empty text) when the reference can't resolve."""

    text: str
    warning: str


def _slug(heading: str) -> str:
    """GitHub-style anchor slug: lowercase, punctuation dropped, spaces become hyphens."""
    cleaned = re.sub(r"[^\w\s-]", "", heading.strip().lower())
    return re.sub(r"\s", "-", cleaned)


def is_allowed_path(rel_path: str, context_paths: list[str]) -> bool:
    """Return True if a normalized repo-relative path matches a context_paths file, dir, or glob."""
    path = PurePosixPath(rel_path)
    for entry in context_paths:
        entry = entry.strip().removeprefix("./")
        if not entry:
            continue
        if path.full_match(entry) or path.full_match(entry.rstrip("/") + "/**"):
            return True
    return False


def extract_section(markdown: str, section: str) -> str | None:
    """Return the heading and body of *section* up to the next heading of equal or higher level.

    Headings inside fenced code blocks are ignored. Returns None if no heading matches.
    """
    target = _slug(section)
    lines = markdown.splitlines(keepends=True)
    start = level = None
    in_fence = False
    for i, line in enumerate(lines):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        match = None if in_fence else _HEADING_RE.match(line)
        if not match:
            continue
        depth = len(match.group(1))
        if start is None:
            if _slug(match.group(2)) == target:
                start, level = i, depth
        elif depth <= level:
            return "".join(lines[start:i]).rstrip()
    if start is None:
        return None
    return "".join(lines[start:]).rstrip()


def resolve_section(
    ref: str,
    context_paths: list[str],
    budget: int,
    repo_dir: Path,
) -> ResolvedSection:
    """Resolve a `path#section` reference under *repo_dir* to that section's text, cut to *budget*.

    Never raises for a bad reference: a path outside *context_paths* (including `../` escapes
    from the repo), a missing file, or a missing section yields a warning and no text. Files
    outside *context_paths* are never read.
    """
    path_part, sep, section = ref.partition("#")
    path_part, section = path_part.strip(), section.strip()
    if not context_paths:
        return ResolvedSection("", f"Context reference '{ref}' skipped: context_paths is empty")
    outside = ResolvedSection("", f"Context reference '{ref}': path is outside context_paths")
    if not path_part:
        return outside

    root = Path(repo_dir).resolve()
    resolved = (root / path_part).resolve()
    if not resolved.is_relative_to(root):
        return outside
    rel_path = resolved.relative_to(root).as_posix()
    if not is_allowed_path(rel_path, context_paths):
        return outside

    if not sep or not section:
        return ResolvedSection("", f"Context reference '{ref}' has no #section in {path_part}")
    try:
        markdown = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return ResolvedSection("", f"Context reference '{ref}': cannot read {path_part}: {exc}")

    text = extract_section(markdown, section)
    if text is None:
        return ResolvedSection("", f"Section '{section}' not found in {path_part}")
    return ResolvedSection(text[: max(budget, 0)], "")
