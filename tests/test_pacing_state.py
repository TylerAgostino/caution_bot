"""Unit tests for the Code 69 pacing overlay state builder and SSE fan-out."""

import threading
import time
from types import SimpleNamespace

from modules.pacing_state import build_pacing_state


class FakeSDK:
    def __init__(self, drivers):
        self._data = {
            "WeekendInfo": {"TrackLength": "5.0 km"},
            "DriverInfo": {"Drivers": drivers},
        }

    def __getitem__(self, key):
        return self._data[key]


def make_drivers(*specs):
    return [
        {"CarIdx": idx, "CarNumber": num, "UserID": uid, "CarIsPaceCar": 0}
        for idx, num, uid in specs
    ]


def make_car(idx, number, actual_position, wave_around=0):
    return {
        "CarIdx": idx,
        "CarNumber": number,
        "ActualPosition": actual_position,
        "WaveAround": wave_around,
        "SlowerClassCatchup": 0,
        "IncorrectOvertakes": [],
        "IncorrectlyOvertakenBy": [],
    }


def make_manager(cars):
    def leader():
        return cars[0] if cars else None

    wave_cars = [c for c in cars if c["WaveAround"] and c["IncorrectOvertakes"] == []]
    out_of_place = [c for c in cars if c["IncorrectOvertakes"]]
    displaced = [c for c in cars if c["IncorrectlyOvertakenBy"]]
    return SimpleNamespace(
        order=cars,
        leader=leader,
        wave_around_cars=wave_cars,
        out_of_place_cars=out_of_place,
        displaced_cars=displaced,
    )


DRIVERS = make_drivers((1, "27", 111), (2, "8", 222), (3, "4", 333))
SDK = FakeSDK(DRIVERS)
RUNNING = [
    {"CarIdx": 1, "CarNumber": "27", "total_completed": 5.9},
    {"CarIdx": 2, "CarNumber": "8", "total_completed": 5.8},
    {"CarIdx": 3, "CarNumber": "4", "total_completed": 3.9},
]


def test_incoming_pops_only_race_lap_cars_with_dual_keys():
    # The notification phase beginning alone shows nothing.
    state = build_pacing_state("incoming", SDK, running_order=RUNNING)
    assert [k for k in state if not k.startswith("_")] == []

    # Only cars that crossed into the safety-margin extra lap pop up.
    state = build_pacing_state(
        "incoming", SDK, running_order=RUNNING, race_lap_idxs={3}
    )
    assert set(state) == {"4", "333"}
    assert state["4"] == state["333"]
    assert state["4"]["action"]["kind"] == "race_lap"


def test_forming_leader_gets_speed_and_followers_get_actions():
    c27 = make_car(1, "27", 1.0)
    c8 = make_car(2, "8", 0.95)
    c4 = make_car(3, "4", 0.9)
    c4["IncorrectOvertakes"] = ["8"]
    c8["IncorrectlyOvertakenBy"] = ["4"]
    mgr = make_manager([c27, c8, c4])

    state = build_pacing_state(
        "forming",
        SDK,
        order=mgr,
        running_order=RUNNING,
        leader_kph=71.4,
        speed_limit_kph=69,
    )

    leader = state["27"]
    assert leader["pacing_leader"] is True
    assert leader["action"]["kind"] == "pace"
    assert leader["speed"]["current_kph"] == 71
    assert leader["speed"]["over"] is True
    assert leader["position"] == 1
    assert leader["order_size"] == 3

    assert state["8"]["action"]["kind"] == "pass"
    assert "PASS #4" in state["8"]["action"]["text"]
    assert state["4"]["action"]["kind"] == "let_by"
    assert "LET #8 BY" in state["4"]["action"]["text"]


def test_forming_does_not_show_join_for_cars_outside_field():
    cars = [make_car(1, "27", 1.0), make_car(2, "8", 0.95)]
    mgr = make_manager(cars)
    state = build_pacing_state(
        "forming", SDK, order=mgr, running_order=RUNNING, speed_limit_kph=69
    )
    # Car 4 has not crossed yet and must not receive another driver's prompt.
    assert "4" not in state
    assert "333" not in state


