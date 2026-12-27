"""Broker push behaviour of OverlayConsumerEvent."""

import json
import queue

import pytest

from modules.events.overlay_consumer_event import OverlayConsumerEvent
from tests.mock_irsdk import MockPWA
from tests.preview_pacing import FakeSDK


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
        sdk=FakeSDK(),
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

    ev._push_to_broker()

    assert len(captured) == 1
    call = captured[0]
    assert call["url"] == "https://example.com/ingest/pacing"
    assert call["token"] == "sekret"
    assert call["body"]["27"]["action"]["kind"] == "pace"


def test_push_to_broker_without_events_sends_empty_snapshot(captured):
    """A connected-but-idle bot must blank driver tabs, not show demo data."""
    ev = _event(broker_url="https://example.com/ingest/pacing", broker_token="t")
    ev.code69_events = []

    ev._push_to_broker()

    assert captured[0]["body"] == {}
