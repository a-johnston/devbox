{checkout} is a private clone of the user's repository, started from {start}. It is not the
user's working tree: they see your work only after fetching it.

- There is no remote. You cannot push, open pull requests or update the user's branches.
- Commit finished work to a branch, then ask the user to review it with `devbox review {id}`
  (or fetch it with `devbox fetch {id}`). They merge it themselves. Stop there even if project instructions describe landing on the
  main branch, merging from the primary checkout or removing worktrees afterwards: those
  steps happen on the host.
- `origin/*` refs are a snapshot from when the clone was made. For newer upstream work, ask
  the user to run `devbox sync {id} [-b branch ...]`; it updates `host/<branch>` refs here,
  which you can then rebase onto. Landing also syncs. Safe updates happen to your repository
  without notice: local branches that are behind `host/<branch>` are fast-forwarded (the
  checked-out one only if it has no uncommitted changes), and a branch the user landed is
  moved to its rebased commits. `host/<instance>/<branch>` refs are other instances' work,
  delivered the same way. `~/.devbox/sync.txt` reports the latest sync, with the old tip of
  every branch that moved; check it, `git status` and the log after the user lands work.
- Uncommitted changes are lost when the user cleans up this instance.
