# Claude Marketplace Plugins Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Claude images install the host's enabled plugins from remote marketplaces, and instances keep `enabledPlugins`, mirroring Pi's package import.

**Architecture:** The Claude profile's `hooks.build_files` turns host `settings.json` + `plugins/known_marketplaces.json` into two flat build-context lists. The Claude Containerfile installs them into the prepared directory `/opt/devbox/prepared/.claude/plugins`, which devbox already symlinks into each home. `adapt_seed` stops stripping `enabledPlugins`.

**Tech Stack:** Python 3.12 (profile hooks, pytest), Containerfile, Claude Code CLI (`claude plugin marketplace add`, `claude plugin install`).

**Spec:** `docs/superpowers/specs/2026-11-29-claude-plugins-design.md`

## Global Constraints

- No new options in `.devbox.toml`, `config.toml` or the hook interface; only `src/devbox/assets/harnesses/claude/*`, tests and docs change.
- Build files are flat names without a leading dot (`state.build_files` enforces this).
- No credentials in image layers: refuse sources with URL userinfo, a query, or whitespace (`ValueError`), as `pi/hooks.py` does.
- `--no-config` yields no plugin files (already handled by `state.build_files`).
- Output is sorted and deduplicated so the prepared image key only changes when the plugin set changes.
- Never pass `-y`/`--accept-command` to `claude plugin install`: marketplace-declared commands must not be auto-accepted.

## Review Focus

- Host `settings.json` without `enabledPlugins`, or no `plugins/known_marketplaces.json` (fresh Claude install): no plugins, no error. Tested in Task 1.
- A plugin enabled on the host whose marketplace is local (`directory`/`file` source) or missing from the marketplace file: skipped, and the rest still installed. Tested in Task 1.
- `known_marketplaces.json` that's a symlink or invalid JSON: symlink → ignored; invalid → the "fix it or use `--no-config`" error. Tested in Task 1.
- Plugin ids or repo names containing whitespace/shell metacharacters would break the `xargs` install: skipped by id/repo validation. Tested in Task 1.
- A plugin enabled in settings but not installed in the image (local marketplace) must not stop Claude from starting. Checked by hand in Task 3.

---

### Task 1: Derive plugin lists from host config

**Files:**
- Modify: `src/devbox/assets/harnesses/claude/hooks.py`
- Test: `tests/test_claude.py`

**Interfaces:**
- Produces: `build_files(seed_dir: Path) -> dict[str, str]` returning exactly the keys `"claude-marketplaces.txt"` (one `marketplace add` source per line) and `"claude-plugins.txt"` (one `<plugin>@<marketplace>` id per line), each sorted, newline-terminated per line, `""` when empty. Returns `{}` only when `settings.json` is missing or a symlink.
- Rules:
  - Plugins: `enabledPlugins` entries whose value is exactly `True` and whose id matches `[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+`.
  - Marketplace lookup by the id's suffix: first `plugins/known_marketplaces.json` (`{name: {"source": {...}}}`), then `extraKnownMarketplaces` in settings (same `{name: {"source": {...}}}` shape).
  - `{"source": "github", "repo": R}` → `R` when `R` matches `[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+`; `{"source": "git" | "url", "url": U}` → `U` when it starts with `https://` or `http://`. Any other source type, or extra keys (`ref`, `path`, `sparsePaths`…), → plugin skipped.
  - URL with userinfo, query or whitespace → `ValueError("Refusing to bake marketplace source into an image: …")`.
  - `HOST_SETTINGS` loses `"enabledPlugins"`; `adapt_seed` is otherwise unchanged.

- [ ] **Step 1: Write the failing tests** in `tests/test_claude.py`, using the existing `claude` fixture and `devbox.state.build_files`. Write host files into `claude.seed_dir` (`settings.json`, `plugins/known_marketplaces.json`).

```python
def test_build_files_lists_remote_marketplace_plugins(claude: Harness) -> None:
    # settings: enabledPlugins = {"superpowers@official": True, "lsp@official": False,
    #   "local@mine": True, "orphan@gone": True, "extra@side": True, "bad id@official": True}
    # known_marketplaces: official={"source":"github","repo":"anthropics/claude-plugins-official"},
    #   mine={"source":"directory","path":"/Users/a/m"}
    # settings.extraKnownMarketplaces: side={"source":{"source":"git","url":"https://example.com/m.git"}}
    assert build_files(claude) == {
        "claude-marketplaces.txt": "anthropics/claude-plugins-official\nhttps://example.com/m.git\n",
        "claude-plugins.txt": "extra@side\nsuperpowers@official\n",
    }
    assert build_files(claude, no_config=True) == {}

def test_build_files_without_plugins(claude: Harness) -> None:
    # settings.json {"model": "opus"}, no plugins dir
    assert build_files(claude) == {"claude-marketplaces.txt": "", "claude-plugins.txt": ""}

@pytest.mark.parametrize("url", ["https://token@example.com/m.git", "https://example.com/m.git?t=1", "https://example.com/a b"])
def test_build_files_refuses_secret_marketplace_urls(claude: Harness, url: str) -> None:
    # one enabled plugin whose marketplace is {"source":"url","url": url}
    with pytest.raises(DevboxError, match="Refusing to bake"):
        build_files(claude)

def test_build_files_ignores_symlinked_and_rejects_invalid_marketplaces(claude: Harness, tmp_path: Path) -> None:
    # known_marketplaces.json as a symlink to a valid file → plugin skipped (empty lists);
    # then a regular file containing "[" → DevboxError match "is invalid"
```

