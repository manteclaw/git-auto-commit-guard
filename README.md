# git-auto-commit-guard

A small, dependency-free guard that keeps a git workspace committed on a
schedule — without ever committing the volatile files (logs, pid files,
state directories, caches) that churn constantly and bury real changes.

It merges two jobs into one CLI:

- **Source mode** commits real work: everything `git status` reports —
  modified, staged, deleted, renamed *and untracked* files — except what
  the skip list excludes.
- **Watch mode** snapshots data directories (logs, state) that are
  normally gitignored, but only when they actually changed since the
  last run.

Standard library only. Requires Python 3.8+ and git.

## Quick start

```sh
# Source mode: commit everything except the skip list, in the current repo
python3 git-auto-commit-guard.py

# A different repo, with pushing
python3 git-auto-commit-guard.py --repo /path/to/repo --push

# Watch mode: snapshot logs/ and .state/ when they change
python3 git-auto-commit-guard.py --repo /path/to/repo --watch logs --watch .state

# See what would happen, change nothing
python3 git-auto-commit-guard.py --dry-run
```

## Source mode

1. Runs `git status --porcelain` and collects **every** changed path,
   including untracked (`??`) files. (The script this was derived from
   silently ignored untracked files, so brand-new files were never
   committed — that bug is fixed here and covered by a test.)
2. Drops any path matching the skip list.
3. Stages the rest, verifies the staged set is non-empty, and commits
   with a categorised message grouped by top-level directory:

   ```
   Auto-commit: scripts (3), docs (2), (root) (1)
   ```

### Skip list

Defaults:

```
*.log  *.pid  logs/  .state/  pids/  __pycache__/  memory_consolidation/
```

A pattern matches with `fnmatch` against the full path, the file name,
any single path segment, or any trailing sub-path — so `logs/` matches
`logs/x.txt` and `deep/logs/x.txt` alike. Add your own with repeatable
`--skip PATTERN` flags or the `skip` key in a config file. Custom
patterns are added to the defaults, not substituted for them.

## Watch mode

`--watch DIR` (repeatable) switches modes:

- The last run's timestamp is read from the state file
  (default `<repo>/.git/auto-commit-guard-state`, override with
  `--state-file`). Keeping it inside `.git/` means the state file is
  never itself committed and never triggers a spurious "changed"
  detection.
- If any file under a watched directory has an mtime newer than that
  timestamp, the watched directories are force-added
  (`git add -f --ignore-errors -- <dirs>` — force, because log/state
  dirs are usually gitignored; ignore-errors, so a file vanishing
  mid-add doesn't fail the run) and committed as
  `auto: data update <UTC date and time>`.
- The state file is then updated. If nothing changed, the tool prints
  that and exits 0 without committing.

## Configuration

`--config FILE` reads a JSON object with these keys (see
`config.example.json`):

| Key          | Meaning                                             |
|--------------|-----------------------------------------------------|
| `repo`       | Repository path                                     |
| `skip`       | Extra skip patterns (list of strings)               |
| `watch_dirs` | Watched directories for watch mode (list)           |
| `push`       | Push after committing (boolean)                     |

Precedence: CLI flags > config file > `AUTO_COMMIT_REPO` environment
variable (repo only) > defaults (repo `.`, no watch dirs, no push).

## Pushing

Pushing is **opt-in** (`--push` flag or `"push": true` in config). When
enabled, the tool pushes the *current* branch — determined via git,
never hardcoded — to `origin`, and additionally to a remote named
`backup` if one exists.

## Cron examples

```cron
# Source mode every 15 minutes
*/15 * * * * cd /path/to/repo && python3 /path/to/git-auto-commit-guard.py >> auto-commit.log 2>&1

# Watch mode every 5 minutes
*/5 * * * * cd /path/to/repo && python3 /path/to/git-auto-commit-guard.py --watch logs --watch .state >> auto-commit.log 2>&1
```

## Safety notes

- **It only commits what the skip list allows.** Anything not matching a
  skip pattern *will* be committed in source mode — including files you
  may not want in history (drafts, scratch files, large binaries).
  **Review and extend the skip list before the first run**, and do a
  `--dry-run` to see exactly what would be staged.
- **Nothing is committed when the staged set is empty.** Clean tree, or
  only skipped changes, means no empty commits.
- **Pushes are opt-in** and off by default. Commits stay local until you
  ask for them to leave the machine.
- Watch mode **force-adds** watched directories, overriding `.gitignore`
  for those paths only. Don't point it at a directory containing secrets.
- Exit codes: `0` = ok / nothing to do, `1` = git error.

## Limits

- One repository per invocation; no recursion into submodules (their
  pointer changes are committed like any other file).
- Watch mode is mtime-based: a file rewritten with an older mtime
  (e.g. restored from backup with preserved timestamps) won't trigger a
  commit.
- Commit messages are one-line summaries; there is no per-file detail.
- No signing, no hook management, no branch creation — pair it with your
  own hooks/signing config if you need those.

## Tests

```sh
python3 -m unittest test_git_auto_commit_guard -v
```

The end-to-end tests build throwaway git repositories in temp
directories and cover: untracked files being committed, skipped files
being left out, watch mode's no-change/change cycle, and `--dry-run`
changing nothing.

## License

MIT — see `LICENSE`.
