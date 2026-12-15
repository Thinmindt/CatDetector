# Running as a service: decisions

The decisions behind [Running as a service](../DESIGN.md#running-as-a-service)
in [DESIGN.md](../DESIGN.md), each with the measurement, the failure or the
constraint that settled it, and when. Start from the summary there; read the
decision here before changing what it covers. Words with a meaning of their own
are in the [glossary](../DESIGN.md#glossary).

## Contents

- [Running as a service](#running-as-a-service)
  - [`main.py` degrades rather than dying](#mainpy-degrades-rather-than-dying)
  - [Shutdown stops the producer first](#shutdown-stops-the-producer-first)
  - [SIGTERM takes the same path as
    Ctrl-C](#sigterm-takes-the-same-path-as-ctrl-c)
  - [It runs as a systemd service (`deploy/catdetector.service.in`,
    2026-09-14)](#it-runs-as-a-systemd-service-deploycatdetectorservicein-2026-09-14)
  - [A timer deploys what the `deploy` branch names
    (2026-12-06)](#a-timer-deploys-what-the-deploy-branch-names-2026-12-06)
  - [CI moves the `deploy` branch
    (2026-12-14)](#ci-moves-the-deploy-branch-2026-12-14)
  - [After an unclean stop the camera stays busy ~10-15
    s](#after-an-unclean-stop-the-camera-stays-busy-10-15-s)
  - [A capture stall ends the process (roadmap
    A.6)](#a-capture-stall-ends-the-process-roadmap-a6)
  - [The detector has a heartbeat of its own (roadmap
    A.6)](#the-detector-has-a-heartbeat-of-its-own-roadmap-a6)
  - [Logging root at WARNING, application loggers at
    INFO](#logging-root-at-warning-application-loggers-at-info)
  - [The web stream binds `0.0.0.0` with no
    authentication](#the-web-stream-binds-0000-with-no-authentication)

## Running as a service

### `main.py` degrades rather than dying

If the recorder cannot be constructed, the web stream still comes up — it is
often how you find out something is wrong — and a review database that fails to
open leaves the Live tab up. The review half then stays off until the service
restarts, and the warning says so (2026-12-11): a later open would need a lazy
review behind the blueprint `create_app` registers once, and only an operator's
`--regroup`, which the README says to run with the service stopped, holds the
lock that long. `Restart=on-failure` does not fire for it. A share that is not
mounted stops neither: recording goes to local disk.

### Shutdown stops the producer first

Tearing down the recorder while the capture thread is still calling into it
races `_start_saving` and can leave a zero-byte clip plus a recorder stuck
reporting "recording".

### SIGTERM takes the same path as Ctrl-C

systemd and `kill` stop a process with SIGTERM, whose default action ends it on
the spot. Without a handler cleanup never runs, so a clip being written stays a
`.part` file until the next start recovers it, and its sidecar is never written.
The handler raises `SystemExit` on the main thread, so `monitor()`'s `finally`
runs the usual shutdown. It also ignores any further SIGTERM, so a second one
cannot interrupt that cleanup.

### It runs as a systemd service (`deploy/catdetector.service.in`, 2026-09-14)

It runs as a systemd service (`deploy/catdetector.service.in`, 2026-09-14), so
it starts at boot and comes back after a crash. A detector started by hand stays
down after a power cut until a person notices, and every hour of that is a gap
in the record. Most of the unit's settings favor recall over tidiness:

- **It wants the share's mount but does not require it.**
  `RequiresMountsFor=/mnt/nas` would stop the detector from starting whenever
  the share is down at boot. Recording does not need the share: clips are staged
  on local disk, and `ClipTransfer` refuses a path that is not a mountpoint. The
  unit is still ordered after the mount, so a share that is coming up is there
  for the first ingest.
- **It waits for NTP, for at most 90 s.** On a Pi with no RTC backup cell,
  fake-hwclock rewinds the clock after a power cut to its last hourly save and
  NTP corrects it about 35 s later (2026-09-14), so a detector that started
  straight away would stamp clips and metrics with the wrong time.
  `systemd-time-wait-sync.service` would do the waiting, but its
  `TimeoutStartSec` is `infinity`, so with the internet down the detector would
  never start. The unit runs the same helper as an `ExecStartPre` under `timeout
  90` and ignores its failure. The helper works unprivileged (checked on a Pi 5,
  2026-09-14).
- **`RestartSec=20`**, because the camera stays busy for 10–15 s after an
  unclean exit (below), and a faster restart would crash-loop on "Camera
  __init__ sequence did not complete".
- **`Restart=on-failure`.** SIGTERM takes the clean-shutdown path and exits 0,
  so a `systemctl stop` is not undone.
- **`TimeoutStopSec=60`** covers the 30 s final clip flush and the metrics
  writer's 10 s join. Every bounded wait in `shut_down` adds up to about 57 s (5
  + 30 + 2 + 10 + 5 + 5), so the margin is 3 s, and `stop_encoder` has no bound
  of its own.
- **It runs the venv's Python, not `uv run`**, which can sync the environment at
  startup, and so change or fail it at boot.

Per-run detection settings live in a systemd drop-in (`systemctl edit
catdetector`), not in `.env` and not in the tracked unit. Putting `METRICS_CSV`
in `.env` would make the test suite's `build_recorder` calls open the real
metrics file, and a run's settings in the tracked unit would be one machine's
experiment published as the default. The tracked file is a template:
`install-service.sh` fills in the user, the checkout path and the share's mount
unit, so the unit is not tied to one account or directory.

### A timer deploys what the `deploy` branch names (2026-12-06)

Deploying by hand over ssh once left the Pi running weeks-old code, and nothing
recorded which commit ran. So when `.env` sets `DEPLOY_REPO`,
`install-service.sh` also installs `catdetector-deploy.timer`, which runs
`deploy.sh` as root 5 minutes after boot and every 10 minutes after that. It
fetches that repository's `deploy` branch anonymously over https, whatever the
checkout's own remote is, so the Pi holds no key. The setting is opt-in, and
names no repository by default, because a stranger's install would otherwise run
whatever this project's maintainer moves the branch to; a re-run without it
removes the timer. The Pi's one new connection is outbound and read-only; a push
from CI would need an open port or a runner's token on the Pi, and nothing
outside the LAN reaches it.

- **It restarts only for a new commit.** A run whose checkout already holds the
  branch's commit restarts nothing: a restart costs about two seconds of
  recording plus the ring's pre-roll. If `/var/lib/catdetector/deployed` does
  not name that commit yet, as on a fresh install, the run writes the line with
  the result `recorded`. A checkout moved behind the branch by hand is deployed
  again.
- **It leaves a Pi in use alone.** On a branch other than `main`, with
  uncommitted changes to tracked files, with commits the `deploy` branch lacks,
  or with the service stopped, it logs which and does nothing. The service runs
  whatever the checkout holds, and it is stopped to free the camera, which takes
  one process at a time. A branch moved back is skipped the same way, so a
  healthy but wrong deploy is undone by a revert commit moved forward.
- **The fetch has 300 s.** A `Type=oneshot` unit has no start timeout, and a
  fetch stalled on a dropped connection would otherwise hold the unit, and with
  it every later run.
- **Git and uv run as the checkout's owner**, through `runuser`: root in the
  owner's checkout trips git's ownership check and leaves root-owned objects in
  `.git` that break the owner's next pull. `runuser` keeps root's PATH, so uv
  is called by its path in the owner's `~/.local/bin`, where the README puts it.
- **`main` moves by `merge --ff-only`**, never `reset --hard`, then `uv sync
  --locked` and a restart.
- **Health is a 90 s window**: the service's MainPID is the same at both ends,
  and `/api/status` reports `"recorder": true`. `active` alone is weak: with
  `Restart=on-failure` a crash-looping service reads active between crashes, and
  the web server answers before monitoring starts. The window covers the forced
  stall exit, 60 s plus the restart, so a camera that stops delivering frames
  fails it too. The recorder flag catches a start where the recorder failed to
  build and only the live feed runs. Frames that arrive but show nothing pass.
- **A failed deploy rolls back**: `main` returns to the previous commit by
  `reset --keep`, `uv sync --locked` runs again (the failed sync may have left
  the venv half changed), and the service restarts and is checked again. The
  journal line names both commits, and the failed commit goes in
  `/var/lib/catdetector/failed` with the rollback's result, so a bad commit
  costs two restarts once rather than every 10 minutes. It is skipped until the
  branch moves. After a rollback that failed, the Pi may be on the failed commit
  or half synced, so every run stops before the fetch, names the commit to
  return to and fails, until someone repairs the Pi and marks the commit rolled
  back, the line the message gives; deleting the file would retry it. The
  `deployed` file keeps the last good line. Two stops of up to 60 s and two
  windows put the worst case at about 5 minutes.
- **The commit to roll back to is written down first**, in
  `/var/lib/catdetector/deploying`, and removed when the run ends. A run cut off
  mid-deploy by a power cut leaves the checkout on a commit nothing checked; the
  next run finds the file, checks that commit, and rolls back to the one before
  it if it fails. If the branch has moved back meanwhile, the run is skipped
  like any other move back, and nothing checks that commit until the branch
  moves forward. Only a checkout at the branch's commit, with no such file,
  counts as already deployed. Each marker is flushed to disk before the step it
  guards, `deploying` before the merge and `failed` before `deploying` is
  removed, since a power cut can leave a file written seconds before it empty.
- **The rollback leaves another branch alone.** If the checkout has left `main`
  by then, it does not reset, and the result is `rollback-failed`.
- **The timer runs an installed copy**, `/usr/local/bin/catdetector-deploy`,
  because the merge rewrites `deploy.sh` while it runs. A deploy never
  refreshes it: the script runs as root and the checkout belongs to its owner,
  so a refresh would let the owner's account write what root runs next. The copy
  and the units change when root runs `install-service.sh` again. It installs
  and enables the timer on the first install only, after the detector's restart,
  so an install cut off before then enables it on the re-run, and a timer
  disabled by hand stays disabled.

The deploy line holds the repository, the commit, a dirty flag (always `no`,
since a dirty checkout is skipped), the host, the UTC time and the result, and
goes to the journal too. Whoever can move `deploy` in the repository
`DEPLOY_REPO` names runs code as the checkout's owner on the Pi within 10
minutes, and as root once root re-runs `install-service.sh`. The next decision
limits who can move the branch; while `deploy.sh` fetches the short name
`deploy`, a writer can still steer the Pi without moving it (below).

### CI moves the `deploy` branch (2026-12-14)

The `deploy` job in `.github/workflows/ci.yml` pushes its commit to `deploy`
after the `check` and `install` jobs pass, on a push to `main`. All three are
jobs of one workflow, so `needs:` holds the push until both pass in the same
run: a failed or unfinished check never moves the branch. A separate workflow
on `workflow_run` would start once per finished workflow, have to look up the
other's result for the same commit, and run only from `main`'s copy, so none of
it could be tried before a merge. Each commit on `main` has a concurrency group
of its own, so no run there cancels or waits for another: a re-run of an older
commit cannot cut off a newer commit's deploy, and a hung run holds up only its
own commit. Two runs can then push out of order; the older one's push is
refused, and it passes once it finds its commit in `deploy`, fetched again
after the refusal. Elsewhere a newer run still cancels the older. The workflow
does not run on pushes to `deploy`: a push with a deploy key, unlike one with
the workflow's token, starts runs, and those would check the merge commit
again.

Only holders of a write deploy key and the repository's admin may move
`deploy`, and CI's key, which only `main`'s `deploy` job can read, is to be the
one write deploy key (the owner's decision, 2026-12-14). Any other write deploy
key added to the repository could move `deploy` too, and so run code on the Pi.
The job pushes with an SSH deploy key with write access, kept as the secret
`DEPLOY_KEY` of a GitHub environment, `deploy`, that only `main` may use, so a
run on any other branch or pull request cannot read it. A ruleset on `deploy`
lets only write deploy keys and the admin create, update or delete it. The
workflow's own token is not used: an exception for GitHub Actions in that
ruleset would reach every workflow run on every branch, and a branch can carry
a workflow of its own. Without the key, the job falls back to the read-only
token, the push is refused, and the job fails. The README's install step says
how to set the key, the environment and the ruleset up.

The ruleset guards the branch, not the name. `deploy.sh` fetches the short name
`deploy`, and git takes `refs/deploy`, then a tag `deploy`, over the branch
(checked on git 2.43). No ruleset covers `refs/deploy`, and the branch
ruleset does not cover the tag, so any writer could choose the Pi's commit
while the script fetches that name. It must fetch `refs/heads/deploy` before
`DEPLOY_REPO` names a repository others can push to; until then the README says
to name one only you can push to.

The push is a plain one, so it only ever moves `deploy` forward. When it is
refused, the job fetches `deploy` again and passes if it already holds the
commit, as after a re-run of an older commit or a newer run that pushed first.
Otherwise the key is missing, or `deploy` is on a commit `main` lacks and every
push is refused, the job failing and saying so, until the admin moves it back
to `origin/main`. A Pi that already ran that commit skips every deploy after it
until it is reset too, as the README's install step says. A failed job makes
the merge commit's checks read failed though `check` and `install` passed. The
job checks out every branch's history, since a one-commit checkout cannot see
`deploy`'s commit.

### After an unclean stop the camera stays busy ~10-15 s

A `kill -9`, a crash or a power cut gives libcamera no chance to release the
sensor, so the next `Picamera2()` fails with "Camera __init__ sequence did not
complete" until the kernel reclaims it. Constructing the camera is the first
thing `main.py` does, so this is a startup failure, not a recording one. The
service's `RestartSec` waits out that window; see `RestartSec` above. Measured
on a Pi 5, 2026-09-12.

### A capture stall ends the process (roadmap A.6)

Once (2026-09-26) libcamera logged "Camera frontend has timed out" and
`capture_arrays()` blocked for hours without raising, while the process and its
web server looked healthy and nothing alerted; only a restart brought frames
back. So `monitor()` checks, once a second, how long ago the capture loop last
got a frame, and past `CAPTURE_STALL_SECONDS` it leaves through the same cleanup
as SIGTERM and exits 1, which `Restart=on-failure` turns into a restart. The
limit is 10 s because, across twelve days of the metrics CSV, the longest gap
between frames that was not a restart or a power-off was 1.95 s. The cleanup did
not need a working camera in that stall: the restart stopped the wedged process
in 5 s, the frame thread's bounded join included. The gap a stall now costs is
the limit, that cleanup, `RestartSec` and startup, about 35 s.

That evidence covers one kind of wedge, the frontend timeout, and other kinds
can hang the exit itself: picamera2 registers `Picamera2.close` with `atexit`,
and its `NullPreview.stop` joins the event-loop thread with no timeout, while
`stop_encoder` takes the encoder's lock and flushes. A SIGTERM exit that hangs
is killed by systemd after `TimeoutStopSec`, but a process that exits on its own
is not being stopped, so nothing would kill it and the outage would return. So a
stall arms a timer, `STALL_EXIT_DEADLINE_SECONDS` (60 s, as `TimeoutStopSec`,
which covers the 30 s final flush and the metrics writer's 10 s join), that
calls `os._exit(1)`, skipping whatever is still waiting; a clip cut off that way
is recovered at the next start like any other. From the moment of the stall
SIGTERM is ignored, as on the SIGTERM path, so a `systemctl stop` cannot raise
mid-cleanup and turn the exit code into 0. The frame clock starts with
distribution, not when the camera opens, so a slow startup is not mistaken for a
stall. The check measures the capture loop, capture and consumers together, so a
consumer that blocks the loop also restarts the process, and the log says "from
the capture loop" rather than blaming the camera. The alternative, reopening the
camera inside the process, would need a second `Picamera2` while the first may
be stuck in libcamera, and the single-instance rule and the recorder's hold on
the encoder make that the less tested path.

### The detector has a heartbeat of its own (roadmap A.6)

A restart ends a stall but tells nobody, and a camera that stays dead restarts
every ~35 s forever. A heartbeat from the Pi itself keeps pinging through a
stall, because it proves the Pi is up, not the camera. So `CaptureHeartbeat`
GETs `CAPTURE_HEARTBEAT_URL` once a minute, but only when the last frame is
newer than `CAPTURE_STALL_SECONDS`: a stall, a restart loop and a stopped
service all go quiet the same way, and the watcher alerts on silence.

- **The interface is a URL and a GET**, nothing more. Healthchecks.io, a
  self-hosted Healthchecks, an Uptime Kuma push monitor and most dead man's
  switches accept exactly that, so no service is named in the code and none is
  required: unset, the heartbeat does not exist. Creating the check and choosing
  where its alert goes happen outside this project.
- **The ping runs on its own thread.** A network call on the capture thread
  would stall every consumer for as long as the network hangs; the GET has a 10
  s timeout and the thread's stop is a bounded join.
- **The class takes a frame-age function and a send function**, not a camera and
  a URL. The camera stays in `CameraManager`, the HTTP in `http_ping`, and the
  tests drive the logic with neither.
- **The URL is a secret**, since whoever has it can keep the check quiet. It is
  never logged: a failure is described by its status or its cause's type, never
  by the exception's text, since `http.client` puts the path in some messages. A
  URL with no host, a space or a control character is refused at startup, also
  without being printed. `scripts/private_terms.sh` adds it to the privacy
  check, with every path segment or query value that looks like a token, since
  services put the token in different places (a Healthchecks ping key is
  followed by a public slug; an Uptime Kuma token is followed by a query).
- **No recorder, no heartbeat.** If the recorder cannot be built, the live feed
  still gets frames but no visit is recorded; a heartbeat then would report
  health during exactly the gap it exists to reveal, so it is off, with a
  warning.
- **The first ping comes 15 s after start**, not a full interval, so a restart
  does not add a minute of silence to its own downtime; 15 s is past the stall
  limit, so frames have had their chance to prove themselves.
- **Failures are logged once per streak**, with a line when pings get through
  again, so a watcher that is down for a day costs two log lines rather than
  1,440.

### Logging root at WARNING, application loggers at INFO

A blanket INFO root turns on every third-party logger; picamera2 narrates every
state change and buries the application's own.

### The web stream binds `0.0.0.0` with no authentication

Deliberate — it is meant to be reachable from other devices on the LAN. Do not
forward the port. See the README's Security section.
