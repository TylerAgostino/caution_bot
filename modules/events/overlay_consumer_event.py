"""
OverlayConsumerEvent
====================
Serves browser-based OBS overlays over a local HTTP server.

Endpoints
---------
GET /                    – Consolidated overlay. Bare URL is broadcast-only;
                           ?id=<id> adds Code 69 pacing and F1 driver highlighting.
GET /overlay             – Alias for the consolidated overlay.
GET /f1[?id=<id>]        – F1 timing/standings only; optional driver highlighting.
GET /pacing?id=<id>      – Driver-facing Code 69 pacing overlay. <id> is the driver's
                           car number or iRacing UserID.
GET /static/fonts/<name> – Font files served from the flet_pages/fonts/ directory.
GET /sse/rc              – Server-Sent Events stream for race-control messages.
GET /sse/f1              – Server-Sent Events stream for F1 timing state.
GET /sse/pacing?id=<id>  – Server-Sent Events stream of one driver's pacing state.

Usage
-----
Add a **single** Browser Source in OBS pointed at::

    http://localhost:<port>/

Enable "Allow transparency" in the Browser Source settings.

The overlay automatically switches between the **timing tower** and the **full
standings board** based on session state:

* **Timing tower** – shown while a session is live and at least one eligible
  driver has not yet completed their final timed lap after the checkered flag.
* **Standings board** – shown once every eligible driver has crossed the line,
  and again during the pre-session countdown between rounds.

Integration with F1 Qualifying
-------------------------------
After starting the F1QualifyingEvent, set ``overlay_event.f1_event = f1_event`` so
the overlay server can poll the live leaderboard.  Clear it on stop.

Message queue
-------------
The overlay consumer reads from the shared ``broadcast_text_queue`` just like the
Discord/SDK text consumers.  If you want both Discord and overlay running at the
same time, be aware that each message is consumed by one reader only; choose one
consumer per deployment or extend SubprocessManager with fan-out if needed.
"""

import json
import queue
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import isnan
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

from modules.events import BaseEvent
from modules.overlay_demo import build_f1_demo_states, build_pacing_demo_scenario

if TYPE_CHECKING:
    from modules.events.f1_qualifying_event import F1QualifyingEvent

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

_THIS_DIR = Path(__file__).parent
_OVERLAY_HTML = _THIS_DIR.parent / "flet_pages" / "overlays" / "overlay.html"
_PACING_HTML = _THIS_DIR.parent / "flet_pages" / "overlays" / "pacing.html"


def get_lan_ip() -> str | None:
    """Best-effort LAN address of this machine (UDP connect sends no packets)."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


_FONTS_DIR = _OVERLAY_HTML.parent.parent / "fonts"
_DEMO_PACING_STEP_SECONDS = 8.0
_DEMO_F1_STEP_SECONDS = 6.0
_BROKER_HEARTBEAT_SECONDS = 2.0


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #


class _OverlayHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with sane defaults for a local overlay server.

    allow_reuse_address – lets the server rebind to the same port immediately
                          after a stop/start cycle without hitting 'Address
                          already in use' errors.
    daemon_threads      – request-handler threads (including long-lived SSE
                          connections) are killed automatically when the main
                          event thread exits, so they never block shutdown.
    """

    allow_reuse_address = True
    daemon_threads = True


# --------------------------------------------------------------------------- #
# Event
# --------------------------------------------------------------------------- #


