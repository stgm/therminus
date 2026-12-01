"""
HeatPumpController — dual state machine for Therminus.

Receives sensor and ebus readings via tick(); updates internal state and
computes a target setpoint. No I/O, no Flask dependencies.

  Heat pump states  (from telemetry):
      dhw          compressor on + DHW valve
      dormant      building circuit flow == 0
      heating      compressor on + heating valve
      circulating  circuit running, compressor off

  Controller states:
      AUTO       startup only; replaced on the first full tick by the state
                 that matches what the pump is doing
      DHW        pump actively making hot water
      DHW_WAIT   DHW just ended; 10-min after-run settling
      IDLE       ready; waiting for pump to start heating
      RUNNING    pump is heating; we are managing the run
      RESTING    compressor just stopped; floor distributing; mandatory 60-min pause

Public attributes (read by app.py):
    state         one of the controller states above
    last_running  last moment the compressor was known to be heating (or None)
    target        setpoint (°C) to write to the pump after the last tick

Basic state transitions for this controller:
    AUTO       → DHW        pump state == dhw
    AUTO       → RUNNING    pump state == heating
    AUTO       → RESTING    compressor off, less than 60 min since it was last seen
                            running (the rest timer continues from that moment)
    AUTO       → IDLE       compressor off for 60 min or more
    *          → DHW        pump state == dhw  (from any non-DHW state)
    DHW        → DHW_WAIT   pump state != dhw  (DHW just finished; 10-min timer starts)
    DHW_WAIT   → IDLE       10-min timer elapsed
    IDLE       → RUNNING    pump state == heating
    RUNNING    → RESTING    pump state != heating
    RESTING    → IDLE       60-min rest timer elapsed
"""

import math
import time

import ebus
from logger import Logger
from run_extender import RunExtender
from night_mode import NightMode
import suppressor

# ── Control constants ─────────────────────────────────────────────────────────

# The desired room temperature. All control logic is centred around this value.
SETPOINT     = 21.0   # °C

# Deadband around SETPOINT. Prevents reacting to tiny fluctuations.
BAND         = 0.3    # °C — half-width

# Proportional gain. During RUNNING:
#   target = clamp(SETPOINT + KP * error + offset + integral, TARGET_MIN, TARGET_MAX)
# KP = 1.0 means: 1°C below setpoint → request 1°C above setpoint from pump.
KP           = 1.0

# Integral term. With KP alone the room settles where the remaining error
# makes up for the pump curve being short: about 20.6-20.7 at 4.5-7 °C outdoor
# in Nov/Dec 2026 (about 1-1.5 °C of flow short). The integral adds
# KP * error * dt / INTEGRAL_TIME per tick until the error is gone.
#   - It only changes while RUNNING with a room reading at most ROOM_STALE old.
#     During DHW, rest, idle and the night limit it keeps its value.
#   - It does not go down while the compressor is at minimum speed: the pump
#     cannot lower its output any further, and a lower target only makes it
#     stop sooner (as on 30 Nov 2026 at 20:27).
#   - It does not go up while the target is at TARGET_MAX.
#   - It is limited to ±INTEGRAL_LIMIT and saved across restarts by app.py.
# INTEGRAL_TIME is long compared with the floor's response of a few hours, so
# the integral cannot push the room far past the setpoint before the room
# responds.
INTEGRAL_TIME  = 8 * 60 * 60   # seconds
INTEGRAL_LIMIT = 1.0           # °C
ROOM_STALE     = 30 * 60       # seconds — older room readings do not count
INTEGRAL_MAX_DT = 5 * 60       # seconds — longest step counted between two ticks

# The run extender lets the pump stop once the room is this far above
# SETPOINT. At 0.0 it released at 21.0 on 30 Nov 2026, and the pump stopped
# 90 min later because its own curve target was below what the floor needed.
EXTENDER_RELEASE = 0.2   # °C

