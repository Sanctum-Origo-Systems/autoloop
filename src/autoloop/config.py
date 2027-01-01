"""AutoLoop configuration: dataclass + TOML loader with env-var overrides."""

from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from autoloop.jev import DEFAULT_BANDS, GATE_HIGH, GATE_LOW, JEV_POINTS, band_for

# Label on AutoLoop's pinned Review Queue issue. Triage always skips it.
REVIEW_QUEUE_LABEL = "review-queue"

REVIEW_DEPTHS = ("basic", "attack")
# Triage has open questions about the issue. It blocks nothing, and a person takes it off.
QUESTION_LABEL = "question"


def __getattr__(name: str):
    if name == "REPO_DIR":
        return Path.cwd()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass
class RepoContext:
    repo_dir: Path
    data_dir: Path = field(init=False)
    worktree_dir: Path = field(init=False)

    def __post_init__(self):
        self.repo_dir = Path(self.repo_dir).resolve()
        remote_url = self._get_remote_url()
        hash_input = remote_url if remote_url else str(self.repo_dir)
        digest = hashlib.sha256(hash_input.encode()).hexdigest()[:16]
        self.data_dir = Path.home() / ".autoloop" / digest
        self.worktree_dir = self.data_dir / "worktrees"
        self._migrate_files()

    def _get_remote_url(self) -> str | None:
        try:
            result = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                cwd=self.repo_dir,
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except FileNotFoundError:
            pass
        return None

    @classmethod
    def for_data_dir(cls, data_dir: Path, repo_dir: Path | None = None) -> RepoContext:
        ctx = object.__new__(cls)
        ctx.data_dir = Path(data_dir).resolve()
        ctx.repo_dir = Path(repo_dir).resolve() if repo_dir is not None else ctx.data_dir.parent
        ctx.worktree_dir = ctx.data_dir / "worktrees"
        return ctx

    def _migrate_files(self):
        for filename in ("run_history.jsonl", "jev_decisions.jsonl"):
            src = self.repo_dir / "autoloop" / filename
            dst = self.data_dir / filename
            if src.exists() and not dst.exists():
                self.data_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)


@dataclass
class AutoLoopConfig:
    # Has no usable default: load_config() refuses a config that doesn't name a repo.
    repo: str = ""
    forge: str = "github"  # or "gitlab". See gitlab.py
    triage_model: str = "sonnet"
    impl_model: str = "claude-opus-5-6"
    review_model: str = ""
    impl_timeout: int = 1800
    triage_timeout: int = 90
    test_timeout: int = 120
    pr_reviewer: str = ""
    max_retries: int = 3
    max_story_points: int = 5
    tree_truncation: int = 3000
    diff_truncation: int = 8000
    error_truncation: int = 2000
    spec_truncation: int = 4000
    comment_truncation: int = 4000
    context_truncation: int = 4000
    verify_cmd: str = "uv run pytest"
    lint_command: str = ""
    test_pattern: str = "tests/*.py"
    timer_prefix: str = "autoloop"
    protected_paths: list[str] = field(default_factory=lambda: ["autoloop/"])
    context_paths: list[str] = field(default_factory=list)
    tree_paths: list[str] = field(default_factory=list)
    test_gate_skip_types: list[str] = field(default_factory=lambda: ["refactor", "docs", "chore"])
    triage_labels: list[str] = field(
        default_factory=lambda: [
            "ready",
            "rejected",
            "needs-decomposition",
            "in-progress",
            "in-review",
            "needs-human",
            "external",
            REVIEW_QUEUE_LABEL,
        ]
    )
    # Rounds count fixes: up to N fixes, each after a failed review, then a closing review.
    max_pr_review_rounds: int = 3
    max_decomposition_depth: int = 2
    auto_merge_edit_rate_threshold: float = 0.05
    auto_merge_success_threshold: float = 0.90
    auto_merge_volume_floor: int = 10
    auto_merge_promotion_level: str = "module"
    auto_merge: bool = False
    # Extra labels that block auto-merge; needs-human always blocks.
    auto_merge_block_labels: list[str] = field(default_factory=list)
    # The [merge] section: which pull requests could be merged without the owner. Merges nothing.
    merge_low_paths: list[str] = field(default_factory=list)
    merge_high_paths: list[str] = field(default_factory=list)
    merge_high_labels: list[str] = field(default_factory=list)
    merge_account: str = ""
    eval_min_n: int = 20
    fixup_window_days: int = 7
    fixup_ignore: list[str] = field(default_factory=list)
    module_prefixes: list[str] = field(default_factory=list)
    jev_mode: str = "off"
    jev_api_key_env: str = "OPENROUTER_API_KEY"
    jev_model: str = "typesafe/jev-1.13"
    jev_timeout_seconds: int = 10
    jev_gate_low: float = GATE_LOW
    jev_gate_high: float = GATE_HIGH
    jev_bands: dict[str, dict[str, dict[str, float]]] = field(
        default_factory=lambda: {
            point: {prob: dict(edges) for prob, edges in probs.items()}
            for point, probs in DEFAULT_BANDS.items()
        }
    )
    test_integrity_guard: bool = False
    test_integrity_patterns: list[str] = field(
        default_factory=lambda: ["pytest.mark.skip", "pytest.mark.xfail"]
    )
    implement_isolation: str = "worktree"
    review_depth: str = "basic"
    review_attack_timeout: int = 1200
    mutation_mode: str = ""
    mutation_test_cmd: str = ""
    mutation_targeted_cmd: str = ""
    mutation_max_mutants: int = 20
    mutation_timeout: int = 120
    mutation_threshold: int = 0
    mutation_memory_limit: int = 4096
    mutation_workers: int = 1
    # Names of `autoloop upgrade` steps that never run in this repo.
    upgrade_skip: list[str] = field(default_factory=list)
    project_dir: str = ""
    default_branch: str = ""
    # Cache for default_branch_name(); filled on first detection so git runs once per config.
    _detected_default_branch: str = field(default="", init=False, repr=False, compare=False)
    _default_branch_commit: str = field(default="", init=False, repr=False, compare=False)

    @property
    def has_merge_rules(self) -> bool:
        """True if autoloop says which pull requests could be merged without the owner."""
        return bool(self.merge_low_paths or self.merge_high_paths or self.merge_high_labels)

    def jev_band(self, point: str, prob: str) -> tuple[float, float]:
        """Resolve the (low, high) Jev band for one probability, falling back to gate_low/high."""
        return band_for(point, prob, self.jev_bands, self.jev_gate_low, self.jev_gate_high)