class OverlayConsumerEvent(BaseEvent):
    """
    Consumer event that serves transparent HTML overlays for OBS browser sources.

    Parameters
    ----------
    port : int
        TCP port for the HTTP server (default 8765).
    width : int
        Overlay canvas width in pixels (default 1920).
    height : int
        Overlay canvas height in pixels (default 1080).
    demo_mode : bool
        Cycle scripted F1 and Code 69 overlays instead of live event data.
    """

    def __init__(
        self,
        port: int = 8765,
        width: int = 1920,
        height: int = 1080,
        broker_url: str = "",
        broker_token: str = "",
        demo_mode: bool = False,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.port = int(port)
        self.width = int(width)
        self.height = int(height)
        # Public pacing broker (overlay-proxy/broker).  When set, the merged
        # pacing snapshot is POSTed there so drivers can load the overlay
        # from an always-on origin instead of this machine.
        self.broker_url = str(broker_url or "").strip()
        self.broker_token = str(broker_token or "").strip()
        self._broker_lock = threading.Lock()
        self._broker_pending: dict[str, dict | None] = {
            "pacing": {},
            "f1": None,
            "rc": None,
        }
        self._broker_pending_seq: dict[str, int] = {
            "pacing": 0,
            "f1": 0,
            "rc": 0,
        }
        self._broker_sent_seq: dict[str, int] = {
            "pacing": 0,
            "f1": 0,
            "rc": 0,
        }
        self._broker_last_posted: dict[str, float] = {
            "pacing": 0.0,
            "f1": 0.0,
            "rc": 0.0,
        }
        self.demo_mode = bool(demo_mode)
        self._demo_pacing_steps: list[dict] = []
        self._demo_f1_steps: list[dict] = []
        self._demo_pacing_idx = 0
        self._demo_f1_idx = 0
        self._demo_pacing_started = 0.0
        self._demo_f1_started = 0.0
        self._demo_pacing_state: dict = {}
        self._demo_f1_state: dict | None = None
        if self.demo_mode:
            self._reset_demo()

        # Per-overlay SSE client queues: list of queue.Queue, one per connected tab.
        self._rc_clients: list[queue.Queue] = []
        self._f1_clients: list[queue.Queue] = []
        # Driver pacing overlay tabs: list of (driver_key, queue.Queue) tuples.
        self._pacing_clients: list[tuple[str, queue.Queue]] = []
        self._clients_lock = threading.Lock()

        # Running code 69 events; each exposes a per-driver `pacing_state`
        # snapshot dict that is polled and fanned out to the pacing tabs.
        self.code69_events: list = []
        # id(event) -> (snapshot tick, monotonic time of last change)
        self._pacing_snap_meta: dict[int, tuple[int | None, float]] = {}

        # Set this to a running F1QualifyingEvent to enable the timing-tower overlay.
        self.f1_event: F1QualifyingEvent | None = None

        self._server = None

    def _reset_demo(self) -> None:
        """Load the scripted overlay demos and start both cycles."""
        self._demo_pacing_steps = [
            step for step in build_pacing_demo_scenario() if step is not None
        ]
        self._demo_f1_steps = build_f1_demo_states()
        self._demo_pacing_idx = 0
        self._demo_f1_idx = 0
        now = time.monotonic()
        self._demo_pacing_started = now
        self._demo_f1_started = now
        self._demo_pacing_state = (
            dict(self._demo_pacing_steps[0]) if self._demo_pacing_steps else {}
        )
        self._demo_f1_state = self._demo_f1_steps[0] if self._demo_f1_steps else None

    def _advance_demo(self) -> None:
        """Advance the F1 and pacing demo cycles independently."""
        if not self.demo_mode:
            return
        now = time.monotonic()
        if (
            self._demo_pacing_steps
            and now - self._demo_pacing_started >= _DEMO_PACING_STEP_SECONDS
        ):
            self._demo_pacing_idx = (self._demo_pacing_idx + 1) % len(
                self._demo_pacing_steps
            )
            self._demo_pacing_started = now
            self._demo_pacing_state = dict(
                self._demo_pacing_steps[self._demo_pacing_idx]
            )
        if (
            self._demo_f1_steps
            and now - self._demo_f1_started >= _DEMO_F1_STEP_SECONDS
        ):
            self._demo_f1_idx = (self._demo_f1_idx + 1) % len(self._demo_f1_steps)
            self._demo_f1_started = now
            self._demo_f1_state = self._demo_f1_steps[self._demo_f1_idx]

    # ---------------------------------------------------------------------- #
    # Public broadcast helpers (called from event_sequence loop)
    # ---------------------------------------------------------------------- #

    def push_rc_message(self, title: str, text: str) -> None:
        """Broadcast a race-control banner to all connected /rc-message clients."""
        message = {"title": title, "text": text}
        payload = json.dumps(message)
        with self._clients_lock:
            for q in list(self._rc_clients):
                q.put(payload)
        self._publish_broker_rc(message)

    def push_f1_state(self, state: dict) -> None:
        """Broadcast an F1 timing-tower update to all connected /f1-timing clients."""
        payload = json.dumps(state)
        with self._clients_lock:
            for q in list(self._f1_clients):
                q.put(payload)
        self._publish_broker_f1_state(state)

    # ---------------------------------------------------------------------- #
    # BaseEvent overrides
    # ---------------------------------------------------------------------- #

    def event_sequence(self) -> None:
        handler_class = self._build_handler()
        self._server = _OverlayHTTPServer(("", self.port), handler_class)

        server_thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name="overlay-http"
        )
        server_thread.start()
        self.logger.info("Overlay server listening on http://localhost:%d/", self.port)
        lan_ip = get_lan_ip()
        if lan_ip:
            self.logger.info(
                "Driver pacing overlay from other PCs: "
                "http://%s:%d/pacing?id=<car number or iRacing ID>",
                lan_ip,
                self.port,
            )

        if self.broker_url:
            threading.Thread(
                target=self._broker_push_loop, daemon=True, name="broker-push"
            ).start()
            self.logger.info("Pushing pacing state to broker: %s", self.broker_url)

        # ---- Main loop: drain queues and push state to SSE clients ---- #
        last_f1_state: dict | None = None
        try:
            while True:
                try:
                    # Race-control messages
                    try:
                        msg = self.broadcast_text_queue.get_nowait()
                        if isinstance(msg, dict):
                            self.push_rc_message(
                                msg.get("title", "Race Control"),
                                msg.get("text", ""),
                            )
                    except queue.Empty:
                        pass

                    self._advance_demo()

                    # F1 timing tower state
                    if self.demo_mode:
                        state = self._demo_f1_state
                    elif self.f1_event is not None:
                        state = self._build_f1_state()
                    else:
                        state = None
                    # Only push when state actually changes to reduce traffic.
                    if state and state != last_f1_state:
                        self.push_f1_state(state)
                        last_f1_state = state

                    # Driver pacing overlays
                    self._push_pacing_states()

                except Exception as exc:
                    # Never let a single bad frame kill the HTTP server.
                    self.logger.warning(
                        "Overlay loop error (server kept alive): %s", exc, exc_info=True
                    )

                try:
                    self.sleep(0.2)
                except KeyboardInterrupt:
                    break
        finally:
            # Always shut down and close the socket so the port is freed
            # immediately and a restart can rebind without 'Address in use'.
            self._server.shutdown()
            self._server.server_close()
            self.logger.info("Overlay server stopped.")

    # ---------------------------------------------------------------------- #
    # Driver pacing state
    # ---------------------------------------------------------------------- #

    def _collect_pacing_states(self) -> dict:
        """Merge per-driver snapshots from all running code 69 events.

        Snapshots whose tick has not advanced for a few seconds are dropped:
        a wedged/cancelled event must not keep the overlay lit forever.
        """
        if self.demo_mode:
            return dict(self._demo_pacing_state)

        merged: dict = {}
        now = time.monotonic()
        for ev in self.code69_events:
            snapshot = getattr(ev, "pacing_state", None)
            if not snapshot:
                self._pacing_snap_meta.pop(id(ev), None)
                continue
            tick = snapshot.get("_tick")
            tracked = self._pacing_snap_meta.get(id(ev))
            if tracked and tracked[0] != tick:
                tracked = None
            if tracked is None:
                self._pacing_snap_meta[id(ev)] = (tick, now)
            elif now - tracked[1] > 3.0:
                continue
            merged.update({k: v for k, v in snapshot.items() if k != "_tick"})
        return merged

    def _broker_endpoint(self, kind: str) -> str:
        base = self.broker_url.rstrip("/")
        # Older presets stored the full pacing endpoint. Accept it, but derive
        # the base URL so F1 and race-control streams can also be published.
        legacy_suffix = "/ingest/pacing"
        if base.endswith(legacy_suffix):
            base = base[: -len(legacy_suffix)]
        return f"{base}/ingest/{kind}"

    def _publish_broker_stream(self, kind: str, payload: dict) -> None:
        with self._broker_lock:
            self._broker_pending[kind] = payload
            self._broker_pending_seq[kind] += 1

    def _publish_broker_pacing(self, snapshot: dict) -> None:
        self._publish_broker_stream("pacing", snapshot)

    def _publish_broker_f1_state(self, state: dict) -> None:
        self._publish_broker_stream("f1", state)

    def _publish_broker_rc(self, message: dict) -> None:
        self._publish_broker_stream("rc", message)

    def _post_to_broker(self, kind: str, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self._broker_endpoint(kind),
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-broker-token": self.broker_token,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            resp.read()

    def _broker_push_once(self) -> None:
        """Send each stream's latest pending state to the public broker."""
        now = time.monotonic()
        for kind in ("pacing", "f1", "rc"):
            with self._broker_lock:
                seq = self._broker_pending_seq[kind]
                if seq == 0:
                    continue
                heartbeat = (
                    kind in ("pacing", "f1")
                    and now - self._broker_last_posted[kind] >= _BROKER_HEARTBEAT_SECONDS
                )
                if self._broker_sent_seq[kind] == seq and not heartbeat:
                    continue
                payload = self._broker_pending[kind]
            self._post_to_broker(kind, payload)
            with self._broker_lock:
                # A newer payload can be published while the HTTP POST is in
                # flight. Mark only the sent generation complete; the newer
                # sequence remains pending for the next loop.
                self._broker_sent_seq[kind] = max(self._broker_sent_seq[kind], seq)
                self._broker_last_posted[kind] = time.monotonic()

    def _broker_push_loop(self) -> None:
        """Push overlay state to the broker twice a second."""
        failures = 0
        while not self.killed:
            try:
                self._broker_push_once()
                failures = 0
            except Exception as exc:
                failures += 1
                if failures == 1 or failures % 120 == 0:
                    self.logger.warning(
                        "Broker push failed (%d in a row): %s", failures, exc
                    )
            try:
                self.sleep(0.5)
            except KeyboardInterrupt:
                break

    def _push_pacing_states(self) -> None:
        """Send each connected pacing tab only its own driver's state."""
        snapshot = self._collect_pacing_states()
        self._publish_broker_pacing(snapshot)
        with self._clients_lock:
            clients = list(self._pacing_clients)
        if not clients:
            return
        idle = json.dumps({"active": False})
        for key, client_q in clients:
            state = snapshot.get(key)
            client_q.put(json.dumps(state) if state else idle)

    # ---------------------------------------------------------------------- #
    # F1 state serialiser
    # ---------------------------------------------------------------------- #

    def _build_f1_state(self) -> dict | None:
        """Read the live F1 event and return a JSON-serialisable timing-tower state."""
        ev = self.f1_event
        if ev is None:
            return None
        user_ids: dict[str, str] = {}
        try:
            for driver in self.sdk["DriverInfo"]["Drivers"]:
                user_ids[str(driver["CarNumber"])] = str(driver.get("UserID", ""))
        except Exception:
            pass
        try:
            # Acquire the leaderboard lock (if present) so we never copy a
            # DataFrame that the F1 event thread is currently rebuilding.
            df_lock = getattr(ev, "leaderboard_lock", None)
            if df_lock is not None:
                with df_lock:
                    df = ev.leaderboard_df.copy()
            else:
                df = ev.leaderboard_df.copy()

            session_name = ev.subsession_name or ""
            time_remaining = ev.subsession_time_remaining or "--:--"
            checkered_flag = getattr(ev, "checkered_flag_out", False)
            q_cols = [c for c in df.columns if c != "Driver"]

            if df.empty:
                return {
                    "session_name": session_name,
                    "time_remaining": time_remaining,
                    "checkered_flag": checkered_flag,
                    "sessions": q_cols,
                    "drivers": [],
                }

            # Determine whether we are inside an active Qn session.
            is_active_session = session_name.startswith(
                "Q"
            ) and not session_name.startswith("Pre-")
            current_q_num = None
            session_advancing = None
            driver_at_risk_idx = None

            current_session_indices = {}
            if is_active_session:
                try:
                    current_q_num = int(session_name[1:])
                    current_q_col = f"Q{current_q_num}"
                    if current_q_col in df.columns:
                        current_session_order = df.sort_values(
                            by=current_q_col,
                            ascending=True,
                            na_position="last",
                            kind="mergesort",
                        ).index
                        current_session_indices = {
                            car_num: rank
                            for rank, car_num in enumerate(current_session_order)
                        }
                    session_idx = current_q_num - 1
                    if 0 <= session_idx < len(ev.session_advancing_cars):
                        session_advancing = ev.session_advancing_cars[session_idx]
                        if 0 < session_advancing <= len(df):
                            driver_at_risk_idx = session_advancing - 1
                except (ValueError, IndexError):
                    pass

            knocked_out_set = getattr(ev, "knocked_out_drivers", set())
            session_finishers = getattr(ev, "session_finishers", set())
            drivers = []

            for pos, (car_num, row) in enumerate(df.iterrows()):
                # During an active session, show the current session time.
                # Otherwise, show the best time across all sessions (smallest positive value).
                best_time = None
                if is_active_session and current_q_num is not None:
                    # Show current session time during active sessions
                    current_q_col = f"Q{current_q_num}"
                    val = row.get(current_q_col)
                    if isinstance(val, (int, float)) and not isnan(val) and val > 0:
                        best_time = val
                else:
                    # Show overall best time between sessions
                    for col in q_cols:
                        val = row.get(col)
                        if isinstance(val, (int, float)) and not isnan(val) and val > 0:
                            if best_time is None or val < best_time:
                                best_time = val

                # Per-session individual lap times for the standings overlay.
                session_times: dict[str, str] = {}
                for col in q_cols:
                    val = row.get(col)
                    if isinstance(val, (int, float)) and not isnan(val) and val > 0:
                        session_times[col] = _fmt_time(val)
                    else:
                        session_times[col] = ""

                # Has this driver NOT yet set a lap in the CURRENT session?
                # (Only meaningful during active sessions; knocked-out drivers are excluded.)
                no_current_time = False
                if (
                    is_active_session
                    and current_q_num is not None
                    and car_num not in knocked_out_set
                ):
                    current_q_col = f"Q{current_q_num}"
                    cval = row.get(current_q_col)
                    no_current_time = (
                        cval is None
                        or not isinstance(cval, (int, float))
                        or isnan(cval)
                        or cval <= 0
                    )

                # Determine status.
                # Display positions follow the overall board; risk follows the active round.
                # _driver_status expects zero-based position and cutoff indices.
                status = self._driver_status(
                    car_num=car_num,
                    row=row,
                    pos=current_session_indices.get(car_num, pos),
                    is_active_session=is_active_session,
                    current_q_num=current_q_num,
                    session_advancing=session_advancing,
                    driver_at_risk_idx=driver_at_risk_idx,
                    knocked_out=knocked_out_set,
                )

                drivers.append(
                    {
                        "position": pos + 1,
                        "car_num": str(car_num),
                        "user_id": user_ids.get(str(car_num), ""),
                        "driver_name": str(row.get("Driver", "Unknown")),
                        "best_time": _fmt_time(best_time),
                        "status": status,
                        "session_times": session_times,
                        "no_current_time": no_current_time,
                        "finished": car_num in session_finishers,
                    }
                )

            return {
                "session_name": session_name,
                "time_remaining": time_remaining,
                "checkered_flag": checkered_flag,
                "sessions": q_cols,
                "drivers": drivers,
            }

        except Exception:
            return None

    @staticmethod
    def _driver_status(
        car_num,
        row,
        pos: int,
        is_active_session: bool,
        current_q_num: int | None,
        session_advancing: int | None,
        driver_at_risk_idx: int | None,
        knocked_out: set,
    ) -> str:
        """Return one of: 'safe', 'at_risk', 'elimination_zone', 'knocked_out'."""
        # Explicitly tracked knocked-out drivers always take priority.
        if car_num in knocked_out:
            return "knocked_out"

        if not is_active_session or session_advancing is None or current_q_num is None:
            return "safe"

        # Drivers who have advanced to this session but not yet set a lap time are
        # shown as 'safe' (not eliminated – they just haven't run yet).
        current_q_col = f"Q{current_q_num}"
        val = row.get(current_q_col)
        no_current_time = (
            val is None or not isinstance(val, (int, float)) or isnan(val) or val <= 0
        )
        if no_current_time:
            return "safe"

        # Classify by finishing position relative to the cutoff.
        if session_advancing <= 0:
            return "safe"
        if driver_at_risk_idx is None:
            return "safe"
        if pos > driver_at_risk_idx:
            return "elimination_zone"
        if pos == driver_at_risk_idx:
            return "at_risk"
        return "safe"

    # ---------------------------------------------------------------------- #
    # HTTP handler factory
    # ---------------------------------------------------------------------- #

    def _build_handler(self):
        """Return a BaseHTTPRequestHandler class closed over *self* (the event)."""
        event = self

        class OverlayHandler(BaseHTTPRequestHandler):

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/health":
                    self._handle_health()
                elif path == "/sse/rc":
                    self._handle_sse(event._rc_clients)
                elif path == "/sse/f1":
                    self._handle_sse(event._f1_clients)
                elif path in ("/", "/overlay", "/f1"):
                    self._serve_html(_OVERLAY_HTML)
                elif path == "/pacing":
                    self._serve_html(_PACING_HTML)
                elif path == "/sse/pacing":
                    qs = parse_qs(urlparse(self.path).query)
                    driver_key = (qs.get("id", [""])[0] or "").strip().lstrip("#")
                    self._handle_pacing_sse(driver_key)
                elif path.startswith("/static/fonts/"):
                    font_name = path[len("/static/fonts/") :]
                    self._serve_file(_FONTS_DIR / font_name, "font/truetype")
                else:
                    # All paths (including "/") serve the consolidated overlay.
                    self._serve_html(_OVERLAY_HTML)

            # ---------------------------------------------------------------- #
            # Health Check
            # ---------------------------------------------------------------- #

            def _handle_health(self):
                """Health check endpoint for nginx upstream monitoring.

                Returns 200 OK with JSON payload indicating:
                - status: always "ok" when server is running
                - active: true if F1 event is currently attached and serving live data
                - port: the port this server is listening on

                This allows nginx to:
                1. Detect when the live server is available (200 response)
                2. Route traffic to backup preview server when this returns 5xx/timeout
                3. Automatically switch back when this server comes back online
                """
                is_active = event.f1_event is not None
                payload = json.dumps(
                    {"status": "ok", "active": is_active, "port": event.port}
                )
                body = payload.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)

            # ---------------------------------------------------------------- #
            # SSE
            # ---------------------------------------------------------------- #

            def _handle_sse(self, client_list: list):
                """Hold the connection open and stream JSON data events."""
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()

                client_q: queue.Queue = queue.Queue()
                with event._clients_lock:
                    client_list.append(client_q)

                try:
                    while True:
                        try:
                            data = client_q.get(timeout=15)
                            self.wfile.write(f"data: {data}\n\n".encode())
                            self.wfile.flush()
                        except queue.Empty:
                            # Keepalive comment keeps the connection alive.
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                except Exception:
                    pass
                finally:
                    with event._clients_lock:
                        if client_q in client_list:
                            client_list.remove(client_q)

            def _handle_pacing_sse(self, driver_key: str):
                """Stream one driver's pacing instructions to their tab."""
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()

                client_q: queue.Queue = queue.Queue()
                entry = (driver_key, client_q)
                with event._clients_lock:
                    event._pacing_clients.append(entry)

                # Immediately tell the tab whether pacing is active for it.
                state = event._collect_pacing_states().get(driver_key)
                try:
                    self.wfile.write(
                        f"data: {json.dumps(state) if state else json.dumps({'active': False})}\n\n".encode()
                    )
                    self.wfile.flush()
                    while True:
                        try:
                            data = client_q.get(timeout=15)
                            self.wfile.write(f"data: {data}\n\n".encode())
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                except Exception:
                    pass
                finally:
                    with event._clients_lock:
                        if entry in event._pacing_clients:
                            event._pacing_clients.remove(entry)

            # ---------------------------------------------------------------- #
            # Static files
            # ---------------------------------------------------------------- #

            def _serve_html(self, file_path: Path):
                if not file_path.exists():
                    self.send_error(404, f"Overlay not found: {file_path.name}")
                    return
                content = file_path.read_text(encoding="utf-8")
                # Simple template substitution for width/height/port.
                content = (
                    content.replace("{{WIDTH}}", str(event.width))
                    .replace("{{HEIGHT}}", str(event.height))
                    .replace("{{PORT}}", str(event.port))
                )
                body = content.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _serve_file(self, file_path: Path, mime: str):
                if not file_path.exists():
                    self.send_error(404, f"Not found: {file_path.name}")
                    return
                data = file_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            # Suppress default access-log noise.
            def log_message(self, format, *args):  # noqa: N802
                pass

        return OverlayHandler


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _fmt_time(seconds) -> str:
    """Format a lap time given in seconds as MM:SS.mmm."""
    if (
        seconds is None
        or not isinstance(seconds, (int, float))
        or isnan(seconds)
        or seconds <= 0
    ):
        return ""
    mins = int(seconds // 60)
    secs = int(seconds % 60)
    millis = int((seconds % 1) * 1000)
    return f"{mins:02d}:{secs:02d}.{millis:03d}"
