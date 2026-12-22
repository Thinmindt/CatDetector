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
[ ! -e "$T/bad" ] || read -r kind bad <"$T/bad"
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
    'case "$1" in show) cat "$T/pid" ;;\n'
    '  is-active) s=$(cat "$T/active"); echo "$s"; [ "$s" = active ] ;; esac',
    "sleep": '[ "$failing" != crash ] || echo $(( $(cat "$T/pid") + 1 )) >"$T/pid"\n'
    '[ ! -e "$T/during" ] || . "$T/during"',
    "curl": 'if [ "$failing" = web-only ]; then r=false; else r=true; fi\n'
    'echo "{\\"detector\\":true,\\"recorder\\":$r}"',
    "sync": 'd=no; [ ! -e "$(dirname "$1")/deploying" ] || d=yes\n'
    'echo "${1##*/} head=$head deploying=$d: $(cat "$1")" >>"$T/sync.log"',
}
UV = '[ -n "$AS_OWNER" ] || exit 97; echo "$head" >>"$T/uv.log"; [ "$failing" != sync ]'
LINE = (
    r"repo=catdetector commit={commit} dirty=no host=\S+ "
    r"time=\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ result={result}{failed}"
)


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

    def run(
        self, url: str | None = None, status_url: str | None = None
    ) -> subprocess.CompletedProcess[str]:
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
        if status_url:
            env["CATDETECTOR_STATUS_URL"] = status_url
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
    assert result.stderr == ""
    assert pi.head() == sha
    deployed = LINE.format(commit=sha, result="deployed", failed="")
    assert re.fullmatch(deployed + "\n", pi.state("deployed"))
    assert pi.state("deployed") in result.stdout
    assert pi.restarts() == 1

    again = pi.run()
    assert again.returncode == 0
    assert again.stdout == ""
    assert pi.restarts() == 1


@pytest.mark.parametrize("ref", ["refs/tags/deploy", "refs/deploy"])
def test_another_ref_named_deploy_is_not_deployed(pi: Pi, ref: str) -> None:
    other = git(pi.upstream, "commit-tree", "-p", "HEAD", "-m", "other", "HEAD^{tree}")
    git(pi.upstream, "update-ref", ref, other)
    sha = pi.move_deploy("second")
    pi.run()

    assert pi.head() == sha


@pytest.mark.parametrize(
    "ref", ["refs/tags/refs/heads/deploy", "refs/heads/refs/heads/deploy"]
)
def test_a_ref_matching_only_the_full_name_is_not_deployed(pi: Pi, ref: str) -> None:
    head = pi.head()
    other = git(pi.upstream, "commit-tree", "-p", "HEAD", "-m", "other", "HEAD^{tree}")
    git(pi.upstream, "branch", "-D", "deploy")
    git(pi.upstream, "update-ref", ref, other)
    result = pi.run()

    assert result.returncode == 1
    assert pi.head() == head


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
    assert pi.state("failed").split() == [bad, "rolled-back", good]
    assert not (pi.tmp / "root/var/lib/catdetector/deploying").exists()

    restarts = pi.restarts()
    again = pi.run()
    assert again.returncode == 0
    waiting = f"{bad} failed before; waiting for the deploy branch to move"
    assert again.stdout == f"skipped: {waiting}\n"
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

    (pi.tmp / "bad").unlink()
    pi.move_deploy("fixed")
    restarts = pi.restarts()
    again = pi.run()
    assert again.returncode == 1
    assert again.stdout.startswith(f"stopped: the rollback from {bad} failed. ")
    assert f"Put main back on {good}," in again.stdout
    assert pi.restarts() == restarts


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
    assert pi.state("failed").split() == [bad, "rolled-back", good]


def test_each_marker_reaches_disk_before_the_step_it_guards(pi: Pi) -> None:
    good = pi.move_deploy("good")
    pi.run()
    bad = pi.move_deploy("bad")
    pi.fail("crash", bad)
    pi.run()

    synced = (pi.tmp / "sync.log").read_text().splitlines()
    assert synced[-2:] == [
        f"deploying head={good} deploying=yes: {good}",
        f"failed head={good} deploying=yes: {bad} rolled-back {good}",
    ]


def test_a_branch_moved_back_after_a_deploy_cut_off_is_skipped(pi: Pi) -> None:
    good = pi.move_deploy("good")
    pi.run()
    pi.move_deploy("bad")
    (pi.tmp / "root/var/lib/catdetector/deploying").write_text(good + "\n")
    git(pi.checkout, "pull", "-q", "--ff-only", str(pi.upstream), "deploy")
    git(pi.upstream, "branch", "-f", "deploy", good)
    result = pi.run()

    ahead = "the checkout has commits the deploy branch does not"
    assert result.stdout == f"skipped: {ahead}\n"


