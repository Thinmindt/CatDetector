import argparse
import datetime
import logging
import os
import pathlib
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from types import FrameType

from config import Config
from src.capture.camera_manager import CameraManager
from src.capture.capture_heartbeat import CaptureHeartbeat, http_ping
from src.capture.clip_transfer import ClipTransfer
from src.capture.motion_detector import MotionDetector
from src.capture.motion_metrics import MetricsLog
from src.capture.motion_recorder import MotionRecorder
from src.capture.web_streamer import WebStreamer
from src.logging_setup import configure_logging
from src.review.api import STAGING_SOURCES, Review, cat_labels
from src.review.calibration import Settings, calibrate, report
from src.review.capture_db import CaptureDB, DatabaseInUseError
from src.review.clip_frames import ClipFrames
from src.review.strips_ahead import StripsAhead
from src.review.timeline import BOXES
from src.web_app import WEB_PORT, create_app, run

log = logging.getLogger(__name__)

CAPTURE_STALL_SECONDS = 10.0
CALIBRATION_SOURCE = "calibration"
STALL_EXIT_DEADLINE_SECONDS = 60.0
EXIT_CAPTURE_STALLED = 1


def _exit_on_sigterm(signum: int, frame: FrameType | None) -> None:  # noqa: ARG001 -- signature fixed by signal.signal
    """Leave through monitor()'s cleanup, as Ctrl-C does. Later SIGTERMs are ignored."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    log.info("Received SIGTERM, shutting down")
    raise SystemExit(0)


def check_capture(camera_manager: CameraManager) -> None:
    """Exit through monitor()'s cleanup if the capture loop has stopped."""
    stalled = camera_manager.seconds_since_last_frame()
    if stalled > CAPTURE_STALL_SECONDS:
        log.error(
            "No frame for %.0f s from the capture loop; exiting to be restarted",
            stalled,
        )
        leave_after_stall()


