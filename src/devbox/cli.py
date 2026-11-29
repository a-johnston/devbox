"""Small argparse CLI; explicit arguments work without a terminal or fzf."""

# PYTHON_ARGCOMPLETE_OK

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, redirect_stdout
from dataclasses import asdict
from pathlib import Path

import argcomplete

from devbox import __version__, transfer
from devbox.app import App
from devbox.cli_builder import CliCommands, arg
from devbox.config import Harness, Project, harnesses, init, relative
from devbox.engine import Container, Image
from devbox.engine.engine import image_identity
from devbox.errors import DevboxError
from devbox.repository import Fetched, Landed
from devbox.state import Instance, Session, Store


def query(ask: str, default_yes: bool = False) -> bool:
    try:
        response = input(f"{ask} {'[Y/n]' if default_yes else '[y/N]'} ").lower().strip()
        return (response or ("y" if default_yes else "n")) == "y"
    except EOFError:
        return False


@contextmanager
def stdout_to_stderr(enabled: bool) -> Generator[None]:
    """With --json, stdout carries only the JSON document: progress, notices and the output of
    child processes (image builds) go to stderr.

    Child processes inherit file descriptor 1, which redirect_stdout leaves alone, so it is
    swapped too. Python's buffers are flushed on both sides of each swap so nothing lands late
    on the wrong stream, and the original descriptor is restored even when the body fails.
    """
    if not enabled:
        yield
        return
    sys.stdout.flush()
    sys.stderr.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        with redirect_stdout(sys.stderr):
            try:
                yield
            finally:
                sys.stderr.flush()
    finally:
        os.dup2(saved, 1)
        os.close(saved)


def require_terminal(message: str = "A terminal is required") -> None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise DevboxError(message)


def _fzf[T](
    items: Sequence[T],
    prompt: str,
    label: Callable[[T], str],
    multiple: bool,
) -> str:
    if not items:
        raise DevboxError(f"No eligible {prompt.lower()}")
    require_terminal()
    if shutil.which("fzf") is None:
        raise DevboxError("Interactive selection requires fzf")
    rows = [f"{i}\t{label(item)}" for i, item in enumerate(items)]
    result = subprocess.run(
        [
            "fzf",
            "--delimiter=\t",
            "--with-nth=2..",
            "--prompt",
            f"{prompt}> ",
            "--height=60%",
            "--reverse",
        ]
        + (["-m"] if multiple else []),
        input="\n".join(rows) + "\n",
        text=True,
        stdout=subprocess.PIPE,
        check=False,
    )
    if result.returncode == 130:
        raise KeyboardInterrupt
    if result.returncode == 1:
        if multiple:
            return ""
        raise KeyboardInterrupt
    if result.returncode:
        raise DevboxError(f"fzf failed ({result.returncode})")
    return result.stdout


def select[T](items: Sequence[T], prompt: str, label: Callable[[T], str]) -> T:
    output = _fzf(items, prompt, label, False)
    return items[int(output.split("\t", 1)[0])]


def select_many[T](items: Sequence[T], prompt: str, label: Callable[[T], str]) -> list[T]:
    output = _fzf(items, prompt, label, True)
    return [items[int(row.split("\t", 1)[0])] for row in output.splitlines()]


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def size_estimate(sizes: dict[str, int | None]) -> str:
    """Total known sizes, keyed by image ID so several references count once."""
    known = [size for size in sizes.values() if size is not None]
    if not known and sizes:
        return "size unavailable"
    return (">" if len(known) < len(sizes) else "~") + format_size(sum(known))


def match[T](
    items: Sequence[T],
    value: str | None,
    prompt: str,
    key: Callable[[T], str],
    label: Callable[[T], str],
) -> T:
    if value is None:
        return select(items, prompt, label)
    exact = [item for item in items if key(item) == value]
    candidates = exact or [item for item in items if key(item).removeprefix("devbox-").startswith(value)]
    if len(candidates) != 1:
        raise DevboxError(f"{value!r} matches {len(candidates)} {prompt.lower()}; use a full ID")
    return candidates[0]


