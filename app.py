"""
Therminus — Heat Pump Controller
=================================
Controls a hydronic heat pump with underfloor heating (UFH) by writing a
fake room-temperature setpoint (TargetTempHc) to the pump via ebusd/pyebus.

See doc/ARCHITECTURE.md for an overview.
"""
import threading
import json
import re
import time
import traceback
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, render_template, jsonify, request
from controller import HeatPumpController, INTEGRAL_LIMIT
from history import DayHistory
import ebus
import weather
import presenter

app = Flask(__name__)

# ── Configuration ─────────────────────────────────────────────────────────────
CONTROL_DT = 60   # seconds — how often the control loop runs

# ── Shared state ──────────────────────────────────────────────────────────────
# All variables below are accessed from multiple threads (Flask request handlers,
# the background control thread, and the SSE generator). All reads and writes
# must happen under state_lock, except where explicitly noted.
state_lock  = threading.Lock()
history     = DayHistory()   # owns room_history, state_events, _prev_badge_cls
sse_clients = []             # list of queue.Queue, one per connected browser

# ── State machine ──────────────────────────────────────────────────────────────
controller = HeatPumpController()


# ── Run state ──────────────────────────────────────────────────────────────────
# controller.last_running and controller.integral survive restarts in this
# file, written relative to the working directory like history.json. The
# controller's AUTO start state uses last_running to rest for only what is left
# of the rest period. The integral takes hours to build up, so it is kept too.
RUN_STATE_FILE = Path("run_state.json")
INTEGRAL_SAVE_STEP = 0.01   # °C — save when the integral has moved this much
# Values last written; only the control thread touches these.
_saved_last_running = None
_saved_integral = 0.0


def _load_run_state() -> tuple[datetime | None, float]:
    try:
        data = json.loads(RUN_STATE_FILE.read_text())
    except FileNotFoundError:
        return None, 0.0
    except Exception as e:
        print(f"[therminus] run state load error: {e!r}")
        return None, 0.0
    last_running = None
    integral = 0.0
    try:
        if data.get("last_running"):
            last_running = datetime.fromisoformat(data["last_running"])
    except Exception as e:
        print(f"[therminus] run state last_running error: {e!r}")
    try:
        integral = float(data.get("integral", 0.0))
        integral = max(-INTEGRAL_LIMIT, min(INTEGRAL_LIMIT, integral))
    except Exception as e:
        print(f"[therminus] run state integral error: {e!r}")
    return last_running, integral


def _save_run_state(last_running: datetime | None, integral: float) -> None:
    # Write to a temporary file and rename, so a power cut mid-write leaves
    # the previous value rather than a truncated file.
    try:
        tmp = RUN_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "last_running": last_running.isoformat(timespec="seconds") if last_running else None,
            "integral": round(integral, 4),
        }))
        tmp.replace(RUN_STATE_FILE)
    except Exception as e:
        print(f"[therminus] run state save error: {e!r}")


# ── Control logic ──────────────────────────────────────────────────────────────

def _tick():
    """
    One control cycle. Called every CONTROL_DT seconds by _background_refresh.

    Ebus I/O happens outside state_lock (blocking calls routed through the
    asyncio loop); control logic and state updates happen inside it.
    """
    if controller.current_temp() is None:
        return

    # Ebus reads outside the lock (blocking I/O).
    telemetry = ebus.read_telemetry()

    with state_lock:
        # run the controller
        setpoints = controller.tick(telemetry, weather_cache=weather.cache)
        # write new target values to ebus
        ebus.write(setpoints)
        # generate UI content
        sentence = presenter.status_sentence(controller)
        badge    = presenter.badge(controller)
        # add to history log
        event    = history.record_state_event(badge["cls"])
        last_running = controller.last_running
        integral = controller.integral
    if event:
        history.save()
    global _saved_last_running, _saved_integral
    if ((last_running is not None and last_running != _saved_last_running)
            or abs(integral - _saved_integral) >= INTEGRAL_SAVE_STEP):
        _save_run_state(last_running, integral)
        _saved_last_running = last_running
        _saved_integral = integral
    _broadcast(json.dumps({
        "type": "update",
        "ts": ebus.now().isoformat(timespec="seconds"),
        "room_temp": controller.current_temp(),
        "target": controller.target,
        "state": controller.state,
        "status": presenter.debug_status(controller),
        "status_sentence": sentence,
        "badge": badge,
        "state_event": event,
        "last_write": ebus.now().time().isoformat(timespec="minutes"),
        "bus": _bus_health(),
    }))


def _bus_health() -> dict:
    """Contact with the heat pump, for the UI. 'failures' counts missed ticks."""
    return {"ok": ebus.bus_healthy(), "failures": ebus.consecutive_failures()}


def _background_refresh():
    """
    Long-running background thread. Runs for the lifetime of the process.

    Refreshes weather every WEATHER_INTERVAL seconds and runs one control
    tick every CONTROL_DT seconds. Sleeps 10 seconds between wakeups so
    ticks land within ±10s of their scheduled time without busy-waiting.

    Nothing raised below may escape this loop. If it did, the thread would
    die while Flask kept serving, so the page would keep showing the last
    known state while the pump was no longer being controlled at all. The two
    halves are guarded separately so a weather failure cannot cost a control
    tick. The timestamps are updated outside the guards, so a failure that
    repeats every cycle does not turn into a busy loop.
    """
    last_weather  = 0.0
    last_tick     = 0.0

    while True:
        now = time.time()
        if now - last_weather >= weather.INTERVAL:
            last_weather = now
            try:
                weather.fetch(on_update=lambda icon, desc: _broadcast(
                    json.dumps({'type': 'weather', 'icon': icon, 'desc': desc})
                ))
            except Exception:
                traceback.print_exc()
        if now - last_tick >= CONTROL_DT:
            last_tick = now
            try:
                _tick()
            except Exception:
                traceback.print_exc()
        time.sleep(10)


