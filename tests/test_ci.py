"""ci.yml: when it and its deploy job run, what they may do, and the job's steps."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CI = (Path(__file__).resolve().parent.parent / ".github/workflows/ci.yml").read_text()
WORKFLOW: dict[Any, Any] = yaml.safe_load(CI)
TRIGGERS = WORKFLOW[True]  # YAML 1.1 reads the key `on` as true
JOBS: dict[str, dict[str, Any]] = WORKFLOW["jobs"]
DEPLOY = JOBS.get("deploy", {})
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


def checkout_step() -> dict[str, Any]:
    uses = [s for s in DEPLOY.get("steps", []) if "uses" in s]
    return next((s for s in uses if s["uses"].startswith("actions/checkout@")), {})


def run_steps() -> list[str]:
    """The deploy job's scripts, each to be run whatever the step before did.

    So a step or job that the runner runs only on some outcomes fails the test.
    """
    steps = DEPLOY.get("steps", [])
    assert "continue-on-error" not in DEPLOY
    assert not [s for s in steps if {"if", "continue-on-error"} & s.keys()]
    return [s["run"] for s in steps if "run" in s]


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


def deploy_from(tmp: Path, commit: str) -> int:
    """The job's checkout at commit, as deep as its fetch-depth, then its run steps.

    Like the runner, each step is a bash of its own, and the first that fails
    ends the job. Returns the job's exit status.
    """
    clone = tmp / "clone"
    git(tmp, "init", "-q", str(clone))
    git(clone, "remote", "add", "origin", str(tmp / "origin"))
    if checkout_step().get("with", {}).get("fetch-depth", 1) == 0:
        git(clone, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    else:
        git(clone, "fetch", "-q", "--depth=1", "origin", commit)
    git(clone, "checkout", "-q", "--detach", commit)
    for script in run_steps():
        status = subprocess.run(  # noqa: S603 -- a step with no shell: runs as bash -e
            [BASH, "-e", "-c", script],
            cwd=clone,
            capture_output=True,
            check=False,
            env=ENV,
        ).returncode
        if status != 0:
            return status
    return 0


def test_no_run_on_main_cancels_or_waits_for_another() -> None:
    assert WORKFLOW["concurrency"]["group"] == (
        "${{ github.workflow }}-"
        "${{ github.ref == 'refs/heads/main' && github.sha || github.ref }}"
    )
    assert not [name for name, job in JOBS.items() if "concurrency" in job]


def test_moving_deploy_starts_no_run_of_its_own() -> None:
    assert TRIGGERS["push"] == {"branches-ignore": ["deploy"]}


def test_no_job_gets_a_token_that_can_write() -> None:
    assert WORKFLOW["permissions"] == {"contents": "read"}
    assert not [name for name, job in JOBS.items() if "permissions" in job]


def test_the_deploy_job_waits_for_every_other_job() -> None:
    assert set(DEPLOY.get("needs", [])) == set(JOBS) - {"deploy"}


def test_the_deploy_job_runs_only_for_main_and_only_when_its_needs_passed() -> None:
    assert DEPLOY.get("if") == "github.ref == 'refs/heads/main'"


def test_the_deploy_job_pushes_with_the_key_only_main_can_read() -> None:
    assert DEPLOY.get("environment") == "deploy"
    assert checkout_step().get("with", {}).get("ssh-key") == "${{ secrets.DEPLOY_KEY }}"


@pytest.mark.parametrize("deploy", ["behind", "not there yet"])
def test_the_deploy_job_moves_deploy_forward_to_its_commit(
    tmp_path: Path, deploy: str
) -> None:
    old, new = origin_with_main(tmp_path, 2)
    if deploy == "behind":
        git(tmp_path / "origin", "branch", "deploy", old)

    assert deploy_from(tmp_path, new) == 0
    assert git(tmp_path / "origin", "rev-parse", "deploy") == new


def test_a_commit_deploy_already_holds_passes_and_leaves_deploy_alone(
    tmp_path: Path,
) -> None:
    old, new = origin_with_main(tmp_path, 2)
    git(tmp_path / "origin", "branch", "deploy", new)

    assert deploy_from(tmp_path, old) == 0
    assert git(tmp_path / "origin", "rev-parse", "deploy") == new


def test_a_deploy_on_a_commit_main_lacks_fails_the_job_and_stays(
    tmp_path: Path,
) -> None:
    old, new = origin_with_main(tmp_path, 2)
    origin = tmp_path / "origin"
    off_main = side_commit(origin, old)
    git(origin, "branch", "deploy", off_main)

    assert deploy_from(tmp_path, new) != 0
    assert git(origin, "rev-parse", "deploy") == off_main
