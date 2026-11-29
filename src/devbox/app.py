"""Build composition and lifecycle. No project- or Pi-specific dependencies here."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

from tzlocal import get_localzone_name

from devbox import repository, sync, transfer
from devbox.config import ASSETS, Harness, Project, configured_secrets, relative
from devbox.engine.engine import (
    IMAGE_BASE,
    IMAGE_KIND,
    IMAGE_SCHEMA,
    IMAGE_STORE,
    MANAGED,
    Container,
    Engine,
    Image,
    RunSpec,
    host_platform,
    image_identity,
    select_engine,
)
from devbox.errors import DevboxError
from devbox.repository import Git, Repository
from devbox.state import (
    Instance,
    Session,
    Store,
    build_files,
    host_version,
    read_session,
    run_hook,
    seed_config,
    shared_config,
    snapshot_session,
)

PREPARED = PurePosixPath("/opt/devbox/prepared")
PALETTE = (24, 25, 29, 53, 60, 88, 94, 96, 130)
# Named instances use their own color; dark enough for the white status text.
COLORS = {
    "red": 124,
    "orange": 166,
    "yellow": 136,
    "green": 28,
    "teal": 30,
    "blue": 25,
    "purple": 91,
    "pink": 162,
    "brown": 94,
    "gray": 240,
}
# Host settings the guest cannot detect itself; manifests and profiles override them.
INHERITED = ("COLORTERM", "TZ")


def host_timezone() -> str:
    """Use a zone name, not today's UTC offset, so the guest follows DST transitions."""
    try:
        name = get_localzone_name()
    except (OSError, ValueError, ZoneInfoNotFoundError) as exc:
        raise DevboxError("Cannot determine the host timezone; set TZ to an IANA name such as Europe/London") from exc
    if not name:
        raise DevboxError("Cannot determine the host timezone; set TZ to an IANA name such as Europe/London")
    return name


def environment_secrets(names: Sequence[str]) -> dict[str, str]:
    """Declared host secrets, with nonempty environment values overriding devbox config."""
    return {
        **configured_secrets(names),
        **{name: value for name in names if (value := os.environ.get(name))},
    }


def session_args(args: Sequence[str], path: str, id: str) -> list[str]:
    """Fill a profile's {session} (guest path under /home/agent) and {session_id}."""
    return [arg.replace("{session}", f"/home/agent/{path}").replace("{session_id}", id) for arg in args]


def accent(id: str) -> int:
    if (color := COLORS.get(id.removeprefix("devbox-"))) is not None:
        return color
    return PALETTE[int(hashlib.sha256(id.encode()).hexdigest()[:8], 16) % len(PALETTE)]


def tmux_config(id: str, project: str, harness: str) -> str:
    # Do not allow project names to introduce tmux format expressions or commands.
    label = re.sub(r"[^A-Za-z0-9_. /|-]", "_", f" {project} | {harness} | {id} ")
    color = accent(id)
    return (ASSETS / "runtime/tmux.conf").read_text() + (
        f"\nset -g status-style bg=colour{color},fg=colour255\n"
        f"set -g pane-active-border-style fg=colour{color}\n"
        f"set -g status-left '{label}'\n"
    )


def harness_digest(directory: Path) -> str:
    """Content of a profile's build context, as _build copies it (without __pycache__)."""
    digest = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(f"{path.relative_to(directory).as_posix()}\0".encode())
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def containerfile_base(file: Path) -> str:
    """The external image a Containerfile's final stage builds on, or "" if unknown."""
    defaults: dict[str, str] = {}
    stages: dict[str, str] = {}
    base = ""
    try:
        lines = file.read_text().splitlines()
    except OSError:
        return ""
    for line in lines:
        words = line.split()
        if not words:
            continue
        if words[0].upper() == "ARG" and len(words) == 2 and "=" in words[1]:
            name, _, value = words[1].partition("=")
            defaults.setdefault(name, value.strip("\"'"))
        elif words[0].upper() == "FROM":
            args = [word for word in words[1:] if not word.startswith("--")]
            if not args:
                return ""
            base = re.sub(r"\$\{(\w+)\}|\$(\w+)", lambda m: defaults.get(m[1] or m[2], m[0]), args[0])
            base = stages.get(base, base)
            if len(args) == 3 and args[1].upper() == "AS":
                stages[args[2]] = base
    return "" if "$" in base or base == "scratch" else base


