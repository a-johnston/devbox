"""The small container-engine interface App uses, and the CLI plumbing its backends share."""

from __future__ import annotations

import contextlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from devbox.config import ASSETS
from devbox.errors import DevboxError

MANAGED = "dev.devbox.managed"
IMAGE_STORE = "dev.devbox.image.store"
IMAGE_SCHEMA = "dev.devbox.image.schema"
IMAGE_KIND = "dev.devbox.image.kind"
IMAGE_BASE = "dev.devbox.image.base"
PLATFORMS = {
    "arm64": "linux/arm64",
    "aarch64": "linux/arm64",
    "x86_64": "linux/amd64",
    "amd64": "linux/amd64",
}


def host_platform() -> str:
    """Images build natively; there is no cross-architecture emulation."""
    machine = platform.machine()
    if machine.lower() not in PLATFORMS:
        raise DevboxError(f"Unsupported host architecture: {machine!r}")
    return PLATFORMS[machine.lower()]


def mount(source: Path | str, target: str) -> tuple[str, str]:
    if any(c in str(source) + target for c in ",\n\r"):
        raise DevboxError("Mount paths cannot contain commas or newlines")
    return "--mount", f"type=bind,source={source},target={target}"


# Runs in the guest before an interactive command: keep TERM only if it has terminfo there.
TERMINAL = 'infocmp "$TERM" >/dev/null 2>&1 || export TERM=xterm-256color; exec "$@"'


@dataclass(frozen=True)
class Container:
    id: str
    state: str
    project: str
    harness: str
    created: str


def image_identity(reference: str) -> str:
    """Match local build tags across the engines' default-registry qualification."""
    return reference.removeprefix("docker.io/library/").removeprefix("localhost/").removeprefix("sha256:")


def image_strings(values: object) -> tuple[str, ...]:
    """Inventory must fail closed, never silently drop an unrecognizable reference."""
    if not isinstance(values, list) or any(not isinstance(value, str) or not value or value.startswith("-") for value in values):
        raise ValueError("Expected image references")
    return tuple(values)


def image_labels(config: object) -> dict[str, str]:
    # OCI config and Labels are optional; other unexpected types are not absence.
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise ValueError("Expected OCI image config")
    labels = config.get("Labels")
    if labels is None:
        return {}
    if not isinstance(labels, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in labels.items()
    ):
        raise ValueError("Expected image labels")
    return labels