def complete_ids(*, clones: bool = False) -> Callable[..., list[str]]:
    """Argcomplete completer for instance IDs, read from saved state without the engine.

    Offers the short form ("blue"), and the full ID once something is typed, matching
    what `match` accepts. Completion must never print or raise, so failures yield nothing.
    """

    def complete(prefix: str, parsed_args: argparse.Namespace, **_: object) -> list[str]:
        try:
            store = Store(parsed_args.state_dir)
            ids = store.clones() if clones else store.saved()
        except (DevboxError, OSError):
            return []
        short = [id.removeprefix("devbox-") for id in ids]
        return short + ids if prefix else short

    return complete


def complete_guest_paths(prefix: str, parsed_args: argparse.Namespace, **_: object) -> list[str]:
    """Complete guest paths from a running instance: relative ones within the outbox."""
    try:
        app = App(store=Store(parsed_args.state_dir))
        saved = app.store.saved()
        # As `match` resolves IDs, without its picker or errors.
        ids = [id for id in saved if id == parsed_args.id] or [
            id for id in saved if id.removeprefix("devbox-").startswith(parsed_args.id)
        ]
        if len(ids) != 1:
            return []
        head, slash, _rest = prefix.rpartition("/")
        directory = (head or "/") if prefix.startswith("/") else str(transfer.OUTBOX / head)
        return [head + slash + name for name in app.guest_entries(ids[0], directory)]
    except (DevboxError, OSError):
        return []


def container_label(container: Container) -> str:
    return f"{container.id}  {container.harness}  {container.state}  {container.project}  {container.created}"


def session_label(session: Session) -> str:
    return f"{session.id}  {session.harness}  {session.project}"


cli = CliCommands()


@cli.command("new", help="New harness or shell environment")
@arg("harness", nargs="?", metavar="target", help="Harness name, or shell for Bash without a harness")
@arg("--environment", help="Named environment preset instead of the project config")
@arg("--no-workspace", action="store_true", help="Start with an empty working directory instead of cloning Git")
@arg("--project", type=Path, default=Path("."))
@arg("--no-config", action="store_true", help="Do not import host config/packages/credentials or mount shared harness state")
@arg("--detach", action="store_true", help="Create without attaching")
@arg(
    "--no-launch",
    action="store_true",
    help="Prepare the harness without starting it, for devbox acp or exec (implies --detach)",
)
@arg("--allow-root", action="store_true", help="Allow guest sudo (Podman: shared kernel, reduced hardening)")
@arg("--json", dest="json_output", action="store_true", help="Print the new instance as JSON (implies --detach)")
def _new(
    app: App,
    *,
    harness: str | None,
    project: Path,
    no_config: bool,
    detach: bool,
    no_launch: bool,
    allow_root: bool,
    environment: str | None,
    no_workspace: bool,
    json_output: bool,
) -> None:
    if no_launch and harness == "shell":
        raise DevboxError("--no-launch needs a harness; shell instances never launch one")
    detach = detach or no_launch or json_output
    selected_harness = None if harness == "shell" else get_harness(harness)
    selected_project = Project.discover(project, workspace=not no_workspace, environment_name=environment)
    if not detach:
        require_terminal()
    if json_output:
        # Offering to start the service must judge the caller's real stdout, not the diverted one.
        app.engine.require_running()
    with stdout_to_stderr(json_output):
        id = app.new(selected_project, selected_harness, no_config=no_config, allow_root=allow_root, launch=not no_launch)
    if json_output:
        metadata = app.store.metadata(id)
        print(json.dumps({"id": id, **{key: metadata[key] for key in ("workdir", "harness", "branch", "base")}}))
    elif not detach:
        app.attach(next(c for c in app.engine.containers() if c.id == id))


@cli.command("build", help="Build harness or shell environment")
@arg("harness", nargs="?", metavar="target", help="Harness name, or shell for the runtime only")
@arg("--environment", help="Named environment preset instead of the project config")
@arg("--project", type=Path, default=Path("."))
@arg("--no-config", action="store_true", help="Do not import host config/packages/credentials or mount shared harness state")
def _build(app: App, *, harness: str | None, project: Path, no_config: bool, environment: str | None) -> None:
    selected = None if harness == "shell" else get_harness(harness)
    print(app.build(Project.discover(project, environment_name=environment), selected, no_config=no_config))


