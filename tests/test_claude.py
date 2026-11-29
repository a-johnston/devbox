import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from devbox.app import App
from devbox.config import ASSETS, Harness, Project
from devbox.errors import DevboxError
from devbox.state import Session, Store, build_files, seed_config, shared_config
from tests.fakes import FakeEngine, FakeGit


@pytest.fixture
def claude(tmp_path: Path) -> Harness:
    return replace(
        Harness.load(ASSETS / "harnesses/claude"),
        seed_dir=tmp_path / "host-config",
        version_command=(),
        secrets=(),
    )


@pytest.mark.parametrize("no_config", [False, True])
def test_new_skips_permission_prompts(project: Project, claude: Harness, tmp_path: Path, no_config: bool) -> None:
    engine = FakeEngine()
    App(engine, Store(tmp_path / "state"), FakeGit()).new(project, claude, no_config=no_config)
    assert engine.execs[-1].args[-4:] == (
        "claude",
        "--dangerously-skip-permissions",
        "--append-system-prompt-file",
        "/home/agent/.devbox/environment.md",
    )


def test_seed_drops_host_specific_settings(tmp_path: Path, claude: Harness) -> None:
    claude.seed_dir.mkdir()
    (claude.seed_dir / "settings.json").write_text(
        json.dumps(
            {
                "model": "opus",
                "enabledPlugins": {"superpowers@official": True},
                "extraKnownMarketplaces": {"side": {"source": {"source": "github", "repo": "a/b"}}},
                "hooks": {"Stop": []},
                "statusLine": {"command": "~/bin/status"},
                "apiKeyHelper": "/usr/local/bin/key",
                "permissions": {"allow": ["Bash(ls)"], "additionalDirectories": ["/Users/a"]},
            }
        )
    )
    (claude.seed_dir / "CLAUDE.md").write_text("instructions")
    (claude.seed_dir / ".claude.json").write_text('{"mcpServers": {"host": {}}}')
    home = tmp_path / "home"
    messages = seed_config(claude, home)
    assert "omitted host-specific setting hooks" in messages
    assert "omitted host-specific setting permissions.additionalDirectories" in messages
    settings = json.loads((home / ".claude/settings.json").read_text())
    assert settings == {
        "model": "opus",
        "enabledPlugins": {"superpowers@official": True},
        "permissions": {"allow": ["Bash(ls)"]},
    }
    assert (home / ".claude/CLAUDE.md").read_text() == "instructions"
    # The host's global config (projects, MCP servers) is never copied.
    assert json.loads((home / ".claude/.claude.json").read_text()) == {"hasCompletedOnboarding": True}


def test_invalid_settings_fail(tmp_path: Path, claude: Harness) -> None:
    claude.seed_dir.mkdir()
    (claude.seed_dir / "settings.json").write_text("[]")
    with pytest.raises(DevboxError, match="settings.json is invalid"):
        seed_config(claude, tmp_path / "home")


def write_plugin_config(seed_dir: Path, settings: dict[str, object], marketplaces: dict[str, object]) -> Path:
    (seed_dir / "plugins").mkdir(parents=True)
    (seed_dir / "settings.json").write_text(json.dumps(settings))
    path = seed_dir / "plugins/known_marketplaces.json"
    path.write_text(json.dumps({name: {"source": source} for name, source in marketplaces.items()}))
    return path


def test_build_files_lists_remote_marketplace_plugins(claude: Harness) -> None:
    write_plugin_config(
        claude.seed_dir,
        {
            "enabledPlugins": {
                "superpowers@official": True,
                "lsp@official": False,
                "local@mine": True,
                "orphan@gone": True,
                "extra@side": True,
                "bad id@official": True,
                "pinned@ref": True,
            },
            "extraKnownMarketplaces": {"side": {"source": {"source": "git", "url": "https://example.com/m.git"}}},
        },
        {
            "official": {"source": "github", "repo": "anthropics/claude-plugins-official"},
            "mine": {"source": "directory", "path": "/Users/a/m"},
            "ref": {"source": "github", "repo": "a/b", "ref": "v1"},
        },
    )
    assert build_files(claude) == {
        "claude-marketplaces.txt": "anthropics/claude-plugins-official\nhttps://example.com/m.git\n",
        "claude-plugins.txt": "extra@side\nsuperpowers@official\n",
    }
    assert build_files(claude, no_config=True) == {}


