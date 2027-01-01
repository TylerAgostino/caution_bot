"""
Per-driver Code 69 pacing state for the driver-facing overlay.

Turns the live internals of a running code 69 event (the pacing order
manager(s), lane assignments, leader speed, restart-zone geometry) into a
small JSON-serialisable snapshot keyed by driver identifier, so the overlay
HTTP server can serve each driver their own instructions without touching
the event thread's mutable structures.

The snapshot is a flat dict::

    {"<car_number_or_user_id>": {<per-driver state>}, ..., "_tick": <int>}

Each driver appears twice when both keys are available: once under their
car number and once under their iRacing UserID, so a browser tab can use
either in its URL.
"""

from __future__ import annotations

PHASES = ("incoming", "forming", "lanes", "restart", "green")


def _track_km(sdk) -> float:
    try:
        return float(str(sdk["WeekendInfo"]["TrackLength"]).replace(" km", ""))
    except (KeyError, TypeError, ValueError):
        return 0.0


def _user_id_map(sdk) -> dict[int, str]:
    ids: dict[int, str] = {}
    try:
        for d in sdk["DriverInfo"]["Drivers"]:
            uid = str(d.get("UserID", "") or "")
            if uid and uid != "-1":
                ids[d["CarIdx"]] = uid
    except (KeyError, TypeError):
        pass
    return ids


def _fmt_cars(numbers) -> str:
    return ", ".join(f"#{n}" for n in numbers)


def build_pacing_state(
    phase: str,
    sdk,
    *,
    order=None,
    lane_orders=None,
    lane_names=None,
    running_order=None,
    field_order=None,
    race_lap_idxs=None,
    catch_field_idxs=None,
    leader_kph: float | None = None,
    speed_limit_kph: float | None = None,
    start_zone: float | None = None,
    zone_start: float | None = None,
    tick: int | None = None,
) -> dict:
    """Build the per-driver pacing snapshot.

    Parameters
    ----------
    phase:
        One of PHASES.  "incoming" means the code 69 has been announced but
        not started; cars are told to race one more lap.
    order:
        A single-file RestartOrderManager (pre-lane-formation phase).
    lane_orders / lane_names:
        Lane managers and names during the multi-lane formation stage.
    running_order:
        BaseEvent.get_current_running_order() list, used for the incoming
        race-one-more-lap popup. Cars not yet in the pacing order are otherwise
        omitted from the snapshot.
    field_order:
        Full-field order manager (pre-lane-split).  When given, each car's
        ``position`` is its overall field rank rather than its position
        within its own lane during multi-lane restarts.
    race_lap_idxs:
        CarIdx set of cars that crossed the line and are racing one more lap
        before the code 69 begins (end-of-lap safety margin).  During the
        "incoming" phase only these cars see the popup; the phase beginning
        itself shows nothing.
    catch_field_idxs:
        CarIdx set of cars that have just joined the pacing order. Only these
        drivers see the temporary "CATCH THE FIELD" popup.
    leader_kph:
        Smoothed current speed of the overall pacing leader.
    start_zone / zone_start:
        Restart-zone position (laps of pacing) and the leader's ActualPosition
        when lane formation began, used to derive meters remaining and
        progress along the bar.
    """
    user_ids = _user_id_map(sdk)
    km = _track_km(sdk)

    states: dict[str, dict] = {}

    def emit(car_idx, car_number, payload):
        entry = dict(payload, car_number=str(car_number))
        for key in (str(car_number).strip().lstrip("#"), user_ids.get(car_idx, "")):
            if key and key != "-1":
                states[key] = entry

    managers = lane_orders if lane_orders is not None else ([order] if order else [])
    non_empty = [m for m in managers if getattr(m, "order", None)]

    overall_leader = None
    if non_empty:
        overall_leader = managers[0].leader() or managers[0].order[0]
    overall_pos = overall_leader["ActualPosition"] if overall_leader else None

    # Overall field rank (1-based), independent of lane grouping.
    field_positions: dict[int, int] = {}
    if field_order is not None:
        for f_idx, f_car in enumerate(getattr(field_order, "order", field_order)):
            field_positions[f_car["CarIdx"]] = f_idx + 1

    joined_idxs: set[int] = set()
    sizes = []
    if field_positions:
        sizes.append(len(field_positions))
    if order is not None:
        sizes.append(len(order.order))
    if lane_orders:
        sizes.append(sum(len(m.order) for m in lane_orders))
    field_size = max(sizes) if sizes else None

    for li, mgr in enumerate(managers):
        if not mgr.order:
            continue
        lane_name = None
        if lane_orders is not None and lane_names and li < len(lane_names):
            lane_name = str(lane_names[li]).upper()
        wave_idxs = {c["CarIdx"] for c in getattr(mgr, "wave_around_cars", [])}

        for i, rec in enumerate(mgr.order):
            joined_idxs.add(rec["CarIdx"])
            is_overall_leader = (
                overall_leader is not None
                and li == 0
                and rec["CarIdx"] == overall_leader["CarIdx"]
            )
            car_ahead = mgr.order[i - 1] if i > 0 else None

            action = _action_for(
                phase,
                rec,
                i,
                li,
                lane_name,
                wave_idxs,
                overall_leader,
                overall_pos,
                car_ahead,
                is_overall_leader,
            )
            if rec["CarIdx"] in (catch_field_idxs or ()):
                action = {
                    "kind": "join",
                    "text": "CATCH THE FIELD",
                    "detail": "Follow the field and look for further instructions",
                }

            payload = {
                "active": True,
                "phase": phase,
                "position": field_positions.get(rec["CarIdx"], i + 1),
                "order_size": field_size,
                "pacing_leader": is_overall_leader,
                "lane": (
                    {"name": lane_name, "index": li, "count": len(managers)}
                    if lane_name
                    else None
                ),
                "follow": (
                    str(car_ahead["CarNumber"])
                    if car_ahead and action["kind"] not in ("wave_around",)
                    else None
                ),
                "action": action,
                "speed": None,
                "zone": None,
            }

            if is_overall_leader:
                payload["speed"] = _speed_block(leader_kph, speed_limit_kph)
                zone = _zone_block(
                    rec["ActualPosition"], start_zone, zone_start, km, phase
                )
                payload["zone"] = zone
                # Zone cue only takes the headline when the leader has no
                # pending pass/let-by/wave instruction; the zone block below
                # the speed row still shows the countdown.
                if zone is not None and action["kind"] in ("pace", "go"):
                    if zone["in_zone"] and phase == "restart":
                        action["kind"] = "go"
                        action["text"] = "GO WHEN READY"
                    elif phase in ("lanes", "restart"):
                        action["kind"] = "zone"
                        action["text"] = (
                            f"RESTART ZONE IN {int(zone['meters'])} M"
                            if zone["meters"] > 0
                            else "RESTART ZONE AHEAD"
                        )

            emit(rec["CarIdx"], rec["CarNumber"], payload)

    # Cars still racing that have not joined the pacing order.
    if running_order:
        for car in running_order:
            if car["CarIdx"] in joined_idxs:
                continue
            if phase == "incoming":
                # Only pop cars that actually crossed the line into the
                # safety-margin extra lap; the notification phase itself
                # shows nothing.
                if car["CarIdx"] not in (race_lap_idxs or ()):
                    continue
                action = {"kind": "race_lap", "text": "RACE 1 MORE LAP"}
                detail = "Code 69 begins next lap"
            else:
                continue
            emit(
                car["CarIdx"],
                car["CarNumber"],
                {
                    "active": True,
                    "phase": phase,
                    "position": None,
                    "order_size": field_size,
                    "pacing_leader": False,
                    "lane": None,
                    "follow": None,
                    "action": action,
                    "detail": detail,
                    "speed": None,
                    "zone": None,
                },
            )

    if tick is not None:
        states["_tick"] = int(tick)
    return states


