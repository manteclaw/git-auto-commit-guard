#!/usr/bin/env python3
"""
git-auto-commit-guard — commit workspace changes safely, on a schedule.

Two modes:

  Source mode (default)
      Scan `git status --porcelain` (including untracked files), stage only
      the files that do NOT match the skip list, and commit them with a
      categorised message such as "Auto-commit: scripts (3), docs (2)".

  Watch mode (--watch DIR ...)
      If any file under a watched directory changed since the timestamp in
      the state file, force-add the watched directories and commit them as
      a data update. Designed for log/state directories that are normally
      gitignored.

Pushing is opt-in (--push). Nothing is ever committed when the staged set
is empty.

Configuration precedence: CLI flags > --config JSON file > environment
(AUTO_COMMIT_REPO) > built-in defaults.

Exit codes: 0 = ok / nothing to do, 1 = git error.
Standard library only.
"""

import argparse
import fnmatch
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_SKIP_PATTERNS = [
    "*.log",
    "*.pid",
    "logs/",
    ".state/",
    "pids/",
    "__pycache__/",
    "memory_consolidation/",
]

STATE_FILE_NAME = "auto-commit-guard-state"


class GitError(Exception):
    """A git command failed."""


# --------------------------------------------------------------------------
# Skip-list matching
# --------------------------------------------------------------------------

def is_skipped(path, patterns):
    """Return True if `path` matches any skip pattern.

    A pattern matches when fnmatch matches it against the full path, the
    file name, any single path segment, or any trailing sub-path. That makes
    directory patterns such as "logs/" or ".state/*" match at any depth,
    including at the repository root.
    """
    norm = path.replace("\\", "/").strip("/")
    if not norm:
        return False
    parts = norm.split("/")
    for raw in patterns:
        pat = raw.strip()
        if not pat:
            continue
        candidates = {pat, pat.strip("/")}
        if pat.endswith("/*"):
            candidates.add(pat[:-2])
        for cand in list(candidates):
            if cand.endswith("/"):
                candidates.add(cand.rstrip("/"))
        for cand in candidates:
            if not cand:
                continue
            if fnmatch.fnmatch(norm, cand):
                return True
            for i, segment in enumerate(parts):
                if fnmatch.fnmatch(segment, cand):
                    return True
                if fnmatch.fnmatch("/".join(parts[i:]), cand):
                    return True
    return False


# --------------------------------------------------------------------------
# git helpers
# --------------------------------------------------------------------------

def run_git(repo, args, check=True):
    result = subprocess.run(
        ["git", "-C", str(repo)] + list(args),
        capture_output=True, text=True,
    )
    if check and result.returncode != 0:
        raise GitError(
            "git %s failed: %s" % (" ".join(args), result.stderr.strip())
        )
    return result


def parse_porcelain_z(data):
    """Parse `git status --porcelain -z` output into a list of paths.

    Handles every status code git emits — including "??" (untracked),
    deletions and renames/copies (whose second path is consumed and
    discarded). Paths are returned as git reports them, relative to the
    repository root.
    """
    entries = data.split("\0")
    paths = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        paths.append(entry[3:])
        if "R" in status or "C" in status:
            i += 1  # rename/copy: the original path follows as its own entry
    return paths


def get_changed_files(repo):
    result = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "-z"],
        capture_output=True,
    )
    if result.returncode != 0:
        raise GitError(
            "git status failed: %s" % result.stderr.decode(errors="replace").strip()
        )
    text = result.stdout.decode("utf-8", errors="surrogateescape")
    return parse_porcelain_z(text)


def get_staged_files(repo):
    result = run_git(repo, ["diff", "--cached", "--name-only"])
    return [line for line in result.stdout.splitlines() if line.strip()]


def current_branch(repo):
    result = run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = result.stdout.strip()
    if not branch or branch == "HEAD":
        raise GitError("cannot push: HEAD is detached (no current branch)")
    return branch


