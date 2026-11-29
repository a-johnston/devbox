"""Instances driven by a coordinator: prepared without launching, then reached via acp or exec."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from devbox import cli
from devbox.app import App
from devbox.config import ASSETS, Harness, Project
from devbox.engine import Container
from devbox.errors import DevboxError
from devbox.state import Session, Store
from tests.fakes import AttachedRequest, FakeEngine, FakeGit


def coordinated(
    project: Project, harness: Harness, tmp_path: Path, *, launch: bool = False, no_config: bool = False
) -> tuple[App, FakeEngine, Container]:
    engine = FakeEngine()
    app = App(engine, Store(tmp_path / "state"), FakeGit())
    id = app.new(project, replace(harness, acp_command=("agent-acp", "--stdio")), no_config=no_config, launch=launch)
    engine.execs.clear()
    return app, engine, Container(id, "running", "project", harness.name, "now")


def test_unlaunched_instance_is_prepared_but_starts_nothing(project: Project, harness: Harness, tmp_path: Path) -> None:
    app, engine, container = coordinated(project, harness, tmp_path)
    directory = app.store.directory(container.id)
    assert len(engine.runs) == 1
    launch = app.store.metadata(container.id)["launch"]
    assert launch["interactive"] is False
    assert launch["acp_command"] == ["agent-acp", "--stdio"]
    # Harness configuration is still prepared for the coordinator's process.
    assert (directory / "home/.devbox/environment.md").is_file()
    assert (directory / "home" / harness.session_dir).is_dir()
    assert not engine.execs


def test_launched_instance_records_interactive_policy(project: Project, harness: Harness, tmp_path: Path) -> None:
    app, _, container = coordinated(project, harness, tmp_path, launch=True)
    assert app.store.metadata(container.id)["launch"]["interactive"] is True


def test_attach_refuses_a_coordinated_instance(project: Project, harness: Harness, tmp_path: Path) -> None:
    app, engine, container = coordinated(project, harness, tmp_path)
    with pytest.raises(DevboxError, match="without launching.*devbox fork"):
        app.attach(container)
    # Recovery would otherwise resume the coordinator's transcript as a second writer.
    assert not engine.execs and not engine.connections


@pytest.mark.parametrize("session", [False, True])
def test_only_new_harness_conversations_skip_launching(project: Project, harness: Harness, tmp_path: Path, session: bool) -> None:
    app = App(FakeEngine(), Store(tmp_path / "state"), FakeGit())
    forked = Session("devbox-red/abc", "devbox-red", harness.name, "project", tmp_path / "abc.jsonl") if session else None
    with pytest.raises(DevboxError, match="without launching"):
        app.new(project, harness if session else None, session=forked, launch=False)
    assert not app.engine.runs  # ty: ignore[unresolved-attribute]


@pytest.mark.parametrize("no_config", [False, True])
def test_acp_uses_saved_policy_and_forwards_secrets_only_to_the_server(
    project: Project, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_config: bool
) -> None:
    harness = replace(harness, secrets=("TEST_TOKEN",))
    app, engine, container = coordinated(project, harness, tmp_path, no_config=no_config)
    monkeypatch.setenv("TEST_TOKEN", "token-value-1234")
    app.acp(container)
    assert engine.attached == [
        AttachedRequest(
            container.id,
            ("agent-acp", "--stdio"),
            str(project.workdir),
            {} if no_config else {"TEST_TOKEN": "token-value-1234"},
            False,
        )
    ]
    assert "token-value-1234" not in json.dumps(app.store.metadata(container.id))


def test_acp_ignores_profile_changes_after_creation(project: Project, harness: Harness, tmp_path: Path) -> None:
    app, engine, container = coordinated(project, harness, tmp_path)
    metadata_path = app.store.directory(container.id) / "metadata.json"
    metadata = json.loads(metadata_path.read_text())
    del metadata["launch"]["acp_command"]
    metadata_path.write_text(json.dumps(metadata))
    with pytest.raises(DevboxError, match="created before ACP support"):
        app.acp(container)
    assert not engine.attached


def test_acp_requires_an_acp_command(project: Project, harness: Harness, tmp_path: Path) -> None:
    engine = FakeEngine()
    app = App(engine, Store(tmp_path / "state"), FakeGit())
    id = app.new(project, replace(harness, acp_command=()))
    with pytest.raises(DevboxError, match="has no acp_command"):
        app.acp(Container(id, "running", "project", harness.name, "now"))
    assert not engine.attached


def test_acp_and_exec_require_a_running_instance(project: Project, harness: Harness, tmp_path: Path) -> None:
    app, engine, container = coordinated(project, harness, tmp_path)
    stopped = replace(container, state="stopped")
    with pytest.raises(DevboxError, match="stopped"):
        app.acp(stopped)
    with pytest.raises(DevboxError, match="stopped"):
        app.exec_command(stopped, ["true"])
    assert not engine.attached


@pytest.mark.parametrize("tty", [False, True])
def test_exec_runs_in_the_workdir_without_credentials(
    project: Project, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tty: bool
) -> None:
    harness = replace(harness, secrets=("TEST_TOKEN",))
    monkeypatch.setenv("TEST_TOKEN", "token-value-1234")
    app, engine, container = coordinated(project, harness, tmp_path)
    app.exec_command(container, ["git", "rev-parse", "HEAD"], tty=tty)
    assert engine.attached == [AttachedRequest(container.id, ("git", "rev-parse", "HEAD"), str(project.workdir), None, tty)]
    with pytest.raises(DevboxError, match="needs a command"):
        app.exec_command(container, [])


def test_claude_profile_serves_acp_with_the_host_matched_install() -> None:
    claude = Harness.load(ASSETS / "harnesses/claude")
    # The adapter has no flag for devbox's instructions; the wrapper injects them into each session.
    assert claude.acp_command == (
        "devbox-claude-acp",
        "--append-system-prompt",
        "/home/agent/.devbox/environment.md",
    )
    assert claude.env["CLAUDE_CODE_EXECUTABLE"] == "/usr/local/bin/claude"
    containerfile = (claude.directory / "Containerfile").read_text()
    assert "claude-agent-acp" in containerfile
    assert "devbox-claude-acp" in containerfile


def test_pi_profile_serves_acp_through_the_shared_auth_launcher() -> None:
    pi = Harness.load(ASSETS / "harnesses/pi")
    # Plain `pi` cannot select devbox's shared credential store; the launcher can.
    assert pi.acp_command[:2] == ("devbox-pi", "--acp")
    assert pi.acp_command[2:] == pi.command[1:]  # The same appended devbox instructions.
    assert "@agentclientprotocol/sdk@" in (pi.directory / "Containerfile").read_text()


# CLI handlers, with App stubbed.


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *methods: str) -> tuple[App, Container, dict[str, Mock]]:
    engine = FakeEngine()
    running = Container("devbox-aabb", "running", "project", "pi", "now")
    engine.rows = [running, Container("devbox-aacc", "stopped", "project", "pi", "now")]
    app = App(engine, Store(tmp_path))
    mocks = {name: Mock() for name in methods}
    for name, mock in mocks.items():
        monkeypatch.setattr(app, name, mock)
    return app, running, mocks


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["exec", "aabb", "ls", "-la"], (["ls", "-la"], False)),
        (["exec", "aabb", "--", "-weird", "--tty"], (["-weird", "--tty"], False)),
        (["exec", "-t", "aabb", "bash"], (["bash"], True)),
    ],
)
def test_exec_dispatch(
    argv: list[str], expected: tuple[list[str], bool], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, running, mocks = _app(tmp_path, monkeypatch, "exec_command")
    terminal = Mock()
    monkeypatch.setattr(cli, "require_terminal", terminal)
    cli.dispatch(cli.parser().parse_args(argv), app)
    command, tty = expected
    mocks["exec_command"].assert_called_once_with(running, command, tty=tty)
    assert terminal.call_count == int(tty)


def test_acp_dispatch_never_needs_a_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, running, mocks = _app(tmp_path, monkeypatch, "acp")
    monkeypatch.setattr(cli, "require_terminal", Mock(side_effect=AssertionError("stdio is the protocol")))
    cli.dispatch(cli.parser().parse_args(["acp", "aabb"]), app)
    mocks["acp"].assert_called_once_with(running)


@pytest.mark.parametrize("action", ["exec", "acp"])
def test_acp_and_exec_require_an_explicit_id(action: str) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.parser().parse_args([action])
    assert exc.value.code == 2


def test_new_no_launch_implies_detach(
    project: Project, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, running, mocks = _app(tmp_path, monkeypatch, "new", "attach")
    mocks["new"].return_value = running.id
    monkeypatch.setattr(cli, "require_terminal", Mock(side_effect=AssertionError("no terminal needed")))
    monkeypatch.setattr(cli, "get_harness", lambda name: harness)
    cli.dispatch(cli.parser().parse_args(["new", "pi", "--project", str(project.cwd), "--no-launch"]), app)
    mocks["new"].assert_called_once_with(project, harness, no_config=False, allow_root=False, launch=False)
    mocks["attach"].assert_not_called()


def test_new_shell_rejects_no_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _, mocks = _app(tmp_path, monkeypatch, "new")
    with pytest.raises(DevboxError, match="needs a harness"):
        cli.dispatch(cli.parser().parse_args(["new", "shell", "--no-launch"]), app)
    mocks["new"].assert_not_called()
