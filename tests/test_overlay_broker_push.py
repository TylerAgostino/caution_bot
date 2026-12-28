"""Broker push behaviour of OverlayConsumerEvent."""

import json
import queue

import pytest

from modules.events.overlay_consumer_event import OverlayConsumerEvent
from modules.overlay_demo import DemoSDK
from tests.mock_irsdk import MockPWA


class _FakeResp:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b'{"ok":true}'


@pytest.fixture
def captured(monkeypatch):
    from modules.events import overlay_consumer_event as oce

    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(
            {
                "url": req.full_url,
                "token": req.get_header("X-broker-token"),
                "body": json.loads(req.data),
            }
        )
        return _FakeResp()

    monkeypatch.setattr(oce.urllib.request, "urlopen", fake_urlopen)
    return calls


def _event(**kwargs):
    return OverlayConsumerEvent(
        port=0,
        sdk=DemoSDK(),
        pwa=MockPWA(),
        broadcast_text_queue=queue.Queue(),
        **kwargs,
    )


def test_push_to_broker_posts_merged_snapshot_with_token(captured):
    ev = _event(broker_url="https://example.com/ingest/pacing", broker_token="sekret")
    code69 = type(
        "FakeCode69",
        (),
        {"pacing_state": {"27": {"active": True, "action": {"kind": "pace"}}}},
    )()
    ev.code69_events = [code69]

    ev._push_pacing_states()
    ev._broker_push_once()

    assert len(captured) == 1
    call = captured[0]
    assert call["url"] == "https://example.com/ingest/pacing"
    assert call["token"] == "sekret"
    assert call["body"]["27"]["action"]["kind"] == "pace"


def test_push_to_broker_without_events_sends_empty_snapshot(captured):
    """A connected-but-idle bot must blank driver tabs, not show demo data."""
    ev = _event(broker_url="https://example.com", broker_token="t")
    ev.code69_events = []

    ev._push_pacing_states()
    ev._broker_push_once()

    assert captured[0]["url"] == "https://example.com/ingest/pacing"
    assert captured[0]["body"] == {}


def test_broker_push_publishes_f1_and_race_control(captured):
    ev = _event(broker_url="https://example.com", broker_token="t")

    ev.push_f1_state({"session_name": "Q1", "drivers": [{"car_num": "27"}]})
    ev.push_rc_message("PULL THROUGH", "Car 8 pit lane")
    ev._broker_push_once()

    assert [(call["url"], call["token"]) for call in captured] == [
        ("https://example.com/ingest/f1", "t"),
        ("https://example.com/ingest/rc", "t"),
    ]
    assert captured[0]["body"]["session_name"] == "Q1"
    assert captured[1]["body"] == {"title": "PULL THROUGH", "text": "Car 8 pit lane"}


def test_broker_push_sends_only_dirty_streams(captured):
    ev = _event(broker_url="https://example.com", broker_token="t")
    ev.push_f1_state({"session_name": "Q1"})
    ev._broker_push_once()
    ev._broker_push_once()

    assert len(captured) == 1


def test_broker_push_preserves_update_published_during_post(monkeypatch):
    from modules.events import overlay_consumer_event as oce

    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(json.loads(req.data))
        # Simulate the main overlay loop producing a newer frame while this
        # HTTP request is in flight.
        ev.push_f1_state({"session_name": "B"})
        return _FakeResp()

    monkeypatch.setattr(oce.urllib.request, "urlopen", fake_urlopen)
    ev = _event(broker_url="https://example.com", broker_token="t")

    ev.push_f1_state({"session_name": "A"})
    ev._broker_push_once()
    assert calls == [{"session_name": "A"}]

    ev._broker_push_once()
    assert calls == [{"session_name": "A"}, {"session_name": "B"}]


def test_broker_push_heartbeats_stable_state(captured):
    ev = _event(broker_url="https://example.com", broker_token="t")
    ev.push_f1_state({"session_name": "Q1"})
    ev._broker_push_once()
    ev._broker_last_posted["f1"] -= 5.0
    ev._broker_push_once()

    assert [call["body"] for call in captured] == [{"session_name": "Q1"}] * 2