def leave_after_stall() -> None:
    """Exit 1 through the usual cleanup, or without it once the deadline passes."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    deadline = threading.Timer(STALL_EXIT_DEADLINE_SECONDS, _force_exit)
    deadline.daemon = True
    deadline.start()
    raise SystemExit(EXIT_CAPTURE_STALLED)


def _force_exit() -> None:
    """End the process now, skipping cleanup that may wait on the camera."""
    log.error(
        "Shutdown after the stall took over %.0f s; exiting without it",
        STALL_EXIT_DEADLINE_SECONDS,
    )
    for handler in logging.getLogger().handlers:
        handler.flush()
    os._exit(EXIT_CAPTURE_STALLED)


def monitor(
    camera_manager: CameraManager,
    serve: Callable[[], None],
    motion_recorder: MotionRecorder | None = None,
    clip_transfer: ClipTransfer | None = None,
    heartbeat: CaptureHeartbeat | None = None,
) -> None:
    """Start frame distribution, then serve the page, then watch the capture.

    serve() may wait out a regroup for up to a minute; frames are recorded
    meanwhile, and the stall check starts once it returns."""
    log.info("Starting motion monitoring with circular buffer...")
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    try:
        camera_manager.start_frame_distribution()
        if heartbeat:
            heartbeat.start()
        serve()
        watch_capture(camera_manager)
    except KeyboardInterrupt:
        log.info("Monitoring stopped by user")
    finally:
        shut_down(camera_manager, motion_recorder, clip_transfer, heartbeat)


def watch_capture(camera_manager: CameraManager) -> None:
    """Block until a signal, or until check_capture ends the process."""
    while True:
        time.sleep(1)
        check_capture(camera_manager)


def shut_down(
    camera_manager: CameraManager,
    motion_recorder: MotionRecorder | None,
    clip_transfer: ClipTransfer | None,
    heartbeat: CaptureHeartbeat | None,
) -> None:
    """Stop the producer first, then everything it feeds."""
    camera_manager.stop_frame_distribution()
    if motion_recorder:
        motion_recorder.cleanup()
    if clip_transfer:
        clip_transfer.stop()
    if heartbeat:
        heartbeat.stop()


def build_metrics() -> MetricsLog | None:
    """A metrics log if METRICS_CSV is configured, otherwise None."""
    if not Config.METRICS_CSV:
        return None
    return MetricsLog(Config.METRICS_CSV)


def build_recorder(
    camera_manager: CameraManager, local_clips: pathlib.Path
) -> MotionRecorder | None:
    """Build the recorder against local disk, or return None if it fails.

    Recording does not wait on the share: ClipTransfer moves finished clips
    across whenever it is reachable.
    """
    try:
        detector = MotionDetector(
            motion_threshold=Config.MOTION_THRESHOLD,
            dark_brightness=Config.DARK_BRIGHTNESS,
            mog2_history=Config.MOG2_HISTORY,
        )
        return MotionRecorder(
            camera_manager=camera_manager,
            video_directory=local_clips,
            detector=detector,
            motion_timeout=Config.MOTION_TIMEOUT,
            metrics=build_metrics(),
        )
    except Exception as error:
        log.warning(
            "Recorder unavailable (%s) - continuing with the stream only", error
        )
        return None


def build_transfer(local_clips: pathlib.Path, share: pathlib.Path) -> ClipTransfer:
    transfer = ClipTransfer(
        local_directory=local_clips,
        destination=Config.CAPTURES_DIR,
        share_root=share,
    )
    transfer.start()
    return transfer


def build_heartbeat(
    camera_manager: CameraManager, recorder: MotionRecorder | None
) -> CaptureHeartbeat | None:
    """A heartbeat if CAPTURE_HEARTBEAT_URL is set and usable and clips are
    being recorded, otherwise None."""
    if not Config.CAPTURE_HEARTBEAT_URL:
        return None
    if recorder is None:
        log.warning("Capture heartbeat off: the recorder is not running")
        return None
    try:
        send = http_ping(Config.CAPTURE_HEARTBEAT_URL)
    except ValueError as error:
        log.warning("Capture heartbeat off: %s", error)
        return None
    return CaptureHeartbeat(
        camera_manager.seconds_since_last_frame, send, CAPTURE_STALL_SECONDS
    )


def open_db() -> CaptureDB:
    return CaptureDB(
        Config.DB_PATH,
        gap_seconds=Config.EVENT_GAP_SECONDS,
        box_distance_px=Config.EVENT_BOX_DISTANCE_PX,
        cat_labels=cat_labels(Config.CAT_NAMES),
    )


def ingest(review: Review) -> None:
    try:
        log.info("Ingest found %d new clip(s)", review.db.ingest(review.captures_dir))
    except Exception:
        log.exception("Startup ingest failed; rescan from the review page")
    review.queue_changed()


def open_review() -> Review:
    """The capture database and its extractor. The share is scanned on its own
    thread, so a stalled mount cannot hold up the camera."""
    captures = pathlib.Path(Config.CAPTURES_DIR)
    db = open_db()
    frames = ClipFrames(Config.REVIEW_CACHE_DIR)
    ahead = StripsAhead(db, frames)
    ahead.start()
    review = Review(db, frames, captures, Config.CAT_NAMES, ahead)
    threading.Thread(
        target=ingest, args=(review,), name="startup-ingest", daemon=True
    ).start()
    return review


def build_review() -> Review | None:
    """Open the review half, or return None so the live feed still comes up."""
    try:
        return open_review()
    except Exception as error:
        log.warning(
            "Review unavailable (%s) - continuing with the live feed;"
            " review stays off until the service restarts",
            error,
        )
        return None


def run_service(camera_manager: CameraManager) -> None:
    """Record, stream and serve the page until a signal or a stall."""
    share = pathlib.Path(Config.NETWORK_SHARE_DIR)
    local_clips = pathlib.Path(Config.LOCAL_CLIP_DIR)
    recorder = build_recorder(camera_manager, local_clips)
    transfer = build_transfer(local_clips, share) if recorder else None
    streamer = WebStreamer(camera_manager=camera_manager, motion_recorder=recorder)
    heartbeat = build_heartbeat(camera_manager, recorder)
    log.info("Starting cat detector with shared camera")
    monitor(camera_manager, lambda: serve(streamer), recorder, transfer, heartbeat)


def serve(streamer: WebStreamer) -> None:
    """Open the review half, waiting out a regroup, then serve the page on its
    own thread."""
    app = create_app(streamer, build_review())
    threading.Thread(target=run, args=(app,), daemon=True).start()
    log.info("Live feed and review at http://<pi-ip>:%d", WEB_PORT)


def regroup_events() -> dict[str, int]:
    """Rebuild every event from the current thresholds. Event ids change.

    Raises DatabaseInUseError while the service has the database open.
    """
    db = open_db()
    try:
        db.regroup()
        return db.counts()
    finally:
        db.close()


def stage_events(args: argparse.Namespace) -> int:
    """Put the labeled events the arguments select back in the review queue.
    Safe beside the service: staging renumbers nothing."""
    db = open_db()
    try:
        return db.stage_labeled(
            args.reason,
            args.source,
            value=args.label,
            labeled_before=args.labeled_before,
        )
    finally:
        db.close()


# The settings a data run is calibrated with, as the service's drop-in sets them.
SERVICE = "catdetector"
RUN_SETTINGS = ("METRICS_CSV", "MOTION_THRESHOLD", "DARK_BRIGHTNESS", "MOTION_TIMEOUT")


class SettingsUnreadError(Exception):
    """The service's run settings could not be read; the message says why."""


