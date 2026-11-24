import time
from collections import deque
import socket

from flask import Flask, request, jsonify, send_file

app = Flask(__name__)

# Recording is an extra: if it can't start (e.g. the data folder isn't writable) the
# live dashboard must still work, so any problem here is reported and then ignored.
try:
    from database import Database
    from recorder import Recorder, RecorderError
    recorder = Recorder(Database())
    if recorder.resumed:
        print("Recording was in progress when the server last stopped - carrying on with it.")
except Exception as e:
    print(f"WARNING: recording is not available: {e}")
    recorder = None

    class RecorderError(Exception):
        pass

MAX_HISTORY_POINTS = 120   # ~4 minutes of history at a 2s reporting interval

# In-memory store: { model: { measurement_type: {value, unit, timestamp, min, max} } }
latest_readings = {}

# In-memory store: { "model|type": deque([{value, timestamp}, ...]) }
reading_history = {}

# In-memory store: { request_id: {prompt, options, answered, choice} }
pending_selections = {}

# Set when someone presses 'Add sensor manually'; the sensor loop collects it
manual_add_requested = False

STALE_AFTER_SECONDS = 10


@app.route("/api/sensor-data", methods=["POST"])
def receive_data():
    data = request.get_json()
    if not data:
        return jsonify({"status": "error", "message": "no data received"}), 400

    model = data.get("model")
    measurement_type = data.get("type")
    if not model or not measurement_type:
        return jsonify({"status": "error", "message": "missing model/type"}), 400

    timestamp = data.get("timestamp", time.time())
    value = data.get("value")

    latest_readings.setdefault(model, {})[measurement_type] = {
        "value": value,
        "unit": data.get("unit", ""),
        "timestamp": timestamp,
        "min": data.get("min"),
        "max": data.get("max"),
    }
    if recorder is not None:
        recorder.ingest(data)

    history_key = f"{model}|{measurement_type}"
    if history_key not in reading_history:
        reading_history[history_key] = deque(maxlen=MAX_HISTORY_POINTS)
    reading_history[history_key].append({"value": value, "timestamp": timestamp})

    return jsonify({"status": "ok"}), 200


@app.route("/api/latest")
def get_latest():
    # Age is computed here, on the Pi, from the Pi's own clock - the same
    # clock that stamped each reading. This keeps "live vs stale" correct
    # no matter what device is viewing the dashboard (a laptop or phone's
    # clock can easily disagree with an offline Pi's clock).
    now = time.time()
    result = {}
    for model, measurements in latest_readings.items():
        result[model] = {}
        for measurement_type, info in measurements.items():
            entry = dict(info)
            entry["age"] = max(0.0, now - info["timestamp"])
            result[model][measurement_type] = entry
    return jsonify(result)


@app.route("/api/history")
def get_history():
    model = request.args.get("model")
    measurement_type = request.args.get("type")
    key = f"{model}|{measurement_type}"
    return jsonify(list(reading_history.get(key, [])))


@app.route("/api/selection-request", methods=["POST"])
def selection_request():
    data = request.get_json()
    request_id = data["request_id"]
    pending_selections[request_id] = {
        "prompt": data["prompt"],
        "options": data["options"],
        "kind": data.get("kind", "choice"),
        "answered": False,
        "choice": None,
    }
    return jsonify({"status": "ok"})


@app.route("/api/live/reset", methods=["POST"])
def live_reset():
    """The sensor program (re)started: drop live panels and questions from an earlier run."""
    latest_readings.clear()
    reading_history.clear()
    pending_selections.clear()
    if recorder is not None:
        recorder.forget_all()
    return jsonify({"status": "ok"})


@app.route("/api/selection-answer/<request_id>")
def get_selection_answer(request_id):
    entry = pending_selections.get(request_id)
    if not entry:
        return jsonify({"answered": False})
    return jsonify({"answered": entry["answered"], "choice": entry["choice"]})


@app.route("/api/selection-answer", methods=["POST"])
def post_selection_answer():
    data = request.get_json()
    request_id = data["request_id"]
    entry = pending_selections.get(request_id)
    if entry:
        entry["answered"] = True
        entry["choice"] = data["choice"]
    return jsonify({"status": "ok"})


@app.route("/api/selection-cancel", methods=["POST"])
def selection_cancel():
    """Withdraws a question (e.g. the sensor was unplugged before anyone answered)."""
    data = request.get_json(silent=True) or {}
    pending_selections.pop(data.get("request_id"), None)
    return jsonify({"status": "ok"})


@app.route("/api/sensor-removed", methods=["POST"])
def sensor_removed():
    """A sensor was unplugged: drop its panels and graph history."""
    data = request.get_json(silent=True) or {}
    model = data.get("model")
    latest_readings.pop(model, None)
    for key in [k for k in reading_history if k.startswith(f"{model}|")]:
        del reading_history[key]
    if recorder is not None:
        recorder.forget_model(model)
    return jsonify({"status": "ok"})


@app.route("/api/manual-add", methods=["GET", "POST"])
def manual_add():
    """POST (the dashboard button) raises a flag; GET (the sensor loop) reads and clears it."""
    global manual_add_requested
    if request.method == "POST":
        manual_add_requested = True
        return jsonify({"status": "ok"})
    requested = manual_add_requested
    manual_add_requested = False
    return jsonify({"requested": requested})


@app.route("/api/pending-selections")
def get_pending_selections():
    return jsonify({rid: v for rid, v in pending_selections.items() if not v["answered"]})


# ---- Recording and Excel download ------------------------------------------

def _recording_unavailable():
    return jsonify({"error": "Recording isn't available on this system - see the dashboard server's log."}), 503


@app.route("/api/recording")
def recording_status():
    if recorder is None:
        return _recording_unavailable()
    return jsonify(recorder.status())


@app.route("/api/recording/start", methods=["POST"])
def recording_start():
    if recorder is None:
        return _recording_unavailable()
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(recorder.start(data.get("interval", 10), data.get("name")))
    except RecorderError as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/recording/stop", methods=["POST"])
def recording_stop():
    if recorder is None:
        return _recording_unavailable()
    return jsonify(recorder.stop())


@app.route("/api/recordings")
def recordings_list():
    if recorder is None:
        return _recording_unavailable()
    active = recorder.status().get("session_id")
    sessions = recorder.db.list_sessions()
    for s in sessions:
        s["recording"] = (s["id"] == active)
    return jsonify(sessions)


@app.route("/api/recordings/<int:session_id>/export.xlsx")
def recording_export(session_id):
    if recorder is None:
        return _recording_unavailable()
    try:
        from exporter import build_workbook
    except ImportError:
        return jsonify({"error": "Excel export needs the 'openpyxl' package. On the Pi run: "
                                 "pip install openpyxl --break-system-packages   "
                                 "then restart the dashboard service."}), 503
    try:
        workbook, filename = build_workbook(recorder.db, session_id)
    except LookupError as e:
        return jsonify({"error": str(e)}), 404
    return send_file(
        workbook,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename,
    )


