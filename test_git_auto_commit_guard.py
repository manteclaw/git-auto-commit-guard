#!/usr/bin/env python3
"""Tests for git-auto-commit-guard.

Unit tests cover skip-pattern matching and commit-message categorisation.
End-to-end tests build throwaway git repositories in temp directories and
run the CLI as a subprocess.
"""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "git-auto-commit-guard.py"

spec = importlib.util.spec_from_file_location("git_auto_commit_guard", SCRIPT)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def git(repo, *args, check=True):
    result = subprocess.run(
        ["git", "-C", str(repo)] + list(args),
        capture_output=True, text=True,
    )
    if check and result.returncode != 0:
        raise AssertionError("git %s failed: %s" % (" ".join(args), result.stderr))
    return result


def make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test User")
    (path / "README.md").write_text("# fixture\n")
    git(path, "add", "README.md")
    git(path, "commit", "-q", "-m", "initial")
    return path


def run_cli(repo, *extra):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo)] + list(extra),
        capture_output=True, text=True,
    )


def commit_count(repo):
    out = git(repo, "rev-list", "--count", "HEAD").stdout.strip()
    return int(out)


class TestSkipPatterns(unittest.TestCase):
    def test_log_extension_anywhere(self):
        self.assertTrue(guard.is_skipped("run.log", guard.DEFAULT_SKIP_PATTERNS))
        self.assertTrue(guard.is_skipped("src/deep/run.log", guard.DEFAULT_SKIP_PATTERNS))

    def test_directory_patterns_at_root_and_depth(self):
        self.assertTrue(guard.is_skipped("logs/app.txt", guard.DEFAULT_SKIP_PATTERNS))
        self.assertTrue(guard.is_skipped("sub/logs/app.txt", guard.DEFAULT_SKIP_PATTERNS))
        self.assertTrue(guard.is_skipped(".state/state.json", guard.DEFAULT_SKIP_PATTERNS))
        self.assertTrue(guard.is_skipped("pkg/__pycache__/mod.pyc", guard.DEFAULT_SKIP_PATTERNS))
        self.assertTrue(guard.is_skipped("memory_consolidation/out.md", guard.DEFAULT_SKIP_PATTERNS))
        self.assertTrue(guard.is_skipped("pids/daemon.pid", guard.DEFAULT_SKIP_PATTERNS))

    def test_safe_files_not_skipped(self):
        self.assertFalse(guard.is_skipped("scripts/tool.py", guard.DEFAULT_SKIP_PATTERNS))
        self.assertFalse(guard.is_skipped("docs/guide.md", guard.DEFAULT_SKIP_PATTERNS))
        self.assertFalse(guard.is_skipped("catalogue.txt", guard.DEFAULT_SKIP_PATTERNS))
        self.assertFalse(guard.is_skipped("dialogue.py", guard.DEFAULT_SKIP_PATTERNS))

    def test_custom_pattern(self):
        patterns = guard.DEFAULT_SKIP_PATTERNS + ["*.tmp", "secrets/"]
        self.assertTrue(guard.is_skipped("a/b.tmp", patterns))
        self.assertTrue(guard.is_skipped("secrets/key.txt", patterns))
        self.assertFalse(guard.is_skipped("a/b.txt", patterns))


class TestMessage(unittest.TestCase):
    def test_categorised_by_top_level_dir(self):
        files = ["scripts/a.py", "scripts/b.py", "docs/x.md", "top.txt"]
        self.assertEqual(
            guard.generate_message(files),
            "Auto-commit: scripts (2), (root) (1), docs (1)",
        )

    def test_single_file(self):
        self.assertEqual(
            guard.generate_message(["only.py"]),
            "Auto-commit: (root) (1)",
        )

    def test_empty_fallback(self):
        self.assertEqual(guard.generate_message([]), "Auto-commit: 0 file(s)")


class TempRepoTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(Path(self._tmp.name) / "repo")

    def tearDown(self):
        self._tmp.cleanup()


class TestSourceMode(TempRepoTestCase):
    def test_end_to_end_commits_untracked_and_skips_log(self):
        (self.repo / "scripts").mkdir()
        new_file = self.repo / "scripts" / "new_tool.py"
        new_file.write_text("print('new')\n")  # untracked: the original bug
        (self.repo / "run.log").write_text("noisy\n")  # skipped by pattern
        (self.repo / "README.md").write_text("# fixture\nchanged\n")  # modified

        before = commit_count(self.repo)
        result = run_cli(self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commit_count(self.repo), before + 1)

        tracked = git(self.repo, "ls-files").stdout
        self.assertIn("scripts/new_tool.py", tracked)
        self.assertNotIn("run.log", tracked)

        # The skipped file is still sitting untracked afterwards.
        status = git(self.repo, "status", "--porcelain").stdout
        self.assertIn("run.log", status)
        self.assertNotIn("new_tool.py", status)

        subject = git(self.repo, "log", "-1", "--pretty=%s").stdout.strip()
        self.assertTrue(subject.startswith("Auto-commit:"), subject)
        self.assertIn("scripts (1)", subject)

    def test_nothing_to_do_when_clean(self):
        before = commit_count(self.repo)
        result = run_cli(self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commit_count(self.repo), before)

    def test_only_skipped_changes_make_no_commit(self):
        (self.repo / "only.log").write_text("x\n")
        before = commit_count(self.repo)
        result = run_cli(self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commit_count(self.repo), before)

    def test_dry_run_makes_no_commit(self):
        (self.repo / "fresh.py").write_text("x = 1\n")
        before = commit_count(self.repo)
        result = run_cli(self.repo, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[dry-run]", result.stdout)
        self.assertEqual(commit_count(self.repo), before)
        status = git(self.repo, "status", "--porcelain").stdout
        self.assertIn("fresh.py", status)  # still untracked, untouched


class TestWatchMode(TempRepoTestCase):
    def setUp(self):
        super().setUp()
        (self.repo / "logs").mkdir()
        (self.repo / ".gitignore").write_text("logs/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "ignore logs")
        self.log_file = self.repo / "logs" / "data.txt"
        self.log_file.write_text("first\n")
        self.state_file = self.repo / ".git" / "auto-commit-guard-state"

    def run_watch(self, *extra):
        return run_cli(self.repo, "--watch", "logs", *extra)

    def test_no_change_then_change(self):
        # First run: the file exists and predates any state -> commit.
        before = commit_count(self.repo)
        result = self.run_watch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commit_count(self.repo), before + 1)
        self.assertTrue(self.state_file.exists())
        tracked = git(self.repo, "ls-files").stdout
        self.assertIn("logs/data.txt", tracked)  # force-added despite .gitignore
        state_after_first = self.state_file.read_text()

        # Second run with no changes: no commit.
        result = self.run_watch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No new data", result.stdout)
        self.assertEqual(commit_count(self.repo), before + 1)

        # Touch the watched file past the recorded timestamp: commit again.
        last = float(state_after_first)
        os.utime(self.log_file, (last + 100, last + 100))
        self.log_file.write_text("second\n")
        os.utime(self.log_file, (last + 100, last + 100))
        result = self.run_watch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commit_count(self.repo), before + 2)
        self.assertNotEqual(self.state_file.read_text(), state_after_first)
        subject = git(self.repo, "log", "-1", "--pretty=%s").stdout.strip()
        self.assertTrue(subject.startswith("auto: data update "), subject)

    def test_watch_dry_run_makes_no_commit_and_no_state(self):
        before = commit_count(self.repo)
        result = self.run_watch("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[dry-run]", result.stdout)
        self.assertEqual(commit_count(self.repo), before)
        self.assertFalse(self.state_file.exists())


if __name__ == "__main__":
    unittest.main()