def image_size(value: object) -> int | None:
    """Optional size metadata must not turn an unknown estimate into zero bytes."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


@dataclass(frozen=True)
class Image:
    reference: str
    id: str
    labels: dict[str, str]
    aliases: tuple[str, ...] = ()
    # Full image bytes, not exclusive disk usage: layers may be shared or cached.
    # App.unused_images reports it minus the base image, which removal does not free.
    size: int | None = None

    @property
    def identities(self) -> set[str]:
        return {image_identity(value) for value in (self.reference, self.id, *self.aliases)}


@dataclass(frozen=True)
class RunSpec:
    name: str
    image: str
    cpus: int
    memory: str
    labels: dict[str, str]
    # (host source, guest target), in mount order.
    binds: tuple[tuple[str, str], ...]
    env: dict[str, str]
    allow_root: bool = False


class Engine(ABC):
    name: str
    executable: str
    install_hint: str
    # Backends must explicitly support instance-local sudo and document its isolation.
    supports_root = False
    # Host command that runs a TTY session's CLI, for backends that leave the host terminal unfit.
    attach_wrapper: tuple[str, ...] = ()

    def run_options(self, spec: RunSpec) -> tuple[str, ...]:
        """Backend-specific run flags, including the instance's privilege policy."""
        return ()

    def require_root_support(self) -> None:
        if not self.supports_root:
            raise DevboxError(f"--allow-root is not supported by the {self.name} backend")

    def enable_root(self, id: str) -> None:
        """Grant agent passwordless sudo in this instance, never in its reusable image."""
        self.require_root_support()
        self.call(
            "exec",
            "--user",
            "root",
            "--interactive",
            id,
            "sh",
            "-s",
            "--",
            "/etc/sudoers.d",
            input=(ASSETS / "runtime/allow-root.sh").read_text(),
        )
        # Do not announce a usable root-enabled instance if runtime restrictions
        # (e.g. no-new-privileges) prevent the agent from actually using sudo.
        self.exec(id, "sudo", "-n", "--", "true")

    def call(
        self,
        *args: str,
        capture: bool = True,
        check: bool = True,
        env: dict[str, str] | None = None,
        input: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                [self.executable, *args],
                input=input,
                text=True,
                capture_output=capture,
                check=False,
                env={**os.environ, **env} if env else None,
            )
        except FileNotFoundError as exc:
            raise DevboxError(self.install_hint) from exc
        if check and result.returncode:
            detail = (result.stderr or "").strip() if capture else "See output above."
            raise DevboxError(f"{self.executable} {args[0]} failed: {detail}")
        return result

    @abstractmethod
    def require_running(self) -> None: ...

    @abstractmethod
    def host_address(self) -> str:
        """The address guests use to reach a listener on the host, which is also the host address
        to bind it to. Any other container on the same network can reach it too."""

    @abstractmethod
    def image_exists(self, reference: str) -> bool: ...

    @abstractmethod
    def building(self) -> AbstractContextManager[None]:
        """Wraps a sequence of builds, for engines that need a builder service."""

    @abstractmethod
    def build(
        self,
        tag: str,
        file: Path,
        context: Path,
        args: dict[str, str],
        *,
        platform: str,
        cpus: int,
        labels: dict[str, str],
    ) -> None: ...

    @abstractmethod
    def images(self) -> list[Image]:
        """Images, including dangling ones, with OCI config ownership labels."""

    @abstractmethod
    def container_images(self) -> set[str]:
        """Image references and immutable IDs used by ALL running or stopped containers."""

    @abstractmethod
    def remove_image(self, reference: str) -> None:
        """Delete one explicit reference without force or global pruning."""

    @abstractmethod
    def container_ids(self) -> set[str]:
        """All containers, including stopped and differently labelled ones, protect saved state."""

    @abstractmethod
    def containers(self) -> list[Container]:
        """Only containers carrying our ownership label."""

    @abstractmethod
    def remove(self, id: str) -> None:
        """Delete a container, even if it never started."""

    def run(self, spec: RunSpec) -> None:
        if spec.allow_root:
            self.require_root_support()
        flags = [
            *(flag for key, value in spec.labels.items() for flag in ("--label", f"{key}={value}")),
            *(flag for source, target in spec.binds for flag in mount(source, target)),
            *(flag for key, value in spec.env.items() for flag in ("--env", f"{key}={value}")),
        ]
        self.call(
            "run",
            "--detach",
            "--init",
            "--name",
            spec.name,
            *self.run_options(spec),
            "--cpus",
            str(spec.cpus),
            "--memory",
            spec.memory,
            *flags,
            spec.image,
        )

    def exec(
        self,
        id: str,
        *args: str,
        check: bool = True,
        env: dict[str, str] | None = None,
        input: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Named variables are inherited from this process, keeping values out of arguments."""
        flags = [flag for name in env or {} for flag in ("--env", name)]
        if input is not None:
            flags.append("--interactive")
        return self.call("exec", "--user", "agent", *flags, id, *args, check=check, env=env, input=input)

    def pipe(
        self,
        id: str,
        *args: str,
        send: Callable[[IO[bytes]], None] | None = None,
        receive: Callable[[IO[bytes]], None] | None = None,
    ) -> None:
        """Stream bytes into (send) or out of (receive) a guest command, without buffering
        them in memory. Callbacks raise DevboxError to abandon the command."""
        flags = ["--interactive"] if send else []
        command = [self.executable, "exec", "--user", "agent", *flags, id, *args]
        with tempfile.TemporaryFile() as errors:
            try:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE if send else subprocess.DEVNULL,
                    stdout=subprocess.PIPE if receive else subprocess.DEVNULL,
                    stderr=errors,
                )
            except FileNotFoundError as exc:
                raise DevboxError(self.install_hint) from exc

            def detail() -> str:
                errors.seek(0)
                text = errors.read().decode(errors="replace").strip()
                return text or f"{self.executable} exec exited with status {process.returncode}"

            with process:
                try:
                    if send and process.stdin:
                        with contextlib.suppress(BrokenPipeError), process.stdin:
                            # The guest may exit early; its status explains why.
                            send(process.stdin)
                    if receive and process.stdout:
                        receive(process.stdout)
                except (DevboxError, KeyboardInterrupt):
                    process.kill()
                    raise
                except Exception as exc:
                    # Usually a truncated stream, after the guest command failed.
                    if process.stdout:
                        process.stdout.close()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    if process.returncode:
                        raise DevboxError(f"{detail()} ({exc})") from exc
                    raise
            if process.returncode:
                raise DevboxError(detail())

    def connect(self, id: str, *args: str, cwd: str | None = None) -> None:
        """Replace the wrapper; detaching the tmux client returns to the host shell."""
        self.exec_attached(id, *args, cwd=cwd, tty=True)

    def exec_attached(
        self,
        id: str,
        *args: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        tty: bool = False,
    ) -> None:
        """Replace this process with a guest command on its stdio, so its exit status is ours.

        Without a TTY the streams stay byte-clean for protocols such as ACP. Named variables
        are inherited from this process, keeping values out of arguments."""
        executable = shutil.which(self.executable)
        if executable is None:
            raise DevboxError(self.install_hint)
        # Do not leak the outer tmux socket/name into the inner client.
        environment = dict(os.environ)
        environment.pop("TMUX", None)
        flags = []
        if tty:
            # Describe the host terminal, unless the guest lacks its terminfo (e.g. xterm-ghostty).
            flags += ["--env", "TERM"] if environment.get("TERM") else []
            args = ("sh", "-c", TERMINAL, "sh", *args)
        for name, value in (env or {}).items():
            flags += ["--env", name]
            environment[name] = value
        flags += ["--workdir", cwd] if cwd else []
        mode = "-it" if tty else "--interactive"
        argv = [*(self.attach_wrapper if tty else ()), executable, "exec", mode, "--user", "agent", *flags, id, *args]
        os.execvpe(argv[0], argv, environment)


def backend_name() -> str:
    """The host OS determines the backend and its saved-state namespace."""
    defaults = {"darwin": "apple", "linux": "podman"}
    if sys.platform not in defaults:
        raise DevboxError(f"No container engine for {sys.platform}")
    return defaults[os.getenv("DEVBOX_CONTAINER_BACKEND", sys.platform)]


def select_engine() -> Engine:
    from devbox.engine.apple import AppleEngine
    from devbox.engine.podman import PodmanEngine

    engines: dict[str, type[Engine]] = {"apple": AppleEngine, "podman": PodmanEngine}
    return engines[backend_name()]()