def _containers(app: App, *, running: bool = False) -> list[Container]:
    app.engine.require_running()
    containers = app.engine.containers()
    return [c for c in containers if c.state == "running"] if running else containers


@cli.command("attach")
@arg("id", nargs="?", help="Container ID", completer=complete_ids())
def _attach(app: App, *, id: str | None) -> None:
    containers = _containers(app, running=id is None)
    if id and not any(c.id == id or c.id.removeprefix("devbox-").startswith(id) for c in containers):
        saved = [s for s in app.store.saved() if s == id or s.removeprefix("devbox-").startswith(id)]
        if len(saved) == 1:
            raise DevboxError(f"{saved[0]} has been removed; use devbox fork to continue its saved conversation")
    container = match(containers, id, "Containers", lambda c: c.id, container_label)
    require_terminal()
    app.attach(container)


@cli.command("shell")
@arg("id", nargs="?", help="Container ID", completer=complete_ids())
def _shell(app: App, *, id: str | None) -> None:
    container = match(_containers(app, running=True), id, "Containers", lambda c: c.id, container_label)
    require_terminal()
    app.shell(container)


@cli.command("exec", help="Run a command as the agent in a running instance's working directory")
@arg("id", help="Container ID", completer=complete_ids())
@arg("-t", "--tty", action="store_true", help="Allocate a terminal (stdin is always attached)")
@arg("command", nargs=argparse.REMAINDER, help="Command and arguments; precede with -- if they start with -")
def _exec(app: App, *, id: str, tty: bool, command: list[str]) -> None:
    container = match(_containers(app, running=True), id, "Containers", lambda c: c.id, container_label)
    if tty:
        require_terminal()
    app.exec_command(container, command[1:] if command[:1] == ["--"] else command, tty=tty)


@cli.command("acp", help="Serve a running instance's harness over the Agent Client Protocol on stdio")
# Always explicit: stdio is the protocol stream, so there is no picker.
@arg("id", help="Container ID", completer=complete_ids())
def _acp(app: App, *, id: str) -> None:
    app.acp(match(_containers(app, running=True), id, "Containers", lambda c: c.id, container_label))


def _selected_containers(app: App, ids: list[str]) -> list[Container]:
    containers = _containers(app)
    if not ids:
        return select_many(containers, "Containers", container_label)
    selected = [match(containers, id, "Containers", lambda c: c.id, container_label) for id in ids]
    return list({c.id: c for c in selected}.values())


@cli.command("rm", help="Remove containers, retaining saved history and clones")
@arg("ids", nargs="*", help="Container IDs", completer=complete_ids())
def _rm(app: App, *, ids: list[str]) -> None:
    for container in _selected_containers(app, ids):
        app.engine.remove(container.id)
        print(f"Removed {container.id}. Saved instance state retained.")


@cli.command("ls")
@arg("--json", dest="json_output", action="store_true")
def _ls(app: App, *, json_output: bool) -> None:
    containers = _containers(app)
    if json_output:
        print(json.dumps([asdict(c) for c in containers], indent=2))
    else:
        for container in containers:
            print(container_label(container))


@cli.command("host-address", help="Print the address guests use to reach the host, and to bind a host listener to")
@arg("--json", dest="json_output", action="store_true", help="Print the address as JSON")
def _host_address(app: App, *, json_output: bool) -> None:
    with stdout_to_stderr(json_output):
        address = app.engine.host_address()
    print(json.dumps({"address": address}) if json_output else address)


@cli.command("sessions")
@arg("--json", dest="json_output", action="store_true")
def _sessions(app: App, *, json_output: bool) -> None:
    sessions = app.store.sessions()
    if json_output:
        print(json.dumps([asdict(s) for s in sessions], default=str, indent=2))
    else:
        for session in sessions:
            print(session_label(session))