# ── SSE broadcast ──────────────────────────────────────────────────────────────

def _broadcast(payload: str):
    """
    Push a JSON string to all connected SSE clients.

    Each client has a Queue (maxsize=50). If a queue is full (client too slow)
    or the client has disconnected, it is silently removed. This ensures a
    slow or disconnected client never blocks the control thread.
    """
    dead = []
    for q in sse_clients:
        try:
            q.put_nowait(payload)
        except Exception:
            dead.append(q)
    for q in dead:
        try:
            sse_clients.remove(q)
        except ValueError:
            pass


# ── Flask routes ───────────────────────────────────────────────────────────────

@app.route("/")
def index():
    """Serve the single-page UI."""
    return render_template("interface.html", update_interval=CONTROL_DT)


@app.route("/roomtemp", methods=["POST"])
def post_roomtemp():
    """
    Receive a room temperature reading from an external sensor.

    Accepts form data or JSON with a 'current' field. Tolerates comma decimal
    separators and unit suffixes (e.g. "21,4 °C"). Frontend receives it
    on the next background cycle (within CONTROL_DT seconds).

    Returns JSON {ok, ts} or {error} with a 4xx status.
    """
    raw = request.form.get("current") or (request.json or {}).get("current")
    if raw is None:
        return jsonify({"error": "missing 'current' param"}), 400

    # Normalise: strip unit suffix, whitespace, replace comma decimal separator
    try:
        cleaned = re.sub(r'[^\d,\.\-]', '', str(raw)).replace(',', '.')
        value = float(cleaned)
    except ValueError:
        return jsonify({"error": "invalid value"}), 400

    if not (5.0 <= value <= 35.0):
        return jsonify({"error": f"value {value} out of bounds [5, 35]"}), 400

    ts = ebus.now().isoformat(timespec="seconds")
    with state_lock:
        controller.update_temp(value)
        history.append_room_temp(ts, value)

    return jsonify({"ok": True, "ts": ts})


@app.route("/api/stream")
def api_stream():
    """
    Server-Sent Events stream. Browsers connect here and receive all real-time
    updates for the lifetime of the page.

    On connect, immediately sends a 'snapshot' event with the full current
    state so the UI can render without waiting for the next tick. Subsequent
    events are 'update' (control tick or sensor POST) and 'weather'.

    Each client gets its own Queue (maxsize=50). Slow or disconnected clients
    are silently dropped — they never block the control thread.
    A keepalive comment (': ping') is sent every 25 seconds so proxies and
    browsers don't close the connection on idle.
    """
    import queue
    q = queue.Queue(maxsize=50)
    sse_clients.append(q)

    def generate():
        with state_lock:
            snap = {
                "type": "snapshot",
                "room_temp": controller.current_temp(),
                "target": controller.target,
                "status": presenter.debug_status(controller),
                "state": controller.state,
                "status_sentence": presenter.status_sentence(controller),
                "badge": presenter.badge(controller),
                "history": list(history.room_history),
                "state_events": list(history.state_events),
                "weather": weather.cache,
                "bus": _bus_health(),
            }
        yield f"data: {json.dumps(snap)}\n\n"
        try:
            while True:
                try:
                    msg = q.get(timeout=25)
                    yield f"data: {msg}\n\n"
                except Exception:
                    yield ": ping\n\n"
        finally:
            try:
                sse_clients.remove(q)
            except ValueError:
                pass

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})


# ── Startup ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    import sys

    # All diagnostics are plain print() to stdout, which is block-buffered when
    # the app runs with its output redirected to a file. Line-buffer it so a
    # fault shows up in the log while it is happening.
    sys.stdout.reconfigure(line_buffering=True)

    _VALID_STATES = ["AUTO", "DHW", "DHW_WAIT", "SUPPRESSED", "IDLE", "RUNNING", "RESTING"]
    parser = argparse.ArgumentParser(description="Therminus heat pump controller")
    parser.add_argument(
        "-i", "--initial-state",
        choices=_VALID_STATES,
        default=None,
        metavar="STATE",
        help=(f"Override the initial controller state. One of: {', '.join(_VALID_STATES)}. "
              "Default: AUTO, which follows the pump and rests only for what is left "
              "of the rest period since the compressor last ran."),
    )
    args = parser.parse_args()

    if args.initial_state is not None:
        controller = HeatPumpController(initial_state=args.initial_state)
    controller.last_running, controller.integral = _load_run_state()
    _saved_last_running, _saved_integral = controller.last_running, controller.integral
    print(f"[therminus] start state {controller.state}, compressor last seen running: "
          f"{controller.last_running.isoformat() if controller.last_running else 'unknown'}, "
          f"integral {controller.integral:+.2f}")

    history.load()
    ebus.start()
    ebus.sync_time()
    threading.Thread(target=_background_refresh, daemon=True).start()
    app.run(host="0.0.0.0", port=6790, debug=False, threaded=True)
