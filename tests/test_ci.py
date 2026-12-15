"""ci.yml's deploy job: when it runs, and its steps run against a fake origin."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

CI = (Path(__file__).resolve().parent.parent / ".github/workflows/ci.yml").read_text()
JOBS = re.findall(r"^  ([\w-]+):$", CI.partition("\njobs:\n")[2], re.MULTILINE)
GIT = shutil.which("git") or "/usr/bin/git"
BASH = shutil.which("bash") or "/bin/bash"
ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


def deploy_job() -> str:
    return CI.partition("\n  deploy:\n")[2]


def setting(name: str, default: str = "") -> str:
    found = re.search(rf"^\s+{name}: (.*)$", deploy_job(), re.MULTILINE)
    return found.group(1) if found else default


def run_steps() -> str:
    return " && ".join(re.findall(r"^\s+- run: (.*)$", deploy_job(), re.MULTILINE))


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 -- fixed argv
        [GIT, "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        env=ENV,
    ).stdout.strip()


def origin_with_main(tmp: Path, commits: int) -> list[str]:
    origin = tmp / "origin"
    git(tmp, "init", "-q", "-b", "main", str(origin))
    shas = []
    for n in range(commits):
        git(origin, "commit", "-q", "--allow-empty", "-m", f"commit {n}")
        shas.append(git(origin, "rev-parse", "HEAD"))
    return shas


def side_commit(origin: Path, parent: str) -> str:
    """A commit on top of parent that main does not have."""
    tree = git(origin, "rev-parse", f"{parent}^{{tree}}")
    return git(origin, "commit-tree", tree, "-p", parent, "-m", "moved by hand")


def deploy_from(tmp: Path, commit: str) -> subprocess.CompletedProcess[str]:
    """The job's checkout at commit, as deep as its fetch-depth, then its run steps."""
    clone = tmp / "clone"
    git(tmp, "init", "-q", str(clone))
    git(clone, "remote", "add", "origin", str(tmp / "origin"))
    if setting("fetch-depth", default="1") == "0":
        git(clone, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    else:
        git(clone, "fetch", "-q", "--depth=1", "origin", commit)
    git(clone, "checkout", "-q", "--detach", commit)
    return subprocess.run(  # noqa: S603 -- fixed argv
        [BASH, "-c", run_steps()],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
        env=ENV,
    )


def test_a_run_on_main_waits_for_the_one_before_rather_than_canceling_it() -> None:
    cancel = re.search(r"^  cancel-in-progress: (.*)$", CI, re.MULTILINE)
    assert cancel
    assert cancel.group(1) == "${{ github.ref != 'refs/heads/main' }}"


def test_the_deploy_job_waits_for_every_other_job() -> None:
    needs = setting("needs").strip("[]").split(", ")
    assert set(needs) == set(JOBS) - {"deploy"}


def test_the_deploy_job_runs_only_for_main_and_only_when_its_needs_passed() -> None:
    assert setting("if") == "github.ref == 'refs/heads/main'"


def test_the_deploy_job_pushes_with_the_key_only_main_can_read() -> None:
    assert setting("environment") == "deploy"
    assert setting("ssh-key") == "${{ secrets.DEPLOY_KEY }}"


def test_the_deploy_job_moves_deploy_forward_to_its_commit(tmp_path: Path) -> None:
    old, new = origin_with_main(tmp_path, 2)
    git(tmp_path / "origin", "branch", "deploy", old)

    assert deploy_from(tmp_path, new).returncode == 0
    assert git(tmp_path / "origin", "rev-parse", "deploy") == new


@pytest.mark.parametrize("on", ["a newer commit on main", "a commit main lacks"])
def test_the_deploy_job_moves_deploy_only_forward(tmp_path: Path, on: str) -> None:
    old, new = origin_with_main(tmp_path, 2)
    origin = tmp_path / "origin"
    if on == "a newer commit on main":
        there, pushed = new, old
    else:
        there, pushed = side_commit(origin, old), new
    git(origin, "branch", "deploy", there)

    assert deploy_from(tmp_path, pushed).returncode != 0
    assert git(origin, "rev-parse", "deploy") == there