def test_build_files_without_plugins(claude: Harness) -> None:
    claude.seed_dir.mkdir()
    (claude.seed_dir / "settings.json").write_text('{"model": "opus"}')
    assert build_files(claude) == {"claude-marketplaces.txt": "", "claude-plugins.txt": ""}


@pytest.mark.parametrize("url", ["https://token@example.com/m.git", "https://example.com/m.git?t=1", "https://example.com/a b"])
def test_build_files_refuses_secret_marketplace_urls(claude: Harness, url: str) -> None:
    write_plugin_config(claude.seed_dir, {"enabledPlugins": {"p@m": True}}, {"m": {"source": "url", "url": url}})
    with pytest.raises(DevboxError, match="Refusing to bake"):
        build_files(claude)


def test_build_files_ignores_symlinked_and_rejects_invalid_marketplaces(claude: Harness, tmp_path: Path) -> None:
    path = write_plugin_config(claude.seed_dir, {"enabledPlugins": {"p@m": True}}, {"m": {"source": "github", "repo": "a/b"}})
    real = tmp_path / "real.json"
    path.rename(real)
    path.symlink_to(real)
    assert build_files(claude) == {"claude-marketplaces.txt": "", "claude-plugins.txt": ""}
    path.unlink()
    path.write_text("[")
    with pytest.raises(DevboxError, match="is invalid"):
        build_files(claude)


def test_sessions_exclude_subagent_transcripts(tmp_path: Path, claude: Harness) -> None:
    store = Store(tmp_path)
    id, directory = store.create()
    (directory / "metadata.json").write_text(
        json.dumps(
            {
                "harness": "claude",
                "project": "/project",
                "session_dir": claude.session_dir,
                "session_glob": claude.session_glob,
            }
        )
    )
    project = directory / "home/.claude/projects/-project"
    (project / "abc/subagents").mkdir(parents=True)
    (project / "abc.jsonl").write_text('{"type":"last-prompt","sessionId":"abc"}\n')
    (project / "abc/subagents/agent-1.jsonl").write_text('{"sessionId":"abc"}\n')
    assert [session.id for session in store.sessions()] == [f"{id}/abc"]


def test_resume_places_snapshot_by_id_and_forks(project: Project, claude: Harness, tmp_path: Path) -> None:
    engine = FakeEngine()
    app = App(engine, Store(tmp_path / "state"), FakeGit())
    original_id, original = app.store.create()
    (original / "metadata.json").write_text("{}")
    source = original / "home/source.jsonl"
    source.write_text('{"sessionId":"abc"}\n')
    session = Session(f"{original_id}/abc", original_id, "claude", str(project.cwd), source)
    id = app.new(project, claude, no_config=True, session=session)
    home = app.store.directory(id) / "home"
    key = "".join(c if c.isalnum() else "-" for c in str(project.workdir))
    assert (home / f".claude/projects/{key}/abc.jsonl").read_text() == source.read_text()
    assert "--dangerously-skip-permissions" in engine.execs[-1].args
    assert engine.execs[-1].args[-3:] == ("--resume", "abc", "--fork-session")


def test_claude_never_copies_the_host_login() -> None:
    assert ".credentials.json" not in Harness.load(ASSETS / "harnesses/claude").seed_files


def test_instances_share_a_devbox_only_login(project: Project, claude: Harness, tmp_path: Path) -> None:
    claude.seed_dir.mkdir()
    (claude.seed_dir / ".credentials.json").write_text('"host refresh token"')
    engine = FakeEngine()
    app = App(engine, Store(tmp_path / "state"), FakeGit())
    for _ in range(2):
        app.new(project, claude)
    shared = shared_config(claude)["auth"]
    assert shared == tmp_path / "config/devbox/shared/claude/auth"
    assert list(shared.iterdir()) == []
    for run in engine.runs:
        assert run.binds[-1] == (str(shared), "/home/agent/.devbox/claude-auth")
        # Claude's refresh locks sit inside and beside the store: both must be on the mount.
        store = PurePosixPath(run.env["CLAUDE_SECURESTORAGE_CONFIG_DIR"])
        assert store.parent == PurePosixPath("/home/agent/.devbox/claude-auth")