def readme_commands(after: str) -> list[str]:
    """The lines of the README's first fenced block after the text `after`."""
    readme = (ROOT / "README.md").read_text()
    assert after in readme, f"README.md no longer says {after!r}"
    block = readme.partition(after)[2].split("```")[1]
    return [line.strip() for line in block.strip().splitlines()]


def move_deploy_off_main(pi: Pi) -> str:
    git(pi.upstream, "switch", "-q", "-c", "by-hand")
    off_main = pi.move_deploy("off main")
    git(pi.upstream, "switch", "-q", "main")
    return off_main


def test_the_readme_moves_deploy_to_main_from_a_stale_clone(pi: Pi) -> None:
    git(pi.upstream, "branch", "-D", "deploy")
    admin = pi.tmp / "admin"
    git(pi.tmp, "clone", "-q", str(pi.upstream), str(admin))
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    git(admin, *identity, "commit", "-q", "--allow-empty", "-m", "unpushed")

    def run(after: str) -> str:
        for command in readme_commands(after):
            git(admin, *command.split()[1:])
        return git(pi.upstream, "rev-parse", "refs/heads/deploy")

    newer = pi.commit(pi.upstream, "newer")
    assert run("the first time before the script runs:") == newer
    newest = pi.commit(pi.upstream, "newest")
    git(pi.upstream, "tag", "deploy", move_deploy_off_main(pi))
    assert run("until the repository's admin puts it back:") == newest


def test_the_readme_puts_a_pi_back_after_a_hand_move_off_main(pi: Pi) -> None:
    off_main = move_deploy_off_main(pi)
    pi.run()
    git(pi.upstream, "branch", "-f", "deploy", "main")
    newer = pi.move_deploy("newer")
    assert pi.run().stdout.startswith("skipped: the checkout has commits")
    git(pi.upstream, "tag", "deploy", off_main)

    fetch, reset, sync, restart = readme_commands("repository `DEPLOY_REPO` names:")
    for command in (fetch, reset):
        url = "https://github.com/you/catdetector"
        git(pi.checkout, *command.replace(url, str(pi.upstream)).split()[1:])
    assert pi.head() == newer, "the README's way back took the tag, not the branch"
    assert (sync, restart) == ("uv sync --locked", "sudo systemctl restart catdetector")
    git(pi.upstream, "tag", "-d", "deploy")
    pi.run()
    newest = pi.move_deploy("newest")
    pi.run()

    assert pi.head() == newest


def test_a_rollback_leaves_a_branch_checked_out_during_it_alone(pi: Pi) -> None:
    good = pi.move_deploy("good")
    pi.run()
    good_line = pi.state("deployed")
    git(pi.checkout, "branch", "trial", good)
    bad = pi.move_deploy("bad")
    pi.fail("crash", bad)
    pi.during_health('"$REAL_GIT" -C "$CO" checkout -q trial')
    result = pi.run()

    assert result.returncode == 1
    assert pi.state("failed").split() == [bad, "rollback-failed", good]

    (pi.tmp / "during").unlink()
    git(pi.checkout, "checkout", "-q", "main")
    stopped = pi.run()
    assert stopped.returncode == 1
    assert pi.state("deployed") == good_line

    failed = pi.tmp / "root/var/lib/catdetector/failed"
    assert f'echo "{bad} rolled-back {good}" | sudo tee {failed}' in stopped.stdout
    git(pi.checkout, "reset", "-q", "--keep", good)
    failed.write_text(f"{bad} rolled-back {good}\n")
    restarts = pi.restarts()
    assert pi.run().returncode == 0
    assert pi.head() == good
    assert pi.restarts() == restarts


def test_an_empty_failed_marker_counts_as_none(pi: Pi) -> None:
    state = pi.tmp / "root/var/lib/catdetector"
    state.mkdir(parents=True)
    (state / "failed").write_text("")
    sha = pi.move_deploy("second")
    result = pi.run()

    assert result.returncode == 0, result.stderr
    assert pi.head() == sha


def test_a_fetch_that_hangs_ends_the_run(pi: Pi) -> None:
    pi.move_deploy("second")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        result = pi.run(url=f"http://127.0.0.1:{server.getsockname()[1]}/repo")

    assert result.returncode != 0
    assert pi.restarts() == 0


