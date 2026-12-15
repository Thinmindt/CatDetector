# Cat Detector

It can be difficult to tell when your cat is unwell. Often the first sign of a
bowel or urinary problem is a change in how a cat uses the litter box: how often
they go, and how long they stay.

Cat Detector is a system that gives you insight into those trends, even for
shared litter boxes. A Raspberry Pi camera mounted over the litter boxes records
every visit, and a review page lets you name the cat that made each one with a
single key or tap. Each cat's habits are reported independently in a friendly
analytics page.

## How it works

```mermaid
flowchart LR
  cam["Camera over<br>the boxes"] --> pi["Motion detection<br>captures each visit"]
  pi --> share[("Share")]
  share --> review["Review page:<br>label each visit"]
  review --> record["View<br>analytics"]
  record -.-> later["Planned:<br>alerts and<br>ML classifier"]
```

1. **The Pi watches** the boxes through a fixed overhead camera and keeps the
   last few seconds in memory. When something moves, it starts a recording clip.
   A clip closes after motion is no longer detected.
2. **Clips land on the Pi first** and move to your share a moment later.
   Recording never waits on the network, so a NAS that is slow, asleep or
   unplugged costs you nothing but a delay.
3. **Label the visit**, name the cat, mark a peek, a cat that looked in and
   left, or a litter cleaning, and the timeline shows what happened and when.

The project errs toward oversensitivity. It would rather record a sunbeam than
miss a visit because one visit can make a big difference. An extra clip only
costs the storage and a quick review.

**Coming Soon:**

- Machine Learning cat classification
- Refined motion detection for fewer clips with no cat
- Alerts when a cat's habits change
- See [the roadmap](docs/ROADMAP.md) for more

## Contents

