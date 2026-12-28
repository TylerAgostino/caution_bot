#!/usr/bin/env python3
"""
preview_pacing.py  —  Driver pacing overlay simulation preview server
=====================================================================

Serves the real driver-facing Code 69 pacing overlay (``/pacing``) from the
production ``OverlayConsumerEvent`` HTTP server, driven by a scripted Code 69
scenario built with the real ``build_pacing_state`` builder — no iRacing
connection or Flet UI required.

The scenario loops through every pacing state for a 4-car field:

    idle → incoming (race one more lap) →
    forming (leader pace cue, let-by / pass / wave-around instructions) →
    lanes (LEFT/RIGHT assignments, do-not-pass, zone countdown) →
    restart (zone approach → IN RESTART ZONE + GO) →
    green flag popup → (restart)

Usage
-----
    python tests/preview_pacing.py
    python tests/preview_pacing.py --port 9766 --seconds 10 --no-browser

Then open one browser tab per driver, e.g.:

    http://localhost:9766/pacing?id=27    overall leader
    http://localhost:9766/pacing?id=8     second, right lane
    http://localhost:9766/pacing?id=4     third, let-by duty
    http://localhost:9766/pacing?id=69    wave-around car

Press Ctrl+C to stop.
"""

from __future__ import annotations

import argparse
import queue
import sys
import threading
import time
import webbrowser
from pathlib import Path

_REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(_REPO_DIR))

from modules.logging_configuration import init_logging  # noqa: E402
from modules.logging_context import set_logger  # noqa: E402
from modules.overlay_demo import (  # noqa: E402
    DEMO_DRIVERS,
    DemoSDK,
    build_pacing_demo_scenario,
)

# ---------------------------------------------------------------------------
# Fake SDK / pacing-order stand-ins
# ---------------------------------------------------------------------------



def main() -> None:
    parser = argparse.ArgumentParser(
        description="Preview the driver Code 69 pacing overlay with fake data.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--port", type=int, default=9766)
    parser.add_argument(
        "--seconds",
        type=float,
        default=8.0,
        help="seconds to hold each pacing state (default 8)",
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="don't open a browser tab"
    )
    args = parser.parse_args()

    logger, _ = init_logging()
    set_logger(logger, None)

    from modules.events.overlay_consumer_event import OverlayConsumerEvent
    from tests.mock_irsdk import MockPWA

    event = OverlayConsumerEvent(
        port=args.port,
        sdk=DemoSDK(),
        pwa=MockPWA(),
        broadcast_text_queue=queue.Queue(),
    )
    fake_code69 = type("FakeCode69", (), {"pacing_state": None})()
    event.code69_events = [fake_code69]

    server_thread = threading.Thread(target=event.event_sequence, daemon=True)
    server_thread.start()
    time.sleep(1.0)

    print(f"\nPacing overlay preview: http://localhost:{args.port}/pacing?id=<car number>")
    print("Try one tab per driver:")
    for d in DEMO_DRIVERS:
        print(f"  http://localhost:{args.port}/pacing?id={d['CarNumber']}")
    print(f"Each state holds for {args.seconds:g}s. Ctrl+C to stop.\n")

    if not args.no_browser:
        webbrowser.open(f"http://localhost:{args.port}/pacing?id=27")

    scenario = build_pacing_demo_scenario()
    tick = 0
    try:
        while True:
            for state in scenario:
                if state is None:
                    label = "idle"
                else:
                    label = next(
                        (
                            v.get("phase", "?")
                            for k, v in state.items()
                            if not k.startswith("_")
                        ),
                        "?",
                    )
                print(f"state: {label}")
                deadline = time.monotonic() + args.seconds
                while time.monotonic() < deadline:
                    # Keep the tick advancing or the server drops the
                    # snapshot as stale after 3 s (as it does live).
                    if state is not None:
                        tick += 1
                        state["_tick"] = tick
                    fake_code69.pacing_state = state
                    time.sleep(0.25)
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        try:
            if event._server:
                event._server.shutdown()
                event._server.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
