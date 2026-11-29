# Claude instances install the host's marketplace plugins

## Intent

Pi instances already install the portable packages declared in the host's Pi settings. Claude
instances drop every plugin setting, so plugins used on the host (e.g. `superpowers`) are missing
in containers. Bring Claude to parity for plugins that come from a remote marketplace.

## Goals

- Plugins enabled on the host (`enabledPlugins` entries set to `true` in `~/.claude/settings.json`)
  whose marketplace is remote are installed into Claude images and enabled in each instance.
- Same controls as Pi: `--no-config` skips the import; disabling a plugin on the host, or a user
  profile override in `~/.config/devbox/harnesses/claude/`, changes what is imported.

## Non-goals

- Host hooks, `statusLine`, user `commands/`, `skills/`, `agents/` and MCP servers. They call host
  scripts or tools and aren't needed in a container that runs without permission prompts.
- A per-plugin include/exclude option in `~/.config/devbox/config.toml` (approach B below). It can be
  added later without reworking this.
- Pinning plugin versions to the host's installed commits.

## Anti-goals

- No new options in the project manifest (`.devbox.toml`): harness configuration belongs to the
  harness profile, not the project layer.
- No credentials in image layers, and no copying the host's plugin cache or install records.

## Approaches

- **A. Mirror Pi's package import (chosen).** `hooks.build_files` derives a plugin list from host
  config; the Containerfile installs it into a prepared directory; `adapt_seed` keeps the matching
  `enabledPlugins`. No new config surface, same behavior as Pi.
- **B. A plus a filter in `~/.config/devbox/config.toml`.** Needs user config passed to profile hooks,
  a hook interface change and `App` plumbing, for a need that doesn't exist yet.
- **C. An explicit plugin list in config, ignoring the host.** Contradicts mirroring the host.

## Design

- `claude/hooks.py` gains `build_files(seed_dir)`, returning a file such as `plugin-sources.txt`:
  - Reads `enabledPlugins` from `settings.json` (keeping `true` entries) and the marketplace sources
    from `plugins/known_marketplaces.json`, falling back to `extraKnownMarketplaces` in settings.
  - Includes a plugin only if its marketplace source is remote (`github` repo, or a git/https URL).
    `directory`/local marketplaces and unknown marketplaces are skipped.
  - Refuses (raises `ValueError`) sources with URL credentials, queries or whitespace, as Pi does.
  - Output is deterministic (sorted), so the image key changes only when the plugin set changes.
  - Symlinked or missing files yield an empty list; invalid JSON is the usual "fix it or use
    `--no-config`" error.
- `claude/profile.toml` adds `prepared_dirs = [".claude/plugins"]`.
- `claude/Containerfile` copies the list and, under `PREPARE_REVISION` (so `devbox build` refreshes
  plugins), runs `claude plugin marketplace add` and `claude plugin install` with
  `CLAUDE_CONFIG_DIR` pointing at `/opt/devbox/prepared/.claude`, then `chown`s it to `agent`.
  An empty placeholder `plugin-sources.txt` ships with the profile, like Pi's.
- `adapt_seed` stops dropping `enabledPlugins` and keeps it unchanged. (It only sees the copied
  state directory, not the host's `known_marketplaces.json`, so it can't tell which entries were
  installable; filtering would need a hook interface change.) Plugins from local marketplaces stay
  listed but aren't installed; the real-container check confirms Claude tolerates that.
  `extraKnownMarketplaces` is still dropped (the prepared `known_marketplaces.json` covers installed
  marketplaces). Hooks, `statusLine` and the helper settings are still dropped.
- README "Config and Credentials" and the harness docs say Claude installs remote marketplace
  plugins like Pi installs packages.

## Left to the builder

- Exact list file format (e.g. one `<marketplace source> <plugin>@<marketplace>` per line) and the
  install loop (`marketplace add` then `install`, or `install --marketplace`).
- Check in a real container that plugins installed with the prepared `CLAUDE_CONFIG_DIR` load at
  run time (`installPath` points under `/opt/devbox/prepared`, reached through the home symlink),
  and that runtime writes to the prepared directory (marketplace refresh, plugin data) work.
- Tests: `build_files`/`adapt_seed` on plain settings data in `tests/test_claude.py`.
