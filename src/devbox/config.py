"""Validated project manifests and declarative harness profiles."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from devbox.errors import DevboxError

ASSETS = Path(__file__).parent / "assets"
# Instances mount their clone here, not at the host checkout's path.
WORKSPACE = PurePosixPath("/workspace")


def table(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DevboxError(f"{name} must be a table")
    return value


def strings(value: Any, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
        raise DevboxError(f"{name} must be an array of nonempty strings")
    return tuple(value)


def text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise DevboxError(f"{name} must be a nonempty string")
    return value


def environment(value: Any, name: str = "environment") -> dict[str, str]:
    result = table(value, name)
    for key, val in result.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or not isinstance(val, str):
            raise DevboxError(f"{name} entries must be NAME = 'string'")
    return dict(result)


def relative(value: str) -> str:
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts or not p.parts or p.parts[0] == ".git":
        raise DevboxError(f"Expected a safe relative directory, got {value!r}")
    return str(p)


def size(value: Any, name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*[KMG]?", value):
        raise DevboxError(f"{name} must be a size such as '8G'")
    return value


def overlapping(paths: tuple[str, ...]) -> bool:
    pure = [PurePosixPath(path) for path in paths]
    return any(a.is_relative_to(b) for i, a in enumerate(pure) for b in pure[:i] + pure[i + 1 :])


def load_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DevboxError(f"Cannot read {path}: {exc}") from exc


# Where the user's Git configuration lives: chosen by the user, never exported by Git itself.
CONFIG_LOCATIONS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")


def git_environment() -> dict[str, str]:
    # Variables exported by Git hooks (GIT_DIR, ...) must not override --project.
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_") or key in CONFIG_LOCATIONS}


def _git(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(directory), *args],
        capture_output=True,
        text=True,
        check=False,
        env=git_environment(),
    )


def git_output(directory: Path, *args: str) -> str | None:
    result = _git(directory, *args)
    return result.stdout.strip() if result.returncode == 0 else None


def git(directory: Path, *args: str) -> str:
    result = _git(directory, *args)
    if result.returncode:
        raise DevboxError(f"git {args[0]} failed in {directory}: {result.stderr.strip()}")
    return result.stdout


def init(directory: Path) -> dict[Path, bool]:
    """Write template project files at the checkout's top level; never overwrite."""
    directory = directory.expanduser().resolve()
    root = Path(git_output(directory, "rev-parse", "--show-toplevel") or directory).resolve()
    # The example tree mirrors where its files go in a project.
    example = ASSETS / "example"
    created = {}
    for template in sorted(p for p in example.rglob("*") if p.is_file()):
        path = root / template.relative_to(example)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("x") as stream:
                stream.write(template.read_text())
            created[path] = True
        except FileExistsError:
            created[path] = False
    return created


