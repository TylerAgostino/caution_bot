"""Tests for the standalone overlay replay preview helpers."""

import json

import pytest

from tests import preview_overlay_replay as preview


class _ClockCancelEvent:
    def __init__(self, clock):
        self.clock = clock
        self.waits = []
        self.cancelled = False

    def is_set(self):
        return self.cancelled

    def wait(self, timeout):
        self.waits.append(timeout)
        self.clock[0] += timeout
        return self.cancelled


def _write_replay(path, times):
    path.write_text(
        json.dumps({"frames": [{"SessionTime": value} for value in times]}),
        encoding="utf-8",
    )


def test_real_time_replay_follows_absolute_session_time(tmp_path, monkeypatch):
    telemetry = tmp_path / "timing.json"
    _write_replay(telemetry, [10.0, 10.25, 10.75])
    clock = [100.0]
    cancel_event = _ClockCancelEvent(clock)
    monkeypatch.setattr(preview.time, "monotonic", lambda: clock[0])
    sdk = preview.RealTimeReplaySDK(telemetry, cancel_event)

    sdk.freeze_var_buffer_latest()
    sdk.freeze_var_buffer_latest()

    assert sdk.current_frame_index == 2
    assert cancel_event.waits == pytest.approx([0.25, 0.5])


def test_real_time_replay_cancellation_does_not_advance_frame(tmp_path):
    telemetry = tmp_path / "timing.json"
    _write_replay(telemetry, [10.0, 10.25])
    clock = [100.0]
    cancel_event = _ClockCancelEvent(clock)
    cancel_event.cancelled = True
    sdk = preview.RealTimeReplaySDK(telemetry, cancel_event)

    with pytest.raises(KeyboardInterrupt):
        sdk.freeze_var_buffer_latest()

    assert sdk.current_frame_index == 0
