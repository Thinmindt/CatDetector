#!/bin/bash
# Deploys the commit the repository's deploy branch names, when it is not the one
# deployed already, and rolls back a deploy that fails. Run as root by
# catdetector-deploy.timer, from the copy install-service.sh puts in
# /usr/local/bin. Git and uv run as the checkout's owner.
#
#   catdetector-deploy CHECKOUT REPOSITORY
#
# CATDETECTOR_ROOT puts the state under another root; the tests use it.
set -euo pipefail

status_url=http://localhost:5000/api/status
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

branch=$(git_ branch --show-current)
[ "$branch" = main ] || skip "the checkout is on ${branch:-a detached HEAD}, not main"
git_ diff --quiet HEAD || skip "the checkout has uncommitted changes to tracked files"
[ "$(systemctl is-active catdetector.service || true)" != inactive ] ||
    skip "the service is stopped"

as_owner timeout "$fetch_timeout" git -C "$checkout" fetch --quiet "$repo_url" deploy
target=$(git_ rev-parse FETCH_HEAD)
deployed=$(sed -n 's/.* commit=\([0-9a-f]*\) .*/\1/p' "$state/deployed" 2>/dev/null || true)
mkdir -p "$state"
previous=$(cat "$state/deploying" 2>/dev/null || git_ rev-parse HEAD)

if [ "$target" = "$previous" ]; then
    [ "$target" = "$deployed" ] || line "$target" recorded | tee "$state/deployed"
    exit 0
fi
failed='' result=''
read -r failed result <"$state/failed" 2>/dev/null || true
if [ "$target" = "$failed" ]; then
    echo "skipped: $target failed before ($result); waiting for the deploy branch to move"
    [ "$result" = rolled-back ] && exit 0
    exit 1
fi
git_ merge-base --is-ancestor HEAD "$target" ||
    skip "the checkout has commits the deploy branch does not"

echo "$previous" >"$state/deploying"
if git_ merge --quiet --ff-only "$target" && sync_venv && restart && healthy; then
    line "$target" deployed | tee "$state/deployed"
    rm "$state/deploying"
    exit 0
fi

result=rollback-failed
if on_main && git_ reset --quiet --keep "$previous" && sync_venv && restart && healthy; then
    result=rolled-back
fi
echo "$target $result" >"$state/failed"
rm "$state/deploying"
line "$previous" "$result" "$target"
exit 1
