"""Tests for the preparation of test output for public comments. All values are made up."""

import base64
import os
import pwd
import random
import re
import subprocess
import time
from pathlib import Path

import pytest

from autoloop import redact
from autoloop.redact import clean_output, code_block, publishable

SECRET = "zq+quick(brown)fox/42=="


@pytest.fixture(autouse=True)
def no_other_secrets(monkeypatch):
    """Drop variables of the machine that would be masked, so that results are predictable."""
    for name, value in list(os.environ.items()):
        if redact._SECRET_NAME.search(name) or redact._URL_LOGIN.search(value):
            monkeypatch.delenv(name)


def _with_pytest_user(path: Path) -> str:
    """The tests' own temporary folder has the user's name too, unless --basetemp is used."""
    return re.sub(r"pytest-of-[^/]+", "pytest-of-user", str(path))


class TestSecrets:
    @pytest.mark.parametrize(
        "name",
        ["EXAMPLE_API_KEY", "GH_TOKEN", "app_secret", "DbPassword", "KEY"]
        + ["PASSWD", "FOX_CREDENTIALS", "AUTH", "BASIC_AUTH", "GITHUB_PAT", "pat_fox"],
    )
    def test_value_is_masked_whatever_the_name_looks_like(self, monkeypatch, name):
        monkeypatch.setenv(name, SECRET)
        assert clean_output(f"key={SECRET}.") == "key=***."

    def test_value_inside_a_longer_string(self, monkeypatch):
        monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
        text = f"https://fox:{SECRET}@example.com/a{SECRET}{SECRET}b"
        assert clean_output(text) == "https://***@example.com/a******b"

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
        """AUTH and PAT count only as whole words."""
        for name in (
            "EXAMPLE_NAME",
            "PYTHONPATH",
            "GIT_AUTHOR_NAME",
            "PWD",
            "PATTERN",
            "XAUTHORITY",
        ):
            monkeypatch.setenv(name, f"quickbrownfox-{name}")
        text = " ".join(v for v in os.environ.values() if v.startswith("quickbrownfox")) + " PATH"
        assert text.count("quickbrownfox") == 6
        assert clean_output(text) == text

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
        shown = _with_pytest_user(home)
        assert clean_output(text, work) == f"./tests/a.py . ~/.config '~' {shown}a/x {shown}-2 ~."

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


# In two parts, so that no scanner takes these made-up tokens for real ones.
TOKENS = [
    *("gh" + kind + "_" + "a1B2" * 9 for kind in "pousr"),
    "github" + "_pat_" + "11ABCDEFG0_quickbrownfox",
    "glpat" + "-" + "quick_brown-fox12345",
    "sk-" + "ant-api03-" + "quickbrownfox_jumps-0",
    "sk-" + "or-v1-" + "0123456789abcdef" * 4,
    "sk-" + "proj-" + "quickbrownfox0123456789",
    "xoxb" + "-1234567890-quickfox",
    "AKIA" + "QUICKBROWNFOX234",
    "AIza" + "q1-B_" * 7,
]


class TestTokens:
    @pytest.mark.parametrize("clean", [clean_output, publishable])
    @pytest.mark.parametrize("token", TOKENS)
    def test_known_shapes_are_masked_without_a_variable(self, clean, token):
        assert clean(f"token={token}, '{token}' x_{token}") == "token=***, '***' x_***"

    @pytest.mark.parametrize("scheme", ["Bearer", "bearer"])
    def test_bearer(self, scheme):
        text = f'curl -H "Authorization: {scheme} abc.DEF-123_456~+/7890==" x'
        assert publishable(text) == f'curl -H "Authorization: {scheme} ***" x'

    def test_login_in_a_url(self):
        for login in ("fox:quick", ":quick", "fox:qu@ck", "x-access-token:abc"):
            text = f"postgres://{login}@db.example.com:5432/fox, https://{login}@example.com"
            assert publishable(text) == (
                "postgres://***@db.example.com:5432/fox, https://***@example.com"
            )

    def test_password_of_a_url_in_the_environment(self, monkeypatch):
        """The URL stays, but the password is masked also where it is shown alone."""
        monkeypatch.setenv("DATABASE_URL", "postgres://foxuser:quick%2Fbrown@db.example.com/fox")
        text = "failed for foxuser with quick/brown (quick%2Fbrown) at db.example.com/fox"
        assert publishable(text) == "failed for foxuser with *** (***) at db.example.com/fox"

    @pytest.mark.parametrize(
        "text",
        [
            "a1b2c3d4" * 5,
            "sha256:" + "0123456789abcdef" * 4,
            "Closes #732",
            "def test_ghp_prefix(): ...",
            "bearer token missing",
            "https://example.com:8080/a@b and me@example.com",
            "git@github.com:example-org/fox.git ssh://git@example.com/fox",
            "sk-learn, task-or-not, xox-, AKIA, risk-proj-x",
            "pytest-of-<user>/pytest-0",
        ],
    )
    def test_ordinary_text_is_unchanged(self, text):
        assert publishable(text) == clean_output(text) == text

    def test_values_of_ordinary_variables_are_unchanged(self, monkeypatch):
        monkeypatch.setenv("PATH", "/opt/quick/bin:/usr/bin")
        monkeypatch.setenv("GIT_AUTHOR_NAME", "Dana Example")
        text = "/opt/quick/bin:/usr/bin, by Dana Example"
        assert publishable(text) == text

    def test_base64_is_not_recognized(self, monkeypatch):
        """A documented limit."""
        monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
        encoded = base64.b64encode(SECRET.encode()).decode()
        assert publishable(encoded) == encoded


class TestPytestFolder:
    @pytest.mark.parametrize("user", ["ann", "ann.example", "Jörg-2", "unknown", "user"])
    @pytest.mark.parametrize("root", ["/tmp", "/private/var/folders/x1/y2/T", "C:\\Temp"])
    def test_user_name_is_replaced(self, user, root):
        text = f"PosixPath('{root}/pytest-of-{user}/pytest-0/test_fox0'), {root}/pytest-of-{user}"
        assert publishable(text) == clean_output(text) == text.replace(f"of-{user}", "of-user")


class TestPublishable:
    def test_nothing_is_cut(self):
        text = "Closes #1\n" + "x" * (redact.MAX_CHARS + 10)
        assert publishable(text) == text

    def test_work_folder_is_not_special(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        assert publishable(f"{tmp_path}/a.py") == f"{_with_pytest_user(tmp_path)}/a.py"

    def test_twice_is_the_same_as_once(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
        monkeypatch.setenv("DATABASE_URL", "postgres://fox:quickbrown@db/fox")
        parts = [*TOKENS, SECRET, "quickbrown", str(tmp_path), "/tmp/pytest-of-ann/pytest-0"]
        parts += [
            "Bearer ",
            "://",
            "fox:",
            "@",
            "/",
            "***",
            "~",
            " ",
            "\n",
            "\r",
            "\x1b[0m",
            "`",
            "a1",
        ]
        rng = random.Random(740)
        for _ in range(3000):
            text = "".join(rng.choice(parts) for _ in range(rng.randrange(1, 9)))
            once = publishable(text)
            assert publishable(once) == once, repr(text)
            assert SECRET not in once
            assert publishable(clean_output(text)) == clean_output(text)

    def test_long_text_is_fast(self):
        started = time.monotonic()
        for unit in ("://", "://a:", "pytest-of-", "Bearer ", "gh", "a" * 50, "x:@"):
            publishable(unit * (300_000 // len(unit)))
        assert time.monotonic() - started < 20
