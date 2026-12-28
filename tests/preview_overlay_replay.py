#!/usr/bin/env python3
"""Run the overlay demos without starting the full caution bot.

With no arguments, the production overlay server cycles through the scripted
F1 and Code 69 demos.  ``--fixture`` instead runs a recorded Code 69 fixture
through the real event and overlay server at the telemetry's original speed.
Only Code 69 fixtures are supported because the other event types do not have
recorded telemetry fixtures yet.

Usage::

    python tests/preview_overlay_replay.py
    python tests/preview_overlay_replay.py --fixture bathurst
    python tests/preview_overlay_replay.py --fixture bathurst --once
    python tests/preview_overlay_replay.py --list-fixtures

Fixture names are the telemetry filename without ``.json``/``.json.gz`` (for
example, ``bathurst``), or the description in its ``.meta.json`` sidecar.
Fixture playback loops until Ctrl+C unless ``--once`` is supplied.

Both modes accept ``--broker-url`` and ``--broker-token`` to publish overlay
updates to the broker.  Scripted mode publishes its F1 and Code 69 streams;
fixture mode publishes the recorded Code 69 pacing and race-control streams.
"""

from __future__ import annotations

import argparse
import queue
import sys
import threading
import time
import webbrowser
from pathlib import Path

_REPO_DIR = Path(__file__).resolve().parent.parent
if str(_REPO_DIR) not in sys.path:
    sys.path.insert(0, str(_REPO_DIR))

from modules.logging_configuration import init_logging  # noqa: E402
from modules.logging_context import set_logger  # noqa: E402
from modules.overlay_demo import DemoSDK  # noqa: E402
from tests.mock_irsdk import MockPWA, ReplaySDK  # noqa: E402


class RealTimeReplaySDK(ReplaySDK):
    """Replay SDK that advances frames on the recorded SessionTime timeline.

    The regular ReplaySDK advances one frame per call, which is useful for
    fast tests but has no wall-clock pacing.  This subclass waits until the
    next frame's recorded time before delegating to that implementation.
    An absolute timeline prevents event processing time from accumulating as
    extra delay on every frame.
    """

    def __init__(self, telemetry_path: str | Path, cancel_event: threading.Event):
        super().__init__(telemetry_path)
        self._cancel_event = cancel_event
        self._timeline_started_at: float | None = None
        self._timeline_started_session_time = 0.0

    def freeze_var_buffer_latest(self) -> None:
        self._wait_for_next_frame()
        super().freeze_var_buffer_latest()

    def _wait_for_next_frame(self) -> None:
        if self._cancel_event.is_set():
            raise KeyboardInterrupt

        next_index = self.current_frame_index + 1
        if next_index >= len(self.frames):
            # Let ReplaySDK raise its normal exhaustion signal.
            return

        current_time = self.frames[self.current_frame_index].get("SessionTime")
        next_time = self.frames[next_index].get("SessionTime")
        if not isinstance(current_time, (int, float)) or not isinstance(
            next_time, (int, float)
        ):
            raise ValueError(
                "Real-time fixture replay requires numeric SessionTime values "
                f"in every frame: {self.frames[self.current_frame_index]!r}"
            )

        now = time.monotonic()
        if self._timeline_started_at is None:
            self._timeline_started_at = now
            self._timeline_started_session_time = float(current_time)

        target = self._timeline_started_at + (
            float(next_time) - self._timeline_started_session_time
        )
        delay = max(0.0, target - now)
        if delay and self._cancel_event.wait(delay):
            raise KeyboardInterrupt


def _fixture_name(fixture) -> str:
    """Return the short telemetry name used on the command line."""
    return fixture.telemetry_path.name.removesuffix(".json.gz").removesuffix(".json")


def _discover_fixtures():
    # Import lazily so the scripted demo does not need to load pytest's
    # fixture infrastructure.  The fixture helpers are test utilities, but
    # this command is intentionally a test/demo entry point.
    from tests.conftest import discover_fixtures

    return discover_fixtures()


