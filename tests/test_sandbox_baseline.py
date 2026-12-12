"""Phase 1 check: the sandbox's planted bugs are reproducible from the `planted-bugs` tag.

The sandbox's own tests are *meant* to fail until the agent fixes them in a worktree, so the
main suite does not run them directly. Instead it rebuilds the tagged baseline in a temp folder
and asserts that exactly the two bug tests fail, for the right reason.
"""

import subprocess
import sys

from app.config import get_settings


def test_sandbox_planted_bugs_reproduce(tmp_path):
    sandbox = get_settings().sandbox_path
    assert (sandbox / ".git").exists(), f"sandbox repo missing at {sandbox}"
    clone = tmp_path / "sb"
    subprocess.run(["git", "-c", "core.longpaths=true", "clone", "-q", str(sandbox), str(clone)], check=True)
    subprocess.run(["git", "-c", "core.longpaths=true", "-C", str(clone), "checkout", "-q", "planted-bugs"], check=True)

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=clone, capture_output=True, text=True, timeout=120,
    )
    out = result.stdout
    assert result.returncode == 1, out
    assert "2 failed, 3 passed" in out, out
    assert "FAILED tests/test_collections_summary.py::test_reversed_payments_excluded" in out
    assert "FAILED tests/test_collections_summary.py::test_date_filter_uses_ist" in out
    assert "assert 1400 == 1000" in out  # reversed payment counted
    assert "assert 800 == 1200" in out  # UTC day boundaries

    repro = subprocess.run(
        [sys.executable, "scripts/reproduce_collection_mismatch.py", "--db", str(tmp_path / "c.db")],
        cwd=clone, capture_output=True, text=True, timeout=120,
    )
    assert repro.returncode == 1, repro.stdout + repro.stderr
    assert "MISMATCH" in repro.stdout