def test_forming_catch_popup_only_for_recently_added_driver():
    cars = [make_car(1, "27", 1.0), make_car(2, "8", 0.95)]
    mgr = make_manager(cars)
    state = build_pacing_state(
        "forming",
        SDK,
        order=mgr,
        running_order=RUNNING,
        speed_limit_kph=69,
        catch_field_idxs={2},
    )
    assert state["8"]["action"]["kind"] == "join"
    assert state["8"]["action"]["text"] == "CATCH THE FIELD"
    assert state["27"]["action"]["kind"] == "pace"
    assert "4" not in state


def test_temporary_popup_deadline_expires():
    from modules.events.random_code_69_event import _active_popup_idxs

    popups = {2: 10.0}
    assert _active_popup_idxs(popups, 9.99) == {2}
    assert _active_popup_idxs(popups, 10.0) == set()


def test_wave_around_action():
    cars = [make_car(1, "27", 2.0), make_car(2, "8", 0.9, wave_around=1)]
    mgr = make_manager(cars)
    state = build_pacing_state(
        "forming", SDK, order=mgr, running_order=RUNNING, speed_limit_kph=69
    )
    assert state["8"]["action"]["kind"] == "wave_around"
    assert state["8"]["follow"] is None


def test_lanes_assignment_and_do_not_pass():
    left = [make_car(1, "27", 2.0), make_car(3, "4", 1.9)]
    right = [make_car(2, "8", 2.05)]  # pulls ahead of the overall leader
    lanes = [make_manager(left), make_manager(right)]

    state = build_pacing_state(
        "lanes",
        SDK,
        lane_orders=lanes,
        lane_names=["LEFT", "RIGHT"],
        running_order=RUNNING,
        leader_kph=64,
        speed_limit_kph=69,
        start_zone=2.9,
        zone_start=1.9,
    )

    assert state["4"]["lane"] == {"name": "LEFT", "index": 0, "count": 2}
    assert state["4"]["position"] == 2
    assert state["4"]["follow"] == "27"
    assert state["4"]["action"]["kind"] == "follow"
    assert state["4"]["zone"] is None

    assert state["8"]["lane"]["name"] == "RIGHT"
    assert state["8"]["action"]["kind"] == "dont_pass"
    assert "DO NOT PASS #27" in state["8"]["action"]["text"]

    leader = state["27"]
    assert leader["action"]["kind"] == "zone"
    assert leader["zone"]["meters"] == int((2.9 - 2.0) * 5.0 * 1000)
    assert leader["zone"]["in_zone"] is False
    assert leader["zone"]["progress"] == 0.1


def test_multi_lane_positions_are_field_wide():
    # Field order 27, 8, 4 split round-robin: LEFT 27,4 / RIGHT 8.
    left = make_manager([make_car(1, "27", 2.0), make_car(3, "4", 1.9)])
    right = make_manager([make_car(2, "8", 2.05)])
    field = SimpleNamespace(
        order=[make_car(1, "27", 2.0), make_car(2, "8", 2.0), make_car(3, "4", 2.0)]
    )
    state = build_pacing_state(
        "lanes",
        SDK,
        lane_orders=[left, right],
        lane_names=["LEFT", "RIGHT"],
        field_order=field,
        start_zone=2.9,
        zone_start=1.9,
    )
    assert state["27"]["position"] == 1
    assert state["8"]["position"] == 2  # lane index would be 1
    assert state["4"]["position"] == 3  # lane index would be 2
    assert state["8"]["lane"]["name"] == "RIGHT"
    assert state["4"]["order_size"] == 3


def test_restart_zone_go_cue():
    cars = [make_car(1, "27", 2.95), make_car(2, "8", 2.94)]
    mgr = make_manager(cars)
    state = build_pacing_state(
        "restart",
        SDK,
        lane_orders=[mgr],
        leader_kph=70,
        speed_limit_kph=69,
        start_zone=2.9,
        zone_start=1.9,
    )
    leader = state["27"]
    assert leader["zone"]["in_zone"] is True
    assert leader["action"]["kind"] == "go"
    assert "GO WHEN READY" in leader["action"]["text"]


