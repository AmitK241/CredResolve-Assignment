"""Git worktrees of the sandbox repo: the only place the agent writes code.

One worktree per request, on branch fix/req-<id>, under settings.worktrees_dir. The sandbox's main branch is
never checked out or written by the agent; it changes only through merge_branch(), which the human approval
flow (app/workflow/fix.py) calls after an approval row exists.
"""

import shutil
import subprocess
from pathlib import Path

from app.config import Settings

AGENT_IDENTITY = ("-c", "user.name=autonomous-product-agent", "-c", "user.email=agent@sandbox.invalid")
MAIN_BRANCH = "main"


class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str, check: bool = True, identity: tuple[str, ...] = AGENT_IDENTITY) -> str:
    proc = subprocess.run(["git", "-c", "core.longpaths=true", *identity, "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=60)
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def branch_name(request_id: int) -> str:
    return f"fix/req-{request_id}"


def worktree_path(settings: Settings, request_id: int) -> Path:
    return Path(settings.worktrees_dir) / f"req-{request_id}"


def artifacts_dir(settings: Settings, request_id: int) -> Path:
    """PR descriptions, patch files and escalation packages (local only)."""
    path = Path(settings.worktrees_dir) / "_artifacts" / f"req-{request_id}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_worktree(settings: Settings, request_id: int) -> Path:
    repo, path, branch = Path(settings.sandbox_path), worktree_path(settings, request_id), branch_name(request_id)
    if (path / ".git").exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = git(repo, "branch", "--list", branch).strip()
    if exists:
        git(repo, "worktree", "add", str(path), branch)
    else:
        git(repo, "worktree", "add", "-b", branch, str(path), MAIN_BRANCH)
    return path


def reset_worktree(path: Path) -> None:
    """Discard uncommitted changes of a failed attempt (inside the worktree only)."""
    git(path, "reset", "--hard", "HEAD")
    git(path, "clean", "-fd")
    # `clean -fd` keeps ignored files, so bytecode compiled from the failed attempt would survive. Python reuses a
    # .pyc when the source's size and mtime (whole seconds) match, so a next attempt of the same length written in
    # the same second would run the old code. Remove it.
    for cache in path.rglob("__pycache__"):
        if cache.is_dir() and path.resolve() in cache.resolve().parents:
            shutil.rmtree(cache, ignore_errors=True)


def diff(path: Path) -> str:
    return git(path, "diff")


def commit_all(path: Path, message: str) -> str:
    git(path, "add", "-A")
    git(path, "commit", "-m", message)
    return git(path, "rev-parse", "HEAD").strip()


def branch_patch(settings: Settings, request_id: int) -> str:
    return git(Path(settings.sandbox_path), "diff", f"{MAIN_BRANCH}...{branch_name(request_id)}")


def merge_branch(settings: Settings, request_id: int, merged_by: str, approval_id: int) -> str:
    """Merge fix/req-<id> into the sandbox main branch. Call only via app.workflow.fix.merge_approved_fix."""
    repo = Path(settings.sandbox_path)
    current = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if current != MAIN_BRANCH:
        raise GitError(f"sandbox repo must have {MAIN_BRANCH} checked out to merge (has {current})")
    identity = ("-c", f"user.name={merged_by}", "-c", "user.email=approver@sandbox.invalid")
    git(repo, "merge", "--no-ff", branch_name(request_id), "-m",
        f"Merge {branch_name(request_id)} (approval #{approval_id} by {merged_by})", identity=identity)
    return git(repo, "rev-parse", "HEAD").strip()


def remove_agent_worktree(settings: Settings, request_id: int) -> None:
    """Remove an agent worktree and its fix branch (used by the demo to start clean). Never touches main."""
    repo, path, branch = Path(settings.sandbox_path), worktree_path(settings, request_id), branch_name(request_id)
    if path.exists():
        git(repo, "worktree", "remove", "--force", str(path), check=False)
    git(repo, "worktree", "prune", check=False)
    if git(repo, "branch", "--list", branch).strip():
        git(repo, "branch", "-D", branch)


def list_worktrees(settings: Settings) -> str:
    return git(Path(settings.sandbox_path), "worktree", "list")