def _select_fixture(name: str):
    fixtures = _discover_fixtures()
    folded_name = name.casefold()
    matches = [
        fixture
        for fixture in fixtures
        if folded_name
        in {
            _fixture_name(fixture).casefold(),
            fixture.telemetry_path.name.casefold(),
            fixture.description.casefold(),
        }
    ]
    if not matches:
        available = ", ".join(_fixture_name(fixture) for fixture in fixtures)
        raise ValueError(f"Unknown fixture '{name}'. Available: {available or 'none'}")
    if len(matches) > 1:
        raise ValueError(f"Fixture name '{name}' is ambiguous")
    return matches[0]


def _ignore_chat(message: str, race_control: bool = False) -> None:
    """Keep demo chat from touching the clipboard or an iRacing window."""


def _demo_sleep(stop_event: threading.Event):
    """Return a cancellation-aware no-op sleep for real-time replay.

    Frame waits are handled by RealTimeReplaySDK.  Leaving the event's normal
    sleeps in place would add extra delay on top of the recorded timeline.
    """

    def sleep(_seconds: float) -> None:
        if stop_event.is_set():
            raise KeyboardInterrupt

    return sleep


def _run_code69(event, done: threading.Event, errors: list[Exception]) -> None:
    """Run one Code 69 event, treating replay exhaustion as completion."""
    try:
        event.event_sequence()
    except (StopIteration, KeyboardInterrupt):
        pass
    except Exception as exc:  # surfaced by the main thread
        errors.append(exc)
    finally:
        event.pacing_state = None
        done.set()