@cli.command("fork", help="Fork a saved conversation into a new container")
@arg("session", nargs="?")
@arg("--project", type=Path, help="Override the saved project's working directory")
@arg(
    "--from",
    dest="source",
    choices=("instance", "host"),
    help="Clone the session's instance (default when it has a clone) or the host checkout",
)
@arg("--detach", action="store_true")
@arg("--no-config", action="store_true")
@arg("--allow-root", action="store_true", help="Allow guest sudo (Podman: shared kernel, reduced hardening)")
def _fork(
    app: App,
    *,
    session: str | None,
    project: Path | None,
    source: str | None,
    detach: bool,
    no_config: bool,
    allow_root: bool,
) -> None:
    selected = match(app.store.sessions(), session, "Sessions", lambda s: s.id, session_label)
    has_clone = selected.instance in app.store.clones()
    if source == "instance" and not has_clone:
        raise DevboxError(f"{selected.instance} has no repository clone; use --from host")
    from_instance = source != "host" and has_clone
    metadata = app.store.metadata(selected.instance)
    workspace = project is not None or source == "host" or metadata.get("checkout", "legacy") is not None
    selected_project = Project.discover(
        project or Path(selected.project),
        workspace=workspace,
        environment_name=metadata.get("environment"),
    )
    print(
        f"Cloning {selected.instance}'s repository."
        if from_instance
        else "Cloning the host checkout."
        if selected_project.checkout
        else "Starting with an empty working directory; only the conversation is copied.",
        flush=True,
    )
    if not detach:
        require_terminal()
    id = app.new(
        selected_project,
        get_harness(selected.harness),
        no_config=no_config,
        session=selected,
        from_instance=from_instance,
        allow_root=allow_root,
    )
    if not detach:
        app.attach(next(c for c in app.engine.containers() if c.id == id))


def printable(value: str) -> str:
    """Branch and file names come from the guest: never let them drive the terminal."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in value)


def _clone(app: App, id: str | None) -> str:
    """An instance with a repository clone, including a removed container's; a picker without id."""

    def label(instance: str) -> str:
        metadata = app.store.metadata(instance)
        return f"{instance}  {metadata.get('harness')}  {metadata.get('project')}"

    clones = app.store.clones()
    if id:
        saved = app.store.saved()
        matches = [i for i in saved if i == id] or [i for i in saved if i.removeprefix("devbox-").startswith(id)]
        if len(matches) == 1 and matches[0] not in clones:
            raise DevboxError(f"{matches[0]} has no repository clone")
    return match(clones, id, "Instances", lambda i: i, label)


def _fetched(app: App, id: str | None) -> tuple[str, list[Fetched]]:
    instance = _clone(app, id)
    fetched = app.fetch(instance)
    if not fetched:
        print(f"{instance} has no branches.")
    return instance, fetched


def fetched_label(branch: Fetched) -> str:
    notes = [f"{branch.commits} new commit{'' if branch.commits == 1 else 's'}"]
    if branch.rewritten:
        notes.append("REWRITTEN since the last fetch")
    if branch.watched:
        notes.append("CHANGES " + ", ".join(printable(path) for path in branch.watched))
    if branch.branch is not None:
        if branch.branch_current:
            notes.append("local branch " + printable(branch.branch))
        else:
            notes.append(
                f"WARNING: local branch {printable(branch.branch)} not updated "
                f"(checked out, changed locally, or could not be created); use {printable(branch.ref)}"
            )
    return f"{printable(branch.ref)}  {'  '.join(notes)}"


@cli.command("fetch", help="Fetch new work as local <short-instance>/<branch> branches")
@arg("id", nargs="?", help="Instance ID, including removed containers", completer=complete_ids(clones=True))
@arg("--json", dest="json_output", action="store_true", help="Print every fetched branch as JSON")
def _fetch(app: App, *, id: str | None, json_output: bool) -> None:
    with stdout_to_stderr(json_output):
        instance, fetched = _fetched(app, id)
        if not json_output:
            for branch in fetched:
                print(fetched_label(branch))
            if fetched:
                print("Compared with the current host HEAD (merge base per branch); see devbox review.")
    if json_output:
        print(json.dumps([asdict(branch) for branch in fetched]))


def _selected_branch(instance: str, fetched: list[Fetched], branch: str | None) -> Fetched:
    """Share review/land selection, including the single changed branch shortcut."""
    changed = [b for b in fetched if b.commits]
    if branch is None and not changed:
        raise DevboxError("No branches have new commits relative to the current host HEAD")
    namespace = f"refs/devbox/{instance}/"
    return (
        changed[0]
        if branch is None and len(changed) == 1
        else match(
            changed if branch is None else fetched,
            branch,
            "Branches",
            lambda b: b.ref.removeprefix(namespace),
            fetched_label,
        )
    )