@app.route("/")
def dashboard():
    return DASHBOARD_HTML


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MulseCube</title>
<style>
  /* Fonts are served from this Pi (static/fonts/), not from the internet.
     font-display: swap shows text immediately in a fallback font. */
  @font-face { font-family: 'Source Serif 4'; font-weight: 500; font-display: swap;
    src: url('/static/fonts/source-serif-4-latin-500-normal.woff2') format('woff2'); }
  @font-face { font-family: 'Source Serif 4'; font-weight: 600; font-display: swap;
    src: url('/static/fonts/source-serif-4-latin-600-normal.woff2') format('woff2'); }
  @font-face { font-family: 'IBM Plex Sans'; font-weight: 400; font-display: swap;
    src: url('/static/fonts/ibm-plex-sans-latin-400-normal.woff2') format('woff2'); }
  @font-face { font-family: 'IBM Plex Sans'; font-weight: 500; font-display: swap;
    src: url('/static/fonts/ibm-plex-sans-latin-500-normal.woff2') format('woff2'); }
  @font-face { font-family: 'IBM Plex Mono'; font-weight: 500; font-display: swap;
    src: url('/static/fonts/ibm-plex-mono-latin-500-normal.woff2') format('woff2'); }
  @font-face { font-family: 'IBM Plex Mono'; font-weight: 600; font-display: swap;
    src: url('/static/fonts/ibm-plex-mono-latin-600-normal.woff2') format('woff2'); }

  :root {
    --bg: #EEF0EC;
    --panel: #FFFFFF;
    --ink: #1B2430;
    --ink-soft: #5B6472;
    --live: #1F6F78;
    --live-dark: #185A62;
    --live-soft: #E2EFF0;
    --stale: #B23B3B;
    --stale-soft: #F8E8E8;
    --alert: #A8672B;
    --alert-soft: #F8EEE1;
    --hairline: #DADDD6;
    --radius: 16px;
    --shadow: 0 1px 2px rgba(27, 36, 48, 0.06), 0 6px 18px rgba(27, 36, 48, 0.05);
    --shadow-hover: 0 2px 4px rgba(27, 36, 48, 0.08), 0 14px 30px rgba(27, 36, 48, 0.11);
    --ease: cubic-bezier(0.2, 0.7, 0.2, 1);
    --mono: 'IBM Plex Mono', ui-monospace, 'Courier New', monospace;
  }

  * { box-sizing: border-box; }
  html { -webkit-text-size-adjust: 100%; }

  body {
    margin: 0;
    min-height: 100vh;
    background: var(--bg);
    background-image: radial-gradient(1100px 380px at 8% -8%, rgba(31, 111, 120, 0.10), transparent 62%);
    background-repeat: no-repeat;
    color: var(--ink);
    font-family: 'IBM Plex Sans', system-ui, -apple-system, 'Segoe UI', sans-serif;
    padding: 2rem clamp(1rem, 4vw, 3rem) 3rem;
  }

  /* ---------- header ---------- */
  header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.9rem 1rem;
    padding-bottom: 1.25rem;
    margin-bottom: 1.5rem;
    border-bottom: 1px solid var(--hairline);
  }

  .brand { display: flex; align-items: center; gap: 0.75rem; min-width: 0; }

  .brand-mark {
    width: 40px; height: 40px;
    border-radius: 12px;
    background: linear-gradient(145deg, #2A8791, var(--live-dark));
    color: #fff;
    display: grid; place-items: center;
    box-shadow: 0 6px 14px rgba(31, 111, 120, 0.32);
    flex: none;
  }
  .brand-mark svg { width: 23px; height: 23px; }

  h1 {
    font-family: 'Source Serif 4', Georgia, 'Times New Roman', serif;
    font-weight: 600;
    font-size: 1.65rem;
    margin: 0;
    letter-spacing: 0.01em;
  }

  .header-right { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }

  #summary {
    display: inline-flex; align-items: center; gap: 0.5rem;
    font-size: 0.85rem;
    color: var(--ink-soft);
    background: var(--panel);
    border: 1px solid var(--hairline);
    border-radius: 999px;
    padding: 0.38rem 0.85rem;
  }
  #summary::before {
    content: "";
    width: 0.5rem; height: 0.5rem; border-radius: 50%;
    background: var(--live);
    animation: ping 2.2s ease-out infinite;
  }

  /* ---------- buttons ---------- */
  .btn {
    display: inline-flex; align-items: center; justify-content: center; gap: 0.5rem;
    font-family: inherit; font-size: 0.85rem; font-weight: 500;
    color: var(--ink);
    background: var(--panel);
    border: 1px solid var(--hairline);
    border-radius: 999px;
    padding: 0.5rem 1rem;
    cursor: pointer;
    transition: border-color 0.2s, background 0.2s, color 0.2s, box-shadow 0.2s, transform 0.15s;
  }
  .btn svg { width: 16px; height: 16px; flex: none; }
  .btn:hover:not(:disabled) { border-color: var(--live); box-shadow: 0 3px 10px rgba(31, 111, 120, 0.16); }
  .btn:active:not(:disabled) { transform: scale(0.97); }
  .btn:disabled { opacity: 0.5; cursor: default; }
  .btn.primary { background: var(--live); border-color: var(--live); color: #fff; }
  .btn.primary:hover:not(:disabled) { background: var(--live-dark); border-color: var(--live-dark); }

  /* ---------- recorder ---------- */
  #recorder {
    position: relative;
    overflow: hidden;
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap;
    gap: 0.9rem 1.75rem;
    background: var(--panel);
    border-radius: var(--radius);
    box-shadow: var(--shadow);
    padding: 1rem 1.25rem 1rem 1.5rem;
    margin-bottom: 1.5rem;
  }
  #recorder::before {
    content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 5px;
    background: var(--hairline); transition: background 0.3s;
  }
  #recorder.recording::before { background: var(--stale); }

  .rec-group { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; min-width: 0; }
  .rec-field { display: flex; align-items: center; gap: 0.5rem; font-size: 0.8rem; color: var(--ink-soft); min-width: 0; }
  .rec-field.grow { flex: 1 1 15rem; }

  #recorder select {
    font-family: inherit; font-size: 0.85rem;
    color: var(--ink);
    background: var(--bg);
    border: 1px solid var(--hairline);
    border-radius: 10px;
    padding: 0.48rem 0.6rem;
    min-width: 0; max-width: 100%;
    text-overflow: ellipsis;
    cursor: pointer;
    transition: border-color 0.2s;
  }
  .rec-field.grow select { flex: 1 1 auto; width: 100%; max-width: 26rem; }
  #recorder select:hover:not(:disabled) { border-color: var(--live); }
  #recorder select:disabled { opacity: 0.5; cursor: default; }

  #rec-toggle { min-width: 9.5rem; }
  #rec-toggle .dot { width: 0.65rem; height: 0.65rem; border-radius: 50%; background: var(--stale); transition: border-radius 0.25s; }
  #recorder.recording #rec-toggle { border-color: var(--stale); color: var(--stale); background: var(--stale-soft); }
  #recorder.recording #rec-toggle .dot { border-radius: 2px; animation: rec-pulse 1.6s ease-in-out infinite; }

  #rec-status { font-family: var(--mono); font-size: 0.8rem; color: var(--ink-soft); overflow-wrap: anywhere; }
  #recorder.recording #rec-status { color: var(--stale); }
  #rec-message { font-size: 0.8rem; color: var(--ink-soft); overflow-wrap: anywhere; min-width: 0; }
  #rec-message.error { color: var(--stale); }

  /* ---------- panels ---------- */
  #grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(min(100%, 240px), 1fr));
    gap: 1rem;
  }

  .panel {
    position: relative;
    overflow: hidden;
    min-width: 0;
    background: var(--panel);
    border-radius: var(--radius);
    box-shadow: var(--shadow);
    padding: 1.25rem 1.25rem 1.05rem;
    display: flex; flex-direction: column; gap: 0.45rem;
    cursor: pointer;
    animation: rise 0.55s var(--ease) both;
    transition: transform 0.25s var(--ease), box-shadow 0.25s var(--ease), opacity 0.3s;
    -webkit-tap-highlight-color: transparent;
  }
  .panel::before {
    content: ""; position: absolute; left: 0; right: 0; top: 0; height: 3px;
    background: var(--live); transition: background 0.3s;
  }
  .panel:hover { transform: translateY(-2px); box-shadow: var(--shadow-hover); }
  .panel:focus-visible { outline: 2px solid var(--live); outline-offset: 2px; }
  .panel.stale::before { background: var(--stale); }
  .panel.alert::before { background: var(--alert); }
  .panel.stale { opacity: 0.88; }
  .panel.leaving { animation: leave 0.26s ease forwards; pointer-events: none; }
  .panel.expanded { grid-column: 1 / -1; }

  .panel-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 0.75rem; }
  .titles { min-width: 0; }

  .icon-tile {
    width: 46px; height: 46px; flex: none;
    border-radius: 13px;
    background: var(--live-soft); color: var(--live);
    display: grid; place-items: center;
    transition: background 0.3s, color 0.3s, transform 0.3s var(--ease);
  }
  .icon-tile svg { width: 27px; height: 27px; }
  .panel:hover .icon-tile { transform: rotate(-6deg) scale(1.06); }
  .panel.stale .icon-tile { background: var(--stale-soft); color: var(--stale); }
  .panel.alert .icon-tile { background: var(--alert-soft); color: var(--alert); }

  .panel .port-label { font-size: 0.72rem; font-weight: 500; letter-spacing: 0.08em; text-transform: uppercase; color: var(--ink-soft); }
  .panel .measurement { font-size: 1rem; color: var(--ink); overflow-wrap: anywhere; }

  .panel .value { font-family: var(--mono); font-weight: 600; line-height: 1.1; margin-top: 0.35rem; overflow-wrap: anywhere; }
  .panel .num { font-size: clamp(1.9rem, 6.5vw, 2.4rem); font-variant-numeric: tabular-nums; }
  .panel .unit { font-size: 1rem; font-weight: 500; color: var(--ink-soft); margin-left: 0.25rem; font-family: 'IBM Plex Sans', system-ui, sans-serif; }
  .panel .value.tick { animation: tick 0.8s var(--ease); }

  .panel .status {
    display: inline-flex; align-items: center; gap: 0.45rem; align-self: flex-start;
    font-size: 0.76rem; color: var(--live);
    background: var(--live-soft); border-radius: 999px; padding: 0.2rem 0.6rem;
    transition: background 0.3s, color 0.3s;
  }
  .panel .pulse { width: 0.42rem; height: 0.42rem; border-radius: 50%; background: currentColor; animation: ping 2.2s ease-out infinite; }
  .panel.stale .status { color: var(--stale); background: var(--stale-soft); }
  .panel.stale .pulse { animation: none; }
  .panel.alert .status { color: var(--alert); background: var(--alert-soft); }

  .panel .range-note { font-size: 0.74rem; color: var(--alert); }
  .panel .range-note[hidden] { display: none; }

  .panel .expand-hint { display: flex; align-items: center; gap: 0.35rem; font-size: 0.72rem; color: var(--ink-soft); letter-spacing: 0.03em; }
  .panel .chev { width: 12px; height: 12px; transition: transform 0.3s var(--ease); }
  .panel.expanded .chev { transform: rotate(180deg); }

  .chart-wrap { display: grid; grid-template-rows: 0fr; transition: grid-template-rows 0.38s var(--ease), margin-top 0.38s var(--ease); }
  .chart-wrap > div { overflow: hidden; min-height: 0; }
  .panel.expanded .chart-wrap { grid-template-rows: 1fr; margin-top: 0.6rem; }
  .panel .chart { display: block; width: 100%; height: 280px; border: 1px solid var(--hairline); border-radius: 10px; background: var(--panel); }

  #empty {
    display: none;
    text-align: center; padding: 3rem 1.25rem;
    color: var(--ink-soft);
    background: var(--panel); border: 1px dashed var(--hairline); border-radius: var(--radius);
  }
  #empty .empty-icon { width: 56px; height: 56px; margin: 0 auto 0.9rem; border-radius: 16px; background: var(--live-soft); color: var(--live); display: grid; place-items: center; animation: float 3.4s ease-in-out infinite; }
  #empty .empty-icon svg { width: 30px; height: 30px; }

  /* ---------- popup questions ---------- */
  #selection-overlay {
    position: fixed; inset: 0; z-index: 20;
    display: flex; align-items: center; justify-content: center;
    background: rgba(27, 36, 48, 0.5);
    -webkit-backdrop-filter: blur(4px); backdrop-filter: blur(4px);
    visibility: hidden; opacity: 0; pointer-events: none;
    transition: opacity 0.22s, visibility 0.22s;
  }
  #selection-overlay.open { visibility: visible; opacity: 1; pointer-events: auto; }

  #selection-box {
    background: var(--panel);
    border-radius: 20px;
    padding: 1.5rem;
    width: calc(100% - 2rem); max-width: 440px; max-height: 88vh; overflow-y: auto;
    box-shadow: 0 24px 70px rgba(0, 0, 0, 0.28);
    transform: translateY(14px) scale(0.98);
    transition: transform 0.3s var(--ease);
  }
  #selection-overlay.open #selection-box { transform: none; }

  #selection-prompt {
    font-family: 'Source Serif 4', Georgia, 'Times New Roman', serif;
    font-size: 1.15rem; line-height: 1.35;
    margin-bottom: 1.1rem;
  }

  .selection-option {
    display: block; width: 100%; text-align: left;
    padding: 0.8rem 1rem; margin-bottom: 0.5rem;
    background: var(--bg);
    border: 1px solid var(--hairline); border-radius: 12px;
    color: var(--ink);
    font-family: inherit; font-size: 0.95rem;
    cursor: pointer;
    transition: border-color 0.18s, background 0.18s, transform 0.12s;
  }
  .selection-option:hover { border-color: var(--live); background: var(--live-soft); }
  .selection-option:active { transform: scale(0.985); }
  .selection-option.ghost { background: transparent; color: var(--ink-soft); text-align: center; }

  .search-wrap { margin-bottom: 0.75rem; }
  #sel-search {
    width: 100%;
    font-family: inherit; font-size: 1rem;
    padding: 0.85rem 1rem;
    border: 1.5px solid var(--hairline); border-radius: 12px;
    background: var(--bg); color: var(--ink);
    outline: none;
    transition: border-color 0.2s, box-shadow 0.2s, background 0.2s;
  }
  #sel-search:focus { border-color: var(--live); background: #fff; box-shadow: 0 0 0 4px rgba(31, 111, 120, 0.14); }

  .results { display: none; margin-top: 0.5rem; max-height: 240px; overflow-y: auto; background: #fff; border: 1px solid var(--hairline); border-radius: 12px; }
  .results.open { display: block; animation: drop 0.2s var(--ease); }
  .result {
    display: flex; justify-content: space-between; align-items: center; gap: 0.75rem;
    width: 100%; text-align: left;
    padding: 0.75rem 1rem;
    background: #fff; border: 0; border-bottom: 1px solid var(--hairline);
    font-family: inherit; font-size: 0.95rem; color: var(--ink);
    cursor: pointer;
    transition: background 0.12s;
  }
  .result:last-child { border-bottom: 0; }
  .result:hover, .result.active { background: var(--live-soft); }
  .result mark { background: transparent; color: var(--live); font-weight: 600; text-decoration: underline; text-underline-offset: 3px; }
  .r-hint { font-size: 0.75rem; color: var(--ink-soft); white-space: nowrap; }
  .result.none { display: block; color: var(--ink-soft); cursor: default; }
  .result.none:hover { background: #fff; }

  /* ---------- motion ---------- */
  @keyframes rise  { from { opacity: 0; transform: translateY(12px) scale(0.985); } to { opacity: 1; transform: none; } }
  @keyframes leave { to { opacity: 0; transform: scale(0.94); } }
  @keyframes tick  { 0% { color: var(--live); transform: translateY(-3px); } 100% { color: inherit; transform: none; } }
  @keyframes ping  { 0% { box-shadow: 0 0 0 0 rgba(31, 111, 120, 0.45); } 70%, 100% { box-shadow: 0 0 0 7px rgba(31, 111, 120, 0); } }
  @keyframes rec-pulse { 50% { opacity: 0.35; } }
  @keyframes drop  { from { opacity: 0; transform: translateY(-6px); } to { opacity: 1; transform: none; } }
  @keyframes float { 50% { transform: translateY(-5px); } }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation: none !important; transition-duration: 0.01ms !important; }
  }

  /* ---------- phones ---------- */
  @media (max-width: 640px) {
    body { padding: 1.1rem 0.85rem 2.5rem; }
    header { margin-bottom: 1.1rem; padding-bottom: 1rem; }
    h1 { font-size: 1.4rem; }
    .brand-mark { width: 36px; height: 36px; border-radius: 11px; }
    .header-right { width: 100%; justify-content: space-between; }
    #add-sensor { flex: 1 1 auto; }

    #recorder { padding: 1rem 1rem 1rem 1.25rem; gap: 0.85rem; }
    .rec-group { width: 100%; }
    #rec-toggle, #rec-download { width: 100%; }
    .rec-field { flex: 1 1 100%; flex-wrap: wrap; }
    .rec-field select, .rec-field.grow select { width: 100%; max-width: 100%; flex: 1 1 100%; font-size: 0.95rem; padding: 0.6rem 0.7rem; }
    #rec-status { width: 100%; }

    #grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.7rem; }
    .panel { padding: 0.95rem 0.95rem 0.85rem; gap: 0.35rem; }
    .panel .num { font-size: clamp(1.5rem, 7.4vw, 1.95rem); }
    .panel .unit { font-size: 0.85rem; margin-left: 0.15rem; }
    .panel .measurement { font-size: 0.92rem; }
    .panel .status { font-size: 0.7rem; padding: 0.18rem 0.5rem; }
    .icon-tile { width: 36px; height: 36px; border-radius: 11px; }
    .icon-tile svg { width: 21px; height: 21px; }
    .panel .chart { height: 220px; }

    #selection-overlay { align-items: flex-end; }
    #selection-box { width: 100%; max-width: none; border-radius: 22px 22px 0 0; padding: 1.35rem 1.1rem 1.6rem; transform: translateY(40px); }
    #sel-search { font-size: 1.05rem; }
    .result { padding: 0.9rem 1rem; }
  }

  @media (max-width: 359px) {
    #grid { grid-template-columns: minmax(0, 1fr); }
  }