# Outdoor offset. Added to the active setpoint when it is cold outside:
#   target = clamp(SETPOINT + KP * error + offset, TARGET_MIN, TARGET_MAX)
#   offset = OUTDOOR_GAIN * max(0, OUTDOOR_BELOW - outdoor_temp)
# This raises the setpoint before the room drops, where KP only reacts after it
# has. It still applies when the room sensor stops updating. Raised from 0.33
# after the nights of 25-27 Nov 2026 (outdoor -0.6 to -2.4 °C), when the room
# settled at 20.1-20.7 with the setpoint at the old 24.0 ceiling. Expected
# steady room with 0.40: about 20.9 at -2.4 °C, 21.15 at -5 °C. See analysis/
# in the therminal repo.
OUTDOOR_GAIN  = 0.40   # °C setpoint per °C below OUTDOOR_BELOW
OUTDOOR_BELOW = 5.0    # °C outdoor — no offset at or above this
TARGET_MIN   = 16.0   # °C — safety floor; never request below this
TARGET_MAX   = 25.0   # °C — safety ceiling; never request above this

# Minimum rest after a run ends (compressor stopped on its own).
# Gives the floor time to distribute heat before the next cycle.
T_MIN_REST   = 60 * 60   # seconds (60 min)

# While RUNNING, refresh last_running at least this often. app.py saves it to
# disk, so after a restart the rest timer can continue from the last moment
# the compressor was known to run, even if the run ended while Therminus was
# down.
LAST_RUNNING_INTERVAL = 10 * 60  # seconds

# After DHW ends, wait this long before leaving DHW_WAIT state.
# Prevents mistaking a post-DHW after-run on the heating circuit for a new heating cycle.
DHW_AFTER_RUN_WAIT = 15 * 60  # seconds (15 min)

# Written to the pump during RESTING (and when IDLE/RUNNING with room above band).
# Far enough below any real room temperature that the pump will not run its
# compressor for space heating.
IDLE_TEMP    = 15.0   # °C

# Written to the pump during SUPPRESSED state.
# Low enough to ensure the circulation pump stops entirely.
SUPPRESSED_TEMP      = 10.0   # °C


def outdoor_offset(outdoor_temp: float | None) -> float:
    """Setpoint offset for cold weather. 0 when the reading is missing or
    implausible (the bus has returned values like -1638.4)."""
    if outdoor_temp is None or not (-30.0 <= outdoor_temp <= 40.0):
        return 0.0
    return OUTDOOR_GAIN * max(0.0, OUTDOOR_BELOW - outdoor_temp)


