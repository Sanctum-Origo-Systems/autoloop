"""Checks on README.md and docs/: links, settings, commands, and a README that stays short."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from autoloop import config
from autoloop.cli import COMMAND_GROUPS, main

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
DOCS = sorted((ROOT / "docs").glob("*.md"))
PAGES = [ROOT / "README.md", ROOT / "CONTRIBUTING.md", *DOCS]

_LINK_RE = re.compile(r"\]\(([^)\s]+)\)")


def _without_code(text: str) -> str:
    return re.sub(r"^ *```.*?^ *```$", "", text, flags=re.M | re.S)


def _anchors(page: Path) -> set[str]:
    """The anchors GitHub gives the headings of *page*."""
    headings = re.findall(r"^#+ (.+)$", _without_code(page.read_text(encoding="utf-8")), re.M)
    return {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in headings}


def _section(title: str, following: str) -> str:
    """The README text between two headings. An issue example contains headings of its own."""
    return README.split(f"\n## {title}\n", 1)[1].split(f"\n## {following}\n", 1)[0]


FIRST_STEPS = _section("Get your first pull request", "What it costs")


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_links_between_pages_work(page):
    broken = []
    for link in _LINK_RE.findall(_without_code(page.read_text(encoding="utf-8"))):
        if re.match(r"[a-z]+:", link):
            continue
        path, _, anchor = link.partition("#")
        target = (page.parent / path).resolve() if path else page
        if not target.exists() or (anchor and anchor not in _anchors(target)):
            broken.append(link)
    assert broken == []


def test_readme_links_to_every_page():
    assert [p.name for p in DOCS if f"(docs/{p.name}" not in README] == []


def test_readme_stays_short():
    """The Prerequisites section doesn't count: it lists versions that need explaining."""
    lines = len(README.splitlines()) - len(
        _section("Prerequisites", "Get your first pull request").splitlines()
    )
    assert lines <= 120, "Move details to the page under docs/ they belong to"


def test_readme_shows_the_first_steps_in_order():
    commands = ["uv tool install", "setup", "doctor", "triage", "implement --auto-fix"]
    found = [FIRST_STEPS.index(c if c.startswith("uv") else f"\nautoloop {c}") for c in commands]
    assert found == sorted(found)
    assert "autoloop init" not in README


def test_readme_installs_a_released_version():
    assert re.search(r"autoloop@v\d+\.\d+\.\d+\n", FIRST_STEPS)
    assert "@main" not in README


_INSTALL_RE = re.compile(
    r"\b(?:pipx?3? install|uv add|uv pip install|uv tool (?:install|run)|uvx)\b(.*)"
)
# A plain name, with or without an extra. Not the end of an address, and not `autoloop @ git+...`.
_NO_SOURCE_RE = re.compile(r"(?<![\w./@-])autoloop(?:\[[\w,-]+\])?(?![\w\[-]|\.\w)(?! *@ *git\+)")


def _installs_without_source(text: str) -> list[str]:
    """The commands in *text* that install autoloop by its name. On PyPI, that is another project."""
    commands = _INSTALL_RE.finditer(text.replace("\\\n", " "))
    # What comes after the command isn't part of it: the rest of a sentence, or the next command.
    return [m[0] for m in commands if _NO_SOURCE_RE.search(re.split("[`;|&#]", m[1])[0])]


def test_no_hint_installs_autoloop_without_a_source():
    folders = [ROOT / name for name in ("src", "docs", "templates", ".github")]
    files = [*ROOT.glob("*.md"), *ROOT.glob("*.toml")]
    files += [p for folder in folders for p in folder.rglob("*") if p.is_file()]
    texts = {
        p: p.read_text(encoding="utf-8", errors="replace") for p in files if p.suffix != ".pyc"
    }
    assert len(texts) > 50
    found = {
        str(p): hints for p, text in texts.items() if (hints := _installs_without_source(text))
    }
    assert found == {}


@pytest.mark.parametrize(
    ("text", "is_found"),
    [
        ("  uv tool install 'autoloop[mcp]'", True),
        ("Run `uv tool install --force autoloop` again.", True),
        ("pip install --upgrade \\\n  autoloop", True),
        ("uvx --from autoloop autoloop-mcp", True),
        ("To repair it, pip install autoloop.", True),
        ("pip install git+https://github.com/acme-corp/autoloop@<tag>", False),
        (
            'uv tool install "autoloop[mcp] @ git+https://github.com/acme-corp/autoloop@<tag>"',
            False,
        ),
        ("Run `pip install ruff`, then autoloop finds it.", False),
    ],
)
def test_hint_without_a_source_is_found(text, is_found):
    assert bool(_installs_without_source(text)) == is_found


