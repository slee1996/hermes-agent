"""Acceptance tests for configured Factory-managed Kanban worktree bases."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


def _configure_identity(repo: Path) -> None:
    _git(repo, "config", "user.email", "kanban@example.com")
    _git(repo, "config", "user.name", "Kanban Test")


def _remote_fixture(tmp_path: Path, *, branch: str) -> tuple[Path, Path, Path]:
    bare = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    local = tmp_path / "local"
    _git(tmp_path, "init", "--bare", str(bare))
    _git(tmp_path, "init", "-b", "main", str(seed))
    _configure_identity(seed)
    _git(seed, "remote", "add", "origin", str(bare))
    (seed / "README.md").write_text("v1\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "v1")
    if branch != "main":
        _git(seed, "branch", branch)
        _git(seed, "push", "origin", "main", branch)
    else:
        _git(seed, "push", "origin", "main")
    _git(tmp_path, "clone", "--branch", "main", str(bare), str(local))
    _configure_identity(local)
    return bare, seed, local


def _write_policy(home: Path, repo: Path, base: str) -> None:
    _write_policy_entries(home, [(repo, base)])


def _write_policy_entries(home: Path, entries: list[tuple[Path | str, object]]) -> None:
    home.joinpath("config.yaml").write_text(
        "kanban:\n"
        "  managed_worktree_bases:\n"
        + "".join(
            f"    {json.dumps(str(repo))}: {json.dumps(base)}\n"
            for repo, base in entries
        ),
        encoding="utf-8",
    )


def _create_worktree_task(conn, repo: Path, *, branch: str = "feature/task") -> str:
    return kb.create_task(
        conn,
        title="managed worktree task",
        assignee="forge",
        workspace_kind="worktree",
        workspace_path=str(repo),
        branch_name=branch,
    )


def _dispatch(conn, *, spawn_calls: list, monkeypatch):
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda _name: True)
    return kb.dispatch_once(
        conn,
        spawn_fn=lambda task, workspace: spawn_calls.append((task, workspace)),
        max_spawn=1,
        reconcile_orphans=False,
    )


def test_managed_worktree_fetches_exact_remote_base_and_persists_sha(
    tmp_path, monkeypatch
):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, seed, local = _remote_fixture(tmp_path, branch="staging")
    _git(seed, "checkout", "staging")
    (seed / "README.md").write_text("staging\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "staging")
    _git(seed, "push", "origin", "staging")
    (local / "dirty.txt").write_text("local dirty\n", encoding="utf-8")
    _write_policy(home, local, "origin/staging")

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local)
        calls: list = []
        result = _dispatch(conn, spawn_calls=calls, monkeypatch=monkeypatch)
        task = kb.get_task(conn, task_id)
        remote_sha = _git(
            local, "rev-parse", "refs/remotes/origin/staging"
        ).stdout.strip()

        assert result.spawned and calls
        assert task.worktree_repository == str(local.resolve())
        assert task.worktree_base_ref == "origin/staging"
        assert task.worktree_base_sha == remote_sha
        assert len(remote_sha) == 40
        assert (
            _git(local / ".worktrees" / task_id, "rev-parse", "HEAD").stdout.strip()
            == remote_sha
        )
    finally:
        conn.close()


def test_managed_worktree_fetch_failure_creates_no_branch_or_worker(
    tmp_path, monkeypatch
):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, _seed, local = _remote_fixture(tmp_path, branch="main")
    _write_policy(home, local, "origin/missing")

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local, branch="feature/fails-closed")
        calls: list = []
        result = _dispatch(conn, spawn_calls=calls, monkeypatch=monkeypatch)
        target = local / ".worktrees" / task_id

        assert result.spawned == []
        assert calls == []
        assert not target.exists()
        assert not _git(
            local,
            "show-ref",
            "--verify",
            "refs/heads/feature/fails-closed",
            check=False,
        ).stdout
    finally:
        conn.close()


def test_managed_worktree_reuse_stays_at_original_sha_without_refetch(
    tmp_path, monkeypatch
):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, seed, local = _remote_fixture(tmp_path, branch="staging")
    _git(seed, "checkout", "staging")
    (seed / "README.md").write_text("staging-v1\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "staging-v1")
    _git(seed, "push", "origin", "staging")
    _write_policy(home, local, "origin/staging")

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local, branch="feature/pinned")
        first_calls: list = []
        _dispatch(conn, spawn_calls=first_calls, monkeypatch=monkeypatch)
        first = kb.get_task(conn, task_id)
        first_sha = first.worktree_base_sha
        assert first_sha

        _git(seed, "checkout", "staging")
        (seed / "README.md").write_text("staging-v2\n", encoding="utf-8")
        _git(seed, "add", "README.md")
        _git(seed, "commit", "-m", "staging-v2")
        _git(seed, "push", "origin", "staging")
        local_task = kb.get_task(conn, task_id)
        fetch_calls: list = []
        original_run = kb.subprocess.run

        def observe_fetch(args, **kwargs):
            if list(args[:2]) == ["git", "fetch"]:
                fetch_calls.append(args)
            return original_run(args, **kwargs)

        monkeypatch.setattr(kb.subprocess, "run", observe_fetch)
        target, _branch = kb._resolve_worktree_workspace(local_task)

        assert target == (local / ".worktrees" / task_id).resolve()
        assert fetch_calls == []
        assert _git(target, "rev-parse", "HEAD").stdout.strip() == first_sha
    finally:
        conn.close()


def test_atlas_style_origin_main_policy_does_not_require_staging(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, seed, local = _remote_fixture(tmp_path, branch="main")
    (seed / "README.md").write_text("main-v2\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "main-v2")
    _git(seed, "push", "origin", "main")
    _write_policy(home, local, "origin/main")

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local, branch="feature/atlas")
        calls: list = []
        result = _dispatch(conn, spawn_calls=calls, monkeypatch=monkeypatch)
        task = kb.get_task(conn, task_id)
        main_sha = _git(local, "rev-parse", "refs/remotes/origin/main").stdout.strip()

        assert result.spawned and calls
        assert task.worktree_base_ref == "origin/main"
        assert task.worktree_base_sha == main_sha
    finally:
        conn.close()


def test_invalid_managed_base_ref_fails_closed(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, _seed, local = _remote_fixture(tmp_path, branch="main")
    _write_policy(home, local, "origin")

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local, branch="feature/invalid")
        calls: list = []
        result = _dispatch(conn, spawn_calls=calls, monkeypatch=monkeypatch)

        assert result.spawned == []
        assert calls == []
        assert not (local / ".worktrees" / task_id).exists()
    finally:
        conn.close()


def test_case_only_policy_alias_matches_real_repository_identity(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, seed, local = _remote_fixture(tmp_path, branch="staging")
    _git(seed, "checkout", "staging")
    (seed / "README.md").write_text("staging\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "staging")
    _git(seed, "push", "origin", "staging")

    case_alias = local.with_name(local.name.swapcase())
    if not case_alias.exists() or not case_alias.samefile(local):
        pytest.skip("requires a case-insensitive filesystem")
    _write_policy(home, case_alias, "origin/staging")

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local, branch="feature/case-alias")
        calls: list = []
        result = _dispatch(conn, spawn_calls=calls, monkeypatch=monkeypatch)
        task = kb.get_task(conn, task_id)
        staging_sha = _git(
            local, "rev-parse", "refs/remotes/origin/staging"
        ).stdout.strip()

        assert result.spawned and calls
        assert task.worktree_repository == str(local.resolve())
        assert task.worktree_base_ref == "origin/staging"
        assert task.worktree_base_sha == staging_sha
        assert (
            _git(
                local / ".worktrees" / task_id,
                "rev-parse",
                "HEAD",
            ).stdout.strip()
            == staging_sha
        )
    finally:
        conn.close()


def test_symlink_aliases_with_same_base_are_accepted_once(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, _seed, local = _remote_fixture(tmp_path, branch="main")
    alias = tmp_path / "repo-link"
    try:
        alias.symlink_to(local, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    _write_policy_entries(
        home,
        [(local, "origin/main"), (alias, "origin/main")],
    )

    assert kb._managed_worktree_base(local) == ("origin", "main", "origin/main")

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local, branch="feature/same-alias")
        calls: list = []
        result = _dispatch(conn, spawn_calls=calls, monkeypatch=monkeypatch)

        assert result.spawned and calls
        assert kb.get_task(conn, task_id).worktree_base_ref == "origin/main"
    finally:
        conn.close()


def test_conflicting_repository_aliases_fail_closed_without_materialization(
    tmp_path, monkeypatch
):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, _seed, local = _remote_fixture(tmp_path, branch="staging")
    alias = tmp_path / "repo-link"
    try:
        alias.symlink_to(local, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    _write_policy_entries(
        home,
        [(local, "origin/main"), (alias, "origin/staging")],
    )

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local, branch="feature/conflict")
        calls: list = []
        result = _dispatch(conn, spawn_calls=calls, monkeypatch=monkeypatch)

        assert result.spawned == []
        assert calls == []
        assert not (local / ".worktrees" / task_id).exists()
        assert not _git(
            local,
            "show-ref",
            "--verify",
            "refs/heads/feature/conflict",
            check=False,
        ).stdout
    finally:
        conn.close()


def test_malformed_case_alias_policy_fails_closed_without_head_fallback(
    tmp_path, monkeypatch
):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, _seed, local = _remote_fixture(tmp_path, branch="main")
    case_alias = local.with_name(local.name.swapcase())
    if not case_alias.exists() or not case_alias.samefile(local):
        pytest.skip("requires a case-insensitive filesystem")
    _write_policy(home, case_alias, "origin")

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local, branch="feature/malformed-alias")
        calls: list = []
        result = _dispatch(conn, spawn_calls=calls, monkeypatch=monkeypatch)

        assert result.spawned == []
        assert calls == []
        assert not (local / ".worktrees" / task_id).exists()
        assert not _git(
            local,
            "show-ref",
            "--verify",
            "refs/heads/feature/malformed-alias",
            check=False,
        ).stdout
    finally:
        conn.close()


def test_unrelated_malformed_policy_does_not_break_managed_repository(
    tmp_path, monkeypatch
):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    other_root = tmp_path / "other-fixture"
    other_root.mkdir()
    _bare, _seed, local = _remote_fixture(tmp_path, branch="main")
    _other_bare, _other_seed, other = _remote_fixture(other_root, branch="main")
    _write_policy_entries(
        home,
        [(other, "origin"), (local, "origin/main")],
    )

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(
            conn, local, branch="feature/unrelated-malformed"
        )
        calls: list = []
        result = _dispatch(conn, spawn_calls=calls, monkeypatch=monkeypatch)
        task = kb.get_task(conn, task_id)

        assert result.spawned and calls
        assert task.worktree_base_ref == "origin/main"
        assert task.worktree_base_sha
    finally:
        conn.close()


def test_unmanaged_worktree_keeps_existing_head_behavior(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")
    _bare, _seed, local = _remote_fixture(tmp_path, branch="main")
    _git(local, "checkout", "-b", "local-only")
    local_head = _git(local, "rev-parse", "HEAD").stdout.strip()

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        task_id = _create_worktree_task(conn, local, branch="feature/unmanaged")
        target, _branch = kb._resolve_worktree_workspace(kb.get_task(conn, task_id))

        assert _git(target, "rev-parse", "HEAD").stdout.strip() == local_head
    finally:
        conn.close()


def test_missing_project_does_not_downgrade_to_scratch(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db(db_path=home / "kanban.db")

    conn = kb.connect(db_path=home / "kanban.db")
    try:
        with pytest.raises(ValueError, match="project"):
            kb.create_task(conn, title="missing project", project_id="does-not-exist")
    finally:
        conn.close()