Extend `test_seed_drops_host_specific_settings`: add `"enabledPlugins": {"superpowers@official": True}` and `"extraKnownMarketplaces": {...}` to the host settings; the expected seeded settings gain `"enabledPlugins": {"superpowers@official": True}` and still have no `extraKnownMarketplaces`.

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_claude.py -v`
Expected: the new tests FAIL (`build_files` returns `{}`), and the seed test fails on the missing `enabledPlugins`.

- [ ] **Step 3: Implement `build_files` and the `HOST_SETTINGS` change** in `claude/hooks.py`. Reuse the module's JSON loading/"is invalid" error style; parse `known_marketplaces.json` only if it's a regular non-symlink file.

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/test_claude.py -v` then `uv run pytest`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add src/devbox/assets/harnesses/claude/hooks.py tests/test_claude.py
git commit -m "Derive Claude marketplace plugin lists from host config"
```

### Task 2: Install the plugins into the Claude image

**Files:**
- Modify: `src/devbox/assets/harnesses/claude/profile.toml`, `src/devbox/assets/harnesses/claude/Containerfile`
- Create: `src/devbox/assets/harnesses/claude/claude-marketplaces.txt`, `src/devbox/assets/harnesses/claude/claude-plugins.txt` (empty placeholders, like `pi/package-sources.txt`)
- Modify docs: `README.md` ("Config and Credentials"), `src/devbox/assets/harnesses/README.md` (Claude mention under `build_files`/prepared dirs, if it names Pi's packages only)
- Test: `tests/test_claude.py`

**Interfaces:**
- Consumes: Task 1's file names `claude-marketplaces.txt`, `claude-plugins.txt`.
- Produces: `prepared_dirs = [".claude/plugins"]` in the Claude profile.

- [ ] **Step 1: Write the failing test** `test_build_context_carries_plugin_lists` in `tests/test_claude.py`. Model it on `test_build_context_never_contains_private_settings` in `tests/test_preparation.py`: host settings with one github plugin, `App(FakeEngine(), …).build(project, claude)`, and in the patched `build` for the step with `"PREPARE_REVISION" in args`, assert `(context / "claude-plugins.txt").read_text() == "superpowers@official\n"` and that no `settings.json`/`known_marketplaces.json` is in the context. Also assert `claude.prepared_dirs == (".claude/plugins",)`.

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/test_claude.py::test_build_context_carries_plugin_lists -v`
Expected: FAIL (no `PREPARE_REVISION` step / no prepared dir).

- [ ] **Step 3: Implement.** Add `prepared_dirs` to the profile. Append to the Containerfile, after the ACP steps:

```dockerfile
# Replaced in the build context by hooks.build_files unless --no-config is used.
COPY claude-marketplaces.txt claude-plugins.txt /tmp/
# Explicit builds refresh plugins; normal launches reuse this image.
ARG PREPARE_REVISION=initial
RUN echo "Preparing Claude plugins: ${PREPARE_REVISION}" \
    && export CLAUDE_CONFIG_DIR=/opt/devbox/prepared/.claude \
    && mkdir -p "$CLAUDE_CONFIG_DIR/plugins" \
    && xargs -r -n1 claude plugin marketplace add < /tmp/claude-marketplaces.txt \
    && xargs -r -n1 claude plugin install < /tmp/claude-plugins.txt \
    && rm -rf /tmp/claude-marketplaces.txt /tmp/claude-plugins.txt /root/.npm \
    && chown -R agent:agent /opt/devbox/prepared
```

Update the README sentence "Pi installs portable npm/git package declarations from host settings. Host-specific settings, local packages and Claude hooks/plugins are omitted." to say that Claude installs enabled plugins from GitHub/git/URL marketplaces the same way, refreshed by `devbox build`, while local packages/marketplaces, Claude hooks, status line, commands, skills and MCP servers are omitted.

- [ ] **Step 4: Run the tests**

Run: `uv run pytest`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add src/devbox/assets/harnesses/claude tests/test_claude.py README.md src/devbox/assets/harnesses/README.md
git commit -m "Install host marketplace plugins into Claude images"
```

### Task 3: Real-container check and hooks

**Files:** none expected; fix in Task 1/2 files if the check fails.

- [ ] **Step 1: Build and launch** from the worktree: `uv run devbox build claude`, then `uv run devbox new claude --detach`.
Expected: the build log shows `Preparing Claude plugins` and installs `superpowers@claude-plugins-official`; the instance is created.

- [ ] **Step 2: Inspect** with `uv run devbox exec <id> claude plugin list` and `uv run devbox exec <id> ls -l /home/agent/.claude/plugins`.
Expected: superpowers is listed as installed and enabled; `plugins` is a symlink to `/opt/devbox/prepared/.claude/plugins`. `rust-analyzer-lsp` is disabled on the host, so it isn't installed.

- [ ] **Step 3: Check an enabled-but-missing plugin.** Run `uv run devbox exec <id> -- claude -p "say ok" --settings '{"enabledPlugins":{"missing@nowhere":true}}'` (or edit the instance's settings).
Expected: Claude still answers; at most a warning. If it fails, note it and stop to ask the user.

- [ ] **Step 4: Remove the test instance** (`uv run devbox rm <id>`), then run `uv run prek run --all-files`.
Expected: all hooks pass.

- [ ] **Step 5: Amend fixes into the matching commit if any were needed; commit the spec update and plan.**

```bash
git add docs/superpowers
git commit -m "Plan: install host marketplace plugins in Claude instances"
```
