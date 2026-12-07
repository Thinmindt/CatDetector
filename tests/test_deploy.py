"""deploy.sh against a fake upstream and checkout; systemd, uv and the web are stubs."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "deploy.sh"
GIT = shutil.which("git") or "/usr/bin/git"
BASH = shutil.which("bash") or "/bin/bash"
TIMEOUT = shutil.which("timeout") or "/usr/bin/timeout"
HERMETIC = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

# $T/bad holds "<kind> <commit pattern>": the stubs fail that way at a matching HEAD.
PRELUDE = """#!/bin/sh
read -r kind bad <"$T/bad" 2>/dev/null
head=$("$REAL_GIT" -C "$CO" rev-parse HEAD)
case $head in $bad) failing=$kind ;; *) failing= ;; esac
"""
STUBS = {
    "runuser": '[ "$2" = "$(stat -c %U "$CO")" ] || exit 99\n'
    'shift 3; AS_OWNER=1 exec "$@"',
    "git": '[ -n "$AS_OWNER" ] || { echo "git as root" >&2; exit 98; }\n'
    'exec "$REAL_GIT" "$@"',
    "timeout": 'shift; exec "$REAL_TIMEOUT" 2 "$@"',
    "getent": 'echo "owner:x:1000:1000::$T/home:/bin/sh"',
    "systemctl": 'echo "$*" >>"$T/systemctl.log"\n'
    'case "$1" in show) cat "$T/pid" ;; is-active) cat "$T/active" ;; esac',
    "sleep": '[ "$failing" != crash ] || echo $(( $(cat "$T/pid") + 1 )) >"$T/pid"\n'
    '[ ! -e "$T/during" ] || . "$T/during"',
    "curl": 'if [ "$failing" = web-only ]; then r=false; else r=true; fi\n'
    'echo "{\\"detector\\":true,\\"recorder\\":$r}"',
}
UV = '[ -n "$AS_OWNER" ] || exit 97; echo "$head" >>"$T/uv.log"; [ "$failing" != sync ]'
LINE = (
    r"repo=catdetector commit={commit} dirty=no host=\S+ "
    r"time=\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ result={result}{failed}"
)
INSTALLED = "/usr/local/bin/catdetector-deploy"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 -- fixed argv
        [GIT, "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, **HERMETIC},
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

    def run(self, url: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            **HERMETIC,
            "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "T": str(self.tmp),
            "CO": str(self.checkout),
            "REAL_GIT": GIT,
            "REAL_TIMEOUT": TIMEOUT,
            "CATDETECTOR_ROOT": str(self.tmp / "root"),
        }
        return subprocess.run(  # noqa: S603 -- fixed argv
            [BASH, str(SCRIPT), str(self.checkout), url or str(self.upstream)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=30,
        )

    def head(self) -> str:
        return git(self.checkout, "rev-parse", "HEAD")

    def restarts(self) -> int:
        log = self.tmp / "systemctl.log"
        return log.read_text().count("restart") if log.exists() else 0

    def state(self, name: str) -> str:
        return (self.tmp / "root/var/lib/catdetector" / name).read_text()

    def fail(self, kind: str, commit: str) -> None:
        (self.tmp / "bad").write_text(f"{kind} {commit}")

    def during_health(self, script: str) -> None:
        (self.tmp / "during").write_text(script)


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
    (tmp_path / "pid").write_text("100\n")
    (tmp_path / "active").write_text("active\n")
    return Pi(tmp_path, upstream, checkout)


def test_a_moved_branch_deploys_once_and_says_what_runs(pi: Pi) -> None:
    sha = pi.move_deploy("second")
    result = pi.run()

    assert result.returncode == 0, result.stderr
    assert pi.head() == sha
    deployed = LINE.format(commit=sha, result="deployed", failed="")
    assert re.fullmatch(deployed + "\n", pi.state("deployed"))
    assert pi.state("deployed") in result.stdout
    assert pi.restarts() == 1

    assert pi.run().returncode == 0
    assert pi.restarts() == 1


def test_a_checkout_at_the_branch_is_recorded_without_a_restart(pi: Pi) -> None:
    result = pi.run()

    assert result.returncode == 0, result.stderr
    recorded = LINE.format(commit=pi.head(), result="recorded", failed="")
    assert re.fullmatch(recorded + "\n", pi.state("deployed"))
    assert pi.restarts() == 0


def test_a_checkout_moved_by_hand_is_deployed_again(pi: Pi) -> None:
    sha = pi.move_deploy("second")
    pi.run()
    git(pi.checkout, "reset", "-q", "--hard", "HEAD~1")
    result = pi.run()

    assert result.returncode == 0, result.stderr
    assert pi.head() == sha
    assert pi.restarts() == 2


@pytest.mark.parametrize("kind", ["sync", "crash", "web-only"])
def test_a_failed_deploy_rolls_back_until_the_branch_moves(pi: Pi, kind: str) -> None:
    good = pi.move_deploy("good")
    pi.run()
    good_line = pi.state("deployed")
    bad = pi.move_deploy("bad")
    pi.fail(kind, bad)
    result = pi.run()

    assert result.returncode == 1
    assert pi.head() == good
    assert (pi.tmp / "uv.log").read_text().splitlines()[-1] == good
    failed = LINE.format(commit=good, result="rolled-back", failed=f" failed={bad}")
    assert re.search(failed, result.stdout), result.stdout
    assert pi.state("deployed") == good_line
    assert pi.state("failed").split() == [bad, "rolled-back"]
    assert not (pi.tmp / "root/var/lib/catdetector/deploying").exists()

    restarts = pi.restarts()
    again = pi.run()
    assert again.returncode == 0
    assert f"{bad} failed before (rolled-back)" in again.stdout
    assert pi.restarts() == restarts

    fixed = pi.move_deploy("fixed")
    assert pi.run().returncode == 0
    assert pi.head() == fixed


def test_a_rollback_that_fails_says_so_on_every_run(pi: Pi) -> None:
    good = pi.move_deploy("good")
    pi.run()
    good_line = pi.state("deployed")
    bad = pi.move_deploy("bad")
    pi.fail("sync", "*")
    result = pi.run()

    assert result.returncode == 1
    failed = LINE.format(commit=good, result="rollback-failed", failed=f" failed={bad}")
    assert re.search(failed, result.stdout), result.stdout
    assert pi.state("deployed") == good_line

    again = pi.run()
    assert again.returncode == 1
    assert f"{bad} failed before (rollback-failed)" in again.stdout


def test_a_deploy_cut_off_midway_rolls_back_to_the_commit_before_it(pi: Pi) -> None:
    good = pi.move_deploy("good")
    pi.run()
    bad = pi.move_deploy("bad")
    (pi.tmp / "root/var/lib/catdetector/deploying").write_text(good + "\n")
    git(pi.checkout, "pull", "-q", "--ff-only", str(pi.upstream), "deploy")
    pi.fail("crash", bad)
    result = pi.run()

    assert result.returncode == 1
    assert pi.head() == good
    assert pi.state("failed").split() == [bad, "rolled-back"]


def test_a_rollback_leaves_a_branch_checked_out_during_it_alone(pi: Pi) -> None:
    good = pi.move_deploy("good")
    pi.run()
    git(pi.checkout, "branch", "trial", good)
    bad = pi.move_deploy("bad")
    pi.fail("crash", bad)
    pi.during_health('"$REAL_GIT" -C "$CO" checkout -q trial')
    result = pi.run()

    assert result.returncode == 1
    assert git(pi.checkout, "rev-parse", "trial") == good
    assert git(pi.checkout, "rev-parse", "main") == bad
    assert pi.state("failed").split() == [bad, "rollback-failed"]


def test_a_fetch_that_hangs_ends_the_run(pi: Pi) -> None:
    pi.move_deploy("second")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        result = pi.run(url=f"http://127.0.0.1:{server.getsockname()[1]}/repo")

    assert result.returncode != 0
    assert pi.restarts() == 0


def in_checkout(*args: str) -> Callable[[Pi], object]:
    return lambda pi: git(pi.checkout, *args)


def edit_tracked(pi: Pi) -> None:
    (pi.checkout / "deploy" / "deploy.sh").write_text("edited")


def commit_locally(pi: Pi) -> None:
    pi.commit(pi.checkout, "local")


def service(state: str) -> Callable[[Pi], object]:
    return lambda pi: (pi.tmp / "active").write_text(state + "\n")


@pytest.mark.parametrize(
    ("change", "reason", "undo"),
    [
        pytest.param(
            in_checkout("checkout", "-qb", "trial"),
            "the checkout is on trial, not main",
            in_checkout("checkout", "-q", "main"),
            id="branch",
        ),
        pytest.param(
            in_checkout("checkout", "-q", "--detach"),
            "the checkout is on a detached HEAD, not main",
            in_checkout("checkout", "-q", "main"),
            id="detached",
        ),
        pytest.param(
            edit_tracked,
            "the checkout has uncommitted changes to tracked files",
            in_checkout("checkout", "--", "."),
            id="dirty",
        ),
        pytest.param(
            commit_locally,
            "the checkout has commits the deploy branch does not",
            in_checkout("reset", "-q", "--hard", "HEAD~1"),
            id="ahead",
        ),
        pytest.param(
            service("inactive"),
            "the service is stopped",
            service("active"),
            id="stopped",
        ),
    ],
)
def test_a_pi_in_use_is_left_alone(
    pi: Pi,
    change: Callable[[Pi], object],
    reason: str,
    undo: Callable[[Pi], object],
) -> None:
    sha = pi.move_deploy("second")
    change(pi)
    result = pi.run()

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"skipped: {reason}\n"
    assert pi.restarts() == 0

    undo(pi)
    assert pi.run().returncode == 0
    assert pi.head() == sha


def test_the_timer_runs_the_copy_the_installer_writes() -> None:
    unit = (ROOT / "deploy" / "catdetector-deploy.service.in").read_text()
    installer = (ROOT / "deploy" / "install-service.sh").read_text()

    runs = re.search(r"^ExecStart=(\S+) ", unit, re.MULTILINE)
    assert runs is not None
    assert runs[1] == INSTALLED
    assert f"install -m 0755 deploy.sh {INSTALLED}\n" in installer