</style>
</head>
<body>

<header>
  <div class="brand">
    <span class="brand-mark"><svg viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16 3.5l11 6v13l-11 6-11-6v-13z"/><path d="M16 15.5v13M16 15.5l-11-6M16 15.5l11-6"/></svg></span>
    <h1>MulseCube</h1>
  </div>
  <div class="header-right">
    <span id="summary">Waiting for readings&hellip;</span>
    <button id="add-sensor" class="btn" type="button"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M8 3v10M3 8h10"/></svg>Add sensor manually</button>
  </div>
</header>

<section id="recorder">
  <div class="rec-group">
    <button id="rec-toggle" class="btn" type="button"><span class="dot"></span><span id="rec-toggle-label">Record</span></button>
    <label class="rec-field">Save every
      <select id="rec-interval">
        <option value="2">2 seconds</option>
        <option value="5">5 seconds</option>
        <option value="10" selected>10 seconds</option>
        <option value="30">30 seconds</option>
        <option value="60">1 minute</option>
        <option value="300">5 minutes</option>
      </select>
    </label>
    <span id="rec-status">Not recording</span>
  </div>
  <div class="rec-group">
    <label class="rec-field grow">Recording
      <select id="rec-session"><option value="">None yet</option></select>
    </label>
    <button id="rec-download" class="btn primary" type="button" disabled><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.5v8M4.8 7.6L8 10.8l3.2-3.2M3 13.5h10"/></svg>Download Excel</button>
    <span id="rec-message"></span>
  </div>
