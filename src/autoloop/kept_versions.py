"""Earlier versions of a person's untracked files that were changed during a run.

They are in the git directory of the main checkout, because `autoloop prune` deletes the one of a
worktree. A version is removed when the same content is in the file again, or in an older version.
Versions of ignored files, such as `.coverage`, are limited in number and age. The first one, which
can be from a person, and the newest one always stay.
"""

from __future__ import annotations

import filecmp
import os
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path

MAX_VERSIONS = 5
MAX_AGE = timedelta(days=30)

_TIME_FORMAT = "%Y-%m-%d-%H%M%S-%f"
_IGNORED, _UNTRACKED = "ignored", "untracked"


def is_same(one: Path, other: Path) -> bool:
    """True if two files or links have the same content."""
    if one.is_symlink() or other.is_symlink():
        both = one.is_symlink() and other.is_symlink()
        return both and os.readlink(one) == os.readlink(other)
    return one.is_file() and other.is_file() and filecmp.cmp(one, other, shallow=False)


class KeptVersions:
    """The earlier versions of the files in the folder *top*, as `<time>/<kind>/<name>`."""

    def __init__(self, folder: Path, top: Path) -> None:
        self._folder, self._top = folder, top

    def add(self, saved: Path, names: Collection[str], ignored: Collection[str]) -> Path:
        """Move the files *names* here from the folder *saved*. Return where they are now."""
        folder = self._folder / datetime.now(UTC).strftime(_TIME_FORMAT)
        folder.mkdir(mode=0o700, parents=True)
        for name in names:
            target = folder / (_IGNORED if name in ignored else _UNTRACKED) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(saved / name, target)
        return folder

    def tidy(self) -> None:
        """Remove what is there twice, and old versions of ignored files."""
        for name, versions in self._versions().items():
            current = self._top / name
            left: list[tuple[datetime, str, Path]] = []
            for time, kind, path in versions:
                if is_same(path, current) or any(is_same(path, other) for *_, other in left):
                    self._remove(path)
                else:
                    left.append((time, kind, path))
            oldest = datetime.now(UTC) - MAX_AGE
            for position, (time, kind, path) in enumerate(left[1:-1], 1):
                is_over = position <= len(left) - MAX_VERSIONS or time < oldest
                if kind == _IGNORED and is_over:
                    self._remove(path)

    def _versions(self) -> dict[str, list[tuple[datetime, str, Path]]]:
        """Return the (time, kind, path) of all versions of each file, oldest first."""
        found: dict[str, list[tuple[datetime, str, Path]]] = {}
        if not self._folder.is_dir():
            return found
        for folder in sorted(self._folder.iterdir()):
            try:
                time = datetime.strptime(folder.name, _TIME_FORMAT).replace(tzinfo=UTC)
            except ValueError:
                continue
            for kind in (_IGNORED, _UNTRACKED):
                for parent, links, files in os.walk(folder / kind):
                    for file in files + [
                        link for link in links if (Path(parent) / link).is_symlink()
                    ]:
                        path = Path(parent) / file
                        name = path.relative_to(folder / kind).as_posix()
                        found.setdefault(name, []).append((time, kind, path))
        return found

    def _remove(self, path: Path) -> None:
        """Remove a version, and the folders that are empty then."""
        path.unlink()
        for parent in path.parents:
            if parent == self._folder.parent or any(parent.iterdir()):
                return
            parent.rmdir()
