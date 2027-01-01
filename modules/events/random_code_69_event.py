import threading
import time

from modules.events import RandomTimedEvent
from modules.pacing_state import build_pacing_state



def _active_popup_idxs(popups: dict[int, float], now: float) -> set[int]:
    """Return drivers whose temporary overlay popup is still within its deadline."""
    return {idx for idx, until in popups.items() if now < until}


class RestartOrderManager:
    def __init__(self, sdk, preset_order=None):
        """
        Initialize the RestartOrderManager.

        Args:
            sdk: The iRacing SDK instance.
            preset_order (list, optional): A preset order of cars. Defaults to None.
        """
        if preset_order is not None:
            self.order = preset_order
        else:
            self.order = []
        self.sdk = sdk
        self.class_separation = False
        self.one_meter = 1 / (
            float(str(self.sdk["WeekendInfo"]["TrackLength"]).replace(" km", "")) * 1000
        )
        self.wave_around_cars = []
        self.out_of_place_cars = []
        self.displaced_cars = []
        self.race_classes = self.sdk["CarIdxClass"]
        self.class_lap_times = {}

        def get_fastest_lap_for_class(cc):
            classes = self.sdk["CarIdxClass"]
            best_laps = self.sdk["CarIdxBestLapTime"]
            last_laps = self.sdk["CarIdxLastLapTime"]
            best_lap = None
            for i, c in enumerate(classes):
                if c == cc:
                    cars_best = best_laps[i] if best_laps[i] > 0 else last_laps[i]
                    if (best_lap is None or cars_best < best_lap) and cars_best > 0:
                        best_lap = cars_best

            if best_lap is None:
                return 999999
            return best_lap

        for car_class in self.race_classes:
            if car_class not in self.class_lap_times:
                self.class_lap_times[car_class] = get_fastest_lap_for_class(car_class)

        # {'1': 'Faestest_class', '2': 'Second_fastest_class', '3': 'Third_fastest_class'}

        self.class_speed_rank = {
            class_: str(i + 1)
            for i, class_ in enumerate(
                sorted(
                    {k: v for k, v in self.class_lap_times.items() if v is not None},
                    key=lambda x: self.class_lap_times[x],
                )
            )
        }
        print(self.class_lap_times)

    def add_car_to_order(
        self, carIdx, wave_around=0, slower_class_catchup=0, began_pacing_distance=None
    ):
        """
        Add a car to the restart order.

        Args:
            carIdx (int): The index of the car to add.
            wave_around (int, optional): Whether this car gets a wave around. Defaults to 0.
            slower_class_catchup (int, optional): Whether this car gets a waved around to not be split from the rest of their class. Defaults to 0.
            began_pacing_distance (float, optional): Override for the car's LapDistPct at the moment it joins the
                pacing order.  When omitted the value is read live from the SDK.  Pass an explicit value when the
                caller has already corrected for an iRacing telemetry quirk where LapCompleted increments before
                LapDistPct resets to 0 after a car crosses the start/finish line.
        """
        if began_pacing_distance is None:
            began_pacing_distance = self.sdk["CarIdxLapDistPct"][carIdx]
        if carIdx not in [car["CarIdx"] for car in self.order]:
            driver = [
                d for d in self.sdk["DriverInfo"]["Drivers"] if d["CarIdx"] == carIdx
            ][0]
            car_number = driver["CarNumber"]
            car_restart_record = {
                "CarIdx": carIdx,
                "CarNumber": car_number,
                "CarClassOrder": self.class_speed_rank[self.sdk["CarIdxClass"][carIdx]],
                "BeganPacingLap": self.sdk["CarIdxLapCompleted"][carIdx],
                "BeganPacingTick": int(self.sdk["SessionTick"]),
                "BeganPacingDistance": began_pacing_distance,
                "WaveAround": wave_around,
                "SlowerClassCatchup": slower_class_catchup,
                "ExpectedPosition": 0,
                "ActualPosition": 0,
                "LatePit": 0,
                "IncorrectOvertakes": [],
                "IncorrectlyOvertakenBy": [],
                "WavesRemain": False,
            }
        else:
            car_restart_record = [car for car in self.order if car["CarIdx"] == carIdx][
                0
            ]
            self.order.remove(car_restart_record)
            car_restart_record["BeganPacingTick"] = int(self.sdk["SessionTick"])
            car_restart_record["LatePit"] = (
                1  # if car_restart_record['ActualPosition'] >= 0.25 else 0
            )

        self.order.append(car_restart_record)
        self.update_order()

    def update_order(self):
        """
        Sort the order of cars based on current rules and parameters.

        Returns:
            list: A list of car numbers in the correct order.
        """
        # check if we've separated classes
        if self.class_separation:
            self.order = sorted(
                self.order,
                key=lambda x: (
                    x["LatePit"],
                    x["CarClassOrder"],
                    x["WaveAround"] + x["SlowerClassCatchup"],
                    x["BeganPacingTick"],
                    -x["BeganPacingDistance"],
                ),
            )
        else:
            self.order = sorted(
                self.order,
                key=lambda x: (
                    x["LatePit"],
                    x["WaveAround"] + x["SlowerClassCatchup"],
                    x["BeganPacingTick"],
                    -x["BeganPacingDistance"],
                ),
            )
        self.update_car_positions()
        return [car["CarNumber"] for car in self.order]

    def update_car_positions(self):
        """
        Update the actual and expected positions of cars in the order.

        This method checks for cars that are out of position, have been overtaken incorrectly,
        or need to perform wave arounds.
        """
        # First update all the actual positions
        # self.sdk.freeze_var_buffer_latest()
        for i, car in enumerate(self.order):
            self.order[i]["ActualPosition"] = (
                self.sdk["CarIdxLapCompleted"][car["CarIdx"]]
                + self.sdk["CarIdxLapDistPct"][car["CarIdx"]]
                - car["BeganPacingLap"]
            )
        # self.sdk.unfreeze_var_buffer_latest()
        # Then update the expected positions to be right behind the car in front of them
        for i, car in enumerate(self.order):
            self.order[i]["IncorrectOvertakes"] = []
            self.order[i]["IncorrectlyOvertakenBy"] = []
            for car_ahead in self.order[:i]:
                wave_adjusted_car_ahead_position = (
                    car_ahead["ActualPosition"]
                    - car_ahead["WaveAround"]
                    - car_ahead["SlowerClassCatchup"]
                    + car["WaveAround"]
                    + car["SlowerClassCatchup"]
                )
                if (
                    car["ActualPosition"] > wave_adjusted_car_ahead_position
                    and not self.sdk["CarIdxOnPitRoad"][car_ahead["CarIdx"]]
                    and not self.sdk["CarIdxOnPitRoad"][car["CarIdx"]]
                    and not self.sdk["CarIdxLapDistPct"][car_ahead["CarIdx"]] == -1
                    and not self.sdk["CarIdxLapDistPct"][car["CarIdx"]] == -1
                ):
                    self.order[i]["IncorrectOvertakes"].append(car_ahead["CarNumber"])
            for car_behind in self.order[i + 1 :]:
                wave_adjusted_car_behind_position = (
                    car_behind["ActualPosition"]
                    - car_behind["WaveAround"]
                    - car_behind["SlowerClassCatchup"]
                    + car["WaveAround"]
                    + car["SlowerClassCatchup"]
                )
                if (
                    car["ActualPosition"] < wave_adjusted_car_behind_position
                    and not self.sdk["CarIdxOnPitRoad"][car_behind["CarIdx"]]
                    and not self.sdk["CarIdxOnPitRoad"][car["CarIdx"]]
                    and not self.sdk["CarIdxLapDistPct"][car_behind["CarIdx"]] == -1
                    and not self.sdk["CarIdxLapDistPct"][car["CarIdx"]] == -1
                ):
                    self.order[i]["IncorrectlyOvertakenBy"].append(
                        car_behind["CarNumber"]
                    )

            self.order[i]["WavesRemain"] = (
                car["ActualPosition"] - (car["WaveAround"] + car["SlowerClassCatchup"])
                < self.leader()["ActualPosition"] - 1
            ) and car["ActualPosition"] > 0

        if self.order:
            self.out_of_place_cars = []
            self.displaced_cars = []
            self.wave_around_cars = []
            for i, car in enumerate(self.order):
                # skip the leader
                if i == 0:
                    continue
                if car["WavesRemain"]:
                    self.wave_around_cars.append(car)
                if car["IncorrectOvertakes"]:
                    self.out_of_place_cars.append(car)
                if car["IncorrectlyOvertakenBy"]:
                    self.displaced_cars.append(car)

    def leader(self):
        """
        Get the current leader car.

        Returns:
            dict: The car data for the current leader, or None if no leader is found.
        """
        return next(
            (
                car
                for car in self.order
                if self.sdk["CarIdxLapDistPct"][car["CarIdx"]] != -1
                and (
                    not [
                        c
                        for c in self.order
                        if not self.sdk["CarIdxOnPitRoad"][c["CarIdx"]]
                    ]
                    or not self.sdk["CarIdxOnPitRoad"][car["CarIdx"]]
                )
            ),
            None,
        )