def do_push(repo):
    branch = current_branch(repo)
    run_git(repo, ["push", "origin", branch])
    print("Pushed to origin (%s)" % branch)
    remotes = run_git(repo, ["remote"]).stdout.split()
    if "backup" in remotes:
        run_git(repo, ["push", "backup", branch])
        print("Pushed to backup (%s)" % branch)


# --------------------------------------------------------------------------
# Commit messages
# --------------------------------------------------------------------------

def generate_message(files):
    """Categorised summary: group by top-level directory, with counts."""
    if not files:
        return "Auto-commit: 0 file(s)"
    counts = {}
    for path in files:
        norm = path.replace("\\", "/").strip("/")
        top = norm.split("/")[0] if "/" in norm else "(root)"
        counts[top] = counts.get(top, 0) + 1
    if not counts:
        return "Auto-commit: %d file(s)" % len(files)
    parts = [
        "%s (%d)" % (name, counts[name])
        for name in sorted(counts, key=lambda n: (-counts[n], n))
    ]
    return "Auto-commit: %s" % ", ".join(parts)


# --------------------------------------------------------------------------
# Source mode
# --------------------------------------------------------------------------

def run_source_mode(repo, skip_patterns, push, dry_run):
    changed = get_changed_files(repo)
    if not changed:
        print("Workspace clean - nothing to commit")
        return 0

    safe = [f for f in changed if not is_skipped(f, skip_patterns)]
    skipped = [f for f in changed if is_skipped(f, skip_patterns)]
    for f in skipped:
        print("Skipping (matches skip list): %s" % f)

    if not safe:
        print("Changes detected but all are volatile (skip list). Skipping.")
        return 0

    if dry_run:
        print("[dry-run] Would stage %d file(s):" % len(safe))
        for f in safe:
            print("  %s" % f)
        print("[dry-run] Would commit with message: %s" % generate_message(safe))
        if push:
            print("[dry-run] Would push afterwards (--push)")
        return 0

    for f in safe:
        # Tolerate individual failures (e.g. a file that vanished between
        # the status scan and the add); the staged-set check below is the
        # real gate.
        run_git(repo, ["add", "--", f], check=False)

    staged = get_staged_files(repo)
    if not staged:
        print("Nothing could be staged - nothing to commit")
        return 0

    message = generate_message(staged)
    run_git(repo, ["commit", "-m", message])
    print("Committed: %s" % message)

    if push:
        do_push(repo)
    return 0


# --------------------------------------------------------------------------
# Watch mode
# --------------------------------------------------------------------------

def read_state_timestamp(state_file):
    try:
        return float(Path(state_file).read_text().strip())
    except (OSError, ValueError):
        return 0.0


def write_state_timestamp(state_file, ts):
    path = Path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(ts))


def any_file_newer_than(repo, watch_dirs, since):
    for entry in watch_dirs:
        base = Path(entry)
        if not base.is_absolute():
            base = Path(repo) / base
        if not base.exists():
            continue
        if base.is_file():
            candidates = [base]
        else:
            candidates = (
                p for p in base.rglob("*") if p.is_file()
            )
        for path in candidates:
            try:
                if path.stat().st_mtime > since:
                    return True
            except OSError:
                continue  # file vanished mid-scan; tolerate
    return False


def rel_watch_dirs(repo, watch_dirs):
    """Express watch dirs relative to the repo root when possible."""
    repo_abs = Path(repo).resolve()
    out = []
    for entry in watch_dirs:
        p = Path(entry)
        if p.is_absolute():
            try:
                out.append(str(p.resolve().relative_to(repo_abs)))
                continue
            except ValueError:
                pass
        out.append(entry)
    return out