def service_environment() -> dict[str, str]:
    """The run settings the service's unit and drop-ins set, which a shell does not
    see. Raises SettingsUnreadError with the cause when there are none to read."""
    try:
        shown = subprocess.run(  # noqa: S603 -- fixed command
            ["systemctl", "show", SERVICE, "--property=LoadState,Environment"],  # noqa: S607 -- systemctl from PATH
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout
        found = run_settings(shown)
    except subprocess.CalledProcessError as failed:
        cause = f"exit status {failed.returncode}: {' '.join(failed.stderr.split())}"
        raise SettingsUnreadError(cause) from failed
    except subprocess.TimeoutExpired as failed:
        raise SettingsUnreadError(f"no answer in {failed.timeout:g} s") from failed
    except (OSError, ValueError) as failed:  # ValueError: an unbalanced quote
        raise SettingsUnreadError(str(failed)) from failed
    return found


def run_settings(shown: str) -> dict[str, str]:
    """The run settings in `systemctl show`'s LoadState and Environment lines. A
    missing unit exits 0 with LoadState=not-found and an empty Environment."""
    lines = (line.partition("=") for line in shown.splitlines())
    properties = {name: value for name, _, value in lines}
    state = properties.get("LoadState", "missing")
    if state != "loaded":
        raise SettingsUnreadError(f"the unit's LoadState is {state}")
    environment = shlex.split(properties["Environment"])
    pairs = (item.partition("=") for item in environment)
    found = {key: value for key, _, value in pairs if key in RUN_SETTINGS}
    if not found:
        raise SettingsUnreadError(f"the unit sets none of {', '.join(RUN_SETTINGS)}")
    return found


def service_settings() -> tuple[dict[str, str], str]:
    """The service's run settings and where they came from: this shell, with the
    cause said, when systemctl cannot give them."""
    try:
        service = service_environment()
    except SettingsUnreadError as cause:
        log.warning("Calibrating with this shell's settings: systemctl: %s", cause)
        return {}, f"this shell (systemctl: {cause})"
    return service, f"the {SERVICE} service"


def calibration_settings(
    args: argparse.Namespace, service: dict[str, str]
) -> tuple[Settings, str | None]:
    """The settings to calibrate with, and the metrics CSV: the service's where
    its drop-in sets them, else this shell's; --metrics wins over both."""
    settings = Settings(
        cats=Config.CAT_NAMES,
        cat_labels=cat_labels(Config.CAT_NAMES),
        boxes=args.boxes,
        dark_brightness=float(service.get("DARK_BRIGHTNESS", Config.DARK_BRIGHTNESS)),
        motion_timeout=float(service.get("MOTION_TIMEOUT", Config.MOTION_TIMEOUT)),
        gap_seconds=Config.EVENT_GAP_SECONDS,
        motion_threshold=int(service.get("MOTION_THRESHOLD", Config.MOTION_THRESHOLD)),
    )
    return settings, args.metrics or service.get("METRICS_CSV") or Config.METRICS_CSV


def calibrate_installation(args: argparse.Namespace) -> int:
    """Report the data run, stage what needs a look, and propose the settings.
    Safe beside the service. Returns the exit status."""
    service, origin = service_settings()
    settings, metrics = calibration_settings(args, service)
    if not metrics or not pathlib.Path(metrics).is_file():
        log.error("--calibrate needs the data run's metrics CSV: --metrics PATH")
        return 1
    if not pathlib.Path(Config.DB_PATH).is_file():
        log.error("No review database at %s: run from the checkout", Config.DB_PATH)
        return 1
    db = open_db()  # held throughout, so a regroup cannot renumber the events
    try:
        result = calibrate(
            db.timeline_rows(), args.since, lambda: lines_of(metrics), settings
        )
        doubts = [(d.event_id, d.question, d.reason) for d in result.doubts]
        staged = db.ask(doubts, CALIBRATION_SOURCE)
        result.open_questions = db.staged_by(CALIBRATION_SOURCE)
    finally:
        db.close()
    lines = [
        (
            f"Settings from {origin}: MOTION_THRESHOLD={settings.motion_threshold},"
            f" metrics {metrics}"
        ),
        *report(result),
        f"Staged {staged} event(s) for review; each question is asked once.",
    ]
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def lines_of(path: str) -> Iterator[str]:
    with pathlib.Path(path).open(encoding="utf-8") as handle:
        yield from handle


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="The cat detector and its review page."
    )
    command = parser.add_mutually_exclusive_group()
    command.add_argument(
        "--regroup",
        action="store_true",
        help="rebuild every event from the current thresholds, then exit",
    )
    command.add_argument(
        "--stage",
        action="store_true",
        help="put labeled events back in the review queue, then exit",
    )
    command.add_argument(
        "--calibrate",
        action="store_true",
        help="report the data run and propose the trigger settings, then exit",
    )
    calibration = parser.add_argument_group("calibration, with --calibrate")
    calibration.add_argument(
        "--since",
        type=datetime.datetime.fromisoformat,
        metavar="TIME",
        help="when the data run started, as ISO time; required",
    )
    calibration.add_argument(
        "--metrics",
        metavar="PATH",
        help="its metrics CSV; default the service's METRICS_CSV",
    )
    calibration.add_argument(
        "--boxes",
        type=box_list,
        default=BOXES,
        metavar="1,2,3",
        help="the thirds of the frame, left to right, that hold a box; default all",
    )
    staging = parser.add_argument_group("staging, with --stage")
    staging.add_argument("--label", help="only events with this label")
    staging.add_argument(
        "--labeled-before",
        type=datetime.datetime.fromisoformat,
        metavar="TIME",
        help="only events labeled before this ISO time",
    )
    staging.add_argument("--reason", help="shown with each event; required")
    staging.add_argument("--source", choices=STAGING_SOURCES, default="human")
    args = parser.parse_args(argv)
    if args.stage:
        _check_staging(parser, args)
    elif _any_staging_option(args):
        parser.error("--label, --labeled-before, --reason and --source need --stage")
    _check_calibration(parser, args)
    return args