class RandomTimedCode69Event(RandomTimedEvent):
    """
    A class to represent a random Code 69 event in the iRacing simulator.

    This event slows down the field to a specific speed (default 69 kph) and coordinates
    an organized restart with options for wave arounds, class separation, and lane formation.

    Attributes:
        wave_arounds (bool): Flag to indicate if wave arounds are allowed.
        notify_on_skipped_caution (bool): Flag to indicate if notifications should be sent when a caution is skipped.
        restart_ready (Event): Threading event to signal when restart is ready.
        max_speed_km (int): Maximum speed in kilometers per hour for pacing.
        extra_lanes (bool): Flag to indicate if multiple restart lanes should be used.
        class_separation (bool): Flag indicating if classes are currently separated.
        can_separate_classes (bool): Flag indicating if class separation is permitted.
        can_separate_lanes (bool): Flag indicating if lane separation is permitted.
        reminder_frequency (int): How often to send reminder messages in chat.
        restart_speed_pct (int): Speed percentage threshold for restart.
        lane_names (list): Names of restart lanes (e.g. 'Left', 'Right').
        max_laps_behind_leader (int): Maximum laps a car can be behind the leader.
    """

    def __init__(
        self,
        wave_arounds=False,
        notify_on_skipped_caution=False,
        max_speed_km=69,
        restart_speed_pct=125,
        lane_names=None,
        reminder_frequency=8,
        auto_restart_get_ready_position=1.85,
        wet_speed_km=69,
        auto_restart_form_lanes_position=1.5,
        extra_lanes=True,
        auto_class_separate_position=1.0,
        quickie_auto_restart_get_ready_position=0.85,
        quickie_auto_restart_form_lanes_position=0.5,
        quickie_auto_class_separate_position=-1,
        quickie_invert_lanes=False,
        end_of_lap_safety_margin=0.1,
        *args,
        **kwargs,
    ):
        """
        Initializes the RandomTimedCode69Event class.

        Args:
            wave_arounds (bool, optional): Flag to indicate if wave arounds are allowed. Defaults to False.
            notify_on_skipped_caution (bool, optional): Flag to indicate if notifications should be sent when a caution is skipped. Defaults to False.
            max_speed_km (int, optional): Maximum speed in kilometers per hour for pacing. Defaults to 69.
            restart_speed_pct (int, optional): Speed percentage threshold for restart. Defaults to 125.
            lane_names (list, optional): Names of restart lanes. Defaults to None.
            reminder_frequency (int, optional): How often to send reminder messages in chat. Defaults to 8.
            auto_restart_get_ready_position (float, optional): Laps of pacing before restarting. Defaults to 1.85.
            auto_restart_form_lanes_position (float, optional): Laps of pacing before forming lanes. Defaults to 1.5.
            extra_lanes (bool, optional): Flag to indicate if multiple restart lanes should be used. Defaults to True.
            auto_class_separate_position (float, optional): Laps of pacing before separating classes. Defaults to 1.0.
            quickie_auto_restart_get_ready_position (float, optional): Quickie laps before restarting. Defaults to 0.85.
            quickie_auto_restart_form_lanes_position (float, optional): Quickie laps before forming lanes. Defaults to 0.5.
            quickie_auto_class_separate_position (float, optional): Quickie laps before separating classes. Defaults to -1.
            quickie_invert_lanes (bool, optional): Whether to invert lanes in quickie events. Defaults to False.
            end_of_lap_safety_margin (float, optional): Safety margin at end of lap. Defaults to 0.1.
        """
        self.wave_arounds = wave_arounds
        self.wave_arounds_active = wave_arounds
        self.notify_on_skipped_caution = notify_on_skipped_caution
        self.restart_ready = threading.Event()
        self.max_speed_km = max_speed_km
        self.wet_speed_km = wet_speed_km
        self.extra_lanes = extra_lanes
        self.class_separation = False
        self.can_separate_classes = True
        self.can_separate_lanes = True
        self.reminder_frequency = reminder_frequency
        self.restart_speed_pct = restart_speed_pct
        # self.restart_speed = self.max_speed_km * (int(restart_speed_pct) / 100)
        self.auto_class_separate_position = auto_class_separate_position
        self.auto_restart_get_ready_position = auto_restart_get_ready_position
        self.auto_restart_form_lanes_position = auto_restart_form_lanes_position
        self.lane_names = lane_names
        self.quickie_auto_restart_get_ready_position = (
            quickie_auto_restart_get_ready_position
        )
        self.quickie_auto_restart_form_lanes_position = (
            quickie_auto_restart_form_lanes_position
        )
        self.quickie_auto_class_separate_position = quickie_auto_class_separate_position
        self.quickie_invert_lanes = quickie_invert_lanes
        self.end_of_lap_safety_margin = end_of_lap_safety_margin
        self.final_restart_order: list[list[str]] = []
        super().__init__(*args, **kwargs)
        self.max_laps_behind_leader = 99999
        self.pacing_speed_km = lambda: (
            self.wet_speed_km if self.sdk["WeatherDeclaredWet"] else self.max_speed_km
        )
        # Per-driver overlay snapshot, replaced atomically on every loop tick.
        # Read by OverlayConsumerEvent from its own thread.
        self.pacing_state: dict | None = None
        self._pacing_speed_sample = {"car_idx": -1, "t": 0.0, "pct": 0.0, "kph": 0.0}
        self._pacing_zone_start: float | None = None

    def run(self, *args, **kwargs):
        """Run the event, guaranteeing the overlay sees it go inactive."""
        try:
            super().run(*args, **kwargs)
        finally:
            self.pacing_state = None

    def _publish_pacing_state(self, phase, **kwargs):
        """Snapshot per-driver pacing instructions for the overlay server."""
        try:
            self.pacing_state = build_pacing_state(
                phase,
                self.sdk,
                tick=int(self.sdk["SessionTick"]),
                **kwargs,
            )
        except Exception as exc:  # overlay state must never kill the event
            self.logger.debug(f"Error publishing pacing state: {exc}")

    def _pacing_leader_kph(self, car_idx):
        """Smoothed leader speed read for the overlay, one publish tick apart."""
        sdk = self.sdk
        pct = sdk["CarIdxLapDistPct"][car_idx]
        t = sdk["SessionTime"]
        sample = self._pacing_speed_sample
        if pct is None or pct < 0 or t is None:
            return sample["kph"]
        if sample["car_idx"] != car_idx:
            sample = {"car_idx": car_idx, "t": t, "pct": pct, "kph": 0.0}
            self._pacing_speed_sample = sample
            return 0.0
        dt = t - sample["t"]
        if dt <= 0:
            return sample["kph"]
        km_per_lap = 0.0
        try:
            km_per_lap = float(str(sdk["WeekendInfo"]["TrackLength"]).replace(" km", ""))
        except (KeyError, TypeError, ValueError):
            pass
        distance_in_lap = (1 + pct - sample["pct"]) % 1
        instantaneous = distance_in_lap / dt * km_per_lap * 3600
        if instantaneous > 500:  # telemetry jump / reset: keep the previous reading
            instantaneous = sample["kph"]
        sample["kph"] += 0.3 * (instantaneous - sample["kph"])
        sample["t"] = t
        sample["pct"] = pct
        return sample["kph"]

    def send_reminders(self, order_generator):
        """
        Send reminder messages to cars that are out of position.

        Args:
            order_generator (RestartOrderManager): The restart order manager instance.
        """
        self.logger.debug(order_generator.order)
        # Instructions to cars that are out of place
        for car in order_generator.wave_around_cars:
            if self.wave_arounds_active:
                self._chat(
                    f"/{car['CarNumber']} Safely overtake the leader and join at the back of the pack."
                )
        for car in order_generator.out_of_place_cars:
            self._chat(
                f"/{car['CarNumber']} Let the {', '.join(car['IncorrectOvertakes'])} car{'s' if len(car['IncorrectOvertakes']) > 1 else ''} by."
            )
        for car in order_generator.displaced_cars:
            self._chat(
                f"/{car['CarNumber']} Pass the {', '.join(car['IncorrectlyOvertakenBy'])} car{'s' if len(car['IncorrectlyOvertakenBy']) > 1 else ''}."
            )

    def event_sequence(self):
        """
        Executes the event sequence for a random Code 69.
        """
        if self.is_caution_active() or self.busy_event.is_set():
            if self.notify_on_skipped_caution:
                self._chat(
                    "Additional caution skipped due to active caution.",
                    race_control=True,
                )
            return

        self.busy_event.set()
        self.restart_ready.clear()
        # self._chat(self.reason, race_control=True)
        self.audio_queue.put("quickiesoon" if self.quickie else "code69beginsoon")

        last_step = self.get_current_running_order()
        send_message_indicator = self.intermittent_boolean_generator(
            self.reminder_frequency
        )

        # wait for someone to start the next lap
        lead_lap = max([car["LapCompleted"] for car in last_step])
        max_total_completed = max([car["total_completed"] for car in last_step])
        if max_total_completed - lead_lap >= 1 - self.end_of_lap_safety_margin:
            self.logger.warning(
                "Safety margin triggered, extending notification phase by 1 lap"
            )
            lead_lap += 1
        this_step = last_step
        last_incoming_publish = 0.0
        # carIdx -> monotonic deadline for the "one more lap" overlay popup.
        # Pop up only around the line crossing (the same event that triggers
        # the chat message), not for the whole notification phase.
        race_lap_popups: dict[int, float] = {}
        msg = f"{'Quickie' if self.quickie else 'Code'} 69 will begin at the end of lap {lead_lap + 1}"
        self._chat(msg, race_control=True)
        broadcast_msg = {
            "title": "Race Control",
            "text": f"Code 69 Beginning at the end of lap {lead_lap + 1}",
        }
        self.broadcast_text_queue.put(broadcast_msg)
        while not any([car["LapCompleted"] > lead_lap for car in this_step]):
            self.sdk.unfreeze_var_buffer_latest()
            self.sdk.freeze_var_buffer_latest()
            last_step = this_step
            this_step = self.get_current_running_order()
            now = time.monotonic()
            if now - last_incoming_publish > 0.5:
                last_incoming_publish = now
                self._publish_pacing_state(
                    "incoming",
                    running_order=this_step,
                    race_lap_idxs=_active_popup_idxs(race_lap_popups, now),
                )
            if any([car["LapCompleted"] > lead_lap for car in this_step]):
                break
            for car in this_step:
                if (
                    self.car_has_completed_lap(car, last_step, this_step)
                    and not self.sdk["CarIdxOnPitRoad"][car["CarIdx"]]
                ) or (
                    self.car_has_left_pits(car, last_step, this_step)
                    and self.sdk["CarIdxLapDistPct"][car["CarIdx"]] < 0.5
                ):
                    self._chat(
                        f"/{car['CarNumber']} YOU ARE STILL RACING FOR AN ADDITIONAL LAP"
                    )
                    race_lap_popups[car["CarIdx"]] = time.monotonic() + 10.0
            if send_message_indicator.__next__():
                self._chat(msg, race_control=True)

        self._chat("Double Yellow Flags in Sector 1", race_control=True)
        self.audio_queue.put("code69begin")
        if self.quickie:
            self._chat("The sequence will be shortened")
            self.audio_queue.put("quickiebegin")

        speed_km_per_hour = 0
        leader_speed_generator = None
        restart_order_generator = RestartOrderManager(self.sdk)
        leader = -1
        # Maps carIdx -> LapCompleted for cars that have crossed the S/F line but
        # are being held out of the pacing order due to an active slowdown (furled)
        # flag.  Without this, a car that crosses immediately after the leader (while
        # the leader's slowdown is still active) would see the leader absent from the
        # pacing order and incorrectly receive a catch-up or wave-around designation.
        pending_slowdown_cars: dict[int, int] = {}
        # carIdx -> monotonic deadline for the driver's temporary catch-field popup.
        catch_field_popups: dict[int, float] = {}

        while not self.restart_ready.is_set():
            this_step = self.get_current_running_order()
            # Get the class leaders
            leaders = {}
            classes = set(self.get_car_class(carIdx=car["CarIdx"]) for car in this_step)
            for class_ in classes:
                cars_in_class_on_track = [
                    car
                    for car in this_step
                    if self.get_car_class(carIdx=car["CarIdx"]) == class_
                    and not car["InPits"]
                ]
                cars_in_class_in_pits = [
                    car
                    for car in this_step
                    if self.get_car_class(carIdx=car["CarIdx"]) == class_
                    and car["InPits"]
                ]
                if cars_in_class_on_track:
                    leader_on_track = cars_in_class_on_track[0]
                    leader_in_pits = (
                        cars_in_class_in_pits[0] if cars_in_class_in_pits else None
                    )
                    if (
                        leader_in_pits
                        and leader_in_pits["LapCompleted"]
                        > leader_on_track["LapCompleted"]
                    ):
                        leader_for_class = leader_in_pits
                    else:
                        leader_for_class = leader_on_track
                    leaders[class_] = leader_for_class

            # When two cars cross the S/F line on the same tick their
            # current LapDistPct has already reset to ~0, making their
            # total_completed values effectively tied.  Break that tie by
            # the car's LapDistPct from the current step so
            # the car that was physically further around the track gets
            # added to the restart order first.
            def _sort_key(car):
                return (car["total_completed"], car["LapDistPct"])

            this_step = sorted(this_step, key=_sort_key, reverse=True)

            for car in this_step:
                existing_restart_record = [
                    c
                    for c in restart_order_generator.order
                    if c["CarIdx"] == car["CarIdx"]
                ]
                car_flags = self.sdk["CarIdxSessionFlags"][car["CarIdx"]]
                if (
                    existing_restart_record
                    and self.car_has_entered_pits(car, last_step, this_step)
                    and existing_restart_record[0]["ActualPosition"] < 0.5
                ):
                    # welcome to Bathurst
                    self.logger.debug(
                        f"Car {car['CarNumber']} has entered pits immediately after S/F, removing from order"
                    )
                    restart_order_generator.order = [
                        c
                        for c in restart_order_generator.order
                        if c["CarIdx"] != car["CarIdx"]
                    ]

                if (
                    car["LapCompleted"] > lead_lap
                    or len(restart_order_generator.order) > 0
                ) and (
                    (
                        car["CarIdx"]
                        not in [c["CarIdx"] for c in restart_order_generator.order]
                        and self.car_has_completed_lap(car, last_step, this_step)
                        and not self.sdk["CarIdxOnPitRoad"][car["CarIdx"]]
                    )
                    or (
                        self.car_has_left_pits(car, last_step, this_step)
                        and [x for x in this_step if x["CarIdx"] == car["CarIdx"]][0][
                            "LapDistPct"
                        ]
                        < 0.5
                    )
                    or (
                        car["CarIdx"]
                        in [c["CarIdx"] for c in restart_order_generator.order]
                        and (
                            self.car_has_entered_pits(car, last_step, this_step)
                            or car_flags & self.Flags.black
                        )
                    )
                ):
                    try:
                        last_step_record = [
                            c for c in last_step if c["CarIdx"] == car["CarIdx"]
                        ][0]
                        if (
                            car["LapCompleted"] == last_step_record["LapCompleted"] + 1
                            and car["LapDistPct"] >= last_step_record["LapDistPct"]
                        ):
                            # iRacing sometimes increments LapCompleted before resetting LapDistPct
                            # to 0 in the same telemetry tick.  Without this correction the car's
                            # BeganPacingDistance would be recorded as ~1.0 (end of the previous
                            # lap) rather than ~0.0 (start of the new lap), causing it to sort
                            # incorrectly ahead of cars that genuinely had a higher track position
                            # when the caution was thrown.
                            car["LapDistPct"] = 0
                        # if the car has a slowdown, delay adding them to the order until they are clear
                        if car_flags & self.Flags.furled:
                            # overwrite the this_step record with the last step record to prevent re-adding them
                            self.logger.debug(
                                f"Car {car['CarNumber']} has a furled flag, delaying adding to order until clear"
                            )
                            pending_slowdown_cars[car["CarIdx"]] = car["LapCompleted"]
                            this_step = [
                                last_step_record if c["CarIdx"] == car["CarIdx"] else c
                                for c in this_step
                            ]
                            continue
                        if (
                            car["CarIdx"]
                            in [c["CarIdx"] for c in restart_order_generator.order]
                            and car_flags & self.Flags.black
                        ):
                            self.logger.debug(
                                f"Car {car['CarNumber']} has a black flag, converting to EOL"
                            )
                            self._chat(f"!clear {car['CarNumber']} Converted to EOL")

                    except IndexError:
                        pass

                    car_class = self.get_car_class(carIdx=car["CarIdx"])
                    class_leader = leaders[car_class]

                    distance_completed = car["total_completed"]
                    class_leader_distance_completed = class_leader["total_completed"]
                    class_leader_in_pits = class_leader["InPits"]

                    gets_catch_up = (
                        1
                        if class_leader["CarIdx"]
                        not in [c["CarIdx"] for c in restart_order_generator.order]
                        # If the class leader has crossed but is pending due to a
                        # slowdown, do NOT award a catch-up.  The car behind crossed
                        # after the leader and should become the new pacing leader.
                        and class_leader["CarIdx"] not in pending_slowdown_cars
                        and class_leader["CarIdx"] != car["CarIdx"]
                        and not class_leader_in_pits
                        else 0
                    )
                    gets_wave_around = 0
                    same_class_pacing = [
                        c
                        for c in restart_order_generator.order
                        if self.get_car_class(carIdx=c["CarIdx"]) == car_class
                    ]
                    if len(same_class_pacing) > 0:
                        pacing_leader = same_class_pacing[0]
                        pacing_leader_laps_complete = pacing_leader["BeganPacingLap"]
                        gets_wave_around = (
                            1
                            if pacing_leader_laps_complete > car["LapCompleted"]
                            else 0
                        )
                    elif pending_slowdown_cars:
                        # The pacing order is empty but the class leader has already
                        # crossed under a slowdown.  A car on a lower lap than the
                        # pending leader should still receive a wave-around.
                        pending_leader_laps_in_class = max(
                            (
                                lap
                                for idx, lap in pending_slowdown_cars.items()
                                if self.get_car_class(carIdx=idx) == car_class
                            ),
                            default=None,
                        )
                        if (
                            pending_leader_laps_in_class is not None
                            and pending_leader_laps_in_class > car["LapCompleted"]
                        ):
                            gets_wave_around = 1

                    gets_wave_around = (
                        gets_wave_around
                        if self.wave_arounds and not self.quickie
                        else 0
                    )
                    if gets_wave_around:
                        self.logger.debug(f"Laps Completed: {distance_completed}")
                        self.logger.debug(
                            f"Class Leader Laps Completed: {class_leader_distance_completed}"
                        )

                        self.logger.debug(
                            f"Class Leader in pits: {class_leader_in_pits}"
                        )

                    is_new_to_pacing_order = car["CarIdx"] not in [
                        c["CarIdx"] for c in restart_order_generator.order
                    ]
                    restart_order_generator.add_car_to_order(
                        car["CarIdx"],
                        wave_around=gets_wave_around,
                        slower_class_catchup=gets_catch_up,
                        # Pass the (potentially corrected) LapDistPct so that
                        # add_car_to_order doesn't re-read the raw SDK value,
                        # which may still reflect the pre-reset position.
                        began_pacing_distance=car["LapDistPct"],
                    )
                    # Car has been accepted into the pacing order; it is no
                    # longer pending regardless of any prior slowdown.
                    pending_slowdown_cars.pop(car["CarIdx"], None)
                    if (
                        len(restart_order_generator.order) > 1
                        and not self.sdk["CarIdxOnPitRoad"][car["CarIdx"]]
                    ):
                        if is_new_to_pacing_order:
                            catch_field_popups[car["CarIdx"]] = time.monotonic() + 10.0
                        self._chat(
                            f"/{car['CarNumber']} Catch the field and look for further instructions"
                        )
                    else:
                        self._chat(
                            f"/{car['CarNumber']} Slow down and look for further instructions"
                        )
                    self.logger.debug(
                        f"Adding car {car['CarNumber']} to order (completed lap)"
                    )
                    self.logger.debug(
                        f"Wave Around: {gets_wave_around}, Catch Up: {gets_catch_up}"
                    )
                    self.logger.debug(f"Correct order: {restart_order_generator.order}")
                    if gets_wave_around or gets_catch_up:
                        self.logger.info(
                            f"{car['CarNumber']} gets wave around: {gets_wave_around}, catch up: {gets_catch_up}"
                        )
                    continue
            self.sdk.unfreeze_var_buffer_latest()
            self.sdk.freeze_var_buffer_latest()
            last_step = this_step
            if not restart_order_generator.leader():
                continue

            correct_order = restart_order_generator.update_order()

            # Send reminders
            if send_message_indicator.__next__():
                # Check the leader's speed
                if len(correct_order) > 0 and (
                    leader_speed_generator is None
                    or leader["CarNumber"]
                    != restart_order_generator.leader()["CarNumber"]
                    or leader["CarNumber"]
                    not in [car["CarNumber"] for car in restart_order_generator.order]
                ):
                    # New leader, we need a new speed generator
                    leader = restart_order_generator.leader()
                    leader_speed_generator = self.monitor_speed(leader["CarIdx"])
                if leader_speed_generator is not None:
                    speed_km_per_hour = leader_speed_generator.__next__()

                self.send_reminders(restart_order_generator)

                if speed_km_per_hour > self.pacing_speed_km():
                    self._chat(
                        f"/{leader['CarNumber']} Slow down to {self.pacing_speed_km()} kph / {int(self.pacing_speed_km() * 0.621371)} mph."
                    )
            state_leader = restart_order_generator.leader()
            self._publish_pacing_state(
                "forming",
                order=restart_order_generator,
                running_order=this_step,
                leader_kph=(
                    self._pacing_leader_kph(state_leader["CarIdx"])
                    if state_leader
                    else None
                ),
                speed_limit_kph=self.pacing_speed_km(),
                catch_field_idxs=_active_popup_idxs(
                    catch_field_popups, time.monotonic()
                ),
            )
            self.sleep(0.1)

            if (
                self.class_separation
                or (
                    0
                    < (
                        self.quickie_auto_class_separate_position
                        if self.quickie
                        else self.auto_class_separate_position
                    )
                    <= restart_order_generator.leader()["ActualPosition"]
                    and len(restart_order_generator.order) > 1
                    and self.can_separate_classes
                )
            ) and len(
                [
                    i
                    for i, v in restart_order_generator.class_lap_times.items()
                    if v is not None
                ]
            ) > 1:
                if self.can_separate_classes:
                    self._chat(f"Performing class separation.", race_control=True)
                restart_order_generator.class_separation = True
                self.can_separate_classes = False
                self.logger.debug(restart_order_generator.order)

            if (
                0
                < (
                    self.quickie_auto_restart_form_lanes_position
                    if self.quickie
                    else self.auto_restart_form_lanes_position
                )
                <= restart_order_generator.leader()["ActualPosition"]
                and restart_order_generator.order
            ):
                self.restart_ready.set()
            elif (
                0
                < (
                    self.quickie_auto_restart_get_ready_position
                    if self.quickie
                    else self.auto_restart_get_ready_position
                )
                <= restart_order_generator.leader()["ActualPosition"]
                and restart_order_generator.order
            ):
                self.extra_lanes = False
                self.restart_ready.set()

        ln = self.lane_names
        if ln is not None:
            if isinstance(ln, str):
                lane_names = ln.split(",")
            else:
                lane_names = ln
        else:
            lane_names = ["LEFT", "RIGHT"]

        lane_names = (
            lane_names[::-1]
            if self.quickie and self.quickie_invert_lanes
            else lane_names
        )
        this_step = self.get_current_running_order()

        broadcast_msg = {
            "title": "Race Control",
            "text": "Code 69 Ending Soon",
        }
        self.broadcast_text_queue.put(broadcast_msg)

        if self.extra_lanes:
            number_of_lanes = len(lane_names)
            self.restart_ready.clear()
            self.audio_queue.put("lanes")
            self._chat(f"Forming {number_of_lanes} restart lanes.", race_control=True)
            lanes_raw = [[] for _ in range(number_of_lanes)]
            lane_order_generators = []
            i = 0
            for car in restart_order_generator.order:
                lanes_raw[i % number_of_lanes].append(car)
                self._chat(
                    f"/{car['CarNumber']} Line up {number_of_lanes} wide in the {str(lane_names[i % number_of_lanes]).upper()} lane."
                )
                try:
                    if car["CarIdx"] == self.sdk["PlayerCarIdx"]:
                        self.logger.warning(
                            f"{str(lane_names[i % number_of_lanes]).upper()} lane for player car"
                        )
                except:
                    pass
                i += 1
            for lane_cars in lanes_raw:
                lane_order_generator = RestartOrderManager(
                    self.sdk, preset_order=lane_cars
                )
                # Fresh managers default to class_separation=False; without
                # inheriting the parent's flag, each lane's first update_order()
                # re-sorts by raw pacing-join order and re-interleaves classes.
                lane_order_generator.class_separation = (
                    restart_order_generator.class_separation
                )
                lane_order_generators.append(lane_order_generator)
                self.logger.debug(f"Lane {lanes_raw.index(lane_cars)}: {lane_cars}")
            self.can_separate_lanes = False
            zone_leader = restart_order_generator.leader()
            self._pacing_zone_start = (
                zone_leader["ActualPosition"] if zone_leader else None
            )

        else:
            number_of_lanes = 1
            lane_order_generators = [restart_order_generator]
        self.wave_arounds_active = False  # no wave arounds during lane formation
        start_zone = (
            self.quickie_auto_restart_get_ready_position
            if self.quickie
            else self.auto_restart_get_ready_position
        )
        less_frequent_messages = self.intermittent_boolean_generator(
            self.reminder_frequency * 2
        )
        while not self.restart_ready.is_set():
            self.sdk.unfreeze_var_buffer_latest()
            self.sdk.freeze_var_buffer_latest()
            last_step = this_step
            this_step = self.get_current_running_order()
            for i in range(number_of_lanes):
                lane_order_generators[i].update_order()
                for car in this_step:
                    if (
                        self.car_has_left_pits(car, last_step, this_step)
                        or self.car_has_entered_pits(car, last_step, this_step)
                    ) and car["CarIdx"] in [
                        lane["CarIdx"] for lane in lane_order_generators[i].order
                    ]:
                        lane_order_generators[i].add_car_to_order(car["CarIdx"])


            if lane_order_generators[0].leader()["ActualPosition"] >= start_zone:
                self.restart_ready.set()

            if send_message_indicator.__next__():
                if len(lane_order_generators[0].order) > 0 and (
                    leader_speed_generator is None
                    or leader["CarNumber"]
                    != lane_order_generators[0].leader()["CarNumber"]
                    or leader["CarNumber"]
                    not in [car["CarNumber"] for car in lane_order_generators[0].order]
                ):
                    # New leader, we need a new speed generator
                    leader = lane_order_generators[0].leader()
                    leader_speed_generator = self.monitor_speed(leader["CarIdx"])
                if leader_speed_generator is not None:
                    speed_km_per_hour = leader_speed_generator.__next__()
                for i in range(number_of_lanes):
                    lane_order_generators[i].update_car_positions()
                    self.send_reminders(lane_order_generators[i])
                    if lane_order_generators[i].leader() is None:
                        continue
                    if (
                        lane_order_generators[i].leader()["ActualPosition"]
                        > lane_order_generators[0].leader()["ActualPosition"]
                    ):
                        self._chat(
                            f"/{lane_order_generators[i].leader()['CarNumber']} DO NOT PASS THE {lane_order_generators[0].leader()['CarNumber']} CAR."
                        )
                if speed_km_per_hour > self.pacing_speed_km():
                    self._chat(
                        f"/{leader['CarNumber']} Slow down to {self.pacing_speed_km()} kph / {int(self.pacing_speed_km() * 0.621371)} mph."
                    )
                try:
                    km_per_lap = float(
                        str(self.sdk["WeekendInfo"]["TrackLength"]).replace(" km", "")
                    )
                    distance_to_restart =  start_zone - lane_order_generators[0].leader()["ActualPosition"]
                    distance_to_restart_meters = int(distance_to_restart * km_per_lap * 1000)
                    if distance_to_restart_meters > 0:
                        self._chat(f"/{leader['CarNumber']} WAIT FOR RESTART ZONE - {distance_to_restart_meters} Meters")
                except Exception as e:
                    self.logger.error(f"Error calculating distance to restart: {e}")
            if less_frequent_messages.__next__():
                for i in range(number_of_lanes):
                    for car in lane_order_generators[i].order:
                        self._chat(
                            f"/{car['CarNumber']} Line up {number_of_lanes} wide in the {str(lane_names[i]).upper()} lane."
                        )
            state_leader = lane_order_generators[0].leader()
            self._publish_pacing_state(
                "lanes",
                lane_orders=lane_order_generators,
                lane_names=lane_names if self.extra_lanes else None,
                running_order=this_step,
                field_order=restart_order_generator,
                leader_kph=(
                    self._pacing_leader_kph(state_leader["CarIdx"])
                    if state_leader
                    else None
                ),
                speed_limit_kph=self.pacing_speed_km(),
                start_zone=start_zone,
                zone_start=self._pacing_zone_start,
            )
            self.sdk.unfreeze_var_buffer_latest()
            self.sdk.freeze_var_buffer_latest()

            self.sleep(0.1)
        self.sdk.unfreeze_var_buffer_latest()

        self.audio_queue.put("code69end")
        self._chat("Get Ready, Code 69 will end soon.", race_control=True)
        self._chat("Get Ready, Code 69 will end soon.", race_control=True)
        self._chat("Get Ready, Code 69 will end soon.", race_control=True)
        self.sleep(2)
        throwaway_speed = (
            leader_speed_generator.__next__()
        )  # Make sure we aren't using an average from a while ago
        immediate_throw = True
        restart_speed = self.pacing_speed_km() * (int(self.restart_speed_pct) / 100)
        while True:
            self._chat(f"/{leader['CarNumber']} you control the field, go when ready")
            speed_km_per_hour = leader_speed_generator.__next__()
            zone_leader = lane_order_generators[0].leader()
            self._publish_pacing_state(
                "restart",
                lane_orders=lane_order_generators,
                lane_names=lane_names if self.extra_lanes else None,
                field_order=restart_order_generator,
                leader_kph=(
                    self._pacing_leader_kph(zone_leader["CarIdx"])
                    if zone_leader
                    else speed_km_per_hour
                ),
                speed_limit_kph=self.pacing_speed_km(),
                start_zone=start_zone,
                zone_start=self._pacing_zone_start,
            )
            if speed_km_per_hour > restart_speed:
                break
            self.sleep(0.5)
            self.sdk.unfreeze_var_buffer_latest()
            self.sdk.freeze_var_buffer_latest()
            immediate_throw = False

        for i in range(len(lane_order_generators)):
            lane_order_generators[i].update_order()
            self.logger.debug(lane_order_generators[i].order)

        # Snapshot the finalised order for tests and post-race inspection.
        self.final_restart_order = [
            [car["CarNumber"] for car in lane_order_generators[i].order]
            for i in range(len(lane_order_generators))
        ]

        self._chat("Green Flag!", race_control=True)
        self._chat("Green Flag!", race_control=True)
        self.audio_queue.put("green")
        self._chat("Green Flag!", race_control=True)
        self._publish_pacing_state(
            "green",
            lane_orders=lane_order_generators,
            lane_names=lane_names if self.extra_lanes else None,
            field_order=restart_order_generator,
        )
        violation_message = "RESTART VIOLATION will be investigated"
        if immediate_throw:
            self._chat(
                f"/{leader['CarNumber']} {violation_message} - Accelerated too early"
            )

        for i in range(len(lane_order_generators)):
            if lane_order_generators[i].leader() is None:
                continue
            if (
                lane_order_generators[i].leader()["ActualPosition"]
                > lane_order_generators[0].leader()["ActualPosition"]
            ):
                self._chat(
                    f"/{lane_order_generators[i].leader()['CarNumber']} {violation_message} - Passed the Leader"
                )

            for car in lane_order_generators[i].out_of_place_cars:
                self._chat(
                    f"/{car['CarNumber']} {violation_message} - Passed the {', '.join(car['IncorrectOvertakes'])} car{'s' if len(car['IncorrectOvertakes']) > 1 else ''}."
                )

        self.cancel_event.wait(2.5)  # let the overlay show the green flash
        self.pacing_state = None
        self.sdk.unfreeze_var_buffer_latest()
        self.busy_event.clear()


from modules.events import RandomLapEvent


class RandomLapCode69Event(RandomLapEvent, RandomTimedCode69Event):
    """
    A class to represent a lap-based Code 69 event in the iRacing simulator.

    This class combines the lap-based triggering mechanism of RandomLapEvent
    with the Code 69 functionality of RandomTimedCode69Event. It allows for
    Code 69 events that are triggered at specific lap milestones rather than
    time-based intervals.
    """

    pass