class HeatPumpController:
    def __init__(self, initial_state: str | None = None):
        # Public — readable by app.py
        self.state       = initial_state if initial_state is not None else "AUTO"
        self.pump        = "dormant"   # last known pump state: dhw|dormant|heating|circulating
        self.target      = IDLE_TEMP

        # Last moment the compressor was known to be heating (ebus.now()), or
        # None if unknown. app.py loads it at startup and saves it when it
        # changes; AUTO uses it to decide how much rest is left.
        self.last_running = None

        # Private
        self._setpoint    = SETPOINT
        self._band        = BAND
        self._state_since = time.monotonic_ns()

        self.run_extender = RunExtender()
        self.night_mode = NightMode()


        self.log = Logger()

        # Last known sensor value, and when it arrived (time.monotonic())
        self._current_temp     = None
        self._temp_updated_at  = None

        # Integral term (°C of setpoint). Public so app.py can save and load it.
        self.integral          = 0.0
        self._integral_tick_at = None

    def _pump_state(self, telemetry: ebus.Telemetry) -> str:
        """
        Derive the current pump hardware state from telemetry — no history, no side effects.

        Priority order ensures unambiguous classification:
        dhw          compressor on + DHW valve (takes priority over all)
        heating      compressor on + heating valve
        dormant      building circuit flow == 0
        circulating  circuit running, compressor off

        heating is checked before dormant because the compressor speed and
        valve are more reliable than the flow reading: during eBUS errors the
        flow occasionally reads 0 once while the compressor keeps running.
        """
        if telemetry.is_making_dhw():      return "dhw"
        if telemetry.is_heating():         return "heating"
        if telemetry.circuit_off():     return "dormant"
        if telemetry.circuit_running(): return "circulating"
        return "dormant"                # telemetry not yet available

    def current_temp(self):
        return self._current_temp

    def update_temp(self, temp: float):
        """Update the known room temperature without running a full tick."""
        self._current_temp = temp
        self._temp_updated_at = time.monotonic()

    def error(self):
        return SETPOINT - self._current_temp

    def elapsed(self) -> float:
        return (time.monotonic_ns() - self._state_since) / 1e9

    def room_temp_above_upper_band(self) -> bool:
        return self._current_temp > self._setpoint + self._band

    def room_temp_below_lower_band(self) -> bool:
        return self._current_temp < self._setpoint - self._band

    def tick(self, telemetry: ebus.Telemetry, weather_cache: dict | None = None) -> dict:
        """
        Advance the state machine one step.

        Reads current conditions; may transition state; always updates
        self.target with the setpoint the pump should receive this tick.
        Returns {"room_target": float | None, "min_flow_temp": float | None}.
        """
        if self._current_temp is None or not telemetry.has_all_data():
            return {}

        def fr(value):
            if value is None: return None
            if type(value) is str: return value[:4]
            return format(value, "3.2f")

        self.log.base = (
            f"flow={fr(telemetry.flow_temp)}°C comp={fr(telemetry.compressor_speed)}%"
            f" valve={fr(telemetry.valve)} in={fr(self.current_temp())} out={fr(telemetry.outdoor_temp)}°C"
        )


        # Night window: 22:00–08:00. Gets the current hour to decide when to start/stop.
        # When starting, it takes weather forecast data + local measurements.
        self.night_mode.tick(
            ebus.now().hour,
            on_activate=lambda: (telemetry.outdoor_temp, weather_cache or {}, self._current_temp),
        )

        self.pump = pump = self._pump_state(telemetry)

        # ── Phase 1: transitions ──────────────────────────────────────────────

        if pump == "dhw":
            # DHW wins from any non-DHW/DHW_WAIT state.
            self._transition("DHW")

        elif self.state == "AUTO":
            self._start_from_pump(pump)

        elif self.state == "DHW":
            if pump != "dhw":
                # DHW just stopped. In this case we move to DHW_WAIT, which
                # makes sure that we do not turn off the cirulation immediately.
                # Instead, we let the remaining hot water from the piping
                # distribute in the heating system for 10 minutes.
                self._transition("DHW_WAIT")

        elif self.state == "DHW_WAIT":
            # normal temperature management, except it will never be set
            # such that the circulation turns off
            if self.elapsed() >= DHW_AFTER_RUN_WAIT:
                self._transition("IDLE")

        elif self.state == "RESTING":
            # for some time after a run, keep target room temp low
            if self.elapsed() >= T_MIN_REST:
                self._transition("IDLE")

        elif self.state == "IDLE":
            if pump == "heating":
                self._transition("RUNNING")

        elif self.state == "RUNNING":
            if pump != "heating":
                self._transition("RESTING")

        if pump == "heating":
            now = ebus.now()
            if (self.last_running is None
                    or (now - self.last_running).total_seconds() >= LAST_RUNNING_INTERVAL):
                self.last_running = now

        # ── Phase 2: compute room target ──────────────────────────────────────

        if self.night_mode.limit_reached():
            # keep artificially low when heating limit is reached during the night
            # this is for colder nights and warmer days, it's fine to have it a bit
            # colder during the mornings
            self._set_idle_target()
            self.log.extra = (
                f"night limit "
                f"({self.night_mode.run_total()/3600:.1f}/"
                f" {self.night_mode.limit_hours:.1f}h)"
            )

        elif self.state == "RESTING":
            # keep the target artificially low for some time after a run, to force a pause
            self._set_idle_target()

        elif self._current_temp > (SETPOINT + BAND):
            # Room satisfied — keep target low so pump won't fire compressor.
            # Stay at 15 (not 10) while RUNNING so we don't risk circuit_off
            # before the compressor stops naturally.
            self.log.extra = "idle"
            self._set_idle_target()

        elif self._current_temp >= (SETPOINT - BAND) and telemetry.outdoor_temp >= 15:
            self.log.extra = "warm enough (out or in)"
            self._set_idle_target()

        else:
            # "active" strategy
            # regulate a little based on room temperature: the heat pump combines
            # with outside temp and heat curve to calculate required flow temp
            offset = outdoor_offset(telemetry.outdoor_temp)
            hold = self._update_integral(telemetry, self.error())
            self.log.extra = (
                "active"
                + (f" +{offset:.1f} out" if offset > 0 else "")
                + f" {self.integral:+.2f} int"
                + (f" ({hold})" if hold else "")
            )
            self._set_active_target(self._current_temp, self.error(), offset + self.integral)

        # ── Phase 3: disable circulation ──────────────────────────────────────
        #

        if self.state == "IDLE" and self.target == IDLE_TEMP:
            if suppressor.check(telemetry):
                self.log.extra = "no circulation"
                self.target = SUPPRESSED_TEMP
            else:
                self.log.extra = "circulation for 5 minutes"
        else:
            suppressor.reset()

        # ── Phase 4: run extender ─────────────────────────────────────────────
        #
        # Slightly raises the minimum flow temp to extend a run started by the
        # heat pump; if not required, set minimum to a safe default (15ºC).

        if self.state == "RUNNING":
            desired_min_flow_temp, self.log.extra = self.run_extender.run(
                self._current_temp >= SETPOINT + EXTENDER_RELEASE, telemetry)
        else:
            desired_min_flow_temp, self.log.extra = self.run_extender.stop()

        # Final conclusion
        conclusion = {
            "room_target": self.target,
            "min_flow_temp": desired_min_flow_temp,
            "dhw_target": self.dhw_scheduled_temp()
        }

        self.log.targets = f'{conclusion["room_target"]} | {conclusion["min_flow_temp"]} | {conclusion["dhw_target"]}'
        print(self.log)
        return conclusion

    def dhw_scheduled_temp(self) -> float:
        """Return the target DHW temperature based on time of day and weekday."""
        now = ebus.now()
        if 6 <= now.hour < 14:
            return 45.0
        if now.hour >= 14 and now.weekday() == 4:  # Friday
            return 60.0
        return 50.0

    def _transition(self, new_state: str) -> None:
        """Record a state change and log it."""
        if self.state == new_state: return
        self.log.extra = f"{self.state} → {new_state}"
        if self.state == "RUNNING" and new_state != "RUNNING":
            self.night_mode.run_ended()
            # The exact end of the run, so a restart can rest for only the remainder.
            self.last_running = ebus.now()
        if new_state == "RUNNING":
            self.night_mode.run_started()
        self.state        = new_state
        self._state_since = time.monotonic_ns()

    def _start_from_pump(self, pump: str) -> None:
        """
        Leave AUTO for the state that matches the pump. DHW is handled by the
        caller. A running compressor is kept running. A stopped one rests for
        whatever is left of T_MIN_REST since it was last seen running, so a
        restart neither cuts a run short nor adds a full rest period.

        If last_running is unknown, or the clock reads earlier than it (the Pi
        has no RTC, and its clock can come up behind after a power cut), it
        rests the full T_MIN_REST, as before.
        """
        if pump == "heating":
            self._transition("RUNNING")
            return

        since = None
        if self.last_running is not None:
            since = (ebus.now() - self.last_running).total_seconds()
        if since is None or since < 0:
            since = 0.0
            self.log.extra = "startup: last run unknown, full rest"
        else:
            self.log.extra = f"startup: compressor last ran {since/60:.0f} min ago"

        if since >= T_MIN_REST:
            self._transition("IDLE")
        else:
            self._transition("RESTING")
            # Continue the rest timer from the moment the compressor last ran.
            self._state_since = time.monotonic_ns() - int(since * 1e9)

    def _update_integral(self, telemetry: ebus.Telemetry, error: float) -> str | None:
        """
        Add this tick's share to the integral. Returns why it was held, or None
        when it changed. See INTEGRAL_TIME for the rules.
        """
        now = time.monotonic()
        dt = 0.0 if self._integral_tick_at is None else now - self._integral_tick_at
        self._integral_tick_at = now
        dt = min(dt, INTEGRAL_MAX_DT)

        if self.state != "RUNNING":
            return "hold: not running"
        if self._temp_updated_at is None or now - self._temp_updated_at > ROOM_STALE:
            return "hold: room reading stale"
        delta = KP * error * dt / INTEGRAL_TIME
        if delta < 0 and telemetry.is_compressor_running_at_min():
            return "hold: compressor at minimum"
        if delta > 0 and self.target >= TARGET_MAX:
            return "hold: target at maximum"
        self.integral = max(-INTEGRAL_LIMIT, min(INTEGRAL_LIMIT, self.integral + delta))
        return None

    def night_limit_reached(self) -> bool:
        return self.night_mode.limit_reached()

    def _set_active_target(self, current_temp: float, error: float, offset: float = 0.0) -> None:
        """Set target using the Vaillant active algorithm: mirror room error onto flow setpoint,
        plus the outdoor offset and the integral term (both passed in offset)."""
        self.target = round(max(TARGET_MIN, min(TARGET_MAX, SETPOINT + KP * error + offset)), 1)

    def _set_idle_target(self) -> None:
        """Set target to idle temp — low enough that the pump will not run its compressor."""
        self.target = IDLE_TEMP