def test_no_config_keeps_a_private_login(project: Project, claude: Harness, tmp_path: Path) -> None:
    engine = FakeEngine()
    App(engine, Store(tmp_path / "state"), FakeGit()).new(project, claude, no_config=True)
    assert all("claude-auth" not in target for _, target in engine.runs[0].binds)
    assert not (tmp_path / "config/devbox/shared").exists()


@pytest.mark.parametrize("no_config", [False, True])
def test_new_trusts_project_and_skips_bypass_warning(project: Project, claude: Harness, tmp_path: Path, no_config: bool) -> None:
    app = App(FakeEngine(), Store(tmp_path / "state"), FakeGit())
    claude.seed_dir.mkdir()
    (claude.seed_dir / "settings.json").write_text('{"model": "opus"}')
    id = app.new(project, claude, no_config=no_config)
    state = app.store.directory(id) / "home/.claude"
    config = json.loads((state / ".claude.json").read_text())
    assert config["projects"][str(project.workdir)]["hasTrustDialogAccepted"] is True
    settings = json.loads((state / "settings.json").read_text())
    assert settings["skipDangerousModePermissionPrompt"] is True
    assert settings.get("model") == (None if no_config else "opus")


@pytest.mark.skipif(shutil.which("node") is None, reason="ACP wrapper tests require Node.js")
def test_claude_acp_wrapper() -> None:
    tests = Path(__file__).parent / "claude/acp-wrapper.test.mjs"
    result = subprocess.run(["node", "--test", str(tests)], capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("no_config", [False, True])
def test_build_context_carries_plugin_lists(
    project: Project, claude: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_config: bool
) -> None:
    write_plugin_config(
        claude.seed_dir,
        {"enabledPlugins": {"superpowers@official": True}},
        {"official": {"source": "github", "repo": "anthropics/claude-plugins-official"}},
    )
    engine = FakeEngine()
    build = engine.build
    seen = []

    def inspect(tag: str, file: Path, context: Path, args: dict[str, str], **kwargs: Any) -> None:
        if "PREPARE_REVISION" in args:
            seen.append((context / "claude-plugins.txt").read_text())
            assert (context / "claude-marketplaces.txt").is_file()
            assert not any(p.name in ("settings.json", "known_marketplaces.json") for p in context.rglob("*"))
        build(tag, file, context, args, **kwargs)

    monkeypatch.setattr(engine, "build", inspect)
    App(engine, Store(tmp_path / "state"), FakeGit()).build(project, claude, no_config=no_config)
    assert seen == ["" if no_config else "superpowers@official\n"]
    assert claude.prepared_dirs == (".claude/plugins",)


def test_plugin_install_skips_failures(tmp_path: Path) -> None:
    bin = tmp_path / "bin"
    bin.mkdir()
    log = tmp_path / "calls"
    fake = bin / "claude"
    fake.write_text(f'#!/bin/sh\necho "$*" >> {log}\ncase "$*" in *bad*) exit 1;; esac\n')
    fake.chmod(0o755)
    (tmp_path / "markets.txt").write_text("bad/market\nhttps://example.com/it's.git\n")
    (tmp_path / "plugins.txt").write_text("bad@m\ngood@m\n")
    script = ASSETS / "harnesses/claude/install-plugins.sh"
    result = subprocess.run(
        ["sh", str(script), str(tmp_path / "markets.txt"), str(tmp_path / "plugins.txt")],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin}:/usr/bin:/bin"},
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "plugin marketplace add bad/market",
        "plugin marketplace add https://example.com/it's.git",
        "plugin install bad@m",
        "plugin install good@m",
    ]
    assert "skipped Claude marketplace bad/market" in result.stderr
    assert "skipped Claude plugin bad@m" in result.stderr
