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
import json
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
from modules.pacing_state import build_pacing_state  # noqa: E402

# ---------------------------------------------------------------------------
# Fake SDK / pacing-order stand-ins
# ---------------------------------------------------------------------------

TRACK_KM = 5.0

_DRIVERS = [
    {"CarIdx": 1, "CarNumber": "27", "UserID": 111, "CarIsPaceCar": 0},
    {"CarIdx": 2, "CarNumber": "8", "UserID": 222, "CarIsPaceCar": 0},
    {"CarIdx": 3, "CarNumber": "4", "UserID": 333, "CarIsPaceCar": 0},
    {"CarIdx": 4, "CarNumber": "69", "UserID": 444, "CarIsPaceCar": 0},
]

_RUNNING_ORDER = [{"CarIdx": d["CarIdx"], "CarNumber": d["CarNumber"]} for d in _DRIVERS]


class FakeSDK:
    """Only the members build_pacing_state and BaseEvent.__init__ touch."""

    def __init__(self):
        self._data = {
            "WeekendInfo": {"TrackLength": f"{TRACK_KM} km"},
            "DriverInfo": {"Drivers": _DRIVERS},
        }

    def __getitem__(self, key):
        return self._data[key]

    def __bool__(self):
        return True

    def startup(self):
        pass

    def shutdown(self):
        pass

    def freeze_var_buffer_latest(self):
        pass

    def unfreeze_var_buffer_latest(self):
        pass


def car(idx, number, position, *, oi=(), ob=(), wave=0):
    """One RestartOrderManager order entry."""
    return {
        "CarIdx": idx,
        "CarNumber": number,
        "ActualPosition": position,
        "WaveAround": wave,
        "SlowerClassCatchup": 0,
        "IncorrectOvertakes": list(oi),
        "IncorrectlyOvertakenBy": list(ob),
    }


class FakeManager:
    """Stands in for RestartOrderManager (order + leader + wave_around_cars)."""

    def __init__(self, order):
        self.order = order
        self.wave_around_cars = [c for c in order if c["WaveAround"]]
        self.out_of_place_cars = [c for c in order if c["IncorrectOvertakes"]]
        self.displaced_cars = [c for c in order if c["IncorrectlyOvertakenBy"]]

    def leader(self):
        return self.order[0] if self.order else None


# ---------------------------------------------------------------------------
# Scripted scenario
# ---------------------------------------------------------------------------

def build_scenario():
    """Return a list of pacing snapshots (None = idle gap)."""
    steps = [None]  # before the caution drops

    # Incoming: the notification phase itself shows nothing; the "one more
    # lap" popup only fires for cars that cross the line into the
    # safety-margin extra lap (here: #4 and #69).
    steps.append(build_pacing_state("incoming", FakeSDK(), running_order=_RUNNING_ORDER))
    steps.append(
        build_pacing_state(
            "incoming",
            FakeSDK(),
            running_order=_RUNNING_ORDER,
            race_lap_idxs={3, 4},
        )
    )

    # Forming single file: #27 leads and drifts fast, #4 must let #8 by,
    # #69 is a wave-around car.
    order = FakeManager(
        [
            car(1, "27", 0.9),
            car(2, "8", 0.85),
            car(3, "4", 0.8, oi=["8"]),
            car(4, "69", 0.75, wave=1),
        ]
    )
    steps.append(
        build_pacing_state(
            "forming",
            FakeSDK(),
            order=order,
            running_order=_RUNNING_ORDER,
            leader_kph=74,
            speed_limit_kph=69,
        )
    )

    # Lanes: #27/#4 LEFT, #8 RIGHT.  #8 was held up and must pass #4.
    left = FakeManager([car(1, "27", 1.9), car(3, "4", 1.85, oi=["8"])])
    right = FakeManager([car(2, "8", 2.0, ob=["4"])])
    field = FakeManager([car(1, "27", 1.9), car(2, "8", 2.0), car(3, "4", 1.85)])
    steps.append(
        build_pacing_state(
            "lanes",
            FakeSDK(),
            lane_orders=[left, right],
            lane_names=["Left", "Right"],
            field_order=field,
            running_order=_RUNNING_ORDER,
            leader_kph=66,
            speed_limit_kph=69,
            start_zone=2.9,
            zone_start=1.9,
        )
    )

    # Restart, approaching the zone: countdown ticks down for the leader.
    for leader_pos in (2.5, 2.75):
        left = FakeManager([car(1, "27", leader_pos), car(3, "4", leader_pos - 0.05)])
        right = FakeManager([car(2, "8", leader_pos - 0.02)])
        steps.append(
            build_pacing_state(
                "restart",
                FakeSDK(),
                lane_orders=[left, right],
                lane_names=["Left", "Right"],
                field_order=field,
                leader_kph=68,
                speed_limit_kph=69,
                start_zone=2.9,
                zone_start=1.9,
            )
        )

    # Restart, inside the zone: leader sees the GO cue.
    left = FakeManager([car(1, "27", 2.93), car(3, "4", 2.90)])
    right = FakeManager([car(2, "8", 2.88)])
    steps.append(
        build_pacing_state(
            "restart",
            FakeSDK(),
            lane_orders=[left, right],
            lane_names=["Left", "Right"],
            field_order=field,
            leader_kph=70,
            speed_limit_kph=69,
            start_zone=2.9,
            zone_start=1.9,
        )
    )

    # Green.
    steps.append(
        build_pacing_state(
            "green",
            FakeSDK(),
            lane_orders=[left],
            lane_names=["Left", "Right"],
            field_order=field,
        )
    )
    return steps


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
    parser.add_argument(
        "--dump-demo",
        metavar="PATH",
        help="write the scenario as broker demo_states.json frames and exit",
    )
    args = parser.parse_args()

    if args.dump_demo:
        states = []
        tick = 0
        for step in build_scenario():
            if step is None:
                continue
            for _ in range(10):  # ~5 s per state at the broker's 500 ms cadence
                tick += 1
                states.append({**step, "_tick": tick})
        Path(args.dump_demo).write_text(json.dumps(states), encoding="utf-8")
        print(f"wrote {len(states)} demo frames to {args.dump_demo}")
        return

    logger, _ = init_logging()
    set_logger(logger, None)

    from modules.events.overlay_consumer_event import OverlayConsumerEvent
    from tests.mock_irsdk import MockPWA

    event = OverlayConsumerEvent(
        port=args.port,
        sdk=FakeSDK(),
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
    for d in _DRIVERS:
        print(f"  http://localhost:{args.port}/pacing?id={d['CarNumber']}")
    print(f"Each state holds for {args.seconds:g}s. Ctrl+C to stop.\n")

    if not args.no_browser:
        webbrowser.open(f"http://localhost:{args.port}/pacing?id=27")

    scenario = build_scenario()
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