@cli.command("review", help="Fetch an instance's branches and show one's changes with git diff")
@arg("id", nargs="?", help="Instance ID, including removed containers", completer=complete_ids(clones=True))
@arg("branch", nargs="?", help="Branch (omit for a picker)")
@arg("--stat", action="store_true", help="Summarize changed files")
def _review(app: App, *, id: str | None, branch: str | None, stat: bool) -> None:
    instance, fetched = _fetched(app, id)
    if not fetched:
        return
    selected = _selected_branch(instance, fetched, branch)
    print(fetched_label(selected), flush=True)
    app.review(instance, selected.ref, *(["--stat"] if stat else []))


def commit_id(value: str) -> str:
    """An argparse type: a full or abbreviated commit id."""
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a commit id (7 to 40 hex digits)")
    return value


@cli.command("land", help="Fetch, rebase onto the current host branch and fast-forward merge")
@arg("id", nargs="?", help="Instance ID, including removed containers", completer=complete_ids(clones=True))
@arg("branch", nargs="?", help="Branch (omit for a picker)")
@arg("--sync", action="store_true", help="Sync instances without confirming, as if not a tty", exclusive_group="sync")
@arg("--no-sync", action="store_true", help="Do not sync instances after landing", exclusive_group="sync")
@arg("--onto", metavar="BRANCH", help="Refuse unless this branch is checked out in the host checkout")
@arg(
    "--expect",
    metavar="COMMIT",
    type=commit_id,
    help="Refuse unless the branch is still at this commit, e.g. the one that was reviewed",
)
@arg("--json", dest="json_output", action="store_true", help="Print the landing as JSON; never prompts")
def _land(
    app: App,
    *,
    id: str | None,
    branch: str | None,
    sync: bool,
    no_sync: bool,
    onto: str | None,
    expect: str | None,
    json_output: bool,
) -> None:
    # Judged on the real stdout, before any diversion. With --json nobody is there to answer
    # questions or to resolve a conflicting rebase.
    interactive = not json_output and sys.stdin.isatty() and sys.stdout.isatty()
    with stdout_to_stderr(json_output):
        landed = _land_selected(app, id, branch, sync=sync, no_sync=no_sync, onto=onto, expect=expect, interactive=interactive)
        if landed is None and json_output:
            raise DevboxError("No branches to land")
    if json_output and landed is not None:
        print(json.dumps(asdict(landed)))


def _land_selected(
    app: App,
    id: str | None,
    branch: str | None,
    *,
    sync: bool,
    no_sync: bool,
    onto: str | None,
    expect: str | None,
    interactive: bool,
) -> Landed | None:
    instance, fetched = _fetched(app, id)
    if not fetched:
        return None
    selected = _selected_branch(instance, fetched, branch)
    print(fetched_label(selected), flush=True)
    announced = False

    def announce(target: str) -> None:
        nonlocal announced
        if not announced:
            print(f"Landed {printable(selected.branch or selected.ref)} onto {printable(target)}.", flush=True)
            announced = True

    def confirm(target: str, containers: list[Container]) -> bool:
        if no_sync:
            return False
        if sync or not interactive:
            return True
        # Mistaken landings are easy to fix on the host, but not once clones have them.
        announce(target)
        names = ", ".join(c.id for c in containers)
        return query(f"Sync {printable(target)} to {names}? Their local branches may move.", default_yes=True)

    landing = app.land(instance, selected, confirm, onto=onto, abort_on_conflict=not interactive, expect=expect)
    announce(landing.landed.target)
    if landing.synced is None:
        print("Not synced; devbox sync updates an instance later.")
    for container, lines in landing.synced or ():
        for line in lines:
            print(f"{container}: {printable(line)}")
    return landing.landed