def box_list(text: str) -> tuple[int, ...]:
    boxes = tuple(sorted({int(box) for box in text.split(",") if box.strip()}))
    if not boxes or not set(boxes) <= set(BOXES):
        raise argparse.ArgumentTypeError(f"boxes are some of {BOXES}, as 1,3")
    return boxes


def _check_calibration(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    if args.calibrate and args.since is None:
        parser.error("--calibrate needs --since, the time the data run started")
    if args.since and args.since.tzinfo:
        parser.error("--since is the Pi's local time, without a UTC offset")
    if not args.calibrate and (args.since or args.metrics or args.boxes != BOXES):
        parser.error("--since, --metrics and --boxes need --calibrate")


def _any_staging_option(args: argparse.Namespace) -> bool:
    chosen = (args.label, args.labeled_before, args.reason)
    return any(value is not None for value in chosen) or args.source != "human"


def _check_staging(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if not (args.reason and args.reason.strip()):
        parser.error("--stage needs a --reason")
    if args.label is None and args.labeled_before is None:
        parser.error("--stage needs --label, --labeled-before or both")


def run_command(args: argparse.Namespace) -> int:
    """Run --regroup, --stage or --calibrate. Returns the exit status."""
    try:
        if args.calibrate:
            return calibrate_installation(args)
        if args.regroup:
            log.info("Regrouped: %s", regroup_events())
        else:
            log.info("Staged %d event(s) for review", stage_events(args))
    except (DatabaseInUseError, ValueError) as refused:
        log.error("%s", refused)  # noqa: TRY400 -- the message is the whole story
        return 1
    return 0


if __name__ == "__main__":
    configure_logging(__name__)
    arguments = parse_args(sys.argv[1:])
    if arguments.regroup or arguments.stage or arguments.calibrate:
        sys.exit(run_command(arguments))
    run_service(CameraManager())
