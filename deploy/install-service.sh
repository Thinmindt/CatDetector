#!/bin/bash
# Installs the cat detector as a systemd service and (re)starts it. Safe to re-run.
# The unit is built from catdetector.service.in for this checkout: its owner runs
# the service, and the share named by NETWORK_SHARE_DIR in .env (default
# /mnt/nas) becomes the mount unit it waits for. When .env sets DEPLOY_REPO, it
# also installs the timer that deploys that repository's deploy branch (deploy.sh);
# when it does not, it removes that timer. CATDETECTOR_ROOT puts the units and
# the copy under another root; the tests use it.
set -euo pipefail
cd "$(dirname "$0")"

if [ "$(id -u)" -ne 0 ]; then
    echo "run with sudo" >&2
    exit 1
fi

checkout=$(cd .. && pwd -P)
user=$(stat -c %U "$checkout")
env_value() { grep -s "^$1=" "$checkout/.env" | tail -n1 | cut -d= -f2- | tr -d "\"'" || true; }
share=$(env_value NETWORK_SHARE_DIR)
deploy_repo=$(env_value DEPLOY_REPO)
share_mount=$(systemd-escape --path --suffix=mount "${share:-/mnt/nas}")

# The camera takes one process at a time, so a copy started by hand must exit first.
if ! systemctl is-active --quiet catdetector.service; then
    for pid in $(pgrep -f "^$checkout/\.venv/bin/python3? main\.py" || true); do
        echo "stopping the detector started by hand (pid $pid)"
        kill -TERM "$pid"
        timeout 60 tail --pid="$pid" -f /dev/null || true
    done
fi

units=${CATDETECTOR_ROOT:-}/etc/systemd/system
copy=${CATDETECTOR_ROOT:-}/usr/local/bin/catdetector-deploy
timer=$units/catdetector-deploy.timer

sed -e "s|@USER@|$user|g" -e "s|@CHECKOUT@|$checkout|g" -e "s|@SHARE_MOUNT@|$share_mount|g" \
    catdetector.service.in > "$units/catdetector.service"
chmod 0644 "$units/catdetector.service"
if [ -n "$deploy_repo" ]; then
    install -m 0755 deploy.sh "$copy"
    sed -e "s|@CHECKOUT@|$checkout|g" -e "s|@REPO@|$deploy_repo|g" catdetector-deploy.service.in \
        > "$units/catdetector-deploy.service"
    chmod 0644 "$units/catdetector-deploy.service"
    [ ! -e "$timer" ] || install -m 0644 catdetector-deploy.timer "$timer"
elif [ -e "$timer" ]; then
    systemctl disable --now catdetector-deploy.timer
    rm -f "$timer" "$units/catdetector-deploy.service" "$copy"
fi
systemctl daemon-reload
systemctl enable catdetector.service
systemctl restart catdetector.service
# Enabled on the first install only; a re-run leaves the timer as it is.
if [ -n "$deploy_repo" ] && [ ! -e "$timer" ]; then
    install -m 0644 catdetector-deploy.timer "$timer"
    systemctl daemon-reload
    systemctl enable --now catdetector-deploy.timer
fi

systemctl --no-pager --lines=5 status catdetector.service
