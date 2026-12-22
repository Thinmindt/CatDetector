#!/bin/bash
# Deploys the commit the repository's deploy branch names, when it is not the one
# deployed already, and rolls back a deploy that fails. Run as root by
# catdetector-deploy.timer, from the copy install-service.sh puts in
# /usr/local/bin. Git and uv run as the checkout's owner.
#
#   catdetector-deploy CHECKOUT REPOSITORY
#
# CATDETECTOR_ROOT puts the state under another root, and CATDETECTOR_STATUS_URL
# names another status page; the tests use them.
set -euo pipefail

status_url=${CATDETECTOR_STATUS_URL:-http://localhost:5000/api/status}
health_window=90
fetch_timeout=300

checkout=$1
repo_url=$2
state=${CATDETECTOR_ROOT:-}/var/lib/catdetector
user=$(stat -c %U "$checkout")
uv=$(getent passwd "$user" | cut -d: -f6)/.local/bin/uv

as_owner() { runuser -u "$user" -- "$@"; }
git_() { as_owner git -C "$checkout" "$@"; }
on_main() { [ "$(git_ branch --show-current)" = main ]; }
sync_venv() { as_owner "$uv" --directory "$checkout" sync --locked; }
restart() { systemctl restart catdetector.service; }
main_pid() { systemctl show --property=MainPID --value catdetector.service; }
skip() {
    echo "skipped: $1"
    exit 0
}

line() {
    printf 'repo=catdetector commit=%s dirty=no host=%s time=%s result=%s%s\n' \
        "$1" "$(uname -n)" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$2" "${3:+ failed=$3}"
}

healthy() {
    local pid
    pid=$(main_pid)
    sleep "$health_window"
    [ "$(main_pid)" = "$pid" ] &&
        curl -sS -m 10 "$status_url" | grep -q '"recorder": *true'
}

failed='' result='' before=''
[ ! -e "$state/failed" ] || read -r failed result before <"$state/failed" || true
if [ "$result" = rollback-failed ]; then
    echo "stopped: the rollback from $failed failed. Put main back on $before," \
        "run uv sync --locked, restart catdetector, then mark it rolled back:" \
        "echo \"$failed rolled-back $before\" | sudo tee $state/failed"
    exit 1
fi

branch=$(git_ branch --show-current)
[ "$branch" = main ] || skip "the checkout is on ${branch:-a detached HEAD}, not main"
git_ diff --quiet HEAD || skip "the checkout has uncommitted changes to tracked files"
[ "$(systemctl is-active catdetector.service)" != inactive ] ||
    skip "the service is stopped"

as_owner timeout "$fetch_timeout" git -C "$checkout" fetch --quiet "$repo_url" refs/heads/deploy
if ! grep -q "branch 'deploy' of " "$(git_ rev-parse --absolute-git-dir)/FETCH_HEAD"; then
    echo "stopped: $repo_url has no deploy branch"
    exit 1
fi
target=$(git_ rev-parse FETCH_HEAD)
head=$(git_ rev-parse HEAD)
deployed=$(sed -n 's/.* commit=\([0-9a-f]*\) .*/\1/p' "$state/deployed" 2>/dev/null || true)
mkdir -p "$state"
previous=$(cat "$state/deploying" 2>/dev/null || echo "$head")

if [ "$target" = "$previous" ] && [ "$target" = "$head" ]; then
    [ "$target" = "$deployed" ] || line "$target" recorded | tee "$state/deployed"
    exit 0
fi
if [ "$target" = "$failed" ]; then
    skip "$target failed before; waiting for the deploy branch to move"
fi
git_ merge-base --is-ancestor HEAD "$target" ||
    skip "the checkout has commits the deploy branch does not"

echo "$previous" >"$state/deploying"
sync "$state/deploying"
if git_ merge --quiet --ff-only "$target" && sync_venv && restart && healthy; then
    line "$target" deployed | tee "$state/deployed"
    rm "$state/deploying"
    exit 0
fi

result=rollback-failed
if on_main && git_ reset --quiet --keep "$previous" && sync_venv && restart && healthy; then
    result=rolled-back
fi
echo "$target $result $previous" >"$state/failed"
sync "$state/failed"
rm "$state/deploying"
line "$previous" "$result" "$target"
exit 1
