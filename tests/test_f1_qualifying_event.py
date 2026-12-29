import logging
import threading

from pandas import DataFrame

from modules.events.f1_qualifying_event import F1QualifyingEvent
from modules.events.overlay_consumer_event import OverlayConsumerEvent


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _make_event():
    ev = F1QualifyingEvent.__new__(F1QualifyingEvent)
    ev.session_minutes = [1, 1, 1]
    ev.session_advancing_cars = [3, 1, 0]
    ev.leaderboard = {"Q1": {}, "Q2": {}, "Q3": {}}
    ev.leaderboard_df = DataFrame(ev.leaderboard)
    ev.leaderboard_lock = threading.Lock()
    ev.sdk = {
        "DriverInfo": {
            "Drivers": [
                {"CarNumber": car, "UserName": f"Driver {car}", "UserID": str(car)}
                for car in (1, 2, 3, 4)
            ]
        }
    }
    ev.logger = logging.Logger("qualifying-test")
    ev.log_capture = _Capture()
    ev.logger.addHandler(ev.log_capture)
    ev._chat = lambda *args, **kwargs: None
    ev.subsession_name = "Q3"
    ev.subsession_time_remaining = "--:--"
    ev.checkered_flag_out = True
    ev.knocked_out_drivers = {1, 2, 4}
    ev.session_finishers = {3}
    return ev


def _run_qualifying(ev):
    ev.update_leaderboard(
        {1: 100.0, 2: 101.0, 3: 102.0, 4: 103.0}, 1, send_msg=False
    )
    # Q2 order differs from Q1: 3, 2, 1. Only car 3 sets a Q3 time.
    ev.update_leaderboard({1: 103.0, 2: 101.0, 3: 100.0}, 2, send_msg=False)
    ev.update_leaderboard({3: 99.0}, 3, send_msg=False)


def _make_active_q2_event():
    ev = _make_event()
    ev.session_advancing_cars = [3, 1, 0]
    ev.leaderboard = {"Q1": {}, "Q2": {}, "Q3": {}}
    ev.leaderboard_df = DataFrame(ev.leaderboard)
    ev.update_leaderboard(
        {1: 100.0, 2: 101.0, 3: 102.0}, 1, send_msg=False
    )
    ev.update_leaderboard({1: 103.0, 2: 101.0, 3: 100.0}, 2, send_msg=False)
    ev.subsession_name = "Q2"
    ev.subsession_time_remaining = "01:00"
    ev.checkered_flag_out = False
    ev.knocked_out_drivers = set()
    ev.session_finishers = set()
    return ev


def _logged_order(ev):
    ev.print_final_results()
    return [
        int(line.split()[0])
        for line in ev.log_capture.messages
        if line.lstrip()[:1].isdigit()
    ]


def test_live_leaderboard_matches_final_results_order():
    ev = _make_event()
    _run_qualifying(ev)

    assert list(ev.leaderboard_df.index) == _logged_order(ev) == [3, 2, 1, 4]


def test_overlay_state_preserves_order_and_position_numbering():
    ev = _make_event()
    _run_qualifying(ev)
    overlay = OverlayConsumerEvent.__new__(OverlayConsumerEvent)
    overlay.sdk = ev.sdk
    overlay.f1_event = ev

    state = overlay._build_f1_state()

    assert [int(driver["car_num"]) for driver in state["drivers"]] == [3, 2, 1, 4]
    assert [driver["position"] for driver in state["drivers"]] == [1, 2, 3, 4]


def test_timing_tower_risk_status_uses_current_round_rank():
    ev = _make_active_q2_event()
    overlay = OverlayConsumerEvent.__new__(OverlayConsumerEvent)
    overlay.sdk = ev.sdk
    overlay.f1_event = ev

    state = overlay._build_f1_state()

    assert {int(driver["car_num"]): driver["status"] for driver in state["drivers"]} == {
        3: "at_risk",
        2: "elimination_zone",
        1: "elimination_zone",
    }