def test_a_status_page_that_hangs_fails_the_deploy(pi: Pi) -> None:
    good = pi.head()
    pi.move_deploy("second")
    (pi.tmp / "bin" / "curl").unlink()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        result = pi.run(status_url=f"http://127.0.0.1:{server.getsockname()[1]}/")

    assert result.returncode == 1
    assert pi.head() == good


@pytest.mark.parametrize("state", ["failed", "activating"])
def test_a_service_that_is_down_but_not_stopped_is_deployed(pi: Pi, state: str) -> None:
    (pi.tmp / "active").write_text(state + "\n")
    sha = pi.move_deploy("second")

    assert pi.run().returncode == 0
    assert pi.head() == sha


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


REPO = "https://example.invalid/catdetector"
TIMER = "/etc/systemd/system/catdetector-deploy.timer"
UNIT = "/etc/systemd/system/catdetector-deploy.service"
COPY = "/usr/local/bin/catdetector-deploy"
INSTALLER_STUBS = {
    "id": "echo 0",
    "systemd-escape": "echo mnt-nas.mount",
    "systemctl": 'echo "$*" >>"$T/systemctl.log"\n'
    '[ "$1" != restart ] || [ ! -e "$T/no-restart" ] || '
    '{ rm "$T/no-restart"; exit 1; }',
}


@dataclass
class Installer:
    tmp: Path

    def run(self, deploy_repo: str = "") -> subprocess.CompletedProcess[str]:
        setting = f"DEPLOY_REPO={deploy_repo}\n" if deploy_repo else ""
        (self.tmp / "co" / ".env").write_text("NETWORK_SHARE_DIR=/mnt/nas\n" + setting)
        return subprocess.run(  # noqa: S603 -- fixed argv
            [BASH, str(self.tmp / "co" / "deploy" / "install-service.sh")],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "T": str(self.tmp),
                "CATDETECTOR_ROOT": str(self.tmp / "root"),
            },
            check=False,
            timeout=30,
        )

    def path(self, installed: str) -> Path:
        return self.tmp / "root" / installed.lstrip("/")

    def calls(self, text: str) -> int:
        return (self.tmp / "systemctl.log").read_text().count(text)


@pytest.fixture
def installer(tmp_path: Path) -> Installer:
    shutil.copytree(ROOT / "deploy", tmp_path / "co" / "deploy")
    for name, body in INSTALLER_STUBS.items():
        path = tmp_path / "bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    (tmp_path / "root/etc/systemd/system").mkdir(parents=True)
    (tmp_path / "root/usr/local/bin").mkdir(parents=True)
    return Installer(tmp_path)


def test_an_install_without_deploy_repo_has_no_timer(installer: Installer) -> None:
    result = installer.run()

    assert result.returncode == 0, result.stderr
    assert not any(installer.path(p).exists() for p in (TIMER, UNIT, COPY))
    assert installer.calls("catdetector-deploy") == 0


def test_an_install_with_deploy_repo_enables_its_timer(installer: Installer) -> None:
    assert installer.run(REPO).returncode == 0
    sources = installer.tmp / "co" / "deploy"
    for name in ("catdetector-deploy.timer", "deploy.sh"):
        (sources / name).write_text((sources / name).read_text() + "# changed\n")
    moved = REPO + "-moved"
    result = installer.run(moved)

    assert result.returncode == 0, result.stderr
    assert "repo=" not in result.stdout
    assert installer.calls("enable --now catdetector-deploy.timer") == 1
    timer = (sources / "catdetector-deploy.timer").read_text()
    assert installer.path(TIMER).read_text() == timer
    copy = installer.path(COPY)
    assert copy.read_bytes() == (sources / "deploy.sh").read_bytes()
    assert copy.stat().st_mode & 0o777 == 0o755
    execstart = f"ExecStart={COPY} {installer.tmp / 'co'} {moved}\n"
    assert execstart in installer.path(UNIT).read_text()


def test_an_install_cut_off_at_the_restart_enables_the_timer_on_a_rerun(
    installer: Installer,
) -> None:
    (installer.tmp / "no-restart").touch()
    assert installer.run(REPO).returncode != 0
    assert installer.run(REPO).returncode == 0
    assert installer.calls("enable --now catdetector-deploy.timer") == 1


def test_an_install_without_deploy_repo_removes_the_timer(installer: Installer) -> None:
    installer.run(REPO)
    result = installer.run()

    assert result.returncode == 0, result.stderr
    assert installer.calls("disable --now catdetector-deploy.timer") == 1
    assert not any(installer.path(p).exists() for p in (TIMER, UNIT, COPY))
