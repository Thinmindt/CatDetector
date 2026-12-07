"""deploy.sh against a fake upstream and checkout; systemd, uv and the web are stubs."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "deploy.sh"
REPO_URL = "https://github.com/Thinmindt/CatDetector"
GIT = shutil.which("git") or "/usr/bin/git"
BASH = shutil.which("bash") or "/bin/bash"

# $T/bad holds "<kind> <commit pattern>": the stubs fail that way at a matching HEAD.
PRELUDE = """#!/bin/sh
read -r kind bad <"$T/bad" 2>/dev/null
head=$(git -C "$CO" rev-parse HEAD)
case $head in $bad) failing=$kind ;; *) failing= ;; esac
"""
STUBS = {
    "runuser": 'shift 3; exec "$@"',
    "getent": 'echo "owner:x:1000:1000::$T/home:/bin/sh"',
    "systemctl": 'echo "$*" >>"$T/systemctl.log"; [ "$1" != show ] || cat "$T/pid"',
    "sleep": '[ "$failing" != crash ] || echo $(( $(cat "$T/pid") + 1 )) >"$T/pid"',
    "curl": 'if [ "$failing" = web-only ]; then r=false; else r=true; fi\n'
    'echo "{\\"detector\\":true,\\"recorder\\":$r}"',
}
UV = 'echo "$head" >>"$T/uv.log"; [ "$failing" != sync ]'
LINE = (
    r"repo=catdetector commit={commit} dirty=no host=\S+ "
    r"time=\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ result={result}{failed}"
)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 -- fixed argv
        [GIT, "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@dataclass
class Pi:
    tmp: Path
    upstream: Path
    checkout: Path

    def commit(self, repo: Path, text: str) -> str:
        (repo / "deploy" / "deploy.sh").write_text(text)
        git(repo, "commit", "-qam", text)
        return git(repo, "rev-parse", "HEAD")

    def move_deploy(self, text: str) -> str:
        sha = self.commit(self.upstream, text)
        git(self.upstream, "branch", "-f", "deploy", sha)
        return sha

    def run(self) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "T": str(self.tmp),
            "CO": str(self.checkout),
            "CATDETECTOR_ROOT": str(self.tmp / "root"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.upstream}.insteadOf",
            "GIT_CONFIG_VALUE_0": REPO_URL,
        }
        return subprocess.run(  # noqa: S603 -- fixed argv
            [BASH, str(SCRIPT), str(self.checkout)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def head(self) -> str:
        return git(self.checkout, "rev-parse", "HEAD")

    def restarts(self) -> int:
        log = self.tmp / "systemctl.log"
        return log.read_text().count("restart") if log.exists() else 0

    def deployed(self) -> str:
        return (self.tmp / "root/var/lib/catdetector/deployed").read_text()

    def fail(self, kind: str, commit: str) -> None:
        (self.tmp / "bad").write_text(f"{kind} {commit}")


def stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PRELUDE + body + "\n")
    path.chmod(0o755)


@pytest.fixture
def pi(tmp_path: Path) -> Pi:
    upstream = tmp_path / "upstream"
    (upstream / "deploy").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(upstream))
    git(upstream, "config", "user.email", "test@example.invalid")
    git(upstream, "config", "user.name", "test")
    (upstream / "deploy" / "deploy.sh").write_text("first")
    git(upstream, "add", ".")
    git(upstream, "commit", "-qm", "first")
    git(upstream, "branch", "deploy")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(upstream), str(checkout))
    git(checkout, "config", "user.email", "test@example.invalid")
    git(checkout, "config", "user.name", "test")
    for name, body in STUBS.items():
        stub(tmp_path / "bin" / name, body)
    stub(tmp_path / "home/.local/bin/uv", UV)
    (tmp_path / "root/usr/local/bin").mkdir(parents=True)
    (tmp_path / "pid").write_text("100\n")
    return Pi(tmp_path, upstream, checkout)


def test_a_moved_branch_deploys_once_and_says_what_runs(pi: Pi) -> None:
    sha = pi.move_deploy("second")
    result = pi.run()

    assert result.returncode == 0, result.stderr
    assert pi.head() == sha
    deployed = LINE.format(commit=sha, result="deployed", failed="")
    assert re.fullmatch(deployed + "\n", pi.deployed())
    assert pi.deployed() in result.stdout
    assert (pi.tmp / "root/usr/local/bin/catdetector-deploy").read_text() == "second"
    assert pi.restarts() == 1

    assert pi.run().returncode == 0
    assert pi.restarts() == 1


@pytest.mark.parametrize("kind", ["sync", "crash", "web-only"])
def test_a_failed_deploy_rolls_back_until_the_branch_moves(pi: Pi, kind: str) -> None:
    good = pi.move_deploy("good")
    pi.run()
    bad = pi.move_deploy("bad")
    pi.fail(kind, bad)
    result = pi.run()

    assert result.returncode == 1
    assert pi.head() == good
    assert (pi.tmp / "uv.log").read_text().splitlines()[-1] == good
    failed = LINE.format(commit=good, result="rolled-back", failed=f" failed={bad}")
    assert re.search(failed, result.stdout), result.stdout
    assert f"commit={good} " in pi.deployed()
    assert (pi.tmp / "root/var/lib/catdetector/failed").read_text().strip() == bad

    restarts = pi.restarts()
    assert pi.run().returncode == 0
    assert pi.restarts() == restarts

    fixed = pi.move_deploy("fixed")
    assert pi.run().returncode == 0
    assert pi.head() == fixed


def test_a_rollback_that_fails_says_so(pi: Pi) -> None:
    good = pi.move_deploy("good")
    pi.run()
    bad = pi.move_deploy("bad")
    pi.fail("sync", "*")
    result = pi.run()

    assert result.returncode == 1
    failed = LINE.format(commit=good, result="rollback-failed", failed=f" failed={bad}")
    assert re.search(failed, result.stdout), result.stdout


@pytest.mark.parametrize(
    ("change", "undo"),
    [
        ("branch", ["checkout", "-q", "main"]),
        ("dirty", ["checkout", "--", "."]),
        ("local commit", ["reset", "-q", "--hard", "HEAD~1"]),
    ],
)
def test_a_checkout_under_trial_is_left_alone(
    pi: Pi, change: str, undo: list[str]
) -> None:
    sha = pi.move_deploy("second")
    if change == "branch":
        git(pi.checkout, "checkout", "-qb", "trial")
    elif change == "dirty":
        (pi.checkout / "deploy" / "deploy.sh").write_text("edited")
    else:
        pi.commit(pi.checkout, "local")
    before = pi.head()
    result = pi.run()

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("skipped: ")
    assert pi.restarts() == 0
    assert pi.head() == before

    git(pi.checkout, *undo)
    assert pi.run().returncode == 0
    assert pi.head() == sha