def run_watch_mode(repo, watch_dirs, state_file, push, dry_run):
    now = time.time()
    last = read_state_timestamp(state_file)

    if not any_file_newer_than(repo, watch_dirs, last):
        print("No new data since last run - nothing to commit")
        return 0

    message = "auto: data update %s" % datetime.now(timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )
    rel_dirs = rel_watch_dirs(repo, watch_dirs)

    if dry_run:
        print("[dry-run] New data detected under: %s" % ", ".join(rel_dirs))
        print("[dry-run] Would force-add the watched dirs and commit: %s" % message)
        print("[dry-run] State file would be updated: %s" % state_file)
        if push:
            print("[dry-run] Would push afterwards (--push)")
        return 0

    print("New data detected, committing...")
    # Force-add: watched dirs (logs, state) are usually gitignored.
    # --ignore-errors keeps one vanishing file from failing the whole add.
    run_git(
        repo,
        ["add", "-f", "--ignore-errors", "--"] + rel_dirs,
        check=False,
    )

    staged = get_staged_files(repo)
    if not staged:
        print("Nothing could be staged - nothing to commit")
        write_state_timestamp(state_file, now)
        return 0

    run_git(repo, ["commit", "-m", message])
    print("Committed: %s" % message)
    write_state_timestamp(state_file, now)

    if push:
        do_push(repo)
    return 0


# --------------------------------------------------------------------------
# Configuration / CLI
# --------------------------------------------------------------------------

def load_config(path):
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text())
    except OSError as exc:
        raise GitError("cannot read config file %s: %s" % (path, exc))
    except ValueError as exc:
        raise GitError("config file %s is not valid JSON: %s" % (path, exc))
    if not isinstance(data, dict):
        raise GitError("config file %s must contain a JSON object" % path)
    return data


def build_parser():
    parser = argparse.ArgumentParser(
        prog="git-auto-commit-guard",
        description="Commit workspace changes safely: source mode stages "
                    "everything except the skip list; watch mode snapshots "
                    "watched data directories when they change.",
    )
    parser.add_argument(
        "--repo", default=None,
        help="repository path (default: $AUTO_COMMIT_REPO or '.')",
    )
    parser.add_argument(
        "--config", default=None,
        help="JSON config file with keys: repo, skip, watch_dirs, push",
    )
    parser.add_argument(
        "--skip", action="append", default=[], metavar="PATTERN",
        help="extra skip pattern (repeatable); matched with fnmatch "
             "against the path and any path segment",
    )
    parser.add_argument(
        "--watch", action="append", default=[], metavar="DIR",
        help="watch this directory (repeatable); supplying any --watch "
             "switches to watch mode",
    )
    parser.add_argument(
        "--state-file", default=None,
        help="watch-mode state file (default: <repo>/.git/%s)" % STATE_FILE_NAME,
    )
    parser.add_argument(
        "--push", action="store_true", default=None,
        help="push the current branch to origin (and to a 'backup' remote "
             "if one exists) after committing",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="report what would be staged/committed; change nothing",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    try:
        config = load_config(args.config)

        repo = (
            args.repo
            or config.get("repo")
            or os.environ.get("AUTO_COMMIT_REPO")
            or "."
        )
        repo = str(Path(repo))

        skip_patterns = list(DEFAULT_SKIP_PATTERNS)
        if isinstance(config.get("skip"), list):
            skip_patterns += [str(p) for p in config["skip"]]
        skip_patterns += list(args.skip)

        watch_dirs = list(args.watch)
        if not watch_dirs and isinstance(config.get("watch_dirs"), list):
            watch_dirs = [str(d) for d in config["watch_dirs"]]

        push = args.push if args.push is not None else bool(config.get("push", False))

        run_git(repo, ["rev-parse", "--git-dir"])  # sanity: is a git repo

        if watch_dirs:
            state_file = args.state_file or str(
                Path(repo) / ".git" / STATE_FILE_NAME
            )
            return run_watch_mode(repo, watch_dirs, state_file, push, args.dry_run)
        return run_source_mode(repo, skip_patterns, push, args.dry_run)
    except GitError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
