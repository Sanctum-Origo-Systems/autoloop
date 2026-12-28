"""Tests for the preparation of test output for public comments. All values are made up."""

import os
import pwd
import re
import subprocess
from pathlib import Path

import pytest

from autoloop import redact
from autoloop.redact import clean_output, code_block

SECRET = "zq+quick(brown)fox/42=="


@pytest.fixture(autouse=True)
def no_other_secrets(monkeypatch):
    """Drop variables of the machine that would be masked, so that results are predictable."""
    for name in list(os.environ):
        if redact._SECRET_NAME.search(name):
            monkeypatch.delenv(name)


class TestSecrets:
    @pytest.mark.parametrize(
        "name",
        ["EXAMPLE_API_KEY", "GH_TOKEN", "app_secret", "DbPassword", "KEY"],
    )
    def test_value_is_masked_whatever_the_name_looks_like(self, monkeypatch, name):
        monkeypatch.setenv(name, SECRET)
        assert clean_output(f"key={SECRET}.") == "key=***."

    def test_value_inside_a_longer_string(self, monkeypatch):
        monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
        text = f"https://fox:{SECRET}@example.com/a{SECRET}{SECRET}b"
        assert clean_output(text) == "https://fox:***@example.com/a******b"

    @pytest.mark.parametrize("line_end", ["\n", "\r\n", "\n    ", "\nE   ", "\\\n"])
    def test_value_wrapped_over_lines(self, monkeypatch, line_end):
        monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
        for position in range(1, len(SECRET)):
            text = f"a {SECRET[:position]}{line_end}{SECRET[position:]} b"
            assert clean_output(text) == "a *** b"

    def test_value_with_color_codes_inside(self, monkeypatch):
        monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
        text = f"\x1b[31ma {SECRET[:5]}\x1b[0m\x1b[1;32m{SECRET[5:]} b\x1b[K"
        assert clean_output(text) == "a *** b"

    def test_value_of_several_lines(self, monkeypatch):
        lines = ["--- BEGIN FOX ---", "quickbrownfox1", "jumpsoverthe22", "--- END FOX ---"]
        monkeypatch.setenv("FOX_PRIVATE_KEY", "\n".join(lines) + "\n")
        shown = "\n".join(lines)
        assert clean_output(f"a {shown} b") == "a *** b"
        assert clean_output(f"key = {shown!r}") == "key = '***'"
        # As pytest shows it, and one line alone.
        for text in ("\n".join(f"E   {line}" for line in lines), f"got {lines[1]}"):
            assert not [line for line in lines if line in clean_output(text)]

    def test_escaped_and_url_encoded_values(self, monkeypatch):
        monkeypatch.setenv("EXAMPLE_PASSWORD", 'pa"ss\\wört/1')
        for shown in ('pa"ss\\wört/1', 'pa\\"ss\\\\w\\u00f6rt/1', "pa%22ss%5Cw%C3%B6rt%2F1"):
            assert clean_output(f"<{shown}>") == "<***>"

    def test_longer_value_wins_over_one_it_contains(self, monkeypatch):
        monkeypatch.setenv("A_KEY", "quickfox")
        monkeypatch.setenv("B_KEY", "quickfox-and-more")
        assert clean_output("quickfox-and-more quickfox") == "*** ***"

    @pytest.mark.parametrize("value", ["", "        ", "1", "quickfo", "  quickfo  "])
    def test_short_values_are_left_alone(self, monkeypatch, value):
        """Masking a value such as `1` or `true` would make the output unreadable."""
        monkeypatch.setenv("EXAMPLE_TOKEN", value)
        assert clean_output("1 quickfo         x") == "1 quickfo         x"

    def test_other_variables_are_left_alone(self, monkeypatch):
        monkeypatch.setenv("EXAMPLE_NAME", "quickbrownfox")
        assert clean_output("quickbrownfox") == "quickbrownfox"

    def test_value_at_the_start_of_a_cut_output(self, monkeypatch):
        monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
        end = "\n" + "x" * (redact.MAX_CHARS - 10)
        cleaned = clean_output(SECRET + end)
        assert cleaned == end[1:]
        assert SECRET[-9:] not in cleaned


class TestFolders:
    def test_work_folder_and_home(self, monkeypatch, tmp_path):
        home = tmp_path / "ann"
        work = home / "work" / "repo"
        work.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        text = f"{work}/tests/a.py {work} {home}/.config '{home}' {home}a/x {home}-2 {home}."
        assert clean_output(text, work) == (f"./tests/a.py . ~/.config '~' {home}a/x {home}-2 ~.")

    def test_symlinked_folders(self, monkeypatch, tmp_path):
        """Tools print the real path. On macOS, for example, /tmp is a link."""
        (tmp_path / "real" / "repo").mkdir(parents=True)
        (tmp_path / "link").symlink_to(tmp_path / "real")
        monkeypatch.setenv("HOME", str(tmp_path / "link"))
        text = f"{tmp_path}/real/repo/a {tmp_path}/link/repo/a {tmp_path}/real/b"
        assert clean_output(text, tmp_path / "link" / "repo") == "./a ./a ~/b"

    def test_relative_work_folder(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        for work in (None, Path(), Path(".")):
            assert clean_output(f"{tmp_path}/a.py", work) == "./a.py"

    @pytest.mark.parametrize("value", [None, "", "/", "relative"])
    def test_home_unset_or_unusable(self, monkeypatch, tmp_path, value):
        if value is None:
            monkeypatch.delenv("HOME")
        else:
            monkeypatch.setenv("HOME", value)
        account = pwd.struct_passwd(("ann", "x", 1000, 1000, "", "/users/ann", "/bin/sh"))
        monkeypatch.setattr(redact.pwd, "getpwuid", lambda uid: account)
        text = "a/b relative/c /users/ann/d"
        assert clean_output(text, tmp_path) == "a/b relative/c ~/d"

    def test_no_home_at_all(self, monkeypatch, tmp_path):
        def missing(uid):
            raise KeyError(uid)

        monkeypatch.delenv("HOME")
        monkeypatch.setattr(redact.pwd, "getpwuid", missing)
        assert clean_output(f"/users/ann {tmp_path}", tmp_path) == "/users/ann ."


def test_control_characters_are_removed():
    text = clean_output("a\x00b\x07\tc\r\nd\re\n")
    assert text == "ab\tc\nd\ne\n"
    subprocess.run(["true", text], check=True)  # a NUL would raise here


def test_plain_output_is_unchanged():
    text = "FAILED tests/test_fox.py::test_fox — über\n\n  indented `code`\n"
    assert clean_output(text) == text


@pytest.mark.parametrize(
    "text", ["fox", "```", "a\n```\nb", "a\n``````python\nb\n```", "````", "`x`", "~~~"]
)
def test_nothing_inside_a_code_block_ends_it(text):
    first, *inside, last = code_block(text).split("\n")
    assert first == last
    assert re.fullmatch("`{3,}", first)
    assert "\n".join(inside) == text
    assert not [line for line in inside if line.strip().startswith(first)]