@dataclass(frozen=True)
class Landing:
    landed: repository.Landed
    # Per instance of the project: its sync report, or why it was not synced. None when the
    # sync was declined.
    synced: list[tuple[str, list[str]]] | None


class App:
    def __init__(
        self,
        engine: Engine | None = None,
        store: Store | None = None,
        git: Callable[[Path], Repository] = Git,
    ) -> None:
        self.engine = engine or select_engine()
        self.store = store or Store(backend=self.engine.name)
        # Opens the host repository at a path.
        self.git = git
        if self.store.backend != self.engine.name:
            raise DevboxError("The saved-state backend must match the container engine")

    @property
    def image_owner(self) -> dict[str, str]:
        return {
            MANAGED: "1",
            IMAGE_STORE: hashlib.sha256(str(self.store.root).encode()).hexdigest(),
            IMAGE_SCHEMA: "1",
        }

    def _image_key(self, project: Project) -> str:
        source = project.config or project.containerfile
        return hashlib.sha256(f"{self.store.root}:{project.root}:{source}".encode()).hexdigest()[:12]

    def _prepared_image(self, project: Project, harness: Harness | None, files: dict[str, str], args: dict[str, str]) -> str:
        # A separate namespace prevents old, unprepared images from taking the fast path.
        inputs = json.dumps(
            {
                "files": files,
                "runtime": (ASSETS / "runtime/Containerfile").read_text(),
                # The profile's build context (its Containerfile and whatever it COPYs) must not
                # reuse an image built from an older version.
                "harness": harness_digest(harness.directory) if harness else None,
                "args": args,
                "platform": host_platform(),
                "ownership": self.image_owner,
            },
            sort_keys=True,
        )
        variant = hashlib.sha256(inputs.encode()).hexdigest()[:12]
        target = harness.name if harness else "shell"
        return f"devbox-{target}-{self._image_key(project)}-prepared-{variant}:latest"

    def _build_args(self, harness: Harness | None) -> dict[str, str]:
        """Match the host's harness version; Containerfiles default to a pinned one."""
        version = host_version(harness) if harness else None
        return {"HARNESS_VERSION": version} if version else {}

    def build(self, project: Project, harness: Harness | None, *, no_config: bool = False) -> str:
        self.engine.require_running()
        files = build_files(harness, no_config=no_config) if harness else {}
        return self._build(project, harness, files, self._build_args(harness))

    def _build(self, project: Project, harness: Harness | None, files: dict[str, str], args: dict[str, str]) -> str:
        key = self._image_key(project)
        base = f"devbox-project-{key}:latest"
        runtime = f"devbox-runtime-{key}:latest"
        image = self._prepared_image(project, harness, files, args)
        if harness is None:
            runtime = image
        started = time.monotonic()
        print("Preparing environment; subsequent launches reuse the prepared image.", flush=True)
        if harness and harness.version_command:
            version = args.get("HARNESS_VERSION")
            print(
                f"Installing {harness.name} {version} to match the host."
                if version
                else f"No host {harness.name} version found; installing the pinned default.",
                flush=True,
            )
        with (
            self.engine.building(),
            tempfile.TemporaryDirectory(prefix="devbox-build-") as temp,
        ):
            # Only harness assets and hook-selected public declarations enter this context.
            context = Path(temp) / "harness"
            if harness:
                shutil.copytree(harness.directory, context, ignore=shutil.ignore_patterns("__pycache__"))
                for name, content in files.items():
                    (context / name).write_text(content)
            layers = [
                (
                    "project",
                    base,
                    project.containerfile,
                    project.context,
                    {},
                    containerfile_base(project.containerfile),
                ),
                (
                    "runtime",
                    runtime,
                    ASSETS / "runtime/Containerfile",
                    ASSETS / "runtime",
                    {"PROJECT_IMAGE": base},
                    base,
                ),
            ]
            if harness:
                layers.append(
                    (
                        "prepared",
                        image,
                        context / "Containerfile",
                        context,
                        {
                            **args,
                            "RUNTIME_IMAGE": runtime,
                            "PREPARE_REVISION": str(time.time_ns()),
                        },
                        runtime,
                    )
                )
            for kind, tag, file, source, layer_args, parent in layers:
                self.engine.build(
                    tag,
                    file,
                    source,
                    layer_args,
                    platform=host_platform(),
                    cpus=project.cpus,
                    labels={
                        **self.image_owner,
                        IMAGE_KIND: kind,
                        IMAGE_BASE: parent,
                        "dev.devbox.project": str(project.root),
                        "dev.devbox.harness": harness.name if harness and kind == "prepared" else "",
                    },
                )
        print(f"Environment prepared in {time.monotonic() - started:.1f}s", flush=True)
        return image

    def new(
        self,
        project: Project,
        harness: Harness | None,
        *,
        no_config: bool = False,
        session: Session | None = None,
        from_instance: bool = False,
        allow_root: bool = False,
        launch: bool = True,
    ) -> str:
        """from_instance clones the forked session's instance instead of the host checkout.

        allow_root grants passwordless sudo on supporting backends.
        It is an explicit instance policy, never inherited from a forked session.

        launch=False prepares the harness (image, config, credentials) without starting it,
        leaving the instance to a coordinator through acp or exec rather than attach.
        """
        if not launch and (not harness or session):
            raise DevboxError("Only a new harness conversation can be created without launching")
        if allow_root:
            self.engine.require_root_support()
        if (project.checkout and self.store.root.is_relative_to(project.root)) or self.store.root.is_relative_to(project.context):
            raise DevboxError("Keep devbox state outside the shared project directory and image build context")
        if session and (not harness or not harness.resume_args):
            raise DevboxError(f"{harness.name if harness else 'shell'} does not support local session resumption")
        if from_instance and (not session or not project.checkout):
            raise DevboxError("Cloning an instance requires a session and a host checkout")
        inherited = {key: os.environ[key] for key in INHERITED if key in os.environ}
        env = {**inherited, **project.env, **(harness.env if harness else {})}
        if "TZ" not in env:
            env["TZ"] = host_timezone()
        self.engine.require_running()
        files = build_files(harness, no_config=no_config) if harness else {}
        args = self._build_args(harness)
        image = self._prepared_image(project, harness, files, args)
        if self.engine.image_exists(image):
            print("Using prepared image; no build needed.", flush=True)
        else:
            image = self._build(project, harness, files, args)
        # Only the harness process receives these: not the container config or saved state.
        secrets = {} if no_config or not harness else environment_secrets(harness.secrets)
        if secrets:
            print("Forwarding harness credentials: " + ", ".join(secrets), flush=True)
        shared_mounts = []
        for name in harness.shared_dirs if harness else ():
            # Reserved for mounted state, never inherited from a project/profile.
            env.pop(f"DEVBOX_SHARED_{name.upper()}", None)
        if harness and not no_config:
            for name, source in shared_config(harness, project_root=project.root).items():
                target = str(PurePosixPath("/home/agent") / harness.shared_dirs[name])
                shared_mounts.append((str(source), target))
                env[f"DEVBOX_SHARED_{name.upper()}"] = target
                print(f"Sharing {harness.name} {name}: {source}", flush=True)
        id, directory = self.store.create(f"devbox-{color}" for color in random.sample(list(COLORS), len(COLORS)))
        cloned = directory / "repo"
        previous = session.instance if session and from_instance else None
        branch, base, start = None, None, None
        if project.checkout:
            branch, base, start = self._clone(project, cloned, previous)
        else:
            cloned = directory / "workspace"
            cloned.mkdir()
        home = directory / "home"
        if harness:
            (home / harness.session_dir).mkdir(parents=True, exist_ok=True)
            if not no_config:
                imported = seed_config(harness, home)
                if imported:
                    print("Seeded isolated config copy: " + ", ".join(imported), flush=True)
            run_hook(harness, "trust_project", home / harness.state_dir, str(project.workdir))
            for prepared in harness.prepared_dirs:
                # Image-local and copy-on-write per container, never through the host mount.
                link = home / prepared
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(PREPARED / prepared)
        command = list(harness.command) if harness else []
        initial_session = None
        if session and harness:
            session_id = session.id.split("/", 1)[1]
            # Harnesses that resume by ID choose where their snapshot must live.
            target = relative(run_hook(harness, "resume_file", session_id, str(project.workdir)) or ".devbox/resume.jsonl")
            snapshot_session(session.path, home / target, root=self.store.directory(session.instance) / "home")
            initial_session = {"path": target, "id": session_id}
            command.extend(session_args(harness.resume_args, target, session_id))
        (home / ".devbox").mkdir(exist_ok=True)
        if harness:
            shutil.copyfile(ASSETS / "runtime/harness.sh", home / ".devbox/harness.sh")
        architecture = host_platform().removeprefix("linux/").upper()
        (home / ".devbox/environment.md").write_text(
            (ASSETS / "runtime/environment.md")
            .read_text()
            .format(
                id=id,
                architecture=architecture,
                repository=(
                    (ASSETS / "runtime/repository.md").read_text().format(id=id, checkout=project.workspace, start=start)
                    if project.checkout
                    else "There is no cloned repository. The user's working directory is not mounted in this instance. "
                    f"{project.workdir} is an empty, instance-owned working directory. "
                    "Use the inbox and outbox to exchange files. Git fetch, review, land and sync do not apply. "
                    "The working directory is retained until the user cleans up the instance. "
                    "Conversation forks do not copy its contents."
                ),
                root_access=(
                    "Passwordless `sudo` is enabled in this container. You may install software with `sudo apt-get` or use "
                    "`sudo -i` for a root shell. Container runtime restrictions still apply. "
                    "Keep permanent dependencies in the project's Containerfile. "
                    "System changes are lost when this container is removed and are not copied by a fork. "
                    "Do not chown or change permissions on mounted repository, home or shared state directories."
                    if allow_root
                    else "Root access is not enabled. Put system dependencies in the project's Containerfile and ask "
                    "the user to rebuild the environment."
                ),
            )
        )
        target = harness.name if harness else "shell"
        (home / ".devbox/tmux.conf").write_text(tmux_config(id, project.root.name, target))
        metadata = {
            "id": id,
            "project": str(project.cwd),
            "root": str(project.root),
            "checkout": str(project.checkout) if project.checkout else None,
            "workspace": str(project.workspace),
            "workdir": str(project.workdir),
            "branch": branch,
            "base": base,
            "harness": harness.name if harness else None,
            "config": str(project.config) if project.config else None,
            "environment": project.environment_name,
            "session_dir": harness.session_dir if harness else None,
            "session_glob": harness.session_glob if harness else None,
            "image": image,
            "forked_from": session.id if session else None,
            "allow_root": allow_root,
            # Public launch policy only: credentials are reacquired on recovery.
            "launch": {
                "command": list(harness.command),
                "continue_args": list(harness.continue_args),
                "secrets": list(harness.secrets),
                "no_config": no_config,
                "initial_session": initial_session,
                "acp_command": list(harness.acp_command),
                # False: a coordinator owns the harness; attach must not start a second writer.
                "interactive": launch,
            }
            if harness
            else None,
        }
        (directory / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
        spec = RunSpec(
            name=id,
            image=image,
            cpus=project.cpus,
            memory=project.memory,
            labels={
                MANAGED: "1",
                "dev.devbox.project": str(project.root),
                "dev.devbox.harness": target,
            },
            binds=(
                (str(cloned), str(project.workspace)),
                (str(home), "/home/agent"),
                *shared_mounts,
            ),
            env={**env, **(self.git(project.cwd).identity() if project.checkout else {}), "DEVBOX_INSTANCE": id},
            allow_root=allow_root,
        )
        started = time.monotonic()
        try:
            self.engine.run(spec)
            if allow_root:
                print(
                    "Warning: enabling passwordless sudo in this container. Root can modify mounted files "
                    "and access guest credentials, including shared harness state.",
                    file=sys.stderr,
                    flush=True,
                )
                self.engine.enable_root(id)
            if harness and launch:
                self._start_harness(
                    id,
                    str(project.workdir),
                    command,
                    secrets,
                    () if no_config else harness.secrets,
                )
        except (DevboxError, KeyboardInterrupt):
            # Retain state for diagnosis, but do not leak a container.
            self.engine.remove(id)
            raise
        print(
            f"Created {id} · {target} · {project.cwd} ({time.monotonic() - started:.1f}s to start)",
            flush=True,
        )
        return id

    def attach(self, container: Container) -> None:
        if container.state != "running":
            raise DevboxError(f"{container.id} is stopped; start it with the container runtime, then attach")
        if self.store.metadata(container.id).get("harness", "legacy") is None:
            self.shell(container)
            return
        directory = self.store.directory(container.id)
        # Serialize the check/restart, but not the interactive connection. Every
        # host devbox process for this instance uses the same saved-state lock.
        with (directory / "attach.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            metadata = self.store.metadata(container.id)
            launch = metadata.get("launch")
            if launch is not None and not launch.get("interactive", True):
                # Recovery would continue the coordinator's latest transcript beside it.
                raise DevboxError(
                    f"{container.id} was created without launching its harness; use devbox acp, exec or shell, "
                    "or devbox fork to continue one of its conversations interactively"
                )
            if launch is None:
                # Older instances have no saved launch policy. Do not guess one
                # from today's profile, which may have changed since creation.
                if self.engine.exec(container.id, "tmux", "has-session", "-t", "agent", check=False).returncode:
                    raise DevboxError(
                        "Harness exited; this older instance has no saved launch policy. "
                        "Use shell to inspect, or devbox fork to continue saved history."
                    )
            elif not self._harness_alive(container.id):
                self._recover_harness(container.id, metadata)
        print("Detach with Ctrl-a, then d. The harness will keep running.", flush=True)
        self.engine.connect(container.id, "tmux", "-u", "attach-session", "-t", "agent")

    def _start_harness(
        self,
        id: str,
        workdir: str,
        command: Sequence[str],
        secrets: dict[str, str],
        names: Sequence[str],
    ) -> None:
        self.engine.exec(
            id,
            "bash",
            "/home/agent/.devbox/harness.sh",
            "start",
            workdir,
            str(len(names)),
            *names,
            *command,
            env=secrets,
        )

    def _harness_alive(self, id: str) -> bool:
        return self.engine.exec(id, "bash", "/home/agent/.devbox/harness.sh", "alive", check=False).returncode == 0

    def _recover_harness(self, id: str, metadata: dict[str, Any]) -> None:
        launch = metadata["launch"]
        command = list(launch["command"])
        home = self.store.directory(id) / "home"
        sessions = self.store.sessions(instance=id)
        latest = max(sessions, key=lambda s: (s.path.stat().st_mtime_ns, s.id), default=None)
        session = (
            {"path": str(latest.path.relative_to(home)), "id": latest.id.split("/", 1)[1]}
            if latest
            else launch.get("initial_session")
        )
        if session:
            try:
                json.loads(read_session(home / relative(session["path"]), home, header=True))
            except (DevboxError, OSError, ValueError) as exc:
                raise DevboxError("Cannot read the saved conversation; use shell to inspect") from exc
            if not launch["continue_args"]:
                raise DevboxError(
                    f"{metadata['harness']} cannot continue a conversation in place; use devbox fork or shell to inspect"
                )
            command.extend(session_args(launch["continue_args"], session["path"], session["id"]))
        names = () if launch["no_config"] else launch["secrets"]
        secrets = environment_secrets(names)
        detail = f"continuing session {session['id']}" if session else "starting a new conversation"
        print(f"Restarting {metadata['harness']} in {id}; {detail}.", flush=True)
        # A dead pane or a replacement shell may still occupy the session. Only
        # remove it after resolving the continuation and credentials successfully.
        # harness.sh start returns only once the new pane leader is recognizable.
        self.engine.exec(id, "tmux", "kill-session", "-t", "agent", check=False)
        self._start_harness(id, metadata["workdir"], command, secrets, names)

    def shell(self, container: Container) -> None:
        if container.state != "running":
            raise DevboxError(f"{container.id} is stopped")
        metadata = self.store.metadata(container.id)
        self.engine.connect(container.id, "/bin/bash", cwd=metadata.get("workdir", metadata["project"]))

    def exec_command(self, container: Container, command: Sequence[str], *, tty: bool = False) -> None:
        """Run a guest command as the agent user in the working directory. No credentials."""
        if container.state != "running":
            raise DevboxError(f"{container.id} is stopped")
        if not command:
            raise DevboxError("exec needs a command")
        metadata = self.store.metadata(container.id)
        self.engine.exec_attached(container.id, *command, cwd=metadata.get("workdir", metadata["project"]), tty=tty)

    def acp(self, container: Container) -> None:
        """Serve the harness's Agent Client Protocol on stdio, with its saved launch policy."""
        if container.state != "running":
            raise DevboxError(f"{container.id} is stopped")
        metadata = self.store.metadata(container.id)
        launch = metadata.get("launch")
        if launch is None:
            raise DevboxError(f"{container.id} has no harness")
        if "acp_command" not in launch:
            # As with recovery, never adopt today's profile for an instance created before it.
            raise DevboxError(f"{container.id} was created before ACP support; create a new instance")
        if not launch["acp_command"]:
            raise DevboxError(f"{metadata['harness']} has no acp_command")
        names = () if launch["no_config"] else launch["secrets"]
        self.engine.exec_attached(
            container.id,
            *launch["acp_command"],
            cwd=metadata["workdir"],
            env=environment_secrets(names),
        )

    def _clone(self, project: Project, target: Path, previous: str | None) -> tuple[str | None, str, str]:
        """Return the host branch and commit the work started from, and what is checked out."""
        if previous:
            metadata = self.store.metadata(previous)
            start = self.git(project.root).fork(self.store.directory(previous) / "repo", target)
            # Keep the original host starting point for provenance and sync bundles.
            return metadata.get("branch"), metadata["base"], start
        assert project.checkout is not None
        started = self.git(project.checkout).start(target)
        if started.dirty:
            print(f"Uncommitted changes in {project.checkout} are not copied.", flush=True)
        return started.branch, started.base, started.branch or started.base[:12]

    def _repository_metadata(self, id: str) -> dict[str, Any]:
        metadata = self.store.metadata(id)
        if "checkout" in metadata and metadata["checkout"] is None:
            raise DevboxError(f"{id} has no repository clone")
        return metadata

    def fetch(self, id: str) -> list[repository.Fetched]:
        """Fetch instance refs and publish new work as <short-instance>/<branch>."""
        metadata = self._repository_metadata(id)
        clone = self.store.directory(id) / "repo"
        # The host's manifest, not the clone's, decides which changes need attention.
        config = metadata.get("config")
        directory = Path(metadata["root"]) if not config or metadata.get("environment") else Path(config).parent
        project = Project.discover(directory, environment_name=metadata.get("environment"))
        if project.checkout is None:
            raise DevboxError(f"Host checkout for {id} is no longer available")
        # A preset's manifest lives outside the clone; still flag changes to the repo's own manifest.
        manifest = project.config if not project.environment_name else None
        # Repository-relative paths: the same in every worktree of the host repository.
        watched = [
            f":(literal){path.relative_to(project.checkout)}"
            for path in (manifest or project.root / ".devbox.toml", project.containerfile, project.context)
            if path.is_relative_to(project.checkout)
        ] + [f":(glob){pattern}" for pattern in project.watch]
        return self.git(project.root).fetch(clone, f"refs/devbox/{id}/", watched, branch_prefix=id.removeprefix("devbox-"))

    def review(self, id: str, ref: str, *options: str) -> None:
        """Show a fetched branch's changes since its merge base with the current host HEAD."""
        metadata = self._repository_metadata(id)
        self.git(Path(metadata["root"])).show_diff(ref, *options)

    def land(
        self,
        id: str,
        branch: repository.Fetched,
        confirm: Callable[[str, list[Container]], bool] = lambda target, containers: True,
        *,
        onto: str | None = None,
        abort_on_conflict: bool = False,
        expect: str | None = None,
    ) -> Landing:
        """Land a fetched branch in the instance's host repository's primary checkout, then
        sync the landed target to every instance of the project if confirm(target, containers)
        agrees; it is asked only when the project has containers.

        A failed or declined sync never fails the landing. The landing instance's own branch
        also moves to its rebased commits, so its history matches what was landed.

        onto, if given, must be the branch checked out in the host checkout, and expect the
        fetched commit (see repository.landing_target). With
        abort_on_conflict a conflicting rebase is undone instead of left for the user.
        """
        root = self._repository_metadata(id)["root"]
        landed = self.git(Path(root)).land(branch, onto=onto, abort_on_conflict=abort_on_conflict, expect=expect)
        try:
            self.engine.require_running()
            containers = self._project_containers(root)
        except DevboxError as exc:
            return Landing(landed, [(id, [f"not synced: {exc}"])])
        if containers and not confirm(landed.target, containers):
            return Landing(landed, None)
        return Landing(landed, self._sync_landed(id, branch, landed, containers))

    def _project_containers(self, root: str) -> list[Container]:
        found = []
        for container in self.engine.containers():
            try:
                metadata = self.store.metadata(container.id)
                if metadata["root"] == root and metadata.get("checkout", "legacy") is not None:
                    found.append(container)
            except DevboxError:
                continue  # Not one of ours, or its saved state is gone.
        return found

    def _sync_landed(
        self, id: str, fetched: repository.Fetched, landed: repository.Landed, containers: list[Container]
    ) -> list[tuple[str, list[str]]]:
        branch = fetched.ref.removeprefix(f"refs/devbox/{id}/")
        report = []
        for container in containers:
            if container.state != "running":
                report.append((container.id, ["stopped, not synced; run devbox sync later"]))
                continue
            rewrites = [(branch, landed.fetched, landed.rebased)] if container.id == id else []
            try:
                report.append((container.id, self.sync(container, [landed.target], rewrites)))
            except DevboxError as exc:
                report.append((container.id, [f"not synced: {exc}"]))
        return report

    def sync(
        self,
        container: Container,
        branches: list[str],
        rewrites: Sequence[tuple[str, str, str]] = (),
        *,
        force: bool = False,
        source: str | None = None,
    ) -> list[str]:
        """Deliver host branches to a running instance as host/<branch>, then update its
        local branches where that loses nothing; returns one report line per branch, also
        left in the instance's ~/.devbox/sync.txt for the agent.

        With a source instance of the same project (running or removed), its branches are
        delivered instead, as host/<short-source>/<branch>: they are copied from its clone into
        the host repository's refs/devbox/<source>/ refs, never published as host branches.

        The bundle is built in the host repository and unpacked by Git in the guest, which
        reports the clone's state; the host decides what is safe to move, and the guest moves
        it only while that state still holds (see devbox.sync). Each rewrite is a
        (branch, old, new) replacement that applies only while the branch is still at old.
        Force also replaces branches that are diverged or ahead; never uncommitted changes.
        """
        if container.state != "running":
            raise DevboxError(f"{container.id} is stopped; sync needs a running container")
        metadata = self._repository_metadata(container.id)
        if source is None:
            branches = branches or ([metadata["branch"]] if metadata.get("branch") else [])
            if not branches:
                raise DevboxError(f"{container.id} started from a detached HEAD; name branches to sync")
            delivery = self.git(Path(metadata["root"])).bundle(branches, metadata["base"])
            prefixes: tuple[str, str] = sync.HOST_BRANCHES
        else:
            branches, delivery, prefixes = self._from_instance(source, container.id, metadata, branches)
        # Instances created before the workspace move mount their clone at the checkout.
        checkout = metadata.get("workspace", metadata["checkout"])
        arguments = sync.inspect_arguments(delivery, branches, rewrites)
        inspected = self.engine.exec(
            container.id, "sh", "-c", sync.INSPECT, "sh", checkout, *prefixes, *arguments, input=delivery.data
        )
        steps = sync.plan(sync.GuestClone.parse(inspected.stdout), branches, rewrites, force=force)
        moves = [step.argument for step in steps if isinstance(step, sync.Move)]
        results = self.engine.exec(container.id, "sh", "-c", sync.APPLY, "sh", checkout, *moves) if moves else None
        lines = sync.report(steps, results.stdout.splitlines() if results else [])
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        # A convenience for the agent; the sync itself has happened.
        with contextlib.suppress(OSError):
            (self.store.directory(container.id) / "home/.devbox/sync.txt").write_text(
                "".join(f"{line}\n" for line in [f"Last devbox sync, {stamp}, of {checkout}:", *lines])
            )
        return lines

    def _from_instance(
        self, source: str, target: str, metadata: dict[str, Any], branches: list[str]
    ) -> tuple[list[str], repository.Delivery, tuple[str, str]]:
        """What sync delivers from another instance: the delivered names, the bundle and
        INSPECT's prefixes. The source's clone is read on the host, as by fetch."""
        if not branches:
            raise DevboxError(f"name the branches to deliver from {source}")
        if source == target:
            raise DevboxError(f"{target} cannot sync from itself")
        if self._repository_metadata(source)["root"] != metadata["root"]:
            raise DevboxError(f"{source} belongs to a different project than {target}")
        namespace = f"refs/devbox/{source}/"
        host = self.git(Path(metadata["root"]))
        host.copy(self.store.directory(source) / "repo", namespace)
        delivery = host.bundle(branches, metadata["base"], namespace=namespace)
        under = f"{source.removeprefix('devbox-')}/"
        known = {f"{under}{name}": commit for name, commit in delivery.known.items()}
        return [f"{under}{name}" for name in branches], replace(delivery, known=known), (namespace, under)

    def put(
        self,
        container: Container,
        named: dict[str, Path],
        directory: PurePosixPath = transfer.INBOX,
        *,
        force: bool = False,
    ) -> None:
        """Upload host files into a running instance, each named after itself."""
        if container.state != "running":
            raise DevboxError(f"{container.id} is stopped; put needs a running container")
        self.engine.pipe(
            container.id,
            "sh",
            "-c",
            transfer.RECEIVE,
            "sh",
            str(transfer.INBOX),
            str(directory),
            "1" if force else "0",
            *named,
            send=lambda stream: transfer.write(stream, named),
        )

    def guest_matches(self, container: Container, patterns: Sequence[str]) -> dict[str, str]:
        """Host name -> resolved guest path for guest paths or globs, relative to the outbox."""
        if container.state != "running":
            raise DevboxError(f"{container.id} is stopped; get needs a running container")
        absolute = [str(transfer.OUTBOX / pattern) for pattern in patterns]
        output = self.engine.exec(container.id, "sh", "-c", transfer.MATCHES, "sh", *absolute)
        fields = output.stdout.split("\0")[:-1]
        return transfer.downloads(list(zip(fields[::2], fields[1::2], strict=True)))[0]

    def get(self, container: Container, named: dict[str, str], destination: Path, *, force: bool) -> None:
        """Download guest paths into destination, refusing to replace names without force."""
        _, archived = transfer.downloads([(name, path) for name, path in named.items()])
        destination.mkdir(parents=True, exist_ok=True)
        if not force and (clashes := transfer.existing(destination, list(named))):
            raise DevboxError(f"{', '.join(map(str, clashes))} already exists; use --force to replace it")
        self.engine.pipe(
            container.id,
            *transfer.tar_arguments(named),
            receive=lambda stream: transfer.extract(stream, destination, archived),
        )

    def guest_entries(self, id: str, directory: str) -> list[str]:
        """A guest directory's names for completion; nothing when it cannot be listed."""
        result = self.engine.exec(id, "sh", "-c", transfer.ENTRIES, "sh", directory, check=False)
        return [] if result.returncode else result.stdout.splitlines()

    def orphaned_instances(self) -> list[Instance]:
        self.engine.require_running()
        return self.store.orphaned(self.engine.container_ids())

    def cleanup(self, instances: list[Instance]) -> tuple[int, int]:
        # Recheck after confirmation. Never add newly discovered instances to the selection.
        current = {instance.id: instance for instance in self.orphaned_instances()}
        removed = recovered = 0
        for id in dict.fromkeys(instance.id for instance in instances):
            if id in current:
                self.store.remove_instance(id)
                removed += 1
                recovered += current[id].size
        return removed, recovered

    def unused_images(self, removing: list[Instance] | None = None) -> list[Image]:
        self.engine.require_running()
        images = self.engine.images()
        owned = [
            image
            for image in images
            if all(image.labels.get(key) == value for key, value in self.image_owner.items())
            and image.labels.get(IMAGE_KIND) in {"project", "runtime", "prepared"}
        ]
        if not owned:
            return []
        references = self.store.image_references({instance.id for instance in removing or []})
        references.update(self.engine.container_images())
        protected = {image_identity(reference) for reference in references}
        # Protect every alias of a referenced image, including other registry/tag spellings.
        for image in images:
            if image.identities & protected:
                protected.update(image.identities)
        by_identity = {identity: image for image in images for identity in image.identities}
        unused = []
        for image in owned:
            if image.identities & protected:
                continue
            # Removing an image leaves its base in place, so only report what it adds.
            base = by_identity.get(image_identity(image.labels.get(IMAGE_BASE, "")))
            if image.size is not None and base and base.size is not None and base.id != image.id:
                image = replace(image, size=max(image.size - base.size, 0))
            unused.append(image)
        return sorted(unused, key=lambda image: image.reference)

    def cleanup_images(self, images: list[Image]) -> tuple[int, dict[str, int | None]]:
        removed = 0
        sizes: dict[str, int | None] = {}
        # Recheck each deletion: new sessions/containers must protect an image even
        # if they appeared during confirmation or an earlier deletion.
        for candidate in dict.fromkeys((image.reference, image.id) for image in images):
            current = {(image.reference, image.id): image for image in self.unused_images()}
            if candidate in current:
                image = current[candidate]
                self.engine.remove_image(image.reference)
                removed += 1
                sizes[image_identity(image.id)] = image.size
        if not removed:
            return 0, {}
        # Removing a tag need not remove its image. Count each ID only once, and only
        # after its last reference disappears, including aliases we do not own.
        remaining = {image_identity(image.id) for image in self.engine.images()}
        return removed, {id: size for id, size in sizes.items() if id not in remaining}

    def kill_all(self) -> int:
        containers = self.engine.containers()
        for container in containers:
            self.engine.remove(container.id)
        return len(containers)