def _action_for(
    phase,
    rec,
    i,
    li,
    lane_name,
    wave_idxs,
    overall_leader,
    overall_pos,
    car_ahead,
    is_overall_leader,
):
    if phase == "green":
        return {"kind": "green", "text": "GREEN FLAG"}

    if rec["CarIdx"] in wave_idxs and phase == "forming":
        return {
            "kind": "wave_around",
            "text": "OVERTAKE THE FIELD",
            "detail": "Rejoin at the back of the pack",
        }

    if rec["IncorrectOvertakes"]:
        return {
            "kind": "let_by",
            "text": f"LET {_fmt_cars(rec['IncorrectOvertakes'])} BY",
            "detail": "Return to your position",
        }

    if rec["IncorrectlyOvertakenBy"]:
        return {
            "kind": "pass",
            "text": f"PASS {_fmt_cars(rec['IncorrectlyOvertakenBy'])}",
            "detail": "Return to your position",
        }

    if li > 0 and i == 0 and overall_leader is not None and overall_pos is not None:
        if rec["ActualPosition"] > overall_pos:
            return {
                "kind": "dont_pass",
                "text": f"DO NOT PASS #{overall_leader['CarNumber']}",
            }

    if is_overall_leader:
        if phase == "restart":
            return {"kind": "go", "text": "YOU CONTROL THE FIELD"}
        return {"kind": "pace", "text": "PACE THE FIELD"}

    if i == 0:
        return {
            "kind": "hold",
            "text": f"LEAD YOUR LANE · {lane_name}" if lane_name else "LEAD YOUR LANE",
        }

    return {
        "kind": "follow",
        "text": f"FOLLOW #{car_ahead['CarNumber']}" if car_ahead else "HOLD POSITION",
    }


def _speed_block(leader_kph, speed_limit_kph):
    if leader_kph is None:
        return None
    limit = int(speed_limit_kph) if speed_limit_kph else None
    current = max(0, int(round(leader_kph)))
    return {
        "current_kph": current,
        "current_mph": int(round(current * 0.621371)),
        "limit_kph": limit,
        "limit_mph": int(round(limit * 0.621371)) if limit else None,
        "over": bool(limit and leader_kph > limit),
    }


def _zone_block(leader_pos, start_zone, zone_start, km, phase):
    if start_zone is None or phase not in ("lanes", "restart"):
        return None
    meters = max(0.0, (start_zone - leader_pos) * km * 1000)
    in_zone = leader_pos >= start_zone
    progress = 0.0
    if zone_start is not None and start_zone > zone_start:
        progress = min(1.0, max(0.0, (leader_pos - zone_start) / (start_zone - zone_start)))
    return {
        "meters": int(meters),
        "progress": round(progress, 3),
        "in_zone": in_zone,
    }
