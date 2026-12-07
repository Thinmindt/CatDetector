#!/bin/bash
# Deploys the commit the public repository's deploy branch names, when it is not
# the one deployed already, and rolls back a deploy that fails. Run as root by
# catdetector-deploy.timer, from the copy install-service.sh puts in
# /usr/local/bin. Git and uv run as the checkout's owner.
#
#   catdetector-deploy CHECKOUT
#
# CATDETECTOR_ROOT puts the state and the installed copy under another root; the
# tests use it.
set -euo pipefail

repo_url=https://github.com/Thinmindt/CatDetector
status_url=http://localhost:5000/api/status
health_window=90

checkout=$1
root=${CATDETECTOR_ROOT:-}
state=$root/var/lib/catdetector
user=$(stat -c %U "$checkout")
uv=$(getent passwd "$user" | cut -d: -f6)/.local/bin/uv

as_owner() { runuser -u "$user" -- "$@"; }
git_() { as_owner git -C "$checkout" "$@"; }
sync_venv() { as_owner "$uv" --directory "$checkout" sync --locked; }
main_pid() { systemctl show --property=MainPID --value catdetector.service; }

line() {
    printf 'repo=catdetector commit=%s dirty=no host=%s time=%s result=%s%s\n' \
        "$1" "$(uname -n)" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$2" "${3:+ failed=$3}"
}

healthy() {
    local pid
    pid=$(main_pid)
    sleep "$health_window"
    [ "$(main_pid)" = "$pid" ] &&
        curl -fsS -m 10 "$status_url" | grep -q '"recorder": *true'
}

branch=$(git_ branch --show-current)
if [ "$branch" != main ]; then
    echo "skipped: the checkout is on ${branch:-a detached HEAD}, not main"
    exit 0
fi
if ! git_ diff --quiet HEAD; then
    echo "skipped: the checkout has uncommitted changes to tracked files"
    exit 0
fi

git_ fetch --quiet "$repo_url" deploy
target=$(git_ rev-parse FETCH_HEAD)
current=$(git_ rev-parse HEAD)
deployed=$(sed -n 's/.* commit=\([0-9a-f]*\) .*/\1/p' "$state/deployed" 2>/dev/null || true)

if [ "$target" = "$deployed" ]; then
    exit 0
fi
if [ "$target" = "$(cat "$state/failed" 2>/dev/null)" ]; then
    echo "skipped: $target failed before; waiting for the deploy branch to move"
    exit 0
fi
if ! git_ merge-base --is-ancestor HEAD "$target"; then
    echo "skipped: the checkout has commits the deploy branch does not"
    exit 0
fi

mkdir -p "$state"
if git_ merge --quiet --ff-only "$target" && sync_venv &&
    systemctl restart catdetector.service && healthy; then
    line "$target" deployed | tee "$state/deployed"
    install -m 0755 "$checkout/deploy/deploy.sh" "$root/usr/local/bin/catdetector-deploy"
    exit 0
fi

echo "$target" >"$state/failed"
git_ reset --quiet --keep "$current"
if sync_venv && systemctl restart catdetector.service && healthy; then
    line "$current" rolled-back "$target"
else
    line "$current" rollback-failed "$target"
fi
exit 1
