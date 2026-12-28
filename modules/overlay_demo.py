"""Scripted F1 and Code 69 overlay demos.

The bot's overlay demo mode and the standalone pacing preview both use these
builders, so demo data does not live in the public broker.
"""

from modules.pacing_state import build_pacing_state

TRACK_KM = 5.0

DEMO_DRIVERS = [
    {
        "CarIdx": 1,
        "CarNumber": "27",
        "UserID": 111,
        "CarIsPaceCar": 0,
        "UserName": "Demo Driver 27",
    },
    {
        "CarIdx": 2,
        "CarNumber": "8",
        "UserID": 222,
        "CarIsPaceCar": 0,
        "UserName": "Demo Driver 8",
    },
    {
        "CarIdx": 3,
        "CarNumber": "4",
        "UserID": 333,
        "CarIsPaceCar": 0,
        "UserName": "Demo Driver 4",
    },
    {
        "CarIdx": 4,
        "CarNumber": "69",
        "UserID": 444,
        "CarIsPaceCar": 0,
        "UserName": "Demo Driver 69",
    },
]

DEMO_RUNNING_ORDER = [
    {"CarIdx": d["CarIdx"], "CarNumber": d["CarNumber"]} for d in DEMO_DRIVERS
]


class DemoSDK:
    """Minimal SDK stand-in for pacing-state construction and BaseEvent init."""

    def __init__(self):
        self._data = {
            "WeekendInfo": {"TrackLength": f"{TRACK_KM} km"},
            "DriverInfo": {"Drivers": DEMO_DRIVERS},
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


def demo_car(idx, number, position, *, oi=(), ob=(), wave=0):
    """One pacing-order entry."""
    return {
        "CarIdx": idx,
        "CarNumber": number,
        "ActualPosition": position,
        "WaveAround": wave,
        "SlowerClassCatchup": 0,
        "IncorrectOvertakes": list(oi),
        "IncorrectlyOvertakenBy": list(ob),
    }


class DemoManager:
    """Stands in for RestartOrderManager in scripted pacing snapshots."""

    def __init__(self, order):
        self.order = order
        self.wave_around_cars = [c for c in order if c["WaveAround"]]
        self.out_of_place_cars = [c for c in order if c["IncorrectOvertakes"]]
        self.displaced_cars = [c for c in order if c["IncorrectlyOvertakenBy"]]

    def leader(self):
        return self.order[0] if self.order else None


def build_pacing_demo_scenario():
    """Return pacing snapshots; ``None`` is an idle gap for the preview tool."""
    steps = [None]

    steps.append(
        build_pacing_state(
            "incoming", DemoSDK(), running_order=DEMO_RUNNING_ORDER
        )
    )
    steps.append(
        build_pacing_state(
            "incoming",
            DemoSDK(),
            running_order=DEMO_RUNNING_ORDER,
            race_lap_idxs={3, 4},
        )
    )

    order = DemoManager(
        [
            demo_car(1, "27", 0.9),
            demo_car(2, "8", 0.85),
            demo_car(3, "4", 0.8, oi=["8"]),
            demo_car(4, "69", 0.75, wave=1),
        ]
    )
    steps.append(
        build_pacing_state(
            "forming",
            DemoSDK(),
            order=order,
            running_order=DEMO_RUNNING_ORDER,
            leader_kph=74,
            speed_limit_kph=69,
        )
    )

    left = DemoManager([demo_car(1, "27", 1.9), demo_car(3, "4", 1.85, oi=["8"])])
    right = DemoManager([demo_car(2, "8", 2.0, ob=["4"])])
    field = DemoManager(
        [
            demo_car(1, "27", 1.9),
            demo_car(2, "8", 2.0),
            demo_car(3, "4", 1.85),
        ]
    )
    steps.append(
        build_pacing_state(
            "lanes",
            DemoSDK(),
            lane_orders=[left, right],
            lane_names=["Left", "Right"],
            field_order=field,
            running_order=DEMO_RUNNING_ORDER,
            leader_kph=66,
            speed_limit_kph=69,
            start_zone=2.9,
            zone_start=1.9,
        )
    )

    for leader_pos in (2.5, 2.75):
        left = DemoManager(
            [demo_car(1, "27", leader_pos), demo_car(3, "4", leader_pos - 0.05)]
        )
        right = DemoManager([demo_car(2, "8", leader_pos - 0.02)])
        steps.append(
            build_pacing_state(
                "restart",
                DemoSDK(),
                lane_orders=[left, right],
                lane_names=["Left", "Right"],
                field_order=field,
                leader_kph=68,
                speed_limit_kph=69,
                start_zone=2.9,
                zone_start=1.9,
            )
        )

    left = DemoManager(
        [demo_car(1, "27", 2.93), demo_car(3, "4", 2.90)]
    )
    right = DemoManager([demo_car(2, "8", 2.88)])
    steps.append(
        build_pacing_state(
            "restart",
            DemoSDK(),
            lane_orders=[left, right],
            lane_names=["Left", "Right"],
            field_order=field,
            leader_kph=70,
            speed_limit_kph=69,
            start_zone=2.9,
            zone_start=1.9,
        )
    )

    steps.append(
        build_pacing_state(
            "green",
            DemoSDK(),
            lane_orders=[left],
            lane_names=["Left", "Right"],
            field_order=field,
        )
    )
    return steps


def _f1_driver(position, car_number, times, *, status="safe", no_current_time=False, finished=False):
    driver = next(d for d in DEMO_DRIVERS if d["CarNumber"] == str(car_number))
    return {
        "position": position,
        "car_num": str(car_number),
        "user_id": str(driver["UserID"]),
        "driver_name": driver["UserName"],
        "best_time": min(times.values()) if times else "",
        "status": status,
        "session_times": dict(times),
        "no_current_time": no_current_time,
        "finished": finished,
    }


def build_f1_demo_states():
    """Return pre-session, live-Q1, and final-results F1 overlay states."""
    sessions = ["Q1", "Q2", "Q3"]
    pre_drivers = [
        _f1_driver(index + 1, d["CarNumber"], {}) for index, d in enumerate(DEMO_DRIVERS)
    ]
    live_drivers = [
        _f1_driver(1, "27", {"Q1": "01:23.456"}),
        _f1_driver(2, "8", {"Q1": "01:24.101"}),
        _f1_driver(3, "4", {"Q1": "01:24.550"}, status="at_risk"),
        _f1_driver(
            4,
            "69",
            {},
            status="elimination_zone",
            no_current_time=True,
        ),
    ]
    result_drivers = [
        _f1_driver(
            1,
            "27",
            {"Q1": "01:23.456", "Q2": "01:22.900", "Q3": "01:23.100"},
            finished=True,
        ),
        _f1_driver(
            2,
            "8",
            {"Q1": "01:24.101", "Q2": "01:23.400", "Q3": "01:23.800"},
            finished=True,
        ),
        _f1_driver(
            3,
            "4",
            {"Q1": "01:24.550", "Q2": "01:24.000", "Q3": "01:24.200"},
            finished=True,
        ),
        _f1_driver(
            4,
            "69",
            {"Q1": "01:25.000", "Q2": "01:24.500", "Q3": "01:24.900"},
            finished=True,
        ),
    ]
    return [
        {
            "session_name": "Pre-Q1",
            "time_remaining": "00:30",
            "checkered_flag": False,
            "sessions": sessions,
            "drivers": pre_drivers,
        },
        {
            "session_name": "Q1",
            "time_remaining": "04:32",
            "checkered_flag": False,
            "sessions": sessions,
            "drivers": live_drivers,
        },
        {
            "session_name": "Q1",
            "time_remaining": "--:--",
            "checkered_flag": True,
            "sessions": sessions,
            "drivers": result_drivers,
        },
    ]