def _parse_jev_bands(raw: object) -> dict[str, dict[str, dict[str, float]]]:
    """Validate a [jev.bands] table. Unknown point, probability, or edge keys raise ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("jev.bands must be a table")
    bands: dict[str, dict[str, dict[str, float]]] = {}
    for point, probs in raw.items():
        if point not in JEV_POINTS:
            raise ValueError(
                f"Unknown point 'jev.bands.{point}'; expected one of: {', '.join(JEV_POINTS)}"
            )
        if not isinstance(probs, dict):
            raise ValueError(f"jev.bands.{point} must be a table")
        bands[point] = {}
        for prob, edges in probs.items():
            if prob not in JEV_POINTS[point]:
                raise ValueError(
                    f"Unknown probability 'jev.bands.{point}.{prob}'; "
                    f"expected one of: {', '.join(JEV_POINTS[point])}"
                )
            if not isinstance(edges, dict):
                raise ValueError(f"jev.bands.{point}.{prob} must be a table")
            unknown = sorted(set(edges) - {"low", "high"})
            if unknown:
                raise ValueError(
                    f"Unknown key(s) in jev.bands.{point}.{prob}: {', '.join(unknown)}; "
                    "expected 'low' and/or 'high'"
                )
            bands[point][prob] = {edge: float(value) for edge, value in edges.items()}
    return bands


def parse_upgrade_skip(data: dict) -> list[str]:
    """Return `[upgrade] skip` from the parsed autoloop.toml *data*, or [] if it isn't set.

    The step names themselves are checked by `autoloop upgrade`, which knows the steps.
    """
    section = data.get("upgrade", {})
    if not isinstance(section, dict):
        raise ValueError("upgrade must be a table")
    skip = section.get("skip", [])
    if not isinstance(skip, list) or not all(isinstance(name, str) for name in skip):
        raise ValueError("upgrade.skip must be a list of step names (strings)")
    return skip


def read_merge_rules(data: dict, config: AutoLoopConfig) -> None:
    """Set what decides whether a pull request needs a person, from the parsed autoloop.toml."""
    if "protected_paths" in data:
        config.protected_paths = list(data["protected_paths"])

    # A bare string would become a list of letters and silently block nothing.
    def is_list(value: object) -> bool:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)

    if "auto_merge_block_labels" in data:
        if not is_list(data["auto_merge_block_labels"]):
            raise ValueError("auto_merge_block_labels must be a list of label names")
        config.auto_merge_block_labels = data["auto_merge_block_labels"]

    merge = data.get("merge", {})
    if not isinstance(merge, dict):
        raise ValueError("merge must be a table")
    lists = ("low_paths", "high_paths", "high_labels")
    if unexpected := sorted(set(merge) - {*lists, "account"}):
        print(f"Warning: unexpected key(s) in [merge]: {', '.join(unexpected)}", file=sys.stderr)
    for key in lists:
        if key in merge:
            if not is_list(merge[key]):
                raise ValueError(f"merge.{key} must be a list of strings")
            setattr(config, f"merge_{key}", merge[key])
    config.merge_account = str(merge.get("account", ""))


_ENV_MAP: dict[str, tuple[str, type]] = {
    "AUTOLOOP_TRIAGE_MODEL": ("triage_model", str),
    "AUTOLOOP_IMPL_MODEL": ("impl_model", str),
    "AUTOLOOP_TIMEOUT": ("impl_timeout", int),
    "AUTOLOOP_TRIAGE_TIMEOUT": ("triage_timeout", int),
    "AUTOLOOP_TEST_TIMEOUT": ("test_timeout", int),
    "AUTOLOOP_REVIEWER": ("pr_reviewer", str),
    "AUTOLOOP_MAX_RETRIES": ("max_retries", int),
    "AUTOLOOP_MAX_STORY_POINTS": ("max_story_points", int),
    "AUTOLOOP_REPO": ("repo", str),
}


class ConfigNotFoundError(FileNotFoundError):
    """There is no autoloop.toml. The message tells the user what to do."""


class RepoConfigError(ValueError):
    """`repo` is missing or isn't owner/name. The message tells the user what to do."""


