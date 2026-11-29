"""Host-side Claude Code adaptations: plugin lists, settings cleanup and resume placement."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# These run host commands or refer to host paths. The image's prepared plugin directory
# records the marketplaces it installed, so the host's extra marketplaces are not needed.
HOST_SETTINGS = (
    "apiKeyHelper",
    "awsAuthRefresh",
    "awsCredentialExport",
    "otelHeadersHelper",
    "hooks",
    "statusLine",
    "extraKnownMarketplaces",
)
NAME = r"[A-Za-z0-9_.-]+"


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError
        return data
    except ValueError:
        raise ValueError(f"Claude {path.name} is invalid; fix it or use --no-config") from None


def _marketplace_source(entry: Any) -> str | None:
    """A `claude plugin marketplace add` argument for a remote marketplace, or None to skip it."""
    source = entry.get("source") if isinstance(entry, dict) else None
    if not isinstance(source, dict):
        return None
    kind, repo, url = source.get("source"), source.get("repo"), source.get("url")
    if kind == "github" and source.keys() == {"source", "repo"} and isinstance(repo, str):
        return repo if re.fullmatch(f"{NAME}/{NAME}", repo) else None
    if kind not in ("git", "url") or source.keys() != {"source", "url"} or not isinstance(url, str):
        return None
    if not url.startswith(("https://", "http://")):
        return None
    # Declarations are visible in image layers: refuse to bake URL credentials.
    parts = urlsplit(url)
    if parts.username or parts.password or parts.query or any(c.isspace() for c in url):
        raise ValueError(f"Refusing to bake marketplace source into an image: {url!r}")
    return url


def build_files(seed_dir: Path) -> dict[str, str]:
    """Enabled plugins from remote marketplaces, to install into the image; never settings or auth."""
    path = seed_dir / "settings.json"
    if path.is_symlink() or not path.is_file():
        return {}
    settings = _json(path)
    known = seed_dir / "plugins/known_marketplaces.json"
    marketplaces = {}
    extra = settings.get("extraKnownMarketplaces")
    if isinstance(extra, dict):
        marketplaces.update(extra)
    if not known.is_symlink() and known.is_file():
        marketplaces.update(_json(known))
    enabled = settings.get("enabledPlugins")
    sources, plugins = set(), set()
    for plugin, on in enabled.items() if isinstance(enabled, dict) else ():
        if on is not True or not re.fullmatch(f"{NAME}@{NAME}", plugin):
            continue
        source = _marketplace_source(marketplaces.get(plugin.split("@")[1]))
        if source:
            sources.add(source)
            plugins.add(plugin)
    return {
        "claude-marketplaces.txt": "".join(f"{source}\n" for source in sorted(sources)),
        "claude-plugins.txt": "".join(f"{plugin}\n" for plugin in sorted(plugins)),
    }


def adapt_seed(state_dir: Path) -> list[str]:
    """Skip first-run login so a stored token applies; drop host-specific settings."""
    # Onboarding insists on its own login flow even when CLAUDE_CODE_OAUTH_TOKEN is set.
    # Without a token, Claude still starts and offers /login.
    (state_dir / ".claude.json").write_text('{"hasCompletedOnboarding": true}\n')
    path = state_dir / "settings.json"
    if not path.is_file():
        return []
    data = _json(path)
    notes = []
    for key in HOST_SETTINGS:
        if data.pop(key, None) is not None:
            notes.append(f"omitted host-specific setting {key}")
    permissions = data.get("permissions")
    if isinstance(permissions, dict) and permissions.pop("additionalDirectories", None):
        notes.append("omitted host-specific setting permissions.additionalDirectories")
    path.write_text(json.dumps(data, indent=2) + "\n")
    return notes


def trust_project(state_dir: Path, cwd: str) -> None:
    """Pre-accept the folder trust and bypass-permissions prompts: the container is the boundary."""
    state_dir.mkdir(parents=True, exist_ok=True)
    for name, update in (
        (
            ".claude.json",
            lambda data: data.setdefault("projects", {}).setdefault(cwd, {}).update(hasTrustDialogAccepted=True),
        ),
        ("settings.json", lambda data: data.update(skipDangerousModePermissionPrompt=True)),
    ):
        path = state_dir / name
        try:
            data = json.loads(path.read_text()) if path.is_file() else {}
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ValueError(f"Claude {name} is invalid; fix it or use --no-config")
        update(data)
        path.write_text(json.dumps(data, indent=2) + "\n")


def resume_file(session_id: str, cwd: str) -> str:
    """Claude looks up --resume IDs in the project directory keyed by the working directory."""
    return f".claude/projects/{re.sub(r'[^A-Za-z0-9]', '-', cwd)}/{session_id}.jsonl"