- [What you need](#what-you-need)
- [Install](#install)
- [Labeling visits](#labeling-visits)
- [Calibrating an installation](#calibrating-an-installation)
- [Settings](#settings)
- [Security](#security)
- [Developing](#developing)
- [Documentation](#documentation)

## What you need

- **A camera fixed overhead**, pointing straight down at the litter boxes.
- **Up to three boxes, side by side across the picture.** Until boxes become a
  setting (roadmap C.3), the review page numbers them by the third of the
  picture they sit in, 1 to 3 from the left.
- **Well lit boxes.** The motion detection is most reliable with consistent
  lighting.
- **Supported hardware.** Today that is one combination: a Raspberry Pi 5 with
  the IR-filtered Camera Module 3, on Raspberry Pi OS trixie. Other Pis and
  cameras are planned (roadmap C.1).
- **Somewhere for the clips** other than the SD card: a mounted share, such as a
  NAS, another computer's share or a USB disk (see [The share](#the-share)).
- **Storage space.** Footage is about 75 MB a minute (10 Mbit/s), and clips have
  averaged about 18 MB; [the design
  notes](docs/design/system.md#the-local-clip-cache-is-sized-for-a-long-outage-of-the-share)
  have the sizing. Nothing is deleted yet; retention is on [the
  roadmap](docs/ROADMAP.md#risks-and-open-questions).
- **Your time.** Every event needs to be reviewed by your eyes.

Recommended: [pi-tools](https://github.com/Thinmindt/pi-tools), a Claude Code
plugin that keeps the Pi's logs across reboots, logs its supply voltage and
temperature, powers a Pi 5 back on after an unexpected power-off, and tells you
when the Pi goes quiet.

## Install

1. **System packages.** `picamera2` and its `libcamera` bindings come from apt,
   not PyPI, so the OS chooses the Python version: 3.13 on trixie.

   ```
   sudo apt update
   sudo apt install libcap-dev python3-dev python3-picamera2 ffmpeg
   ```

   `ffmpeg` builds the review page's tiles and videos; the tests use it too.

2. **The code.**

   ```
   git clone https://github.com/Thinmindt/CatDetector
   cd CatDetector
   ```

3. **The Python environment**, with [uv](https://docs.astral.sh/uv/). The venv
   must see the apt-installed packages, which is what `--system-site-packages`
   arranges:

   ```
   curl -LsSf https://astral.sh/uv/install.sh | sh
   source $HOME/.local/bin/env      # puts uv on this shell's PATH; a new shell has it
   uv venv --system-site-packages
   uv sync
   ```

   > **Never delete `.venv` and run a bare `uv sync`.** uv recreates the venv
   > *without* system site packages, and `import picamera2` fails. Re-run both
   > lines above to recover, and after an OS upgrade, which empties the old venv
   > just as quietly.

4. **Settings.** Create `.env` in the checkout; it is gitignored. Most
   installations need two lines:

   ```
   NETWORK_SHARE_DIR=/mnt/nas
   CAT_NAMES=Ada,Bea
   ```

   [Settings](#settings) lists the rest.

5. **Try it.**

   ```
   uv run python tests/manual/check_camera.py   # the camera works: writes test_images/test_image.jpg
   uv run python main.py                        # the detector; open http://<the Pi's address>:5000
   ```

   The page has three tabs: **Live**, the camera and whether it is recording;
   **Review**; and **Timeline**.

6. **Run it as a service**, so it starts at boot and comes back after a crash:

   ```
   sudo bash deploy/install-service.sh
   journalctl -u catdetector -f         # its logs
   sudo systemctl stop catdetector      # free the camera, which takes one process at a time
   ```

   The script builds the unit for this checkout, run as the checkout's owner and
   started once the share is mounted. The service also restarts itself when the
   camera stops delivering frames. Settings for one run, such as the threshold
   of a [data run](#calibrating-an-installation), go in a drop-in, systemd's
   file of local additions to a unit, where they survive a re-run of the script:

   ```
   sudo systemctl edit catdetector      # add Environment= lines under [Service]
   ```

7. **How a commit reaches the Pi**, if you want it to. Add the repository the
   Pi should follow to `.env`, an address git can fetch without a login:

   ```
   DEPLOY_REPO=https://github.com/you/catdetector
   ```

   Then the script also installs a timer that checks that repository every 10
   minutes; without `DEPLOY_REPO` it installs none and removes one installed
   before. When the repository's
   `deploy` branch names a commit the Pi does not run, the Pi pulls it, syncs
   the venv, restarts the detector and checks that it stays up. Move the branch
   to ship what is on `main`, the first time before the script runs:

   ```
   git fetch origin
   git push origin origin/main:deploy
   ```

   After that, CI moves `deploy` forward to each commit on `main` whose checks
   pass, and the hand move above still works. CI pushes with a deploy key that
   only runs on `main` can read. To set it up, in the repository's settings on
   GitHub:

   - Under Rules, add a branch ruleset for `deploy` that restricts creations,
     updates and deletions, with Deploy keys and Repository admin allowed to
     bypass it.
   - Under Environments, add one named `deploy`, and limit its deployment
     branches to `main`.
   - On your own computer, not the Pi and outside any checkout, make a key pair
     with `ssh-keygen -t ed25519 -N '' -f deploy_key`. Add `deploy_key.pub`
     under Deploy keys, with write access, and the contents of `deploy_key` as
     the `deploy` environment's secret `DEPLOY_KEY`. Then delete both files.

   Whoever can move `deploy` runs code on the Pi, so add the ruleset before the
   script runs with `DEPLOY_REPO` set, whether or not CI moves the branch. The
   Pi fetches the short name `deploy`, and git takes a tag, or a ref such as
   `refs/deploy`, of that name over the branch, which no ruleset fully guards.
   Until it fetches `refs/heads/deploy`, set `DEPLOY_REPO` only to a repository
   where no one but you can push.

   Move `deploy` by hand only to a commit already on `main`. From any other,
   CI's pushes are refused until the repository's admin puts it back:

   ```
   git fetch origin
   git push --force origin origin/main:deploy
   ```

   If the Pi already ran that other commit, it skips every deploy after it, and
   the journal says the checkout has commits the deploy branch does not. Put it
   back as the checkout's owner, in the checkout, on `main`, fetching from the
   repository `DEPLOY_REPO` names:

   ```
   git fetch https://github.com/you/catdetector refs/heads/deploy
   git reset --keep FETCH_HEAD
   uv sync --locked
   sudo systemctl restart catdetector
   ```

   To see which commit runs, and what the last checks did:

   ```
   cat /var/lib/catdetector/deployed    # repo, commit, dirty flag, host, UTC time, result
   journalctl -u catdetector-deploy
   ```

   A deploy that fails rolls back to the commit before it and says so in the
   journal. The failed commit is not tried again until the branch moves; to
   retry it, run `sudo rm /var/lib/catdetector/failed`. A deploy that passes its
   checks but is wrong is undone by a revert commit on `main`, moved to `deploy`
   like any other: moving the branch back is skipped.

   If the rollback fails too, the journal says `rollback-failed`, and every run
   stops and names the commit to return to until the Pi is repaired. As the
   checkout's owner, on `main`, put it back on that commit with `git reset
   --keep <commit>` if it is not there already, then run `uv sync --locked` and
   `sudo systemctl restart catdetector`. Last, mark the failed commit rolled
   back with the `echo … | sudo tee /var/lib/catdetector/failed` line the
   journal gives, so that it waits for the branch to move like any other.
   Deleting the file instead retries that commit on the next run.

   The timer leaves the Pi alone while the checkout is on another branch, has
   uncommitted changes to tracked files or has commits of its own, and while
   the service is stopped. So a branch can still be tried by hand, and the
   camera freed for a test. A deploy changes the detector, not what deploys it:
   a change to `deploy/deploy.sh` or the unit files under `deploy/` takes effect
   when the script is run again, once `deployed` names the commit that made it;
   run during a deploy, the script's restart fails that deploy's check.

   To stop following the branch, remove `DEPLOY_REPO` and run the script again,
   which removes the timer. To pause it instead, which a re-run of the script
   leaves as it is, and to resume:

   ```
   sudo systemctl disable --now catdetector-deploy.timer
   sudo systemctl enable --now catdetector-deploy.timer
   ```

## Labeling visits

The **Review** tab shows one visit at a time as a grid of stills, enough to tell
at a glance which cat it was. Press that cat's key, or tap their name on your
phone, and the next one appears. The page calls each of these an **event**,
since not everything that moves is a cat; [the
glossary](docs/DESIGN.md#glossary) has the project's other words.

| key | button | records |
|---|---|---|
| `1`–`9` | the cat's name | that cat made the visit; the keys follow the order of `CAT_NAMES` |
| `m` | multiple | more than one cat (once `CAT_NAMES` is set) |
| `c` | cat, which one not decided | a cat whose coat the tiles do not show (under "more" once names are set) |
| `n` | not a cat | a person, a lighting change, anything else |
| `u` | unsure | the tiles cannot tell |
| `p`, then a digit | a peek | that cat looked in and used no box, so it is not counted as a visit; `p` again clears the mark |
| `l` | cleaning | a litter cleaning: type the poops found in each box, `Enter` saves |
| `z` | back | brings back the last event you labeled, to label it again |
| `→` | next | skips, while walking a filter |
| `Esc` | close | closes the "more" sheet |

The share is read when the detector starts and when you ask, so a page left open
shows nothing new until you **rescan clip directory**, under "more", or restart
(roadmap B.3 makes this automatic). Click a tile for the full frame, or
**watch** to play the clip. A visit the detector split in two is rejoined with
**same visit as the next event**, under "more"; two it ran together are parted
with **a new visit starts here**. A join and a split both survive `--regroup`,
the rebuild of every event described below.

**What it shows.** By default the Review tab walks the **review queue**: every
visit not yet labeled, and every labeled one sent back for a second look, with
the reason beside it. A filter in the address walks another set:
`/review?filter=multi` for the visits made of several clips, `?filter=labeled`
for everything labeled, `?filter=<label>` for one label. The address names the
visit, so a reload, Back or a shared link returns to it.

**Cleanings.** When you scoop, tell the camera what you found: hold a hand over
each box, palm to the camera, one finger per poop, a fist for none. Hold it a
few seconds so the stills catch it. Later, label that event a cleaning (`l`) and
type the counts in.

The **Timeline** tab lists the events that match, newest first, with their time,
label, box, length and clip count. Label chips choose which labels show, so one
cat's rows are that cat's visit log. Drag across the day strip or the hour strip
to take a slice of time, and "outside the range" turns a daytime slice into the
night; "labeled before" picks out old labels. Any row, or everything the filter
matches, can be sent back to the review queue with a reason. The filter is kept
in the address.

From the command line, beside the running service, `--stage` sends labeled
events back to the review queue with a reason, keeping their labels; here, every
`not_cat` labeled before 20 September. `--source` says who asked: `human` by
default, or `agent` or `model`.

```
uv run python main.py --stage --label not_cat --labeled-before 2026-09-20 --reason "recheck"
```

`--regroup` rebuilds every event from the current [grouping
settings](#settings). It renumbers the events, so stop the service first; labels
follow their clips.

## Calibrating an installation

The default thresholds come from one installation. Another camera height, lens,
framing or set of cats needs its own numbers, and they come from a **data run**:
a week or two of recording everything, labeled by hand. Until then the default
is a starting point, not a promise: a cat that shows up fainter than the cats it
was tuned on may never reach it.

1. **Start the data run.** Settle the framing, the lighting and the camera mode
   first: changing one afterwards means starting the run again. Then, in the
   service's drop-in (`sudo systemctl edit catdetector`), set a low threshold so
   nothing is missed, and turn on the per-frame metrics:

   ```
   [Service]
   Environment=MOTION_THRESHOLD=150
   Environment=METRICS_CSV=/home/you/metrics.csv
   ```

   Keep the CSV on local disk; it grows by about 150 MB a day. Note when the run
   starts.

2. **Label every day.** Name the cat on each visit, mark peeks, and join a visit
   that was split in two. Labeling is what limits a data run: fall behind, and
   the backlog outlives the run.

3. **Check progress** now and then, beside the running service:

   ```
   uv run python main.py --calibrate --since 2026-09-16
   ```

   It reads the run's settings from the service's drop-in and says where they
   came from; `--metrics PATH` names another CSV. A couple of weeks of CSV takes
   several minutes. It reports what the run still needs: enough visits, some of
   them at night and some from each cat; every box used; and the weakest visit
   settled, so the run has seen how faint a cat can read. With fewer than three
   boxes, name the thirds that hold one: `--boxes 1,3`. The roadmap's
   [A.2](docs/ROADMAP.md#a2-measure-before-tuning) gives the targets and the
   reasons for them. Varied weather, including an overcast day, is yours to
   judge; it matters less when the boxes' own light swamps the daylight.

   It also sends events that need a second look to the review queue, each with
   its question, and asks each question only once:

   - the same cat seconds apart: one visit split in two?
   - the weakest visits: a peek?
   - `not_cat` events that held something visit-sized: a cat after all?
   - a visit the metrics show no blob for: is its label right?

   A label answers any of them, and joining the event with the next one
   answers the first.

4. **Apply the result.** Once every condition holds, it replays a range of
   thresholds over the CSV. For each it shows the visits it would miss, how many
   clips an hour it would start with no cat in them, and how much of each visit
   it would record. It can judge only the visits the run recorded, which is why
   the run's threshold is low. It proposes the highest threshold that misses no
   visit and still records nearly all of a typical one, marked provisional while
   any of its questions waits in the queue. Put it in the drop-in, remove
   `METRICS_CSV`, and restart the service.

## Settings

Settings come from `.env` in the checkout, or from the service's drop-in; the
drop-in wins. `config.py` describes each one. One more, `DEPLOY_REPO` (default
none), is read by `deploy/install-service.sh` rather than the detector: install
step 7 describes it.

| setting | default | what it sets |
|---|---|---|
| `NETWORK_SHARE_DIR` | `/mnt/nas` | the share; clips land in its `captures/` |
| `CAT_NAMES` | none | the cats, comma-separated, in the order of their digit keys |
| `LOCAL_CLIP_DIR` | `.clip_cache` | where clips are written before they ship |
| `DB_PATH` | `captures.db` | the review database: local disk, never the share |
| `REVIEW_CACHE_DIR` | `.review_cache` | the review page's tiles and videos |
| `MOTION_THRESHOLD` | 300 | changed pixels, of the 640x480 analysis frame, that start a clip; from one installation, and `--calibrate` proposes yours |
| `MOTION_TIMEOUT` | 10 | seconds without motion before a clip closes |
| `MOG2_HISTORY` | 500 | frames the background model (MOG2) learns over; something still fades into it in about that many |
| `DARK_BRIGHTNESS` | 10 | mean gray level, 0–255, below which motion is ignored |
| `EVENT_GAP_SECONDS` | 180 | how soon a clip must follow the last to join its visit |
| `EVENT_BOX_DISTANCE_PX` | 120 | how close two clips' positions must be to count as one box |
| `METRICS_CSV` | off | a local file for a row of detection metrics per frame, for a data run |
| `CAPTURE_HEARTBEAT_URL` | off | a URL pinged once a minute while the camera delivers frames |

### The share

`NETWORK_SHARE_DIR` must be a real mountpoint, so that a missing mount cannot
fill the SD card, and a rename within it must be atomic, so that no one sees a
half-copied clip. A NAS, another computer's SMB or NFS share, a USB disk and
cloud storage mounted with rclone all qualify; on a cloud mount the review
page's tiles are slow to build. A plain local directory is refused for now
(roadmap C.5).

Mount a share from `/etc/fstab` with the `soft` option written out. On a `hard`
mount an unreachable server blocks writes forever instead of failing. `soft` is
the CIFS default, so it is easy to lose without noticing, and NFS mounts `hard`
unless told otherwise. A CIFS line, with the login in a file only root can read:

```
//server/share  /mnt/nas  cifs  credentials=/root/.smbcredentials,soft,_netdev,uid=you,gid=you  0  0
```

### The capture heartbeat

Set `CAPTURE_HEARTBEAT_URL` to be told when the camera stops. The detector then
sends an HTTP GET to it once a minute, but only while the camera is delivering
frames. A dead man's switch watching that URL alerts you when the pings stop: a
stalled camera, a detector restarting in a loop, or one that is not running at
all.

The check that receives the pings is yours to set up: a free one at
[Healthchecks.io](https://healthchecks.io), a self-hosted Healthchecks, an
Uptime Kuma push monitor, or any service that alerts when a URL stops being
fetched. Give it a period of one minute and a grace time of at least three, so a
routine restart does not alert. If pi-tools pings a check for the Pi, make a
second one for the camera: the Pi can be up while the camera is not.

The URL is a secret, since anyone who has it can keep your check quiet. Keep it
in `.env` and out of every tracked file; `scripts/check_private.sh`, one of the
gates `scripts/check.sh` runs, fails on a commit that contains it. A URL that is
not `http://` or `https://`, has no host, or contains a space turns the
heartbeat off with a warning. A recorder that failed to start turns it off too,
since frames would then arrive with nothing recorded.

## Security

**The web page has no login.** The live camera, every recorded clip and the
labels are open to anyone who can reach port 5000, over plain HTTP, from Flask's
development server. Run it only on a network you trust, and **do not forward
port 5000 through your router** or let UPnP open it. To reach it from outside,
put authentication and a real WSGI server (waitress, gunicorn) in front of it
first.

## Developing

```
npm install                  # once per checkout, for the JavaScript lint (needs node)
bash scripts/check.sh        # every gate, stopping at the first failure
uv run pytest                # the tests alone: no camera or picamera2 needed, ffmpeg is
uv run ruff check --fix .    # lint, fixing what it can
uv run ruff format .         # format
npm run vendor               # after changing d3's version in package.json
```

`check.sh` runs the privacy check, shellcheck, codespell, ruff, the format
check, mypy, eslint, a check that the committed d3 matches the version
`package.json` pins, and pytest, whose tests include the documents' own: links,
settings, options, keys, spelling and readability. GitHub Actions runs the same
script on every push to a branch other than `deploy`, and every commit must pass
it. A second job runs this README's install steps on a clean Debian, then the
tests. Read
[docs/DESIGN.md](docs/DESIGN.md) and the decisions behind the part you change
before changing behavior, [docs/STYLE.md](docs/STYLE.md) before writing code,
and the traps in [CLAUDE.md](CLAUDE.md), which is written for coding agents and
useful to anyone.

## Documentation

- [docs/DESIGN.md](docs/DESIGN.md): how it works and why, in a few minutes; each
  part links to the decisions behind it.
- [docs/ROADMAP.md](docs/ROADMAP.md): what is planned, and the open questions.
- [docs/STYLE.md](docs/STYLE.md) and [CLAUDE.md](CLAUDE.md): how to write code
  here, and the traps; written for coding agents, useful to anyone.

## License

MIT — see [LICENSE](LICENSE).