</section>

<div id="grid"></div>
<div id="empty">
  <div class="empty-icon"><svg viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16 3.5l11 6v13l-11 6-11-6v-13z"/><path d="M16 15.5v13M16 15.5l-11-6M16 15.5l11-6"/></svg></div>
  No sensors reporting yet. Plug a sensor in, or press &ldquo;Add sensor manually&rdquo;, to see live values here.
</div>

<div id="selection-overlay">
  <div id="selection-box" role="dialog" aria-modal="true" aria-labelledby="selection-prompt">
    <div id="selection-prompt"></div>
    <div id="selection-options"></div>
  </div>
</div>

<script>
  const STALE_AFTER_SECONDS = 10;

  // Measurement types whose graph zooms in on the actual readings instead of
  // stretching to the sensor's full rated range (which would flatten them).
  const ZOOMED_TYPES = ['temperature'];
  // Smallest temperature span the zoomed graph will show, in degrees. Smaller =
  // more zoomed in. With a ~230px tall plot, 4 degrees gives ~40px per degree.
  const ZOOMED_MIN_SPAN = 4;
  const expandedPanels = new Set();

  function niceNumber(value, round) {
    if (value === 0) return 0;
    const exponent = Math.floor(Math.log10(Math.abs(value)));
    const fraction = Math.abs(value) / Math.pow(10, exponent);
    let niceFraction;
    if (round) {
      if (fraction < 1.5) niceFraction = 1;
      else if (fraction < 3) niceFraction = 2;
      else if (fraction < 7) niceFraction = 5;
      else niceFraction = 10;
    } else {
      if (fraction <= 1) niceFraction = 1;
      else if (fraction <= 2) niceFraction = 2;
      else if (fraction <= 5) niceFraction = 5;
      else niceFraction = 10;
    }
    return niceFraction * Math.pow(10, exponent);
  }

  function niceTicks(min, max, tickCount) {
    const range = niceNumber(max - min, false) || 1;
    const step = niceNumber(range / (tickCount - 1), true) || 1;
    const niceMin = Math.floor(min / step) * step;
    const niceMax = Math.ceil(max / step) * step;
    const ticks = [];
    for (let v = niceMin; v <= niceMax + step * 0.5; v += step) {
      ticks.push(Math.round(v * 10000) / 10000);
    }
    return ticks;
  }

  // Like niceTicks, but never widens the axis: it only picks round-numbered
  // gridlines that fall inside [min, max]. Used for the zoomed graphs.
  function ticksWithin(min, max, tickCount) {
    const step = niceNumber((max - min) / (tickCount - 1), true) || 1;
    const first = Math.ceil(min / step);
    const last = Math.floor(max / step);
    const ticks = [];
    for (let i = first; i <= last; i++) {
      ticks.push(Math.round(i * step * 10000) / 10000);
    }
    return ticks.length >= 2 ? ticks : [min, max];
  }

  function formatSecondsAgo(seconds) {
    if (seconds <= 0) return 'now';
    if (seconds < 60) return `-${Math.round(seconds)}s`;
    const mins = Math.floor(seconds / 60);
    const secs = Math.round(seconds % 60);
    return secs ? `-${mins}m${secs}s` : `-${mins}m`;
  }

  function drawLineChart(canvas, points, minRange, maxRange, unit, type) {
    const ctx = canvas.getContext('2d');
    canvas.width = canvas.clientWidth;
    canvas.height = canvas.clientHeight;
    const width = canvas.width;
    const height = canvas.height;
    ctx.clearRect(0, 0, width, height);

    const padding = { top: 16, right: 24, bottom: 32, left: 56 };
    const plotWidth = width - padding.left - padding.right;
    const plotHeight = height - padding.top - padding.bottom;

    if (!points || points.length < 2) {
      ctx.fillStyle = '#5B6472';
      ctx.font = '12px "IBM Plex Sans", system-ui, sans-serif';
      ctx.fillText('Not enough data yet', padding.left, height / 2);
      return;
    }

    const values = points.map(p => p.value);
    const hasRange = (minRange !== null && minRange !== undefined && maxRange !== null && maxRange !== undefined);

    const dataMin = Math.min(...values);
    const dataMax = Math.max(...values);
    const zoomed = ZOOMED_TYPES.includes(type);

    let axisMin, axisMax, yTicks, tickMin, tickMax;
    if (zoomed) {
      // Fit the axis to the readings themselves (never narrower than
      // ZOOMED_MIN_SPAN), so a one-degree change is clearly visible.
      const center = (dataMin + dataMax) / 2;
      const span = Math.max(dataMax - dataMin, ZOOMED_MIN_SPAN);
      axisMin = center - span / 2 - span * 0.15;
      axisMax = center + span / 2 + span * 0.15;
      yTicks = ticksWithin(axisMin, axisMax, 5);
      tickMin = axisMin;
      tickMax = axisMax;
    } else {
      // Everything else (e.g. humidity) keeps the full rated range in view.
      axisMin = hasRange ? Math.min(dataMin, minRange) : dataMin;
      axisMax = hasRange ? Math.max(dataMax, maxRange) : dataMax;
      const spread = (axisMax - axisMin) || 1;
      axisMin -= spread * 0.12;
      axisMax += spread * 0.12;
      yTicks = niceTicks(axisMin, axisMax, 5);
      tickMin = yTicks[0];
      tickMax = yTicks[yTicks.length - 1];
    }

    function yFor(v) {
      return padding.top + plotHeight - ((v - tickMin) / (tickMax - tickMin)) * plotHeight;
    }

    // This is what makes the graph "zoom out" over time - the visible time
    // span is however much real history exists so far (up to ~4 minutes),
    // not a fixed window, so it fills in and widens as more data arrives.
    const newestTime = points[points.length - 1].timestamp;
    const oldestTime = points[0].timestamp;
    const timeSpan = Math.max(newestTime - oldestTime, 1);

    function xFor(t) {
      return padding.left + ((t - oldestTime) / timeSpan) * plotWidth;
    }

    // Y-axis gridlines and numeric labels
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    ctx.font = '11px "IBM Plex Mono", ui-monospace, monospace';
    yTicks.forEach(tick => {
      const y = yFor(tick);
      ctx.strokeStyle = '#E7E8E2';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padding.left, y);
      ctx.lineTo(width - padding.right, y);
      ctx.stroke();
      ctx.fillStyle = '#5B6472';
      ctx.fillText(String(tick), padding.left - 8, y);
    });

    // X-axis time labels, relative to the most recent reading
    const xTickCount = 4;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    for (let i = 0; i <= xTickCount; i++) {
      const t = oldestTime + (timeSpan * i / xTickCount);
      const x = xFor(t);
      ctx.fillStyle = '#5B6472';
      ctx.fillText(formatSecondsAgo(newestTime - t), x, padding.top + plotHeight + 8);
    }

    // Axis titles
    ctx.save();
    ctx.translate(14, padding.top + plotHeight / 2);
    ctx.rotate(-Math.PI / 2);
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = '#1B2430';
    ctx.font = '10px "IBM Plex Sans", system-ui, sans-serif';
    ctx.fillText(unit || 'value', 0, 0);
    ctx.restore();

    ctx.textAlign = 'center';
    ctx.fillStyle = '#1B2430';
    ctx.font = '10px "IBM Plex Sans", system-ui, sans-serif';
    ctx.fillText('time', padding.left + plotWidth / 2, height - 8);

    // Expected min/max drawn as explicit labeled limit lines, not just a shaded band
    if (hasRange) {
      [{ v: minRange, label: 'min' }, { v: maxRange, label: 'max' }].forEach(({ v, label }) => {
        if (v < tickMin || v > tickMax) {
          // Zoomed in past this limit: keep it on the graph as an edge note
          const above = v > tickMax;
          ctx.fillStyle = '#A8672B';
          ctx.font = '10px \\"IBM Plex Mono\\", ui-monospace, monospace';
          ctx.textAlign = 'right';
          ctx.textBaseline = above ? 'top' : 'bottom';
          ctx.fillText(`${above ? '\\u25b2' : '\\u25bc'} ${label} ${v} (off scale)`,
                       width - padding.right - 4,
                       above ? padding.top + 4 : padding.top + plotHeight - 4);
          return;
        }

        const y = yFor(v);
        ctx.strokeStyle = '#A8672B';
        ctx.setLineDash([5, 4]);
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(padding.left, y);
        ctx.lineTo(width - padding.right, y);
        ctx.stroke();
        ctx.setLineDash([]);

        ctx.fillStyle = '#A8672B';
        ctx.font = '10px "IBM Plex Mono", ui-monospace, monospace';
        ctx.textAlign = 'left';
        ctx.textBaseline = label === 'min' ? 'top' : 'bottom';
        ctx.fillText(`${label} ${v}`, width - padding.right - 66, y + (label === 'min' ? 3 : -3));
      });
    }

    // The actual data line
    ctx.strokeStyle = '#1F6F78';
    ctx.lineWidth = 2;
    ctx.beginPath();
    points.forEach((p, i) => {
      const x = xFor(p.timestamp);
      const y = yFor(p.value);
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.stroke();

    const lastX = xFor(newestTime);
    const lastY = yFor(points[points.length - 1].value);
    ctx.fillStyle = '#1F6F78';
    ctx.beginPath();
    ctx.arc(lastX, lastY, 3.5, 0, Math.PI * 2);
    ctx.fill();

    // Axis lines
    ctx.strokeStyle = '#5B6472';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padding.left, padding.top);
    ctx.lineTo(padding.left, padding.top + plotHeight);
    ctx.lineTo(padding.left + plotWidth, padding.top + plotHeight);
    ctx.stroke();
  }

  async function loadHistoryAndDraw(model, type, canvas, minRange, maxRange, unit) {
    try {
      const res = await fetch(`/api/history?model=${encodeURIComponent(model)}&type=${encodeURIComponent(type)}`);
      const points = await res.json();
      drawLineChart(canvas, points, minRange, maxRange, UNIT_DISPLAY[unit] || unit, type);
    } catch (e) {
      // ignore transient errors
    }
  }

  // ---- Sensor pictures (drawn here as simple icons, so nothing is downloaded) ----
  const ICON_CLIMATE = '<path d="M11 19.2V7a3 3 0 0 1 6 0v12.2a5 5 0 1 1-6 0z"/><path d="M14 11v10"/><circle cx="14" cy="23" r="1.7" fill="currentColor" stroke="none"/><path d="M24 12.5c-2.2 2.9-3.8 4.8-3.8 6.8a3.8 3.8 0 0 0 7.6 0c0-2-1.6-3.9-3.8-6.8z"/>';
  const ICON_PROBE = '<g transform="rotate(45 16 16)"><rect x="12.6" y="2.5" width="6.8" height="16" rx="3.4"/><path d="M16 18.5V29.5"/><path d="M14.4 7.5h3.2M14.4 11h3.2"/></g>';
  const ICON_SUN = '<circle cx="16" cy="16" r="5.4"/><path d="M16 3.8v3M16 25.2v3M3.8 16h3M25.2 16h3M7.4 7.4l2.1 2.1M22.5 22.5l2.1 2.1M24.6 7.4l-2.1 2.1M9.5 22.5l-2.1 2.1"/>';
  const ICON_GAS = '<circle cx="16" cy="16" r="11.5"/><circle cx="16" cy="16" r="7.4" stroke-dasharray="2 2.6"/><circle cx="13.5" cy="16" r="2.5"/><circle cx="18.5" cy="16" r="2.5"/>';
  const ICON_CHIP = '<rect x="9" y="9" width="14" height="14" rx="2.6"/><path d="M13 5v4M19 5v4M13 23v4M19 23v4M5 13h4M5 19h4M23 13h4M23 19h4"/>';

  function sensorIcon(model) {
    const m = String(model).toUpperCase();
    let body = ICON_CHIP;
    if (m.startsWith('DHT')) body = ICON_CLIMATE;
    else if (m.startsWith('DS18')) body = ICON_PROBE;
    else if (m.startsWith('LTR')) body = ICON_SUN;
    else if (m.startsWith('MQ')) body = ICON_GAS;
    return '<svg viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + '</svg>';
  }

  const UNIT_DISPLAY = {'Cel': '°C'};

  function esc(text) {
    return String(text).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
  }

  // ---- Popup questions ----
  const popup = {signature: ''};

  function closePopup() {
    document.getElementById('selection-overlay').classList.remove('open');
    popup.signature = '';
  }

  async function answerSelection(requestId, choice) {
    closePopup();
    await fetch('/api/selection-answer', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({request_id: requestId, choice: choice})
    });
  }

  function buildChoices(container, requestId, options) {
    options.forEach(option => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'selection-option' + ((option === 'Cancel' || option.startsWith('Skip')) ? ' ghost' : '');
      btn.textContent = option;
      btn.onclick = () => answerSelection(requestId, option);
      container.appendChild(btn);
    });
  }

  // A box to type in. Nothing is listed until something is typed; then every option whose
  // number contains what was typed is shown (typing 1 lists 12, 13, 16 ... and 21).
  function buildSearch(container, requestId, options) {
    container.innerHTML =
      '<div class="search-wrap">' +
        '<input id="sel-search" type="text" inputmode="numeric" autocomplete="off" spellcheck="false" ' +
          'placeholder="Type a pin number, for example 12" aria-label="Search for a GPIO pin">' +
        '<div id="sel-results" class="results" role="listbox"></div>' +
      '</div>' +
      '<button type="button" class="selection-option ghost" id="sel-cancel">Cancel</button>';

    const input = container.querySelector('#sel-search');
    const results = container.querySelector('#sel-results');
    let shown = [];
    let active = -1;

    function render() {
      const query = input.value.replace(/[^0-9]/g, '');
      results.innerHTML = '';
      shown = [];
      active = -1;
      if (!query) { results.classList.remove('open'); return; }

      shown = options
        .filter(o => String(o.value).includes(query))
        .sort((a, b) => {
          const aStarts = String(a.value).startsWith(query) ? 0 : 1;
          const bStarts = String(b.value).startsWith(query) ? 0 : 1;
          return aStarts - bStarts || Number(a.value) - Number(b.value);
        });

      if (shown.length === 0) {
        const none = document.createElement('div');
        none.className = 'result none';
        none.textContent = 'No free pin matches ' + query;
        results.appendChild(none);
      }
      shown.forEach((o, i) => {
        const value = String(o.value);
        const at = value.indexOf(query);
        const label = String(o.label).startsWith('GPIO')
          ? 'GPIO' + esc(value.slice(0, at)) + '<mark>' + esc(query) + '</mark>' + esc(value.slice(at + query.length))
          : esc(o.label);
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'result';
        row.setAttribute('role', 'option');
        row.innerHTML = '<span class="r-label">' + label + '</span><span class="r-hint">' + esc(o.hint || '') + '</span>';
        row.addEventListener('click', () => answerSelection(requestId, o.value));
        results.appendChild(row);
      });
      results.classList.add('open');
    }

    function highlight(delta) {
      if (!shown.length) return;
      active = (active + delta + shown.length) % shown.length;
      Array.from(results.querySelectorAll('.result')).forEach((row, i) => row.classList.toggle('active', i === active));
      const row = results.querySelectorAll('.result')[active];
      if (row && row.scrollIntoView) row.scrollIntoView({block: 'nearest'});
    }

    input.addEventListener('input', render);
    input.addEventListener('keydown', e => {
      if (e.key === 'ArrowDown') { e.preventDefault(); highlight(1); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); highlight(-1); }
      else if (e.key === 'Enter') {
        e.preventDefault();
        const pick = shown[active >= 0 ? active : 0];
        if (pick) answerSelection(requestId, pick.value);
      } else if (e.key === 'Escape') { input.value = ''; render(); }
    });
    container.querySelector('#sel-cancel').addEventListener('click', () => answerSelection(requestId, 'Cancel'));
  }

  async function checkPendingSelections() {
    let pending;
    try {
      const res = await fetch('/api/pending-selections');
      pending = await res.json();
    } catch (e) {
      return;
    }

    const overlay = document.getElementById('selection-overlay');
    const ids = Object.keys(pending);
    if (ids.length === 0) { closePopup(); return; }

    const requestId = ids[0];
    const entry = pending[requestId];
    const signature = requestId + '|' + entry.prompt + '|' + JSON.stringify(entry.options);
    if (popup.signature === signature && overlay.classList.contains('open')) return;   // already showing it: leave it alone, so typing isn't wiped

    popup.signature = signature;
    document.getElementById('selection-prompt').textContent = entry.prompt;
    const container = document.getElementById('selection-options');
    container.innerHTML = '';
    if (entry.kind === 'search') buildSearch(container, requestId, entry.options);
    else buildChoices(container, requestId, entry.options);
    overlay.classList.add('open');
    if (entry.kind === 'search') {
      setTimeout(() => { const box = document.getElementById('sel-search'); if (box) box.focus(); }, 80);
    }
  }

  // ---- Live panels: each one is created once and then updated in place, so only a new
  // ---- panel animates, and a value that changes can flash. ----
  const panelEls = new Map();

  function createPanel(key, model, type) {
    const el = document.createElement('div');
    el.className = 'panel';
    el.setAttribute('role', 'button');
    el.tabIndex = 0;
    el.innerHTML =
      '<div class="panel-top">' +
        '<div class="titles"><div class="port-label">' + esc(model) + '</div>' +
        '<div class="measurement">' + esc(type.replace(/_/g, ' ')) + '</div></div>' +
        '<div class="icon-tile">' + sensorIcon(model) + '</div>' +
      '</div>' +
      '<div class="value"><span class="num"></span><span class="unit"></span></div>' +
      '<div class="range-note" hidden></div>' +
      '<div class="status"><span class="pulse"></span><span class="status-text"></span></div>' +
      '<div class="expand-hint"><svg class="chev" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 4.5L6 8l3.5-3.5"/></svg><span class="hint-text">tap for graph</span></div>' +
      '<div class="chart-wrap"><div><canvas class="chart"></canvas></div></div>';

    const entry = {
      el, model, type, info: {},
      value: el.querySelector('.value'),
      num: el.querySelector('.num'),
      unit: el.querySelector('.unit'),
      note: el.querySelector('.range-note'),
      statusText: el.querySelector('.status-text'),
      hint: el.querySelector('.hint-text'),
      canvas: el.querySelector('canvas.chart'),
      hasValue: false,
    };
    const toggle = () => togglePanel(key);
    el.addEventListener('click', toggle);
    el.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } });
    return entry;
  }

  function applyExpanded(entry, key) {
    const open = expandedPanels.has(key);
    entry.el.classList.toggle('expanded', open);
    entry.el.setAttribute('aria-expanded', open ? 'true' : 'false');
    entry.hint.textContent = open ? 'tap to hide graph' : 'tap for graph';
    if (open) loadHistoryAndDraw(entry.model, entry.type, entry.canvas, entry.info.min, entry.info.max, entry.info.unit);
  }

  function togglePanel(key) {
    const entry = panelEls.get(key);
    if (!entry) return;
    if (expandedPanels.has(key)) expandedPanels.delete(key); else expandedPanels.add(key);
    applyExpanded(entry, key);
  }

  function formatValue(info) {
    if (info.unit === 'bool') return [Number(info.value) === 1 ? 'Detected' : 'Not detected', ''];
    return [String(info.value), UNIT_DISPLAY[info.unit] || info.unit || ''];
  }

  async function refresh() {
    let data;
    try {
      const res = await fetch('/api/latest');
      data = await res.json();
    } catch (e) {
      return;
    }

    const grid = document.getElementById('grid');
    const empty = document.getElementById('empty');
    const summary = document.getElementById('summary');
    const seen = new Set();
    let panelCount = 0;
    let liveCount = 0;

    for (const [model, measurements] of Object.entries(data)) {
      for (const [type, info] of Object.entries(measurements)) {
        const key = `${model}|${type}`;
        seen.add(key);
        panelCount++;

        let entry = panelEls.get(key);
        if (!entry) {
          entry = createPanel(key, model, type);
          entry.el.style.animationDelay = Math.min(panelCount - 1, 8) * 60 + 'ms';
          grid.appendChild(entry.el);
          panelEls.set(key, entry);
          if (expandedPanels.has(key)) applyExpanded(entry, key);
        }
        entry.info = {min: info.min, max: info.max, unit: info.unit};

        const age = info.age;      // computed by the Pi, not the browser's clock
        const stale = age > STALE_AFTER_SECONDS;
        const isBoolean = info.unit === 'bool';
        const detected = isBoolean && Number(info.value) === 1;
        const hasRange = (info.min !== null && info.min !== undefined && info.max !== null && info.max !== undefined);
        const outOfRange = !isBoolean && hasRange && (Number(info.value) < info.min || Number(info.value) > info.max);
        if (!stale) liveCount++;

        entry.el.classList.toggle('stale', stale);
        entry.el.classList.toggle('alert', !stale && (detected || outOfRange));

        const [numText, unitText] = formatValue(info);
        if (entry.num.textContent !== numText) {
          entry.num.textContent = numText;
          if (entry.hasValue) {
            entry.value.classList.remove('tick');
            void entry.value.offsetWidth;          // restart the animation
            entry.value.classList.add('tick');
          }
        }
        entry.hasValue = true;
        if (entry.unit.textContent !== unitText) entry.unit.textContent = unitText;

        if (outOfRange) {
          entry.note.textContent = `Outside expected range (${info.min}\\u2013${info.max}${UNIT_DISPLAY[info.unit] || info.unit})`;
          entry.note.hidden = false;
        } else {
          entry.note.hidden = true;
        }

        const statusText = stale ? 'No recent data' : 'Live \\u00b7 ' + Math.round(age) + 's ago';
        if (entry.statusText.textContent !== statusText) entry.statusText.textContent = statusText;

        if (expandedPanels.has(key)) {
          loadHistoryAndDraw(model, type, entry.canvas, info.min, info.max, info.unit);
        }
      }
    }

    for (const [key, entry] of Array.from(panelEls.entries())) {
      if (!seen.has(key)) {
        panelEls.delete(key);
        expandedPanels.delete(key);
        entry.el.classList.add('leaving');
        setTimeout(() => entry.el.remove(), 280);
      }
    }

    empty.style.display = panelCount === 0 ? 'block' : 'none';
    summary.textContent = panelCount === 0
      ? 'Waiting for readings\\u2026'
      : `${liveCount} of ${panelCount} reading${panelCount === 1 ? '' : 's'} live`;
  }

  document.getElementById('add-sensor').addEventListener('click', async () => {
    try {
      await fetch('/api/manual-add', {method: 'POST'});
    } catch (e) { /* ignore */ }
  });

  // ---- Recording and Excel download ----
  const rec = {recording: false, sessionId: null, userPicked: false, sessionIds: 'none', busy: false};
  const recEl = {
    box: document.getElementById('recorder'),
    toggle: document.getElementById('rec-toggle'),
    toggleLabel: document.getElementById('rec-toggle-label'),
    interval: document.getElementById('rec-interval'),
    status: document.getElementById('rec-status'),
    session: document.getElementById('rec-session'),
    download: document.getElementById('rec-download'),
    message: document.getElementById('rec-message'),
  };

  function recSay(text, isError) {
    recEl.message.textContent = text || '';
    recEl.message.className = isError ? 'error' : '';
  }

  function formatDuration(seconds) {
    seconds = Math.max(0, Math.round(seconds));
    const pad = n => String(n).padStart(2, '0');
    return pad(Math.floor(seconds / 3600)) + ':' + pad(Math.floor((seconds % 3600) / 60)) + ':' + pad(seconds % 60);
  }

  function describeSession(s) {
    const length = s.recording ? 'recording now'
      : (s.last_ts ? formatDuration(s.last_ts - s.started) : 'no data');
    return s.name + ' \u00b7 ' + s.sample_count + ' sample' + (s.sample_count === 1 ? '' : 's') + ' \u00b7 ' + length;
  }

  async function recFetch(url, options) {
    const res = await fetch(url, options);
    let body = null;
    try { body = await res.json(); } catch (e) { /* not JSON */ }
    return {ok: res.ok, body: body};
  }

  async function refreshRecorder() {
    let status, sessions;
    try {
      status = await recFetch('/api/recording');
      sessions = await recFetch('/api/recordings');
    } catch (e) {
      return;                                   // server unreachable: leave the display as it is
    }

    if (!status.ok) {
      recEl.status.textContent = 'Recording unavailable';
      recEl.toggle.disabled = true;
      recEl.download.disabled = true;
      recSay(status.body && status.body.error ? status.body.error : '', true);
      return;
    }

    const s = status.body;
    rec.recording = !!s.recording;
    recEl.box.classList.toggle('recording', rec.recording);
    recEl.toggleLabel.textContent = rec.recording ? 'Stop recording' : 'Record';
    recEl.interval.disabled = rec.recording;
    recEl.toggle.disabled = rec.busy;

    if (rec.recording) {
      recEl.status.textContent = 'Recording ' + formatDuration(s.elapsed) + ' \u00b7 '
        + s.samples + ' sample' + (s.samples === 1 ? '' : 's');
      if (rec.sessionId !== s.session_id) { rec.sessionId = s.session_id; rec.userPicked = false; }
      if (Array.from(recEl.interval.options).some(o => o.value === String(s.interval))) {
        recEl.interval.value = String(s.interval);
      }
    } else {
      recEl.status.textContent = 'Not recording';
      rec.sessionId = null;
    }
    if (s.error) recSay('Problem saving readings: ' + s.error, true);

    const list = sessions.ok ? sessions.body : [];
    if (!list.length) {
      if (rec.sessionIds !== 'none') {
        recEl.session.innerHTML = '<option value="">None yet</option>';
        rec.sessionIds = 'none';
      }
    } else {
      const ids = list.map(x => x.id).join(',');
      if (ids !== rec.sessionIds) {
        const previous = recEl.session.value;
        recEl.session.innerHTML = '';
        list.forEach(x => {
          const option = document.createElement('option');
          option.value = String(x.id);
          option.textContent = describeSession(x);
          recEl.session.appendChild(option);
        });
        rec.sessionIds = ids;
        const keep = rec.userPicked && list.some(x => String(x.id) === previous);
        recEl.session.value = keep ? previous
          : (rec.sessionId ? String(rec.sessionId) : String(list[0].id));
      } else {
        Array.from(recEl.session.options).forEach((option, i) => { option.textContent = describeSession(list[i]); });
      }
    }
    recEl.download.disabled = rec.busy || !recEl.session.value;
  }

  recEl.session.addEventListener('change', () => {
    rec.userPicked = true;
    recEl.download.disabled = rec.busy || !recEl.session.value;
  });

  recEl.toggle.addEventListener('click', async () => {
    if (rec.busy) return;
    rec.busy = true;
    recEl.toggle.disabled = true;
    recSay('');
    try {
      const headers = {'Content-Type': 'application/json'};
      const result = rec.recording
        ? await recFetch('/api/recording/stop', {method: 'POST', headers: headers, body: '{}'})
        : await recFetch('/api/recording/start', {method: 'POST', headers: headers,
            body: JSON.stringify({interval: Number(recEl.interval.value)})});
      if (!result.ok) recSay(result.body && result.body.error ? result.body.error : 'That did not work.', true);
    } catch (e) {
      recSay('Could not reach the dashboard server.', true);
    }
    rec.busy = false;
    await refreshRecorder();
  });

  recEl.download.addEventListener('click', async () => {
    const id = recEl.session.value;
    if (!id || rec.busy) return;
    rec.busy = true;
    recEl.download.disabled = true;
    recSay('Preparing the Excel file...');
    try {
      const res = await fetch('/api/recordings/' + id + '/export.xlsx');
      if (!res.ok) {
        let message = 'The download failed.';
        try { const body = await res.json(); if (body.error) message = body.error; } catch (e) { /* keep default */ }
        recSay(message, true);
      } else {
        const blob = await res.blob();
        const disposition = res.headers.get('Content-Disposition') || '';
        let name = 'mulsecube.xlsx';
        const at = disposition.indexOf('filename=');
        if (at !== -1) name = disposition.slice(at + 9).split(';')[0].split('"').join('').trim();
        const url = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = url;
        link.download = name;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 10000);
        recSay('Downloaded ' + name);
      }
    } catch (e) {
      recSay('Could not reach the dashboard server.', true);
    }
    rec.busy = false;
    recEl.download.disabled = !recEl.session.value;
  });

  refreshRecorder();
  setInterval(refreshRecorder, 1000);

  refresh();
  setInterval(refresh, 2000);
  checkPendingSelections();
  setInterval(checkPendingSelections, 1500);
</script>

</body>
</html>
"""

def _listen_host():
    """
    '::' accepts both IPv6 and IPv4 connections (on Linux), so the dashboard opens
    whether a browser resolves pi5.local to an IPv6 or an IPv4 address. If this
    system can't do that, fall back to IPv4 only, as before.
    """
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::", 0))
            if probe.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 0:
                return "::"
    except (OSError, AttributeError):
        pass
    return "0.0.0.0"


def serve():
    host = _listen_host()
    try:
        app.run(host=host, port=5000)
    except OSError:
        if host == "0.0.0.0":
            raise
        print("Could not listen on IPv6 - falling back to IPv4 only.")
        app.run(host="0.0.0.0", port=5000)


if __name__ == "__main__":
    serve()
