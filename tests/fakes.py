"""Application-level fakes: record requests, never translate backend CLI arguments or run Git."""

import subprocess
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from devbox.engine import Container, Engine, Image, RunSpec, backend_name
from devbox.errors import DevboxError
from devbox.repository import Delivery, Fetched, Landed, Repository, Started

BASE = "0123456789abcdef" * 2 + "01234567"
STARTED = Started("main", BASE, dirty=False)


class FakeGit:
    """In-memory host Git for App: opens FakeRepository views that share this state, record
    what App asks for (with the repository's path) and answer with the configured results.
    Instances start from an empty stand-in clone. Use Git itself to test Git behavior."""

    def __init__(self, started: Started = STARTED, identity: dict[str, str] | None = None) -> None:
        self.started = started
        self.author = identity or {}
        self.fetched: list[Fetched] = []
        # What land returns, or raises.
        self.landed: Landed | DevboxError = Landed("main", "fetched", "rebased")
        self.land_options: list[dict[str, object]] = []
        self.delivery = Delivery("", {})
        self.calls: list[tuple[object, ...]] = []

    def __call__(self, path: Path) -> "FakeRepository":
        return FakeRepository(path, self)


class FakeRepository(Repository):
    def __init__(self, path: Path, state: FakeGit) -> None:
        super().__init__(path)
        self.state = state

    def start(self, target: Path) -> Started:
        (target / ".git").mkdir(parents=True)
        return self.state.started

    def fork(self, source: Path, target: Path) -> str:
        (target / ".git").mkdir(parents=True)
        return "copied"

    def identity(self) -> dict[str, str]:
        return self.state.author

    def copy(self, clone: Path, namespace: str) -> None:
        self.state.calls.append(("copy", self.path, clone, namespace))

    def fetch(self, clone: Path, namespace: str, watched: Sequence[str], *, branch_prefix: str) -> list[Fetched]:
        self.state.calls.append(("fetch", self.path, clone, namespace, list(watched), branch_prefix))
        return list(self.state.fetched)

    def show_diff(self, ref: str, *options: str) -> None:
        self.state.calls.append(("show_diff", self.path, ref, *options))

    def land(
        self, fetched: Fetched, *, onto: str | None = None, abort_on_conflict: bool = False, expect: str | None = None
    ) -> Landed:
        self.state.calls.append(("land", self.path, fetched))
        self.state.land_options.append({"onto": onto, "abort_on_conflict": abort_on_conflict, "expect": expect})
        if isinstance(self.state.landed, DevboxError):
            raise self.state.landed
        return self.state.landed

    def bundle(self, branches: Sequence[str], base: str, *, namespace: str = "refs/heads/") -> Delivery:
        self.state.calls.append(("bundle", self.path, list(branches), base, namespace))
        return self.state.delivery


@dataclass(frozen=True)
class BuildRequest:
    tag: str
    file: Path
    context: Path
    args: dict[str, str]
    platform: str
    cpus: int
    labels: dict[str, str]


@dataclass(frozen=True)
class ExecRequest:
    id: str
    args: tuple[str, ...]
    check: bool
    env: dict[str, str] | None
    input: str | None = None


@dataclass(frozen=True)
class AttachedRequest:
    id: str
    args: tuple[str, ...]
    cwd: str | None
    env: dict[str, str] | None
    tty: bool


class FakeEngine(Engine):
    name = backend_name()

    def __init__(self) -> None:
        self.builds: list[BuildRequest] = []
        self.runs: list[RunSpec] = []
        self.execs: list[ExecRequest] = []
        self.connections: list[tuple[str, tuple[str, ...], str | None]] = []
        self.attached: list[AttachedRequest] = []
        self.removed: list[str] = []
        self.root_enabled: list[str] = []
        self.rows: list[Container] = []
        self.built_images: set[str] = set()
        self.image_checks: list[str] = []
        self.build_scopes = 0
        self.building_active = False
        # What every exec prints, as a guest script would.
        self.stdout = ""
        # Per-call output instead, consumed in order.
        self.replies: list[str] = []
        # What host_address returns, or raises.
        self.address: str | DevboxError = "192.168.64.1"

    def call(self, *args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("Application tests must not invoke backend CLI plumbing")

    def require_running(self) -> None:
        pass

    def host_address(self) -> str:
        if isinstance(self.address, DevboxError):
            raise self.address
        return self.address

    def image_exists(self, reference: str) -> bool:
        self.image_checks.append(reference)
        return reference in self.built_images

    @contextmanager
    def building(self) -> Generator[None]:
        self.build_scopes += 1
        self.building_active = True
        try:
            yield
        finally:
            self.building_active = False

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
    ) -> None:
        assert self.building_active
        self.builds.append(BuildRequest(tag, file, context, args, platform, cpus, labels))
        self.built_images.add(tag)

    def images(self) -> list[Image]:
        return []

    def container_images(self) -> set[str]:
        return set()

    def remove_image(self, reference: str) -> None:
        raise AssertionError("No image inventory configured")

    def containers(self) -> list[Container]:
        return self.rows

    def container_ids(self) -> set[str]:
        return {row.id for row in self.rows}

    def run(self, spec: RunSpec) -> None:
        self.runs.append(spec)

    def enable_root(self, id: str) -> None:
        self.require_root_support()
        self.root_enabled.append(id)

    def exec(
        self,
        id: str,
        *args: str,
        check: bool = True,
        env: dict[str, str] | None = None,
        input: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.execs.append(ExecRequest(id, args, check, env, input))
        return subprocess.CompletedProcess(args, 0, self.replies.pop(0) if self.replies else self.stdout, "")

    def pipe(self, id: str, *args: str, **kwargs: object) -> None:
        raise AssertionError("No guest configured for streamed exec")

    def connect(self, id: str, *args: str, cwd: str | None = None) -> None:
        self.connections.append((id, args, cwd))

    def exec_attached(
        self,
        id: str,
        *args: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        tty: bool = False,
    ) -> None:
        self.attached.append(AttachedRequest(id, args, cwd, env, tty))

    def remove(self, id: str) -> None:
        self.removed.append(id)