def _start_overlay(overlay, stop_event: threading.Event):
    """Start the production overlay server and wait until its socket exists."""
    errors: list[Exception] = []

    def run() -> None:
        try:
            overlay.event_sequence()
        except Exception as exc:  # surfaced by the main thread
            errors.append(exc)

    thread = threading.Thread(
        target=run, name="overlay-demo-http", daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 5.0
    while overlay._server is None and time.monotonic() < deadline:
        if errors or not thread.is_alive():
            break
        time.sleep(0.05)

    if errors or overlay._server is None:
        stop_event.set()
        thread.join(timeout=2.0)
        detail = errors[0] if errors else "server did not start"
        error = RuntimeError(f"Overlay server failed to start: {detail}")
        if errors:
            raise error from detail
        raise error
    return thread, errors


def _print_urls(
    port: int, *, fixture: bool, driver_key: str | None = None
) -> None:
    print(f"\nOverlay demo: http://localhost:{port}/")
    if fixture:
        target = driver_key or "<car number or iRacing ID>"
        print(f"Driver pacing: http://localhost:{port}/pacing?id={target}")
    else:
        print(f"Driver pacing: http://localhost:{port}/pacing?id=27")
    print("Press Ctrl+C to stop.\n")


def _run_scripted_demo(args, stop_event: threading.Event) -> None:
    from modules.events.overlay_consumer_event import OverlayConsumerEvent

    overlay = OverlayConsumerEvent(
        port=args.port,
        broker_url=args.broker_url,
        broker_token=args.broker_token,
        sdk=DemoSDK(),
        pwa=MockPWA(),
        broadcast_text_queue=queue.Queue(),
        demo_mode=True,
        cancel_event=stop_event,
    )
    overlay_thread, overlay_errors = _start_overlay(overlay, stop_event)
    try:
        _print_urls(args.port, fixture=False)
        if not args.no_browser:
            webbrowser.open(f"http://localhost:{args.port}/")
        while overlay_thread.is_alive():
            overlay_thread.join(timeout=0.2)
        if overlay_errors:
            raise overlay_errors[0]
    finally:
        stop_event.set()
        overlay_thread.join(timeout=5.0)


def _run_fixture_demo(args, fixture, stop_event: threading.Event) -> None:
    from modules.events.overlay_consumer_event import OverlayConsumerEvent

    broadcast_queue = queue.Queue()
    overlay = OverlayConsumerEvent(
        port=args.port,
        broker_url=args.broker_url,
        broker_token=args.broker_token,
        sdk=DemoSDK(),
        pwa=MockPWA(),
        broadcast_text_queue=broadcast_queue,
        cancel_event=stop_event,
    )
    overlay_thread, overlay_errors = _start_overlay(overlay, stop_event)
    code69_thread = None
    urls_printed = False
    try:
        print(f"\nReplaying Code 69 fixture: {fixture.description}")
        print(f"Telemetry: {fixture.telemetry_path}")
        print("Playback follows the recorded SessionTime timeline.\n")

        while not stop_event.is_set():
            if overlay_errors:
                raise overlay_errors[0]
            if not overlay_thread.is_alive():
                raise RuntimeError("Overlay server stopped during fixture replay")

            sdk = RealTimeReplaySDK(fixture.telemetry_path, stop_event)
            if not urls_printed:
                drivers = sdk["DriverInfo"]["Drivers"]
                driver = next(
                    (d for d in drivers if d.get("CarIsPaceCar") != 1),
                    drivers[0],
                )
                driver_key = str(driver["CarNumber"])
                _print_urls(args.port, fixture=True, driver_key=driver_key)
                if not args.no_browser:
                    webbrowser.open(
                        f"http://localhost:{args.port}/pacing?id={driver_key}"
                    )
                urls_printed = True
            code69 = fixture.build_event(sdk)
            code69.cancel_event = stop_event
            code69.broadcast_text_queue = broadcast_queue
            code69._chat = _ignore_chat
            code69.sleep = _demo_sleep(stop_event)
            overlay.code69_events = [code69]

            done = threading.Event()
            code69_errors: list[Exception] = []
            code69_thread = threading.Thread(
                target=_run_code69,
                args=(code69, done, code69_errors),
                name=f"code69-fixture-{_fixture_name(fixture)}",
                daemon=True,
            )
            code69_thread.start()
            while not done.wait(timeout=0.2):
                if overlay_errors:
                    raise overlay_errors[0]
                if not overlay_thread.is_alive():
                    raise RuntimeError("Overlay server stopped during fixture replay")
                if stop_event.is_set():
                    break
            code69_thread.join(timeout=5.0)
            if code69_thread.is_alive():
                raise RuntimeError("Code 69 fixture did not stop")
            code69_thread = None
            overlay.code69_events = []

            if code69_errors:
                raise code69_errors[0]
            if args.once or stop_event.is_set():
                break
            print(f"Replay complete; restarting {fixture.description}.\n")
    finally:
        stop_event.set()
        overlay.code69_events = []
        if code69_thread is not None:
            code69_thread.join(timeout=5.0)
        overlay_thread.join(timeout=5.0)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--port", type=int, default=8765, help="overlay HTTP port")
    parser.add_argument(
        "--broker-url",
        default="",
        help="broker base URL for overlay pushes (for example https://broker.example)",
    )
    parser.add_argument(
        "--broker-token", default="", help="broker authentication token"
    )
    parser.add_argument(
        "--fixture",
        help="Code 69 fixture name to replay at its original speed/timing",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one fixture instead of looping (requires --fixture)",
    )
    parser.add_argument(
        "--list-fixtures", action="store_true", help="list available Code 69 fixtures"
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="do not open a browser tab"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.list_fixtures:
        for fixture in _discover_fixtures():
            print(f"{_fixture_name(fixture)} — {fixture.description}")
        return 0
    if args.once and not args.fixture:
        parser.error("--once requires --fixture")

    logger, logfile = init_logging()
    set_logger(logger, logfile)
    stop_event = threading.Event()
    try:
        if args.fixture:
            try:
                fixture = _select_fixture(args.fixture)
            except ValueError as exc:
                parser.error(str(exc))
            _run_fixture_demo(args, fixture, stop_event)
        else:
            _run_scripted_demo(args, stop_event)
    except KeyboardInterrupt:
        stop_event.set()
    except Exception as exc:
        logger.error("Overlay demo failed: %s", exc, exc_info=True)
        return 1
    finally:
        stop_event.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
