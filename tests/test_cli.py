import json
import os
import subprocess
import sys
from dataclasses import replace
from functools import partial
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from devbox import cli
from devbox.app import App, Landing
from devbox.cli import dispatch, get_harness, main, match, parser, query, select, session_label
from devbox.config import Harness, Project
from devbox.engine import Container
from devbox.engine.apple import AppleEngine
from devbox.engine.engine import backend_name
from devbox.errors import DevboxError
from devbox.repository import Fetched, Git, Landed
from devbox.state import Session, Store
from tests.fakes import FakeEngine, FakeGit
from tests.test_utils import patch_input


@pytest.mark.parametrize(
    "args",
    [
        ("y", True),
        (" Y ", True),
        ("n", False),
        ("yes", False),
    ],
)
def test_query(monkeypatch: pytest.MonkeyPatch, args) -> None:
    value, expected = args
    patch_input(monkeypatch, value)
    assert expected == query("")


def test_installed_devbox_entry_point() -> None:
    # One packaging smoke test; parser behavior is covered in-process below.
    result = subprocess.run(
        [str(Path(sys.executable).with_name("devbox")), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "devbox" in result.stdout


@pytest.mark.parametrize(
    ("argv", "handler", "expected"),
    [
        (
            ["new"],
            "_new",
            dict(
                harness=None,
                project=Path("."),
                no_config=False,
                detach=False,
                no_launch=False,
                allow_root=False,
                environment=None,
                no_workspace=False,
                json_output=False,
            ),
        ),
        (["build"], "_build", dict(harness=None, project=Path("."), no_config=False, environment=None)),
        (["attach"], "_attach", dict(id=None)),
        (["shell"], "_shell", dict(id=None)),
        (["rm"], "_rm", dict(ids=[])),
        (["ls"], "_ls", dict(json_output=False)),
        (["sessions"], "_sessions", dict(json_output=False)),
        (["host-address"], "_host_address", dict(json_output=False)),
        (["fetch"], "_fetch", dict(id=None, json_output=False)),
        (["review"], "_review", dict(id=None, branch=None, stat=False)),
        (["land"], "_land", dict(id=None, branch=None, sync=False, no_sync=False, onto=None, expect=None, json_output=False)),
        (["sync"], "_sync", dict(id=[], branch=[], force=False, source=None)),
        (["put", "box", "file"], "_put", dict(id="box", paths=["file"], directory=None, force=False)),
        (["get", "box"], "_get", dict(id="box", paths=[], to=Path("."), force=False)),
        (["fork"], "_fork", dict(session=None, project=None, source=None, detach=False, no_config=False, allow_root=False)),
        (["rm-all"], "_rm_all", dict(yes=False)),
        (["cleanup"], "cleanup", dict(select=False, only=None)),
        (["init"], "_init", dict(project=Path("."))),
        (["completion", "bash"], "_completion", dict(shell="bash")),
    ],
)
def test_subcommand_defaults_and_handlers(argv: list[str], handler: str, expected: dict[str, object]) -> None:
    values = vars(parser().parse_args(argv))
    assert values.pop("func") is getattr(cli, handler)
    assert values.pop("state_dir") is None
    assert values == expected


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["put"],
        ["put", "box"],
        ["get"],
        ["completion"],
        ["completion", "unknown"],
        ["fork", "--from", "unknown"],
        ["cleanup", "--only", "unknown"],
        ["land", "box", "--sync", "--no-sync"],
    ],
)
def test_subcommand_constraints(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        parser().parse_args(argv)
    assert exc.value.code == 2


def test_new_defaults_to_current_project() -> None:
    args = parser().parse_args(["new", "pi", "--detach"])
    assert args.project == Path(".")
    assert args.harness == "pi"
    assert args.detach


@pytest.mark.parametrize("action", ["attach", "shell"])
def test_single_container_commands_reject_multiple_ids(action: str) -> None:
    with pytest.raises(SystemExit) as exc:
        parser().parse_args([action, "first", "second"])
    assert exc.value.code == 2


def test_dispatch_initializes_app_with_custom_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = App(FakeEngine(), Store(tmp_path))
    factory = Mock(return_value=app)
    monkeypatch.setattr(cli, "App", factory)
    handler = Mock()
    args = parser().parse_args(["--state-dir", str(tmp_path), "rm", "first", "second"])
    args.func = handler
    dispatch(args)
    assert factory.call_args.kwargs["store"].root == app.store.root
    handler.assert_called_once_with(app=app, ids=["first", "second"])
    assert "func" not in vars(args)
    assert "state_dir" not in vars(args)


@pytest.mark.parametrize("detach", [False, True])
@pytest.mark.parametrize("allow_root", [False, True])
def test_new_dispatch_creates_and_optionally_attaches(
    detach: bool,
    allow_root: bool,
    project: Project,
    harness: Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = FakeEngine()
    container = Container("devbox-aabb", "running", "project", "pi", "now")
    engine.rows = [container]
    app = App(engine, Store(tmp_path / "state"))
    create = Mock(return_value=container.id)
    attach = Mock()
    terminal = Mock()
    monkeypatch.setattr(app, "new", create)
    monkeypatch.setattr(app, "attach", attach)
    monkeypatch.setattr(cli, "require_terminal", terminal)
    monkeypatch.setattr(cli, "get_harness", lambda name: harness)
    argv = ["new", "pi", "--project", str(project.cwd), "--no-config"]
    if allow_root:
        argv.append("--allow-root")
    dispatch(parser().parse_args([*argv, *(["--detach"] if detach else [])]), app)
    create.assert_called_once_with(project, harness, no_config=True, allow_root=allow_root, launch=True)
    assert terminal.call_count == (0 if detach else 1)
    assert attach.call_args_list == ([] if detach else [((container,), {})])


def test_new_json_prints_only_the_instance_document(
    project: Project, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    app = App(FakeEngine(), Store(tmp_path / "state"))
    id, directory = app.store.create(["devbox-aabb"])
    metadata = {"workdir": "/workspace/p", "harness": "pi", "branch": "main", "base": "abc", "project": "not exposed"}
    (directory / "metadata.json").write_text(json.dumps(metadata))
    attach, terminal = Mock(), Mock()
    monkeypatch.setattr(app, "attach", attach)
    monkeypatch.setattr(cli, "require_terminal", terminal)
    monkeypatch.setattr(cli, "get_harness", lambda name: harness)

    def create(*args: object, **kwargs: object) -> str:
        print("Created devbox-aabb", flush=True)
        return id

    monkeypatch.setattr(app, "new", create)
    dispatch(parser().parse_args(["new", "pi", "--project", str(project.cwd), "--json"]), app)
    out = capsys.readouterr()
    assert json.loads(out.out) == {"id": id, "workdir": "/workspace/p", "harness": "pi", "branch": "main", "base": "abc"}
    assert "Created" in out.err and "Created" not in out.out  # Progress is diverted.
    assert not attach.called and not terminal.called  # Implies --detach.


def test_new_json_reads_the_saved_instance_and_honours_no_launch(
    project: Project, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    app = App(FakeEngine(), Store(tmp_path / "state"), FakeGit())
    monkeypatch.setattr(cli, "get_harness", lambda name: harness)
    create = Mock(wraps=app.new)
    monkeypatch.setattr(app, "new", create)
    dispatch(parser().parse_args(["new", "pi", "--project", str(project.cwd), "--no-launch", "--json"]), app)
    document = json.loads(capsys.readouterr().out)
    assert document["id"].startswith("devbox-")
    assert document["harness"] == "pi"
    assert document["workdir"] == str(project.workdir)
    assert document["branch"] == "main" and document["base"]
    assert create.call_args.kwargs["launch"] is False


CHILD_OUTPUT = [sys.executable, "-I", "-c", "print('child output')"]


@pytest.mark.parametrize("command", ["new", "fetch", "land"])
@pytest.mark.parametrize("fails", [False, True])
def test_json_diverts_child_process_output_to_stderr(
    command: str,
    fails: bool,
    project: Project,
    harness: Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    # Image builds run as children that inherit file descriptor 1, not Python's sys.stdout.
    app = App(FakeEngine(), Store(tmp_path / "state"), FakeGit())
    id = app.new(project, harness, no_config=True)
    capfd.readouterr()

    def child(*args: object, **kwargs: object) -> list[Fetched]:
        subprocess.run(CHILD_OUTPUT, check=True)
        if fails:
            raise DevboxError("failed")
        return [Fetched(f"refs/devbox/{id}/main", "c0", 0, False, (), None, False)]

    monkeypatch.setattr(cli, "get_harness", lambda name: harness)
    if command == "new":
        monkeypatch.setattr(app, "new", lambda *a, **k: child() and id)
        argv = ["new", "pi", "--project", str(project.cwd), "--json"]
    elif command == "fetch":
        monkeypatch.setattr(app, "fetch", child)
        argv = ["fetch", id, "--json"]
    else:
        monkeypatch.setattr(app, "fetch", lambda i: [Fetched(f"refs/devbox/{i}/one", "c1", 1, False, (), "x/one", True)])
        monkeypatch.setattr(app, "land", lambda *a, **k: child() and Landing(Landed("main", "f", "r"), None))
        argv = ["land", id, "--json"]
    out_before = os.fstat(1)
    if fails:
        with pytest.raises(DevboxError):
            dispatch(parser().parse_args(argv), app)
    else:
        dispatch(parser().parse_args(argv), app)
    out = capfd.readouterr()
    assert "child output" in out.err
    assert "child output" not in out.out
    assert out.out == "" if fails else isinstance(json.loads(out.out), dict | list)
    # The real stdout is back, even after a failure.
    assert os.fstat(1).st_ino == out_before.st_ino
    print("restored")
    assert capfd.readouterr().out == "restored\n"


def test_new_json_checks_the_service_before_diverting_output(
    project: Project, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Diverted, stdout is stderr: a service prompt could then be offered to a caller whose
    # stdout is a pipe. The first check must see the real stdout.
    app = App(FakeEngine(), Store(tmp_path / "state"))
    original = sys.stdout
    seen = []
    monkeypatch.setattr(app.engine, "require_running", lambda: seen.append(sys.stdout))
    monkeypatch.setattr(app, "new", lambda *a, **k: seen.append(sys.stdout) or "devbox-none")
    monkeypatch.setattr(cli, "get_harness", lambda name: harness)
    with pytest.raises(DevboxError):  # No saved state for the stubbed id.
        dispatch(parser().parse_args(["new", "pi", "--project", str(project.cwd), "--json"]), app)
    assert seen[0] is original and seen[1] is not original


def test_new_json_without_a_terminal_fails_instead_of_prompting(
    project: Project, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("must not prompt"))
    engine = AppleEngine()
    monkeypatch.setattr(engine, "call", lambda *a, **k: Mock(returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(cli, "get_harness", lambda name: harness)
    monkeypatch.setattr(cli, "App", lambda store: App(engine, store))
    argv = ["--state-dir", str(tmp_path / "state"), "new", "pi", "--project", str(project.cwd), "--json"]
    assert main(argv) == 1
    out = capsys.readouterr()
    assert out.out == "" and "container system start" in out.err


def test_build_dispatch(
    project: Project,
    harness: Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = App(FakeEngine(), Store(tmp_path / "state"))
    build = Mock(return_value="prepared-image")
    monkeypatch.setattr(app, "build", build)
    monkeypatch.setattr(cli, "get_harness", lambda name: harness)
    dispatch(parser().parse_args(["build", "pi", "--project", str(project.cwd), "--no-config"]), app)
    build.assert_called_once_with(project, harness, no_config=True)
    assert capsys.readouterr().out == "prepared-image\n"


@pytest.mark.parametrize(("detach", "override"), [(False, False), (True, True)])
@pytest.mark.parametrize("allow_root", [False, True])
def test_fork_dispatch(
    detach: bool,
    override: bool,
    allow_root: bool,
    project: Project,
    harness: Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = FakeEngine()
    container = Container("devbox-ccdd", "running", "project", "pi", "now")
    engine.rows = [container]
    app = App(engine, Store(tmp_path / "state"))
    session = Session(
        "devbox-aabb/conversation",
        "devbox-aabb",
        "pi",
        "/missing" if override else str(project.cwd),
        tmp_path,
    )
    monkeypatch.setattr(app.store, "sessions", lambda: [session])
    monkeypatch.setattr(app.store, "metadata", lambda id: {})
    create = Mock(return_value=container.id)
    attach = Mock()
    terminal = Mock()
    monkeypatch.setattr(app, "new", create)
    monkeypatch.setattr(app, "attach", attach)
    monkeypatch.setattr(cli, "require_terminal", terminal)
    monkeypatch.setattr(cli, "get_harness", lambda name: harness)
    argv = ["fork", "aabb/conversation", "--no-config"]
    if override:
        argv.extend(["--project", str(project.cwd)])
    if detach:
        argv.append("--detach")
    if allow_root:
        argv.append("--allow-root")
    dispatch(parser().parse_args(argv), app)
    create.assert_called_once_with(project, harness, no_config=True, session=session, from_instance=False, allow_root=allow_root)
    assert terminal.call_count == (0 if detach else 1)
    assert attach.call_args_list == ([] if detach else [((container,), {})])


@pytest.mark.parametrize(
    ("flag", "has_clone", "expected"),
    [
        ([], True, True),
        ([], False, False),
        (["--from", "host"], True, False),
        (["--from", "instance"], True, True),
        (["--from", "instance"], False, None),
    ],
)
def test_fork_clone_source(
    flag: list[str],
    has_clone: bool,
    expected: bool | None,
    project: Project,
    harness: Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = App(FakeEngine(), Store(tmp_path / "state"))
    session = Session("devbox-aabb/c", "devbox-aabb", "pi", str(project.cwd), tmp_path)
    monkeypatch.setattr(app.store, "sessions", lambda: [session])
    monkeypatch.setattr(app.store, "clones", lambda: ["devbox-aabb"] if has_clone else [])
    monkeypatch.setattr(app.store, "metadata", lambda id: {})
    monkeypatch.setattr(cli, "get_harness", lambda name: harness)
    create = Mock(return_value="devbox-ccdd")
    monkeypatch.setattr(app, "new", create)
    args = parser().parse_args(["fork", "aabb/c", "--detach", *flag])
    if expected is None:
        with pytest.raises(DevboxError, match="--from host"):
            dispatch(args, app)
        return
    dispatch(args, app)
    assert create.call_args.kwargs["from_instance"] is expected


def test_multiple_container_ids_are_resolved_before_mutation(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.rows = [
        Container("devbox-aabb", "running", "project", "pi", "now"),
        Container("devbox-ccdd", "running", "project", "pi", "now"),
    ]
    app = App(engine, Store(tmp_path))
    with pytest.raises(DevboxError, match="matches 0"):
        dispatch(parser().parse_args(["rm", "aab", "missing"]), app)
    assert not engine.removed
    dispatch(parser().parse_args(["rm", "aab", "ccd", "devbox-aabb"]), app)
    assert engine.removed == [
        "devbox-aabb",
        "devbox-ccdd",
    ]


@pytest.mark.parametrize("cancel", [False, True])
def test_missing_ids_use_multi_select(cancel: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeEngine()
    running = Container("devbox-aabb", "running", "project", "pi", "now")
    stopped = Container("devbox-ccdd", "stopped", "project", "pi", "now")
    engine.rows = [running, stopped]
    eligible = engine.rows
    picker = Mock(return_value=[] if cancel else eligible)
    monkeypatch.setattr(cli, "select_many", picker)
    dispatch(parser().parse_args(["rm"]), App(engine, Store(tmp_path)))
    picker.assert_called_once_with(eligible, "Containers", cli.container_label)
    assert engine.removed == ([] if cancel else [c.id for c in eligible])


def test_rm_accepts_stopped_containers(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.rows = [Container("devbox-aabb", "stopped", "project", "pi", "now")]
    dispatch(parser().parse_args(["rm", "aabb"]), App(engine, Store(tmp_path)))
    assert engine.removed == ["devbox-aabb"]


@pytest.mark.parametrize("action", ["stop", "resume"])
def test_removed_commands_are_rejected(action: str) -> None:
    with pytest.raises(SystemExit):
        parser().parse_args([action])


def test_attach_stopped_container_explains_runtime_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeEngine()
    engine.rows = [Container("devbox-aabb", "stopped", "project", "pi", "now")]
    monkeypatch.setattr(cli, "require_terminal", Mock())
    with pytest.raises(DevboxError, match="start it with the container runtime"):
        dispatch(parser().parse_args(["attach", "aabb"]), App(engine, Store(tmp_path)))
    assert not engine.execs and not engine.connections and not engine.runs


def test_attach_removed_instance_suggests_fork(tmp_path: Path) -> None:
    app = App(FakeEngine(), Store(tmp_path))
    id, directory = app.store.create()
    (directory / "metadata.json").write_text("{}")
    with pytest.raises(DevboxError, match="removed; use devbox fork"):
        dispatch(parser().parse_args(["attach", id]), app)


@pytest.mark.parametrize("action", ["attach", "shell"])
def test_single_container_dispatch(action: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeEngine()
    running = Container("devbox-aabb", "running", "project", "pi", "now")
    engine.rows = [running, Container("devbox-aacc", "stopped", "project", "pi", "now")]
    app = App(engine, Store(tmp_path))
    handler = Mock()
    terminal = Mock()
    monkeypatch.setattr(app, action, handler)
    monkeypatch.setattr(cli, "require_terminal", terminal)
    dispatch(parser().parse_args([action, "aabb"]), app)
    handler.assert_called_once_with(running)
    terminal.assert_called_once_with()


@pytest.mark.parametrize("json_output", [False, True])
def test_container_listing_dispatch(json_output: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    engine = FakeEngine()
    engine.rows = [
        Container("devbox-aabb", "running", "project", "pi", "now"),
        Container("devbox-ccdd", "stopped", "project", "pi", "now"),
    ]
    dispatch(
        parser().parse_args(["ls", *(["--json"] if json_output else [])]),
        App(engine, Store(tmp_path)),
    )
    output = capsys.readouterr().out
    if json_output:
        assert [row["id"] for row in json.loads(output)] == [c.id for c in engine.rows]
    else:
        assert output.splitlines() == [cli.container_label(c) for c in engine.rows]


def test_sync_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeEngine()
    first = Container("devbox-aabb", "running", "project", "pi", "now")
    second = Container("devbox-ccdd", "running", "project", "pi", "now")
    engine.rows = [first, second, replace(first, id="devbox-eeff", state="stopped")]
    app = App(engine, Store(tmp_path))
    sync = Mock(return_value=["main: up to date"])
    monkeypatch.setattr(app, "sync", sync)
    dispatch(parser().parse_args(["sync", "aabb", "-b", "main", "--branch", "other"]), app)
    sync.assert_called_once_with(first, ["main", "other"], force=False, source=None)
    sync.reset_mock()
    dispatch(parser().parse_args(["sync", "aabb", "devbox-ccdd", "aabb", "--force"]), app)
    assert sync.call_args_list == [
        call(first, [], force=True, source=None),
        call(second, [], force=True, source=None),
    ]
    sync.reset_mock()
    monkeypatch.setattr(cli, "select_many", lambda items, *a: [items[1]])
    dispatch(parser().parse_args(["sync"]), app)  # Only running containers are offered.
    sync.assert_called_once_with(second, [], force=False, source=None)


def test_sync_from_another_instance_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeEngine()
    target = Container("devbox-aabb", "running", "project", "pi", "now")
    engine.rows = [target]
    app = App(engine, Store(tmp_path))
    # The source may be a removed container: only its saved clone is needed.
    monkeypatch.setattr(app.store, "clones", lambda: ["devbox-aabb", "devbox-ccdd"])
    monkeypatch.setattr(app.store, "saved", lambda: ["devbox-aabb", "devbox-ccdd"])
    monkeypatch.setattr(app.store, "metadata", lambda id: {})
    sync = Mock(return_value=["ccdd/work: delivered as host/ccdd/work (no local branch)"])
    monkeypatch.setattr(app, "sync", sync)
    dispatch(parser().parse_args(["sync", "aabb", "--from", "ccdd", "-b", "work"]), app)
    sync.assert_called_once_with(target, ["work"], force=False, source="devbox-ccdd")
    with pytest.raises(DevboxError, match="-b"):
        dispatch(parser().parse_args(["sync", "aabb", "--from", "ccdd"]), app)


def test_sync_continues_past_a_failing_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = FakeEngine()
    first = Container("devbox-aabb", "running", "project", "pi", "now")
    second = replace(first, id="devbox-ccdd")
    engine.rows = [first, second]
    app = App(engine, Store(tmp_path))

    def sync(container: Container, branches: list[str], *, force: bool, source: str | None) -> list[str]:
        if container is first:
            raise DevboxError("detached")
        return ["main: up to date"]

    monkeypatch.setattr(app, "sync", sync)
    with pytest.raises(DevboxError, match="1 of 2 instances not synced"):
        dispatch(parser().parse_args(["sync", "aabb", "ccdd"]), app)
    assert capsys.readouterr().out.splitlines() == [
        "devbox-aabb: not synced: detached",
        "devbox-ccdd: main: up to date",
    ]


def test_kill_all_yes_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeEngine()
    engine.rows = [Container("devbox-aabb", "running", "project", "pi", "now")]
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    dispatch(parser().parse_args(["rm-all", "--yes"]), App(engine, Store(tmp_path)))
    assert engine.removed == ["devbox-aabb"]


@pytest.fixture
def fetching(project: Project, harness: Harness, tmp_path: Path) -> tuple[App, str, FakeGit]:
    """An instance whose fetch finds main and one changed branch."""
    repository = FakeGit()
    app = App(FakeEngine(), Store(tmp_path / "state"), repository)
    id = app.new(project, harness, no_config=True)
    short = id.removeprefix("devbox-")
    repository.fetched = [
        Fetched(f"refs/devbox/{id}/main", "c0", 0, False, (), None, False),
        Fetched(f"refs/devbox/{id}/feature/x", "c1", 1, False, (".devbox/Containerfile",), f"{short}/feature/x", True),
    ]
    return app, id, repository


def diffs(repository: FakeGit) -> list[tuple[object, ...]]:
    return [call[1:] for call in repository.calls if call[0] == "show_diff"]


def test_fetch_dispatch_prints_flagged_refs(fetching: tuple[App, str, FakeGit], capsys: pytest.CaptureFixture[str]) -> None:
    app, id, _ = fetching
    capsys.readouterr()
    dispatch(parser().parse_args(["fetch", id.removeprefix("devbox-")[:6]]), app)
    out = capsys.readouterr().out
    assert f"refs/devbox/{id}/feature/x  1 new commit  CHANGES .devbox/Containerfile" in out
    assert f"refs/devbox/{id}/main  0 new commits\n" in out
    assert f"local branch {id.removeprefix('devbox-')}/feature/x" in out
    assert "WARNING" not in out
    assert "Compared with the current host HEAD (merge base per branch); see devbox review." in out
    assert "git merge" not in out


def test_fetch_json_lists_every_branch_with_its_commit(
    fetching: tuple[App, str, FakeGit], capsys: pytest.CaptureFixture[str]
) -> None:
    app, id, _ = fetching
    capsys.readouterr()
    dispatch(parser().parse_args(["fetch", id, "--json"]), app)
    out = capsys.readouterr()
    short = id.removeprefix("devbox-")
    assert json.loads(out.out) == [
        # Unchanged branches stay listed, with no local branch, so callers can tell them from missing.
        {
            "ref": f"refs/devbox/{id}/main",
            "commit": "c0",
            "commits": 0,
            "rewritten": False,
            "watched": [],
            "branch": None,
            "branch_current": False,
        },
        {
            "ref": f"refs/devbox/{id}/feature/x",
            "commit": "c1",
            "commits": 1,
            "rewritten": False,
            "watched": [".devbox/Containerfile"],
            "branch": f"{short}/feature/x",
            "branch_current": True,
        },
    ]
    assert out.err == ""


def test_fetch_json_without_branches_is_an_empty_list(
    fetching: tuple[App, str, FakeGit], capsys: pytest.CaptureFixture[str]
) -> None:
    app, id, repository = fetching
    repository.fetched = []
    capsys.readouterr()
    dispatch(parser().parse_args(["fetch", id, "--json"]), app)
    out = capsys.readouterr()
    assert json.loads(out.out) == []
    assert "has no branches" in out.err


def test_fetched_label_warns_about_unpublished_and_rewritten_branches() -> None:
    branch = Fetched("refs/devbox/i/feature", "c2", 2, True, (), "i/feature", False)
    assert cli.fetched_label(branch) == (
        "refs/devbox/i/feature  2 new commits  REWRITTEN since the last fetch  "
        "WARNING: local branch i/feature not updated (checked out, changed locally, or could not be created); "
        "use refs/devbox/i/feature"
    )


def test_review_diffs_the_only_changed_branch(
    fetching: tuple[App, str, FakeGit],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app, id, repository = fetching
    monkeypatch.setattr(cli, "select", lambda *a: pytest.fail("one changed branch needs no picker"))
    dispatch(parser().parse_args(["review", id]), app)
    assert "1 new commit" in capsys.readouterr().out
    assert diffs(repository) == [(Path(app.store.metadata(id)["root"]), f"refs/devbox/{id}/feature/x")]


def test_review_matches_named_branches_and_passes_stat(fetching: tuple[App, str, FakeGit]) -> None:
    app, id, repository = fetching
    dispatch(parser().parse_args(["review", id, "main", "--stat"]), app)
    assert diffs(repository) == [(Path(app.store.metadata(id)["root"]), f"refs/devbox/{id}/main", "--stat")]


def test_review_picks_among_changed_branches(fetching: tuple[App, str, FakeGit], monkeypatch: pytest.MonkeyPatch) -> None:
    app, id, repository = fetching
    repository.fetched.append(replace(repository.fetched[1], ref=f"refs/devbox/{id}/two"))
    offered = []

    def pick(items: list, prompt: str, label: object) -> object:
        offered.extend(item.ref for item in items)
        return items[-1]

    monkeypatch.setattr(cli, "select", pick)
    dispatch(parser().parse_args(["review", id]), app)
    assert offered == [f"refs/devbox/{id}/{name}" for name in ("feature/x", "two")]
    assert diffs(repository)[0][1] == f"refs/devbox/{id}/two"


def test_show_diff_runs_git_diff_from_the_merge_base(monkeypatch: pytest.MonkeyPatch) -> None:
    execs = []
    monkeypatch.setattr("devbox.repository.os.execvpe", lambda f, argv, env: execs.append((f, argv)))
    Git(Path("/host")).show_diff("refs/devbox/i/x", "--stat")
    assert execs == [("git", ["git", "-C", "/host", "diff", "--stat", "HEAD...refs/devbox/i/x", "--"])]


def test_unknown_command_fails(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        parser().parse_args(["not-a-command"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_completion_script_does_not_create_state(
    shell: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("completion must not initialize the application or run subprocesses")

    monkeypatch.setattr("devbox.cli.App", unexpected)
    monkeypatch.setattr("devbox.cli.subprocess.run", unexpected)
    state = tmp_path / "state"
    assert main(["--state-dir", str(state), "completion", shell]) == 0
    assert "devbox" in capsys.readouterr().out
    assert not state.exists()


def test_init_creates_missing_templates_without_engine_or_state(
    repository: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("devbox.cli.App", lambda *a, **kw: pytest.fail("init needs no engine"))
    (repository / ".devbox.toml").unlink()
    (repository / "nested").mkdir()
    state = tmp_path / "state"
    assert main(["--state-dir", str(state), "init", "--project", str(repository / "nested")]) == 0
    out = capsys.readouterr().out
    assert f"Created {repository / '.devbox.toml'}" in out
    assert f"Kept existing {repository / '.devbox/Containerfile'}" in out
    assert (repository / ".devbox/Containerfile").read_text() == "FROM ubuntu:24.04\n"
    assert not state.exists()
    project = Project.discover(repository)
    assert (project.containerfile, project.context) == (
        repository / ".devbox/Containerfile",
        repository / ".devbox",
    )
    assert (project.cpus, project.memory, project.env, project.watch) == (4, "8G", {}, ())


@pytest.mark.parametrize(
    ("shell", "line", "expected"),
    [
        ("bash", "devbox n", "new"),
        ("bash", "devbox fo", "fork"),
        ("bash", "devbox cl", "cleanup"),
        ("bash", "devbox cleanup --", "--select"),
        ("bash", "devbox ", "completion"),
        ("bash", "devbox --st", "--state-dir"),
        ("bash", "devbox new --", "--detach"),
        ("bash", "devbox new --allow", "--allow-root"),
        ("bash", "devbox fork --allow", "--allow-root"),
        ("bash", "devbox completion ", "fish"),
        # Shell-specific formatting needs a smoke test, not the full parser matrix.
        ("zsh", "devbox n", "new"),
        ("fish", "devbox n", "new"),
    ],
)
def test_shell_completion(line: str, expected: str, tmp_path: Path, shell: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert expected in complete(line, tmp_path, monkeypatch, shell=shell)


def test_completion_does_not_filter_prefix_like_filenames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "n").touch()
    assert "n" in complete("devbox --state-dir ", tmp_path, monkeypatch)


def complete(line: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, shell: str = "bash") -> list[str]:
    # Argcomplete supports injectable output/exit methods: exercise main() without
    # starting another interpreter or letting os._exit() terminate pytest.
    output = StringIO()
    finder = cli.argcomplete.CompletionFinder()
    # Do not let argcomplete take ownership of pytest's fd 9 for shell debugging.
    monkeypatch.setattr(finder, "_init_debug_stream", lambda: None)
    monkeypatch.setattr(cli.argcomplete, "autocomplete", partial(finder, output_stream=output, exit_method=sys.exit))
    monkeypatch.setattr(cli, "App", lambda *a, **kw: pytest.fail("completion needs no app"))
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    for key, value in {
        "_ARGCOMPLETE": "1",
        "_ARGCOMPLETE_SHELL": shell,
        "COMP_LINE": line,
        "COMP_POINT": str(len(line)),
        "_ARGCOMPLETE_SUPPRESS_SPACE": "1",
        "XDG_STATE_HOME": str(state),
    }.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert not state.exists()
    values = output.getvalue().split("\v")
    # Zsh receives command:description pairs; compare only the inserted text.
    return [value.partition(":")[0] for value in values] if shell == "zsh" else values


def test_prefix_selection() -> None:
    assert match(["devbox-aabb", "devbox-bbcc"], "aab", "Containers", str, str) == "devbox-aabb"
    with pytest.raises(DevboxError, match="matches 2"):
        match(["aa", "ab"], "a", "Containers", str, str)


def test_missing_argument_without_terminal_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(DevboxError, match="terminal"):
        select(["pi"], "Harnesses", str)


def test_picker_uses_fzf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("devbox.cli.require_terminal", lambda: None)
    monkeypatch.setattr("devbox.cli.shutil.which", lambda _: "/bin/fzf")
    monkeypatch.setattr(
        "devbox.cli.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, "1\tsecond\n", ""),
    )
    assert select(["first", "second"], "Harnesses", str) == "second"


def test_session_listing_and_picker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session = Session("devbox-aabb/conversation", "devbox-aabb", "pi", "/project", tmp_path)
    expected = "devbox-aabb/conversation  pi  /project"
    assert session_label(session) == expected
    app = App(FakeEngine(), Store(tmp_path))
    monkeypatch.setattr(app.store, "sessions", lambda: [session])
    dispatch(parser().parse_args(["sessions"]), app)
    assert capsys.readouterr().out == expected + "\n"
    dispatch(parser().parse_args(["sessions", "--json"]), app)
    (row,) = json.loads(capsys.readouterr().out)
    assert "title" not in row
    assert row["id"] == session.id
    assert row["project"] == "/project"

    monkeypatch.setattr("devbox.cli.require_terminal", lambda: None)
    monkeypatch.setattr("devbox.cli.shutil.which", lambda _: "/bin/fzf")

    def pick(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["input"] == f"0\t{expected}\n"
        return subprocess.CompletedProcess(args, 0, f"0\t{expected}\n", "")

    monkeypatch.setattr("devbox.cli.subprocess.run", pick)

    assert match([session], None, "Sessions", lambda s: s.id, session_label) == session
    assert match([session], "aabb/conversation", "Sessions", lambda s: s.id, session_label) == session


def test_picker_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("devbox.cli.require_terminal", lambda: None)
    monkeypatch.setattr("devbox.cli.shutil.which", lambda _: "/bin/fzf")
    monkeypatch.setattr("devbox.cli.subprocess.run", lambda *a, **kw: subprocess.CompletedProcess(a, 130, "", ""))
    with pytest.raises(KeyboardInterrupt):
        select(["pi"], "Harnesses", str)


def test_unknown_harness() -> None:
    with pytest.raises(DevboxError, match="Unknown harness"):
        get_harness("not-installed")


def test_kill_all_noninteractive_requires_yes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeEngine()
    engine.rows = [Container("ours", "running", "project", "pi", "now")]
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(DevboxError, match="terminal"):
        dispatch(parser().parse_args(["rm-all"]), App(engine, Store(tmp_path)))
    assert not engine.removed


def test_cli_text_is_platform_neutral() -> None:
    text = parser().format_help()
    assert "Apple" not in text
    assert "Containerized coding harnesses" in text


def test_missing_fzf_hint_is_platform_neutral(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("devbox.cli.require_terminal", lambda: None)
    monkeypatch.setattr("devbox.cli.shutil.which", lambda _: None)
    with pytest.raises(DevboxError, match="requires fzf") as error:
        select(["first"], "Harnesses", str)
    assert "brew" not in str(error.value)


@pytest.fixture
def saved_instances(tmp_path: Path) -> Path:
    state = tmp_path / "saved"
    for id, clone in (("devbox-blue", True), ("devbox-1a2b3c4d", False)):
        directory = state / backend_name() / "instances" / id
        directory.mkdir(parents=True)
        (directory / "metadata.json").write_text("{}")
        if clone:
            (directory / "repo/.git").mkdir(parents=True)
    return state


@pytest.mark.parametrize(
    ("line", "expected", "absent"),
    [
        ("devbox attach ", {"blue", "1a2b3c4d"}, {"devbox-blue"}),
        ("devbox attach b", {"blue"}, {"1a2b3c4d"}),
        ("devbox attach devbox-b", {"devbox-blue"}, {"blue"}),
        ("devbox shell ", {"blue", "1a2b3c4d"}, {"devbox-blue"}),
        ("devbox rm blue ", {"1a2b3c4d"}, set()),
        ("devbox sync ", {"blue", "1a2b3c4d"}, {"devbox-blue"}),
        ("devbox put ", {"blue", "1a2b3c4d"}, {"devbox-blue"}),
        ("devbox get ", {"blue", "1a2b3c4d"}, {"devbox-blue"}),
        ("devbox fetch ", {"blue"}, {"1a2b3c4d"}),
        ("devbox review ", {"blue"}, {"1a2b3c4d"}),
        ("devbox land ", {"blue"}, {"1a2b3c4d"}),
    ],
)
def test_instance_id_completion(
    line: str,
    expected: set[str],
    absent: set[str],
    saved_instances: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = complete(
        f"devbox --state-dir {saved_instances} {line.removeprefix('devbox ')}",
        tmp_path,
        monkeypatch,
    )
    assert expected <= set(found)
    assert not absent & set(found)


def test_instance_id_completion_without_saved_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = complete(f"devbox --state-dir {tmp_path / 'nope'} attach ", tmp_path, monkeypatch)
    assert not [c for c in found if not c.startswith("-")]


def test_main_restores_umask(tmp_path: Path) -> None:
    before = os.umask(0o022)
    try:
        assert main(["--state-dir", str(tmp_path / "state"), "completion", "bash"]) == 0
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)


@pytest.mark.parametrize("json_output", [False, True])
def test_host_address_prints_the_bare_address_or_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], json_output: bool
) -> None:
    app = App(FakeEngine(), Store(tmp_path / "state"))
    dispatch(parser().parse_args(["host-address", *(["--json"] if json_output else [])]), app)
    out = capsys.readouterr().out
    assert (json.loads(out) if json_output else out) == ({"address": "192.168.64.1"} if json_output else "192.168.64.1\n")


def test_host_address_failure_prints_nothing_on_stdout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    engine = FakeEngine()
    engine.address = DevboxError("host-address is not supported on Podman yet")
    with pytest.raises(DevboxError, match="not supported"):
        dispatch(parser().parse_args(["host-address", "--json"]), App(engine, Store(tmp_path / "state")))
    assert capsys.readouterr().out == ""