# In the output of a command that ended with a SystemicError, this comes before the reason.
RUN_STOPPED = "Run stopped: "


class SystemicError(Exception):
    """The whole run has to stop, for example because Claude or GitHub can't be reached.

    It isn't about one issue, so no other issue is tried. The message is the reason. The command
    ends with it and exit code 1.
    """


def repo_problem(repo: object, forge: str = "github") -> str:
    """Return what is wrong with *repo* as the config's `repo`, or "" if it is owner/name.

    On GitLab, a project can be in groups within groups: group/subgroup/name.
    """
    if repo is None or repo == "":
        problem = 'repo is not set in autoloop.toml. Add repo = "owner/name"'
        return f"{problem}." if forge == "gitlab" else f"{problem}, or run autoloop setup."
    pattern = r"[\w.-]+(/[\w.-]+)+" if forge == "gitlab" else r"[\w.-]+/[\w.-]+"
    if not isinstance(repo, str) or not re.fullmatch(pattern, repo, re.ASCII):
        return f'repo must be "owner/name", but autoloop.toml or AUTOLOOP_REPO sets it to {repo!r}.'
    return ""


@contextmanager
def exit_on_config_error() -> Iterator[None]:
    """End the command with exit code 1 and only the message if there is no usable config.

    The same goes for a SystemicError.
    """
    try:
        yield
    except (ConfigNotFoundError, RepoConfigError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    except SystemicError as exc:
        sys.stdout.flush()  # so that the reason comes last in a log with both
        print(f"{RUN_STOPPED}{exc}", file=sys.stderr)
        sys.exit(1)


def load_config(path: Path | None = None, *, require_repo: bool = True) -> AutoLoopConfig:
    """Load config with precedence: env vars > TOML file > dataclass defaults.

    Raises ConfigNotFoundError when the resolved config path does not exist, and RepoConfigError
    when `repo` isn't owner/name. With require_repo=False, `repo` isn't checked.
    """
    config_path = path or Path.cwd() / "autoloop.toml"
    if not config_path.exists():
        raise ConfigNotFoundError(
            f"There is no {config_path}. Run autoloop from the folder that has it, or run"
            " `autoloop setup` to add autoloop to this repo."
        )
    config = AutoLoopConfig()
    config.project_dir = str(config_path.parent.resolve())

    with open(config_path, "rb") as f:
        data = tomllib.load(f)

    for key in (
        "repo",
        "triage_model",
        "impl_model",
        "review_model",
        "pr_reviewer",
        "verify_cmd",
        "lint_command",
        "timer_prefix",
        "test_pattern",
        "jev_api_key_env",
        "default_branch",
        "forge",
    ):
        if key in data:
            setattr(config, key, data[key])

    for key in (
        "impl_timeout",
        "triage_timeout",
        "test_timeout",
        "max_retries",
        "max_story_points",
        "tree_truncation",
        "diff_truncation",
        "error_truncation",
        "spec_truncation",
        "comment_truncation",
        "context_truncation",
        "max_pr_review_rounds",
        "max_decomposition_depth",
        "eval_min_n",
    ):
        if key in data:
            setattr(config, key, int(data[key]))

    if config.forge not in ("github", "gitlab"):
        raise ValueError(f"forge must be 'github' or 'gitlab', got '{config.forge}'")

    if config.max_pr_review_rounds < 1:
        raise ValueError(
            f"max_pr_review_rounds must be at least 1, got {config.max_pr_review_rounds}"
        )

    for key in (
        "auto_merge_edit_rate_threshold",
        "auto_merge_success_threshold",
    ):
        if key in data:
            setattr(config, key, float(data[key]))

    if "auto_merge_volume_floor" in data:
        config.auto_merge_volume_floor = int(data["auto_merge_volume_floor"])

    if "auto_merge" in data:
        config.auto_merge = bool(data["auto_merge"])

    read_merge_rules(data, config)

    if "auto_merge_promotion_level" in data:
        level = str(data["auto_merge_promotion_level"])
        if level not in ("repo", "module"):
            raise ValueError(
                f"auto_merge_promotion_level must be 'repo' or 'module', got '{level}'"
            )
        config.auto_merge_promotion_level = level

    jev = data.get("jev", {})
    _jev_known_keys = {
        "mode",
        "api_key_env",
        "model",
        "timeout_seconds",
        "gate_low",
        "gate_high",
        "bands",
    }
    _jev_unexpected = sorted(set(jev) - _jev_known_keys)
    if _jev_unexpected:
        print(
            f"Warning: unexpected key(s) in [jev]: {', '.join(_jev_unexpected)}",
            file=sys.stderr,
        )
    if "mode" in jev:
        mode = str(jev["mode"])
        if mode not in ("off", "shadow", "gate"):
            raise ValueError(f"jev.mode must be 'off', 'shadow', or 'gate', got '{mode}'")
        config.jev_mode = mode
    if "api_key_env" in jev:
        config.jev_api_key_env = str(jev["api_key_env"])
    if "model" in jev:
        config.jev_model = str(jev["model"])
    if "timeout_seconds" in jev:
        config.jev_timeout_seconds = int(jev["timeout_seconds"])
    if "gate_low" in jev:
        config.jev_gate_low = float(jev["gate_low"])
    if "gate_high" in jev:
        config.jev_gate_high = float(jev["gate_high"])
    if "bands" in jev:
        # A probability table in TOML replaces that probability's default override,
        # so an empty table resets it to gate_low/gate_high.
        for point, probs in _parse_jev_bands(jev["bands"]).items():
            config.jev_bands.setdefault(point, {}).update(probs)
    if "context_paths" in data:
        config.context_paths = list(data["context_paths"])

    if "tree_paths" in data:
        config.tree_paths = list(data["tree_paths"])

    if "test_gate_skip_types" in data:
        config.test_gate_skip_types = list(data["test_gate_skip_types"])

    if "test_integrity_guard" in data:
        config.test_integrity_guard = bool(data["test_integrity_guard"])

    if "test_integrity_patterns" in data:
        config.test_integrity_patterns = list(data["test_integrity_patterns"])

    implement = data.get("implement", {})
    if "isolation" in implement:
        isolation = str(implement["isolation"])
        if isolation not in ("off", "worktree"):
            raise ValueError(f"implement.isolation must be 'off' or 'worktree', got '{isolation}'")
        config.implement_isolation = isolation

    review = data.get("review", {})
    if "depth" in review:
        depth = str(review["depth"])
        if depth not in REVIEW_DEPTHS:
            raise ValueError(f"review.depth must be 'basic' or 'attack', got '{depth}'")
        config.review_depth = depth
    if "attack_timeout" in review:
        config.review_attack_timeout = int(review["attack_timeout"])

    mutation = data.get("mutation", {})
    if "mode" in mutation:
        mutation_mode = str(mutation["mode"])
        if mutation_mode not in ("", "changed-lines"):
            raise ValueError(
                f"mutation.mode must be empty or 'changed-lines', got '{mutation_mode}'"
            )
        config.mutation_mode = mutation_mode
    if "test_cmd" in mutation:
        config.mutation_test_cmd = str(mutation["test_cmd"])
    if "targeted_cmd" in mutation:
        targeted_cmd = str(mutation["targeted_cmd"])
        if targeted_cmd and "{files}" not in targeted_cmd:
            raise ValueError(
                "mutation.targeted_cmd must contain {files}, the place for the changed test "
                f"files, got '{targeted_cmd}'"
            )
        config.mutation_targeted_cmd = targeted_cmd
    if "max_mutants" in mutation:
        config.mutation_max_mutants = int(mutation["max_mutants"])
    if "timeout" in mutation:
        config.mutation_timeout = int(mutation["timeout"])
    if "threshold" in mutation:
        config.mutation_threshold = int(mutation["threshold"])
    if "memory_limit" in mutation:
        config.mutation_memory_limit = int(mutation["memory_limit"])
    if config.mutation_memory_limit < 0:
        raise ValueError(
            "mutation.memory_limit must be 0 (off) or a positive number of MB, "
            f"got {config.mutation_memory_limit}"
        )
    if "workers" in mutation:
        workers = mutation["workers"]
        # Not coerced with int(), which accepts "4", 2.5 and true. A bool is also an int.
        if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
            raise ValueError(f"mutation.workers must be an integer of 1 or more, got {workers!r}")
        if workers > 1 and config.mutation_memory_limit == 0:
            raise ValueError(
                f"mutation.workers = {workers} needs a memory limit: more than one worker "
                "requires mutation.memory_limit above 0"
            )
        config.mutation_workers = workers

    config.upgrade_skip = parse_upgrade_skip(data)

    eval_section = data.get("eval", {})
    if "fixup_window_days" in eval_section:
        config.fixup_window_days = int(eval_section["fixup_window_days"])
    if "fixup_ignore" in eval_section:
        config.fixup_ignore = list(eval_section["fixup_ignore"])
    if "module_prefixes" in eval_section:
        config.module_prefixes = list(eval_section["module_prefixes"])

    if "triage_labels" in data:
        config.triage_labels = list(data["triage_labels"])

    if not config.review_model:
        config.review_model = config.impl_model

    for env_var, (attr, coerce) in _ENV_MAP.items():
        if value := os.environ.get(env_var):
            setattr(config, attr, coerce(value))

    if jev_mode_env := os.environ.get("JEV_MODE"):
        if jev_mode_env not in ("off", "shadow", "gate"):
            raise ValueError(f"jev.mode must be 'off', 'shadow', or 'gate', got '{jev_mode_env}'")
        config.jev_mode = jev_mode_env

    if not config.review_model:
        config.review_model = config.impl_model

    if require_repo and (problem := repo_problem(config.repo, config.forge)):
        raise RepoConfigError(problem)

    return config


FALLBACK_DEFAULT_BRANCH = "main"


def _detect_default_branch(repo_dir: Path) -> str:
    """Read origin/HEAD in *repo_dir*; return "" when git fails or it is unset."""
    try:
        result = subprocess.run(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            capture_output=True,
            text=True,
            cwd=repo_dir,
        )
    except FileNotFoundError:
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip().removeprefix("origin/")


def default_branch_name(cfg: AutoLoopConfig) -> str:
    """Return the repo's default branch: cfg.default_branch, else origin/HEAD, else "main".

    Detection runs at most once per config; the result is cached on *cfg*.
    """
    if cfg.default_branch:
        return cfg.default_branch
    if not cfg._detected_default_branch:
        repo_dir = Path(cfg.project_dir) if cfg.project_dir else Path.cwd()
        cfg._detected_default_branch = _detect_default_branch(repo_dir) or FALLBACK_DEFAULT_BRANCH
    return cfg._detected_default_branch


def default_branch_ref(cfg: AutoLoopConfig) -> str:
    """Return the remote-tracking ref of the default branch, e.g. ``origin/main``.

    Another build, or an editor, can fetch at any time and move it. So steps that need the same
    commit, and also one git command that reads the ref twice, such as ``git checkout -B``, take
    the commit ID from `pin_default_branch`.
    """
    return getattr(cfg, "_default_branch_commit", "") or f"origin/{default_branch_name(cfg)}"


def pin_default_branch(cfg: AutoLoopConfig, repo_dir: Path | None) -> AutoLoopConfig:
    """Return a copy of *cfg* for which `default_branch_ref` is the commit ID that the ref has now.

    If git can't find the commit, it is *cfg* itself, and the next command fails with the reason.
    """
    result = subprocess.run(
        ["git", "rev-parse", "--verify", f"{default_branch_ref(cfg)}^{{commit}}"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    if result.returncode != 0 or not (commit := result.stdout.strip()):
        return cfg
    pinned = copy.copy(cfg)
    pinned._default_branch_commit = commit
    return pinned


def touches_protected_path(files: list[str], protected: list[str]) -> bool:
    """Return True if any file path starts with a protected prefix."""
    return any(f.startswith(p) for f in files for p in protected)


def verify_implementation(config: AutoLoopConfig) -> int:
    """Run the shell command in *config.verify_cmd* and return its exit code."""
    result = subprocess.run(
        config.verify_cmd,
        shell=True,
        capture_output=True,
    )
    return result.returncode