@cli.command("sync", help="Deliver host branches to a running instance as host/<branch>")
@arg("id", nargs="*", help="Container IDs (omit for a picker)", completer=complete_ids())
@arg(
    "-b",
    "--branch",
    action="append",
    default=[],
    help="Host branch to deliver, repeatable (default: the one each instance started from)",
)
@arg(
    "--force",
    action="store_true",
    help="Also replace local branches that are diverged from or ahead of the host's "
    "(old tips are reported; uncommitted changes are never discarded)",
)
@arg(
    "--from",
    dest="source",
    metavar="ID",
    help="Deliver another instance's branches (-b), as host/<short-instance>/<branch>, without "
    "publishing them as host branches; the instance may be a removed container",
    completer=complete_ids(),
)
def _sync(app: App, *, id: list[str], branch: list[str], force: bool, source: str | None) -> None:
    if source is not None:
        if not branch:
            raise DevboxError("name the branches to deliver from another instance with -b")
        source = _clone(app, source)
    running = _containers(app, running=True)
    if id:
        containers = list(dict.fromkeys(match(running, value, "Containers", lambda c: c.id, container_label) for value in id))
    else:
        containers = select_many(running, "Containers", container_label)
    failed = 0
    for container in containers:
        try:
            lines = app.sync(container, branch, force=force, source=source)
        except DevboxError as exc:
            failed += 1
            lines = [f"not synced: {exc}"]
        for line in lines:
            print(f"{container.id}: {printable(line)}")
    if failed:
        raise DevboxError(f"{failed} of {len(containers)} instances not synced")


@cli.command("put", help=f"Copy host files into a running instance's {transfer.INBOX}")
@arg("id", help="Container ID", completer=complete_ids())
@arg("paths", nargs="+", help="Host files or directories; quote ** globs")
@arg("--dir", dest="directory", help=f"Directory within {transfer.INBOX} to put them in")
@arg("--force", action="store_true", help="Replace existing names")
def _put(app: App, *, id: str, paths: list[str], directory: str | None, force: bool) -> None:
    container = match(_containers(app, running=True), id, "Containers", lambda c: c.id, container_label)
    named = transfer.uploads(transfer.expand(paths))
    target = transfer.INBOX / relative(directory) if directory else transfer.INBOX
    files, size = transfer.measure(list(named.values()))
    print(
        f"Sending {files} file{'' if files == 1 else 's'} ({format_size(size)}) to {container.id}:{target}",
        flush=True,
    )
    app.put(container, named, target, force=force)
    print(f"Put {', '.join(printable(name) for name in named)} in {target}")


@cli.command("get", help=f"Copy files out of a running instance, such as from its {transfer.OUTBOX}")
@arg("id", help="Container ID", completer=complete_ids())
@arg(
    "paths",
    nargs="*",
    help=f"Guest paths or quoted globs, relative to {transfer.OUTBOX} (omit for a picker)",
    completer=complete_guest_paths,
)
@arg("--to", type=Path, default=Path("."), help="Host directory (default: current)")
@arg("--force", action="store_true", help="Replace existing names")
def _get(app: App, *, id: str, paths: list[str], to: Path, force: bool) -> None:
    container = match(_containers(app, running=True), id, "Containers", lambda c: c.id, container_label)
    if not paths:
        entries = app.guest_entries(container.id, str(transfer.OUTBOX))
        if not entries:
            raise DevboxError(f"{container.id}:{transfer.OUTBOX} is empty")
        paths = [entry.rstrip("/") for entry in select_many(entries, "Outbox", printable)]
        if not paths:
            print("Nothing selected.")
            return
    named = app.guest_matches(container, paths)
    app.get(container, named, to, force=force)
    print(f"Got {', '.join(printable(name) for name in named)} in {to}")


@cli.command("rm-all", help="Stop/remove only managed containers; retain saved history")
@arg("--yes", action="store_true", help="Skip confirmation")
def _rm_all(app: App, *, yes: bool) -> None:
    containers = _containers(app)
    if not containers:
        print("No managed containers.")
        return
    if not yes:
        require_terminal()
        if not query(f"Stop/remove {len(containers)} containers? Saved history is retained."):
            return
    print(f"Removed {app.kill_all()} containers. Saved conversations retained.")


