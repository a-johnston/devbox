# devbox

Run Pi or Claude Code in disposable Linux environments with a clone of the target project,
or launch a managed shell with or without a repository.

## Install

- Requires python 3.12+
- Recommended [uv](https://docs.astral.sh/uv/) for installation and development
- Optionally [fzf](https://github.com/junegunn/fzf) for interactive commands
- Container engine
  - macos: [container](https://github.com/apple/container)
  - linux: [podman](https://wiki.archlinux.org/title/Podman) (rootless, shared kernel, https://github.com/containers/crun/issues/2090)

Clone this repo and install with:

```sh
uv tool install --editable .
```

## Use

```sh
devbox new [{pi,claude,shell}] [--project project] [--allow-root]  # project defaults to .
# Optional: --environment <preset> --no-workspace --no-config --detach --no-launch --json
devbox review [id] [branch]                       # fetch, pick a branch, and show its diff
devbox land [id] [branch] [--onto branch] [--json]  # fetch, rebase onto the current host branch, ff-merge
# Optional: --expect commit (refuse unless the branch is still at the reviewed commit)

devbox fetch [id] [--json]                        # fetch new work as local <instance id>/<branch>
devbox sync [id ...] [-b branch ...] [--force]    # deliver host branches to instances as host/<branch>
devbox sync id ... --from source -b branch ...    # deliver another instance's branches as host/<source>/<branch>
devbox put id path ...                            # copy host files into the instance's /devbox/inbox
devbox get id [path ...]                          # copy files from its /devbox/outbox (or any path)
devbox attach [id]                                # attach to the harness (recovering it if needed), or open a shell
devbox shell [id]                                 # attach to an existing instance in a non-root bash shell
devbox exec id [-t] [--] command ...              # run a command as the agent in the instance's working directory
devbox acp id                                     # serve the instance's harness over ACP on stdio
devbox host-address [--json]                      # print the address containers use to reach the host

devbox ls                                         # list running and stopped managed containers
devbox sessions                                   # list saved conversations, including removed containers
devbox fork [session-id] [--allow-root]           # fork a conversation into a new container
devbox rm [id ...]                                # remove container, retaining saved instance state
devbox rm-all                                     # remove all managed containers
devbox cleanup [--only {instances,images}]        # remove orphaned state and unused images

devbox init                                       # default template .devbox.toml and .devbox/Containerfile
devbox build [harness|shell] [--environment preset] # rebuild the project/runtime/optional harness image
devbox completion {bash,zsh,fish} | source        # install completions 
```

Harness instances run the selected harness in tmux within the container - `C+a` then `d` detaches without stopping it.
Shell-only instances open Bash directly; exiting the shell leaves the container running.
Instance IDs accept unique shorthand, e.g. `g` instead of `devbox-green`.

## Project setup

`devbox init` writes a template `.devbox.toml` and minimal `.devbox/Containerfile` at the project root if the files don't
already exist. The templates can be found [here](src/devbox/assets/example) (see also this repo's [config](.devbox.toml)
and [containerfile](.devbox/Containerfile)).

The project Containerfile installs dependencies on a Debian/Ubuntu (apt, glibc) base; devbox adds the terminal
runtime and optional harness on its own. Without a `.devbox.toml`, devbox uses its stock Ubuntu 24.04 environment
with the usual resource defaults (4 CPUs, 8G memory); no project files need to be generated. An invalid manifest or
missing configured Containerfile is an error, not a reason to fall back.

`devbox fetch` always warns about branches that change the project config, Containerfile or build context. To flag other
paths, such as hooks or scripts that run on the host, list them as paths relative to the repository root under `[review] watch`:

```toml
[review]
watch = ["prek.toml", "scripts/**"]
```

This check always uses the host's config rather than the fetched config. Supports glob patterns.

## Creating Instances

`devbox new` creates a new container with the selected harness for a given project path, defaulting to the current
directory. When a Git checkout is available, the instance clones its committed `HEAD` into saved state and mounts the clone
at `/workspace/<name>`. Uncommitted changes are not copied. The clone has no remote and must be resynced with the host
checkout with `devbox sync`. Agents learn these constraints from devbox's [instructions](src/devbox/assets/runtime/environment.md),
which every harness appends to its system prompt. Container images are reused when possible and only require rebuilding
when the project dependencies or harness version change.

### Shells and workspace-free instances

`devbox new shell` creates the same managed environment without installing a harness, importing harness settings or
credentials, mounting shared authentication, or recording conversations. It clones the checkout if one is present.
`devbox attach` and `devbox shell` both open Bash for these instances; `--detach` creates without opening a shell.
Omitting the launch target preserves the usual harness selection.

Outside a Git checkout, devbox starts with an empty, instance-owned `/workspace`; it does not copy or mount the host
working directory. Use `--no-workspace` to request the same behavior even inside a checkout. A project manifest, if
present, still controls the image and environment. The scratch workspace and home are retained after `devbox rm`
until `devbox cleanup`; the inbox/outbox and the container's writable layer are not.

```sh
devbox new shell --allow-root                 # shell + checkout, with optional sudo
devbox new pi --no-workspace --no-config      # fresh workspace without imported harness credentials
devbox new shell --no-workspace --detach      # create now, connect with devbox shell later
```

Lifecycle commands, shell access and `put`/`get` work in every mode. `fetch`, `review`, `land` and `sync` require a
repository clone. Shell-only instances do not appear in `sessions`. Forking a workspace-free conversation copies
its conversation, not its scratch files, and starts with another empty workspace; `--from host` or `--project` can
explicitly select a host checkout instead. Forks retain the selected environment preset.

No checkout does not mean no credentials or no networking: harness authentication may still be shared unless
`--no-config` is used. A container is not a guarantee that untrusted downloads are safe; review artifacts before
opening or running them on the host.

### Named environment presets

Environment presets are independent of launch targets and instance names. Select one with
`devbox new shell --environment ubuntu` or `devbox build pi --environment ubuntu`. A preset replaces the project's
image, resource and environment settings; it does not change which checkout is cloned or choose a harness.

Presets live under `$XDG_CONFIG_HOME/devbox/environments/<name>/` (normally `~/.config/devbox/environments/<name>/`).
Each contains a `.devbox.toml` using the project manifest format, plus its Containerfile and build context. Image
inputs must stay inside the preset directory. Names use lowercase letters, digits and hyphens, starting with a letter.
A missing or invalid selected preset is an error. Presets still require a compatible Debian/Ubuntu (apt, glibc) base,
not an arbitrary OS image.

For example, create a preset using the existing template and then customize its files:

```sh
mkdir -p ~/.config/devbox/environments/ubuntu
devbox init --project ~/.config/devbox/environments/ubuntu
# Edit .devbox.toml and .devbox/Containerfile in that directory.
devbox new shell --environment ubuntu --no-workspace --allow-root
```

New containers use the host's timezone (including daylight-saving rules), detected when the instance is created.
The host's `TZ` environment variable takes precedence over system timezone detection; a project or harness `TZ`
setting overrides that default. Timezone changes do not require an image rebuild, but existing containers keep
the timezone they were created with.

### Optional guest root access

Instances do not have passwordless root access by default. For experiments that need system packages,
explicitly opt in when creating an instance:

```sh
devbox new pi --allow-root
devbox fork blue/session-id --allow-root
```

The harness and `devbox shell` still run as the unprivileged `agent` user, but can use `sudo apt-get update`,
`sudo apt-get install ...`, or `sudo -i` without a password. Devbox records the permission in instance metadata
and tells the agent whether sudo is available. The permission remains in that container across attach,
harness recovery and container stop/start. It is **not inherited by a fork**: every new container requires
its own `--allow-root`. No `--privileged` flag, extra mounts or host container sockets are added.

Both backends support this option, with different isolation boundaries:

- **Apple `container`:** each container, including commands started with exec, runs inside its own Linux VM.
- **Rootless Podman with crun/runc:** guest root is a user-namespace identity, not host root, but shares the
  host Linux kernel. Devbox retains the `keep-id` mapping, default seccomp/LSM confinement and a bounded
  capability set for sudo and ordinary package management. It explicitly disables no-new-privileges for
  opted-in instances so setuid sudo can work. Default instances still have no-new-privileges and drop all
  capabilities. Rootful Podman remains unsupported.

Podman prints an additional shared-kernel/reduced-hardening warning for `--allow-root`. Guest root does not
mean every privileged operation is available: packages or install scripts requiring extra capabilities,
mounts or device access may fail. Do not work around this with `--privileged` or unconfined settings; prefer
installing those dependencies during the image build.

Devbox still rejects Podman's krun runtime because exec does not run inside its microVM. Once both run and
exec reliably stay inside krun's VM, it could become the recommended Podman mode for guest-root workloads.
Do not select krun for Devbox until that support is implemented and tested.

Use this for temporary experimentation; put permanent dependencies in the project's Containerfile.
Installed packages and other changes to the container's writable layer disappear when it is removed,
are not included in a fork, and are not saved to the reusable image.

**Security tradeoffs:**

- Passwordless sudo gives the agent, its subprocesses, dependencies and prompt-injected commands guest root,
  subject to the runtime's remaining restrictions, not just permission to install packages. It can replace system
  tools, inspect other guest processes and credentials, disable guest-level protections or break the instance.
- Neither a VM nor a user namespace isolates bind-mounted data from the guest. Root can modify or delete the instance's saved home and clone,
  and any mounted shared harness state (including authentication). Shared-state changes can affect other
  instances. Ownership/permission changes can also interfere with host access and cleanup. Do not run recursive
  chown/chmod on these mounts.
- Forwarded tokens and shared logins remain available to a compromised guest, and network access can be used
  to exfiltrate them or attack reachable services. `--no-config` avoids Devbox's settings/credential import and
  shared-state mounts, but does not disable networking or remove credentials you supply yourself.
- VM, hypervisor and filesystem-sharing vulnerabilities remain possible; VM isolation is not a guarantee
  against a host escape. Root broadens the guest attack surface. Disk exhaustion, destructive commands and
  malicious artifacts later fetched or copied to the host are still risks. Review changes before running them.

For rootless Podman, allowing setuid escalation and additional namespaced capabilities increases the attack
surface exposed to the shared host kernel. A kernel vulnerability may permit an escape despite the user namespace.
Keep the host kernel and runtime patched. Prefer VM isolation or a disposable dedicated machine for potentially
hostile workloads or sensitive hosts. Guest root does not gain general access to unmounted host files or host-root
privileges; it can still damage mounted files accessible to the mapped host account, and chown can leave files
owned by subordinate UIDs that complicate cleanup.

### Coordinated instances

A coordinator (an orchestrator driving agents programmatically) can own an instance's harness instead of a terminal:

```sh
devbox new claude --no-launch      # prepare image, config and credentials; start nothing
devbox acp blue                    # Agent Client Protocol on stdio, for the coordinator to spawn
devbox exec blue git rev-parse HEAD
```

`devbox acp` runs the profile's `acp_command` as the agent user in the working directory, with the harness's
declared secrets forwarded only to that process, like the interactive launch. Its stdio is the protocol stream: there
is no picker or terminal, and its exit status is the server's. The command and secret names are saved when the instance
is created; instances created before ACP support must be recreated. Claude uses `claude-agent-acp` behind a small relay
(`devbox-claude-acp`): the client chooses each session's permission mode and system prompt, and the relay adds
devbox's instructions (`/home/agent/.devbox/environment.md`) to the `systemPrompt` of every `session/new`, `session/load`,
`session/resume` and `session/fork` request, as an appended block, even after a client's `override`. Everything else
passes through byte for byte. Pi uses devbox's own launcher (`devbox-pi --acp`, see [its notes](src/devbox/assets/harnesses/pi/README.md)),
which keeps the shared login, appends those instructions itself and connects the client's MCP servers. ACP sessions
are saved conversations like any other, so `devbox sessions` lists them and `devbox fork` continues one interactively.
`attach` refuses `--no-launch` instances, since recovering the harness would continue the coordinator's latest
transcript beside it.

`devbox exec` runs any command the same way, without credentials; `-t` allocates a terminal. Neither opens a path
from the guest to the host: tools the coordinator serves to the agent need their own route into the container.

`devbox host-address [--json]` prints the address guests use to reach a listener on the host (Apple: the default
network's gateway, eg `192.168.64.1`), which is also the address to bind that listener to; `--json` prints
`{"address": "192.168.64.1"}`. Podman does not support it yet. Any other container on the same bridge can reach that
address too, so a listener must authenticate its clients.

## Fetch, Review, and Land

Containers create local branches and `devbox fetch` copies them into the host repo. Container
branches with commits not yet in the current host `HEAD` can then be referenced as local
branches named `<id>/<branch>` (eg `orange/my-feature` from `devbox-orange`). Commit counts
exclude work already in the host branch, and branches without new commits are ignored. Warnings
are logged for changes to the config, Containerfile, build context, and configured `[review] watch`
paths compared to each branch's merge base.

`devbox review [id] [branch]` fetches, picks a branch, and shows `git diff HEAD...<fetched-ref>`:
only that branch's changes since its most recent shared ancestor with the host branch.
Review and land use the **host checkout's current branch**, even if the instance started
from another branch or worktree.

After reviewing a change, `devbox land [id] [branch]` locally rebases `<short-instance>/<branch>`
onto the host's current branch and then fast-forward merges. After a successful merge, the
local fetched branch is deleted. Similar to review, branch can be omitted if there's only one
branch with new commits available from a given instance.

For a coordinator, `new`, `fetch` and `land` accept `--json`: stdout is then a single JSON document
and everything else they print goes to stderr. Failures still print `devbox: ...` on stderr, exit 1
and leave stdout empty. `new --json` implies `--detach` and prints `id`, `workdir`, `harness`, `branch` and `base`.
`fetch --json` lists every branch of the clone, including unchanged ones (`"branch": null`), with its `ref`, tip
`commit`, `commits`, `rewritten`, `watched`, `branch` and `branch_current`. `land --json` prints the `target`,
the `fetched` tip and the `rebased` tip. It syncs the landed target to the project's instances without asking, as when not on
a terminal, unless `--no-sync` is passed.

`devbox land --onto <branch>` refuses, before rebasing anything, unless `<branch>` is the host checkout's
current branch. `--expect <commit>` (a full or abbreviated id) likewise refuses unless the fetched branch is still at that
commit, for example the one that was reviewed, so nothing committed since is landed unseen. Without a terminal on stdin
and stdout, or with `--json`, a conflicting rebase is aborted instead of left in progress: the host checkout and the
local `<id>/<branch>` branch are as they were, and the command fails.

## Sync

`devbox sync [id ...] [-b branch ...]` delivers host branches to running instances (several
IDs, or an fzf multi-picker without any) as `host/<branch>` refs and fast-forwards branches when
possible. If no branch is specified, the branch each instance was started with is synced. Each
moved branch is reported with its old tip, and the report is also left in the instance's
`~/.devbox/sync.txt` for the agent. `--force` also replaces container branches that are diverged
from or ahead of the host's. Uncommitted changes and in-progress Git operations are never overridden,
and replaced tips remain in the reflog.

`devbox sync id ... --from source -b branch ...` delivers another instance's branches instead, as
`host/<short-source>/<branch>` (for example `host/teal/feature`), without publishing them as host branches:
they are copied from the source's clone into the host repository's hidden `refs/devbox/<source>/` refs, as
`fetch` does, and bundled from there. The source must be an instance of the same project. It may be a removed
container, since its clone is kept. Coordinators use this to hand work from one agent to another without
touching the host checkout.

By default, `devbox land` asks to sync the target branch with the landed changes in every running
instance of the project. Accepts `--sync` or `--no-sync` to skip the question.

## Files

`devbox put <id> <path> ...` copies host files and directories into a running instance's
`/devbox/inbox/`, or a directory within it given by `--dir`. Each one is named after its own
basename regardless of its directory, so `~/Downloads/crash.log` becomes `/devbox/inbox/crash.log`.
Follows symlinks and supports glob patterns.

`devbox get <id> [<path> ...]` copies files the other way, into the current directory or `--to`.
Relative paths and quoted globs are resolved from `/devbox/outbox/`. Absolute paths can name anything
in the container.

Neither command replaces an existing path without `--force`, and both check every name before
copying anything. The inbox and outbox live on the container's disk: they aren't shared with
other instances, and removing the container removes them.

## Config and Credentials

Each instance gets an isolated copy of selected harness settings. Pi installs portable npm/git package
declarations from host settings, and Claude installs the plugins enabled on the host from GitHub, git or URL
marketplaces. Both are baked into the prepared image and refreshed by `devbox build`. Host-specific settings,
local packages and marketplaces, and Claude's hooks, status line, commands, skills and MCP servers are omitted.
Use `--no-config` to skip importing settings/packages/plugins/credentials and mounting shared harness state, then
log in independently inside the guest.

Both Pi and Claude instances support a shared login between containers using the same harness. For each harness,
a path under `~/.config/devbox/shared/` is mounted to each container for that harness such that tokens and refreshes
can be coordinated between containers. The host login is never used or copied, so the first instance for a given
container will need to run `/login` and get a new login auth. Pi uses a [custom wrapper](src/devbox/assets/harnesses/pi/README.md)
to redirect the auth path, Claude relies on an undocumented option `CLAUDE_SECURESTORAGE_CONFIG_DIR` to do the same.

Alternatively, Claude instances can use a separate long-lived token created with `claude setup-token` passed either
via `CLAUDE_CODE_OAUTH_TOKEN` or saved in `$XDG_CONFIG_HOME/devbox/config.toml` (default `~/.config/devbox/config.toml`):

```toml
[secrets]
CLAUDE_CODE_OAUTH_TOKEN = "your-token"
```

A nonempty environment value takes precedence over the config file and both take precedence over the shared login.
Only secrets declared by the selected harness are forwarded, and only to the harness process - not to images, container
config or saved state. Instances run with `--no-config` do not use any of these three auth sources.

Git author identity, `COLORTERM`, `TZ` and, for `attach` and `shell`, `TERM` are inherited automatically.
Other environment values must be declared by the project or harness. Harness profiles live in
`$XDG_CONFIG_HOME/devbox/harnesses/<name>/`; see [harness docs](src/devbox/assets/harnesses/README.md).

## Saved state

Container state by default is saved to `$XDG_DATA_HOME/devbox/{apple,podman}/instances/<id>/`
(default `~/.local/share/devbox`) unless overridden with `--state-dir`. Removing a container does not remove
the saved state.

`devbox cleanup` previews orphaned saved instances and/or unused devbox images, optionally `--select`ing
which ones to clean up, then asks for confirmation before deleting that data, which includes conversations
and unfetched branches.

## Attach, Fork and Container Lifecycle

`devbox attach [id]` reconnects to a live harness. If the harness has exited or tmux was killed, attach recreates it in the
same running container, resuming that instance's most recently modified conversation if one is present.

`devbox fork [session-id]` forks an existing session into a new session and new container. Conversation history and project
state are copied to the new instance from the source session by default. Use `--from host` to clone the host checkout instead.
This is not a container snapshot: uncommitted files and the old container's writable layer are not copied.

## Development

```sh
uv sync --locked
uv run pytest
uv run prek install
uv run prek run --all-files
```

- [container engine docs](src/devbox/engine/README.md)
- [harness docs](src/devbox/assets/harnesses/README.md)