def test_leader_pending_letby_keeps_headline_over_zone_cue():
    leader = make_car(1, "27", 2.7)
    leader["IncorrectOvertakes"] = ["8"]
    mgr = make_manager([leader, make_car(2, "8", 2.6)])
    state = build_pacing_state(
        "restart",
        SDK,
        order=mgr,
        leader_kph=68,
        speed_limit_kph=69,
        start_zone=2.9,
        zone_start=1.9,
    )
    drv = state["27"]
    assert drv["pacing_leader"] is True
    assert drv["action"]["kind"] == "let_by"
    assert drv["zone"] is not None and abs(drv["zone"]["meters"] - 1000) <= 1


def test_leader_cue_follows_leader_method_not_list_index():
    # order[0] is a pit/disconnected car; manager.leader() skips it.
    pit = make_car(4, "55", 2.9)
    front = make_car(1, "27", 2.8)
    mgr = SimpleNamespace(
        order=[pit, front],
        leader=lambda: front,
        wave_around_cars=[],
        out_of_place_cars=[],
        displaced_cars=[],
    )
    state = build_pacing_state(
        "lanes",
        SDK,
        order=mgr,
        leader_kph=66,
        speed_limit_kph=69,
        start_zone=3.1,
        zone_start=1.9,
    )
    assert state["27"]["pacing_leader"] is True
    assert state["27"]["speed"] is not None
    assert state["27"]["action"]["kind"] == "zone"
    assert state["27"]["zone"]["meters"] == 1500
    assert state["55"]["pacing_leader"] is False
    assert state["55"]["speed"] is None

def test_green_phase_and_tick_passthrough():
    cars = [make_car(1, "27", 3.1)]
    mgr = make_manager(cars)
    state = build_pacing_state(
        "green", SDK, lane_orders=[mgr], lane_names=None, tick=12345
    )
    assert state["27"]["action"]["kind"] == "green"
    assert state["_tick"] == 12345


# ---------------------------------------------------------------------------
# OverlayConsumerEvent pacing fan-out
# ---------------------------------------------------------------------------


def _bare_overlay_event():
    """OverlayConsumerEvent without touching the real SDK/window connection."""
    from modules.events.overlay_consumer_event import OverlayConsumerEvent

    ev = OverlayConsumerEvent.__new__(OverlayConsumerEvent)
    ev.code69_events = []
    ev._pacing_snap_meta = {}
    ev.demo_mode = False
    ev._broker_lock = threading.Lock()
    ev._broker_pending = {"pacing": {}, "f1": None}
    ev._broker_pending_seq = {"pacing": 0, "f1": 0}
    ev._broker_sent_seq = {"pacing": 0, "f1": 0}
    return ev


def test_collect_merges_active_events_and_drops_inactive():
    ev = _bare_overlay_event()
    live = SimpleNamespace(pacing_state={"27": {"a": 1}, "_tick": 1})
    idle = SimpleNamespace(pacing_state=None)
    ev.code69_events = [live, idle]
    assert ev._collect_pacing_states() == {"27": {"a": 1}}


def test_collect_drops_stale_snapshot():
    ev = _bare_overlay_event()
    frozen = SimpleNamespace(pacing_state={"27": {"a": 1}, "_tick": 7})
    ev.code69_events = [frozen]
    # First read accepts it and starts tracking the tick.
    assert "_tick" not in ev._collect_pacing_states()  # tick stripped from result
    assert "27" in ev._collect_pacing_states()
    # Rewind the tracking timestamp to simulate the event thread going quiet.
    tick, _ = ev._pacing_snap_meta[id(frozen)]
    ev._pacing_snap_meta[id(frozen)] = (tick, time.monotonic() - 5.0)
    assert ev._collect_pacing_states() == {}


def test_push_delivers_only_own_driver_state_to_each_tab():
    import json
    import queue

    ev = _bare_overlay_event()
    import threading

    ev._clients_lock = threading.Lock()
    q27, q8 = queue.Queue(), queue.Queue()
    ev._pacing_clients = [("27", q27), ("8", q8), ("unknown", q27)]
    ev.code69_events = [
        SimpleNamespace(pacing_state={"27": {"x": 1}, "8": {"x": 2}, "_tick": 3})
    ]

    ev._push_pacing_states()

    assert json.loads(q27.get()) == {"x": 1}
    assert json.loads(q8.get()) == {"x": 2}
    assert json.loads(q27.get()) == {"active": False}  # "unknown" key -> idle