@cli.command("cleanup", help="Delete orphaned saved instances and unused Devbox images")
@arg("--select", action="store_true", help="Choose instances, then images, with fzf before confirming")
@arg("--only", choices=("instances", "images"), help="Clean up only orphaned instances or only unused images")
def cleanup(app: App, *, select: bool, only: str | None = None) -> None:
    require_terminal("Cleanup requires a terminal for confirmation")
    with_instances, with_images = only != "images", only != "instances"
    instances = app.orphaned_instances() if with_instances else []
    picked_nothing = False

    def label(instance: Instance) -> str:
        return f"{instance.id}  ~{format_size(instance.size)}"

    def image_label(image: Image) -> str:
        return f"{image.reference}  {size_estimate({image.id: image.size})}"

    if select and instances:
        instances = select_many(instances, "Orphaned instances", label)
        picked_nothing = not instances
    # Only the chosen instances release their images; others keep protecting theirs.
    images = app.unused_images(instances) if with_images else []
    if select and images:
        images = select_many(images, "Unused images", image_label)
        picked_nothing = picked_nothing or not images
    if not instances and not images:
        if picked_nothing:
            print("Nothing selected. Nothing removed.")
            return
        missing = [
            *(["orphaned instances"] if with_instances else []),
            *(["unused Devbox images"] if with_images else []),
        ]
        print(f"No {' or '.join(missing)}.")
        return
    if instances:
        print(f"Orphaned instances in {app.store.instances}:")
        for instance in instances:
            print(f"  {label(instance)}")
        print("This permanently deletes instance files, including unfetched repository clones.")
    if images:
        print("Unused Devbox image references:")
        for image in images:
            print(f"  {image_label(image)}")
        print("Images can be rebuilt; shared layers and build caches may remain.")
    targets = []
    if with_instances:
        size = format_size(sum(instance.size for instance in instances))
        targets.append(f"{len(instances)} instances (~{size})")
    if with_images:
        sizes = {image_identity(image.id): image.size for image in images}
        targets.append(f"{len(images)} images ({size_estimate(sizes)})")
    if not query(f"Delete {' and '.join(targets)}?"):
        print("Cancelled. Nothing removed.")
        return
    if instances:
        removed, recovered = app.cleanup(instances)
        print(f"Removed {removed} instances; approximately {format_size(recovered)} recovered.")
    if not images:
        return
    removed_images, reclaimed = app.cleanup_images(images)
    known = [size for size in reclaimed.values() if size is not None]
    if reclaimed and not known:
        estimate = "approximate recovered space unavailable"
    else:
        estimate = f"approximately {format_size(sum(known))} recovered"
        if len(known) < len(reclaimed):
            estimate += ", plus images of unknown size"
    print(f"Removed {removed_images} image references; {estimate}.")
    if removed_images:
        print("Image estimates exclude base images; shared layers and build caches may reduce recovery.")


@cli.command("completion", help="Print shell completion setup")
@arg("shell", choices=("bash", "zsh", "fish"))
def _completion(*, shell: str) -> None:
    print(argcomplete.shellcode(["devbox"], shell=shell))


@cli.command("init", help="Create a template .devbox.toml and .devbox/Containerfile if missing")
@arg("--project", type=Path, default=Path("."))
def _init(*, project: Path) -> None:
    for path, created in init(project).items():
        print(f"{'Created' if created else 'Kept existing'} {path}")
    print("Add project dependencies to the Containerfile, then run devbox new.")


# Handlers that need neither an engine nor saved state.
STANDALONE = (_completion, _init)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Containerized coding harnesses")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--state-dir", type=Path, help="Custom state directory")
    cli.build_subcommands(p)
    return p


def get_harness(name: str | None) -> Harness:
    available = harnesses()
    if name is None:
        return select(list(available.values()), "Harnesses", lambda h: h.name)
    if name not in available:
        raise DevboxError(f"Unknown harness {name!r}; available: {', '.join(available)}")
    return available[name]


def dispatch(args: argparse.Namespace, app: App | None = None) -> None:
    state_dir = args.__dict__.pop("state_dir")
    if args.func not in STANDALONE:
        args.app = app if app is not None else App(store=Store(state_dir))
    args.__dict__.pop("func")(**args.__dict__)


def main(argv: Sequence[str] | None = None) -> int:
    previous_umask = os.umask(0o077)
    try:
        command_parser = parser()
        argcomplete.autocomplete(command_parser)
        args = command_parser.parse_args(argv)
        dispatch(args)
    except (DevboxError, OSError) as exc:
        print(f"devbox: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        # In-process callers (tests) must not keep the restrictive umask.
        os.umask(previous_umask)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
