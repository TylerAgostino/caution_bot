"""Shared overlay demo data and bot demo-mode behavior."""

import queue

from modules.events.overlay_consumer_event import (
    _DEMO_F1_STEP_SECONDS,
    _DEMO_PACING_STEP_SECONDS,
    OverlayConsumerEvent,
)
from modules.overlay_demo import (
    DemoSDK,
    build_f1_demo_states,
    build_pacing_demo_scenario,
)
from tests.mock_irsdk import MockPWA


def test_demo_scenarios_cover_f1_and_code69():
    pacing_steps = [step for step in build_pacing_demo_scenario() if step is not None]
    phases = {
        next(
            value.get("phase")
            for key, value in step.items()
            if not key.startswith("_")
        )
        for step in pacing_steps
        if any(not key.startswith("_") for key in step)
    }
    assert {"incoming", "forming", "lanes", "restart", "green"} <= phases

    f1_states = build_f1_demo_states()
    assert [state["session_name"] for state in f1_states] == [
        "Pre-Q1",
        "Q1",
        "Q3",
    ]
    assert all(len(state["drivers"]) == 20 for state in f1_states)
    assert f1_states[0]["drivers"][0]["user_id"] == "715269"
    assert f1_states[0]["drivers"][0]["driver_name"] == "Brooks Clayton"
    assert f1_states[-1]["checkered_flag"] is True
    assert sum(driver["finished"] for driver in f1_states[-1]["drivers"]) == 10
    assert all(
        "Q3" in driver["session_times"]
        for driver in f1_states[-1]["drivers"][:10]
    )
    assert all(
        "Q3" not in driver["session_times"]
        for driver in f1_states[-1]["drivers"][10:]
    )


def test_overlay_demo_mode_cycles_f1_and_pacing():
    event = OverlayConsumerEvent(
        port=0,
        sdk=DemoSDK(),
        pwa=MockPWA(),
        broadcast_text_queue=queue.Queue(),
        demo_mode=True,
    )

    event._demo_pacing_started -= _DEMO_PACING_STEP_SECONDS + 1
    event._demo_f1_started -= _DEMO_F1_STEP_SECONDS + 1
    event._advance_demo()

    assert event._collect_pacing_states()
    assert event._demo_f1_state["session_name"] == "Q1"
    assert event._demo_f1_state["drivers"][0]["car_num"] == "9"