def _setting_names() -> list[str]:
    """Every setting as it is written in autoloop.toml, from the config dataclass."""
    names = []
    for field in dataclasses.fields(config.AutoLoopConfig):
        name = field.name
        if name.startswith("_") or name == "project_dir" or name.startswith("jev_"):
            continue
        if name.startswith("mutation_"):
            name = name.replace("_", ".", 1)
        elif name in (
            *("implement_isolation", "upgrade_skip"),
            *("review_depth", "review_attack_timeout"),
            *("merge_low_paths", "merge_high_paths", "merge_high_labels", "merge_account"),
        ):
            name = name.replace("_", ".", 1)
        elif name in ("fixup_window_days", "fixup_ignore", "module_prefixes"):
            name = f"eval.{name}"
        names.append(name)
    return names


def test_every_setting_is_listed_once():
    page = (ROOT / "docs" / "settings.md").read_text(encoding="utf-8")
    listed = re.findall(r"^\| `([^`]+)` \| (?!`)|^\| `([^`]+)` \| `", page, re.M)
    names = [a or b for a, b in listed if not (a or b).startswith(("AUTOLOOP_", "JEV_"))]
    assert sorted(names) == sorted(_setting_names())


def test_every_environment_variable_is_listed():
    page = (ROOT / "docs" / "settings.md").read_text(encoding="utf-8")
    rows = dict(re.findall(r"^\| `((?:AUTOLOOP|JEV)_\w+)` \| `([\w.]+)` \|$", page, re.M))
    expected = {name: setting for name, (setting, _) in config._ENV_MAP.items()}
    assert rows == {**expected, "JEV_MODE": "jev.mode"}


def test_every_jev_setting_is_listed():
    page = (ROOT / "docs" / "jev.md").read_text(encoding="utf-8")
    fields = [f.name for f in dataclasses.fields(config.AutoLoopConfig)]
    names = [n.removeprefix("jev_") for n in fields if n.startswith("jev_") and n != "jev_bands"]
    assert [n for n in names if f"| `{n}` |" not in page] == []
    assert "[jev.bands." in page


def _help(monkeypatch, capsys, *args: str) -> str:
    monkeypatch.setattr("sys.argv", ["autoloop", *args, "--help"])
    with pytest.raises(SystemExit):
        main()
    return capsys.readouterr().out


def test_every_command_and_flag_is_documented(monkeypatch, capsys):
    commands = re.search(r"\{([\w,-]+)\}", _help(monkeypatch, capsys))[1].split(",")
    page = (ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
    assert [c for c in commands if f"| `autoloop {c}` |" not in page] == []

    everything = README + "".join(p.read_text(encoding="utf-8") for p in DOCS)
    missing = []
    for command in commands:
        for flag in set(re.findall(r"--[a-z][a-z-]*[a-z]", _help(monkeypatch, capsys, command))) - {
            "--help"
        }:
            if not re.search(rf"{flag}(?![\w-])", everything):
                missing.append(f"{command} {flag}")
    assert sorted(missing) == []


def test_every_command_is_in_exactly_one_group(monkeypatch, capsys):
    commands = re.search(r"\{([\w,-]+)\}", _help(monkeypatch, capsys))[1].split(",")
    grouped = [c for names in COMMAND_GROUPS.values() for c in names]
    assert sorted(grouped) == sorted(commands), "Add the command to COMMAND_GROUPS in cli.py"


def test_help_lists_the_commands_by_group(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "80")
    text = _help(monkeypatch, capsys).split("\ncommands:\n", 1)[1]
    parts = re.split(r"^  (\w[\w ]*):$", text, flags=re.M)
    listed = {t: re.findall(r"^    ([\w-]+)", p, re.M) for t, p in zip(parts[1::2], parts[2::2])}
    assert list(listed.items()) == [(t, list(names)) for t, names in COMMAND_GROUPS.items()]


def test_commands_page_uses_the_same_groups():
    page = (ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
    parts = re.split(r"^## (.+)$", page, flags=re.M)
    listed = {
        t: re.findall(r"^\| `autoloop ([\w-]+)` \|", p, re.M)
        for t, p in zip(parts[1::2], parts[2::2])
    }
    listed = [(title, names) for title, names in listed.items() if names]
    assert listed == [(t, list(names)) for t, names in COMMAND_GROUPS.items()]


def test_example_units_have_no_comment_after_a_value():
    """Regression: systemd takes it for a part of the value, and refused to load the timers."""
    text = "\n".join(page.read_text(encoding="utf-8") for page in PAGES)
    units = "".join(re.findall(r"```ini\n(.*?)```", text, re.S))
    assert units.count("OnCalendar=") >= 3
    assert re.findall(r"^\w+=.*#.*$", units, re.M) == []


def test_example_timer_for_run_has_no_time_limit():
    page = (ROOT / "docs" / "scheduling.md").read_text(encoding="utf-8")
    [service] = [b for b in re.findall(r"```ini\n(.*?)```", page, re.S) if "autoloop run" in b]
    settings = dict(re.findall(r"^(\w+)=(.*)$", service, re.M))
    assert settings["Type"] == "oneshot"  # it has no time limit by itself
    assert not {"TimeoutStartSec", "TimeoutSec", "RuntimeMaxSec"} & settings.keys()
    assert "disable --now myapp-run.timer" in page