@dataclass(frozen=True)
class Project:
    config: Path | None
    root: Path
    cwd: Path
    # The worktree to clone, or None for an empty instance-owned working directory.
    checkout: Path | None
    containerfile: Path
    context: Path
    env: dict[str, str]
    cpus: int = 4
    memory: str = "8G"
    # Paths that fetch flags when an instance's branches change them, beyond the image inputs.
    watch: tuple[str, ...] = ()
    environment_name: str | None = None

    @property
    def workspace(self) -> PurePosixPath:
        """The clone's guest path (named after the primary checkout), or the scratch workspace."""
        return WORKSPACE / self.root.name if self.checkout else WORKSPACE

    @property
    def workdir(self) -> PurePosixPath:
        """cwd's counterpart in the clone, or the scratch workspace when there is no clone."""
        return self.workspace / self.cwd.relative_to(self.checkout).as_posix() if self.checkout else self.workspace

    @classmethod
    def discover(cls, directory: Path, *, workspace: bool = True, environment_name: str | None = None) -> Project:
        cwd = directory.expanduser().resolve()
        if not cwd.is_dir():
            raise DevboxError(f"Project directory does not exist: {cwd}")
        # Outside a work tree (including bare repositories and .git), launch without a clone.
        # Manifest discovery is independent: non-Git directories may still configure an image.
        found = git_output(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel")
        common, toplevel = found.split("\n") if found else (None, None)
        # Only a normal repository's .git directory identifies a primary checkout.
        # Bare repos and linked worktrees outside that checkout are not workspace mounts.
        primary = Path(common).parent if common and Path(common).name == ".git" else None
        candidates = [p / ".devbox.toml" for p in (cwd, *cwd.parents)]
        if primary:
            candidates.append(primary / ".devbox.toml")
        config = next((p for p in candidates if p.is_file()), None)
        root = primary or (config.parent if config else Path(toplevel) if toplevel else cwd)
        if not cwd.is_relative_to(root):
            raise DevboxError("Worktrees must live inside the primary checkout (e.g. .worktrees/)")
        checkout = Path(toplevel).resolve() if toplevel and workspace else None
        if environment_name is not None:
            if not re.fullmatch(r"[a-z][a-z0-9-]*", environment_name):
                raise DevboxError(f"Invalid environment name: {environment_name!r}")
            base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser()
            config = base / "devbox/environments" / environment_name / ".devbox.toml"
        if config is None:
            return cls(None, root, cwd, checkout, ASSETS / "default/Containerfile", ASSETS / "default", {})
        data = load_toml(config)
        if data.get("version") != 1:
            raise DevboxError(f"{config}: expected version = 1")
        image = table(data.get("image", {}), "image")
        container = table(data.get("container", {}), "container")
        review = table(data.get("review", {}), "review")
        context = (config.parent / text(image.get("context", "."), "image.context")).resolve()
        containerfile = (config.parent / text(image.get("containerfile", "Containerfile"), "image.containerfile")).resolve()
        if not context.is_dir() or not containerfile.is_file():
            raise DevboxError(f"Image context or Containerfile missing in {config}")
        # Builds read these from the host; the guest can edit the manifest that names them.
        real = config.parent.resolve() if environment_name else root.resolve()
        for path in (context, containerfile):
            if not path.is_relative_to(real) or path.is_relative_to(real / ".git"):
                raise DevboxError(f"{path} must be inside {real} and outside .git")
        cpus = container.get("cpus", 4)
        if type(cpus) is not int or cpus < 1:
            raise DevboxError("container.cpus must be a positive integer")
        return cls(
            config,
            root,
            cwd,
            checkout,
            containerfile,
            context,
            environment(data.get("environment", {})),
            cpus,
            size(container.get("memory", "8G"), "container.memory"),
            tuple(relative(v) for v in strings(review.get("watch", []), "review.watch")),
            environment_name,
        )


@dataclass(frozen=True)
class Harness:
    name: str
    directory: Path
    command: tuple[str, ...]
    resume_args: tuple[str, ...]
    state_dir: str
    session_dir: str
    seed_dir: Path
    seed_files: tuple[str, ...]
    env: dict[str, str]
    prepared_dirs: tuple[str, ...] = ()
    session_glob: str = "**/*.jsonl"
    version_command: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    shared_dirs: dict[str, str] = field(default_factory=dict)
    continue_args: tuple[str, ...] = ()
    # An Agent Client Protocol server over stdio, for coordinators driving the harness.
    acp_command: tuple[str, ...] = ()

    @classmethod
    def load(cls, directory: Path) -> Harness:
        data = load_toml(directory / "profile.toml")
        name = text(data.get("name"), "harness.name")
        if not re.fullmatch(r"[a-z][a-z0-9-]*", name):
            raise DevboxError(f"Invalid harness name: {name!r}")
        command = strings(data.get("command"), "command")
        resume = strings(data.get("resume_args", []), "resume_args")
        continuation = strings(data.get("continue_args", []), "continue_args")
        if not command:
            raise DevboxError("Harness needs a command")
        for key, args in (("resume_args", resume), ("continue_args", continuation)):
            if args and not any("{session}" in arg or "{session_id}" in arg for arg in args):
                raise DevboxError(f"Harness needs {{session}} or {{session_id}} in {key}")
        prepared = tuple(relative(v) for v in strings(data.get("prepared_dirs", []), "prepared_dirs"))
        state_dir = relative(text(data.get("state_dir"), "state_dir"))
        session_dir = relative(text(data.get("session_dir"), "session_dir"))
        if overlapping((*prepared, session_dir)):
            raise DevboxError("Prepared directories must not overlap each other or sessions")
        shared = table(data.get("shared_dirs", {}), "shared_dirs")
        if any(not re.fullmatch(r"[a-z][a-z0-9_]*", key) for key in shared):
            raise DevboxError("Shared directory names must be lowercase identifiers")
        shared = {key: relative(text(value, "shared_dirs")) for key, value in shared.items()}
        if overlapping(tuple(shared.values())) or any(
            overlapping((target, reserved))
            for target in shared.values()
            for reserved in (
                state_dir,
                session_dir,
                *prepared,
                ".devbox/environment.md",
                ".devbox/tmux.conf",
                ".devbox/harness.sh",
                ".devbox/resume.jsonl",
            )
        ):
            raise DevboxError("Shared directories must not overlap harness state or each other")
        if not (directory / "Containerfile").is_file():
            raise DevboxError(f"Missing {directory / 'Containerfile'}")
        return cls(
            name,
            directory,
            command,
            resume,
            state_dir,
            session_dir,
            Path(text(data.get("seed_dir"), "seed_dir")).expanduser(),
            tuple(relative(v) for v in strings(data.get("seed_files", []), "seed_files")),
            environment(data.get("environment", {})),
            prepared,
            relative(text(data.get("session_glob", "**/*.jsonl"), "session_glob")),
            strings(data.get("version_command", []), "version_command"),
            tuple(environment({name: "" for name in strings(data.get("secrets", []), "secrets")})),
            shared,
            continuation,
            strings(data.get("acp_command", []), "acp_command"),
        )

    def hook(self, name: str) -> Callable[..., Any] | None:
        """An optional host-side adapter function from the profile's hooks.py."""
        path = self.directory / "hooks.py"
        if not path.is_file():
            return None
        spec = importlib.util.spec_from_file_location(f"devbox_hooks_{self.name}", path)
        if spec is None or spec.loader is None:
            raise DevboxError(f"Cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return getattr(module, name, None)


def configured_secrets(names: Sequence[str]) -> dict[str, str]:
    """Only profile-declared secrets from the user's host-only devbox configuration."""
    if not names:
        return {}
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser()
    path = base / "devbox/config.toml"
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError, UnicodeError):
        # Parser diagnostics can include source text containing credentials.
        raise DevboxError(f"Cannot read {path}: expected a readable TOML configuration") from None
    values = environment(data.get("secrets", {}), f"{path}: secrets")
    return {name: values[name] for name in names if values.get(name)}


def harnesses() -> dict[str, Harness]:
    """Built-in and user profiles."""
    result = {}
    user = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "devbox/harnesses"
    for base in (ASSETS / "harnesses", user):
        if base.is_dir():
            for directory in sorted(base.iterdir()):
                if directory.is_dir() and (directory / "profile.toml").is_file():
                    harness = Harness.load(directory)
                    result[harness.name] = harness
    return result
