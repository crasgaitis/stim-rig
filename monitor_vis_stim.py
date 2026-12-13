"""
browser-based visual stimuli for receptive-field hotspot mapping 

  python monitor_vis_stim.py
  Bat monitor : open http://localhost:5000/stim 
  Control     : open http://localhost:5000/control

Keys (on the control page)
  0  manual mode       arrows move the square on the grid;
                       HOLD Shift -> white square,
                       HOLD / (the ?/ key) -> black square
                       
  1  automatic sparse noise
  2  motion noise      (a square drifts across the field in a random direction)
  3  white full-screen flash (once)
  4  black full-screen flash (once)
  
  P  play / pause      (modes 1 and 2)
  V  show / hide hotspot overlay on the grid
  Space   mark a hotspot (any mode)
  
  = / -   increase / decrease square size
  
  Output is saved locally, and copied to SERVER_DIR with the "Copy to server" button and on exit.
  Output explained:
    hotpots_<timestamp>.csv : time, t_s, mode, azimuth_deg, elevation_deg, color, size_deg
    stimuli_<timestamp>.csv  : every stimulus onset/offset (for aligning with recordings later)
"""

import atexit
import csv
import json
import math
import os
import queue
import shutil
import threading
import time
from collections import deque
from datetime import datetime

from flask import Flask, Response, jsonify, render_template_string, request

# PARAMETERS
CONFIG = {
    # --- Bat monitor geometry ---
    "SCREEN_WIDTH_CM": 33.7,        # visible image width of the bat monitor
    "SCREEN_HEIGHT_CM": 33.7* 9 / 16,       # visible image height
    "VIEW_DIST_CM": 20.0,           # eye to screen, along the perpendicular
    "EYE_X_CM": 0.0,                # where the perpendicular from the eye hits the screen,
    "EYE_Y_CM": 0.0,                #   relative to screen centre (+right, +up)
    "AZ_OFFSET_DEG": 0.0,           # azimuth/elevation of that perpendicular in the bat's frame
    "EL_OFFSET_DEG": 0.0,           #   (e.g. 45 if the screen faces 45 deg lateral); added to logs
    "FLAT_SCREEN_CORRECTION": False, # squares drawn in true visual degrees

    # --- Grid (deg, relative to the perpendicular point) ---
    "AZ_RANGE": [-50.0, 50.0],
    "EL_RANGE": [-25.0, 25.0],
    "GRID_STEP_DEG": 5.0,

    # --- Size ---
    "SQUARE_SIZE_DEG": 10.0,        # starting square size (side length, deg)
    "SIZE_STEP_DEG": 2.5,           # change per = / - press
    "MIN_SIZE_DEG": 2.5,
    "MAX_SIZE_DEG": 40.0,

    # --- Colours ---
    "BACKGROUND": "#808080",
    "WHITE": "#ffffff", #4AFF00 
    "BLACK": "#000000",

    # --- Mode 1: sparse noise ---
    "SPARSE_ON_S": 0.25,
    "SPARSE_OFF_S": 0.25,
    "SPARSE_P_WHITE": 0.5,

    # --- Mode 2: motion noise ---
    "MOTION_SPEED_DEG_S": 30.0,
    "MOTION_ISI_S": 0.5,
    "MOTION_P_WHITE": 0.5,

    # --- Modes 3/4: full-screen flash ---
    "FLASH_DURATION_S": 0.5,

    # --- Hotspots: in modes 1-4 a Space press is assigned to the stimulus shown this long
    #     before the press (your reaction time). Manual mode uses the current cursor. ---
    "REACTION_LAG_S": 0.2,

    # --- Photodiode patch, bottom-left of the bat monitor ---
    "PHOTODIODE": False,
    "PHOTODIODE_SIZE_PX": 20,
}

HOST = "127.0.0.1"   # "0.0.0.0" to open the control page from another device on the network
PORT = 5000
# LOCAL_DIR = os.path.join(os.path.expanduser("~"), "rf_logs")
LOCAL_DIR = os.path.join(os.getcwd(), "rf_logs")
SERVER_DIR = r"\\vast.rockfish.jhu.edu\pbs-mosslab\rf_logs"   # TODO: rockfish put my dir

MODE_NAMES = {0: "manual", 1: "sparse_noise", 2: "motion_noise", 3: "white_flash", 4: "black_flash"}


def frange(lo, hi, step):
    vals, v = [], lo
    while v <= hi + 1e-9:
        vals.append(round(v, 6))
        v += step
    return vals


AZ_GRID = frange(*CONFIG["AZ_RANGE"], CONFIG["GRID_STEP_DEG"])
EL_GRID = frange(*CONFIG["EL_RANGE"], CONFIG["GRID_STEP_DEG"])


def nearest(vals, x):
    return min(vals, key=lambda v: abs(v - x))


# Shared state
lock = threading.Lock()
T0 = time.time()
state = {
    "mode": 0,
    "paused": False,
    "size": CONFIG["SQUARE_SIZE_DEG"],
    "cursor": [nearest(AZ_GRID, 0.0), nearest(EL_GRID, 0.0)],
    "manual_color": None,      # "white" / "black" / None (nothing shown)
}
last_manual_color = "white"
history = deque(maxlen=5000)   # stimulus events, server-timestamped
events_by_id = {}
hotspots = []
subscribers = []


def broadcast(msg):
    data = json.dumps(msg)
    for q in list(subscribers):
        q.put(data)


def state_msg():
    return {"type": "state", "state": state}


# Logs
os.makedirs(LOCAL_DIR, exist_ok=True)
STAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
HOT_PATH = os.path.join(LOCAL_DIR, f"hotspots_{STAMP}.csv")
STIM_PATH = os.path.join(LOCAL_DIR, f"stimuli_{STAMP}.csv")
hot_f = open(HOT_PATH, "w", newline="")
stim_f = open(STIM_PATH, "w", newline="")
hot_w = csv.writer(hot_f)
stim_w = csv.writer(stim_f)
hot_w.writerow(["time", "t_s", "mode", "azimuth_deg", "elevation_deg", "color", "size_deg"])
stim_w.writerow(["time", "t_s", "event", "id", "mode", "azimuth_deg", "elevation_deg", "color",
                 "size_deg", "direction_deg", "speed_deg_s"])
hot_f.flush()
stim_f.flush()


def fmt(v):
    return "" if v is None else (round(v, 3) if isinstance(v, float) else v)


def with_offset(az, el):
    if az is None:
        return None, None
    return az + CONFIG["AZ_OFFSET_DEG"], el + CONFIG["EL_OFFSET_DEG"]


def copy_to_server():
    hot_f.flush()
    stim_f.flush()
    if not SERVER_DIR:
        return "Server copy disabled."
    try:
        os.makedirs(SERVER_DIR, exist_ok=True)
        for p in (HOT_PATH, STIM_PATH):
            shutil.copy2(p, SERVER_DIR)
        return f"Copied to {SERVER_DIR}"
    except OSError as e:
        return f"Could not copy to server ({e}). Files are safe in {LOCAL_DIR}."


@atexit.register
def _on_exit():
    print(f"Saved locally:\n  {HOT_PATH}\n  {STIM_PATH}")
    print(copy_to_server())
    hot_f.close()
    stim_f.close()


# ---------------------------------------------------------------------
# Hotspot assignment
# ---------------------------------------------------------------------
def motion_pos(ev, tq):
    end = ev["t_off"] if ev["t_off"] is not None else tq
    dt = min(max(tq, ev["t_on"]), end) - ev["t_on"]
    th = math.radians(ev["direction"])
    return (ev["start"][0] + math.cos(th) * ev["speed"] * dt,
            ev["start"][1] + math.sin(th) * ev["speed"] * dt)


def stim_at(tq):
    for ev in reversed(history):
        if ev["t_on"] <= tq:
            return ev
    return None


def make_hotspot(t):
    tq = t - CONFIG["REACTION_LAG_S"]
    ev = stim_at(tq)
    recent_flash = (ev is not None and ev["kind"] == "full"
                    and tq - ev["t_on"] < CONFIG["FLASH_DURATION_S"] + 0.5)
    if state["mode"] == 0 and not recent_flash:
        return {"mode": 0, "az": state["cursor"][0], "el": state["cursor"][1],
                "color": state["manual_color"] or last_manual_color, "size": state["size"]}
    if ev is None:
        return None
    if ev["kind"] == "motion":
        az, el = motion_pos(ev, tq)
    else:
        az, el = ev["az"], ev["el"]
    return {"mode": ev["mode"], "az": az, "el": el, "color": ev["color"], "size": ev["size"]}


# ---------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------
app = Flask(__name__)


@app.route("/")
def index():
    return ('<h2>RF stim</h2><p><a href="/stim">/stim</a></p>'
            '<p><a href="/control">/control</a> - control page</p>')


@app.route("/stim")
def stim_page():
    return render_template_string(STIM_HTML)


@app.route("/control")
def control_page():
    return render_template_string(CONTROL_HTML)


@app.route("/api/config")
def api_config():
    with lock:
        return jsonify({"config": CONFIG, "az_grid": AZ_GRID, "el_grid": EL_GRID,
                        "state": state, "hotspots": hotspots, "mode_names": MODE_NAMES})


@app.route("/api/stream")
def api_stream():
    q = queue.Queue()
    subscribers.append(q)

    def gen():
        try:
            with lock:
                yield f"data: {json.dumps(state_msg())}\n\n"
            while True:
                try:
                    yield f"data: {q.get(timeout=15)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            subscribers.remove(q)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/cmd", methods=["POST"])
def api_cmd():
    global last_manual_color
    c = request.get_json(force=True)
    cmd = c.get("cmd")
    with lock:
        if cmd == "mode":
            m = int(c["value"])
            if m in (3, 4):
                broadcast({"type": "flash", "color": "white" if m == 3 else "black", "mode": m})
                return jsonify(ok=True)
            state.update(mode=m, paused=False, manual_color=None)
        elif cmd == "move" and state["mode"] == 0:
            ai, ei = AZ_GRID.index(state["cursor"][0]), EL_GRID.index(state["cursor"][1])
            d = c["value"]
            ai += {"left": -1, "right": 1}.get(d, 0)
            ei += {"down": -1, "up": 1}.get(d, 0)
            state["cursor"] = [AZ_GRID[max(0, min(len(AZ_GRID) - 1, ai))],
                               EL_GRID[max(0, min(len(EL_GRID) - 1, ei))]]
        elif cmd == "manual_color" and state["mode"] == 0:
            state["manual_color"] = c["value"]
            if c["value"]:
                last_manual_color = c["value"]
        elif cmd == "pause" and state["mode"] in (1, 2):
            state["paused"] = not state["paused"]
        elif cmd == "size":
            step = CONFIG["SIZE_STEP_DEG"] * (1 if c["value"] > 0 else -1)
            state["size"] = max(CONFIG["MIN_SIZE_DEG"],
                                min(CONFIG["MAX_SIZE_DEG"], state["size"] + step))
        broadcast(state_msg())
    return jsonify(ok=True)


@app.route("/api/stim_on", methods=["POST"])
def api_stim_on():
    ev = request.get_json(force=True)
    t = time.time() - T0
    ev.update(t_on=t, t_off=None)
    with lock:
        history.append(ev)
        events_by_id[ev["id"]] = ev
        az, el = with_offset(ev.get("az"), ev.get("el"))
        stim_w.writerow([datetime.now().isoformat(timespec="milliseconds"), round(t, 4), "on",
                         ev["id"], MODE_NAMES[ev["mode"]], fmt(az), fmt(el), ev["color"],
                         fmt(ev.get("size")), fmt(ev.get("direction")), fmt(ev.get("speed"))])
        stim_f.flush()
        broadcast({"type": "stim_on", "ev": ev})
    return jsonify(ok=True)


@app.route("/api/stim_off", methods=["POST"])
def api_stim_off():
    eid = request.get_json(force=True)["id"]
    t = time.time() - T0
    with lock:
        ev = events_by_id.pop(eid, None)
        if ev is not None:
            ev["t_off"] = t
            stim_w.writerow([datetime.now().isoformat(timespec="milliseconds"), round(t, 4),
                             "off", eid, MODE_NAMES[ev["mode"]], "", "", "", "", "", ""])
            stim_f.flush()
        broadcast({"type": "stim_off", "id": eid})
    return jsonify(ok=True)


@app.route("/api/hotspot", methods=["POST"])
def api_hotspot():
    t = time.time() - T0
    with lock:
        h = make_hotspot(t)
        if h is None:
            return jsonify(ok=False, msg="No stimulus shown yet.")
        az, el = with_offset(h["az"], h["el"])
        hot_w.writerow([datetime.now().isoformat(timespec="milliseconds"), round(t, 4),
                        MODE_NAMES[h["mode"]], fmt(az), fmt(el), h["color"], fmt(h["size"])])
        hot_f.flush()
        h["az_out"], h["el_out"], h["t"] = az, el, t
        hotspots.append(h)
        broadcast({"type": "hotspot", "h": h, "n": len(hotspots)})
    return jsonify(ok=True, h=h)


@app.route("/api/copy", methods=["POST"])
def api_copy():
    with lock:
        return jsonify(msg=copy_to_server())


# Shared JS: degrees -> pixels on the bat monitor
GEOMETRY_JS = r"""
function degToCm(C, az, el) {
  const r = Math.PI / 180;
  let x, y;
  if (C.FLAT_SCREEN_CORRECTION) {
    x = C.VIEW_DIST_CM * Math.tan(az * r);
    y = Math.hypot(C.VIEW_DIST_CM, x) * Math.tan(el * r);
  } else {
    const k = C.VIEW_DIST_CM * Math.tan(r);
    x = az * k; y = el * k;
  }
  return [x + C.EYE_X_CM, y + C.EYE_Y_CM];
}
function squareDeg(az, el, size, n) {
  n = n || 8; const h = size / 2, p = [];
  for (let i = 0; i < n; i++) p.push([az - h + size * i / n, el - h]);
  for (let i = 0; i < n; i++) p.push([az + h, el - h + size * i / n]);
  for (let i = 0; i < n; i++) p.push([az + h - size * i / n, el + h]);
  for (let i = 0; i < n; i++) p.push([az - h, el + h - size * i / n]);
  return p;
}
"""

# Stimulus page (bat monitor)
STIM_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>RF stim - bat monitor</title>
<style>html,body{margin:0;height:100%;overflow:hidden;background:#808080}
canvas{display:block;width:100vw;height:100vh}
#msg{position:fixed;top:40%;width:100%;text-align:center;font:24px sans-serif;color:#fff}</style>
</head><body><canvas id="c"></canvas>
<div id="msg">Drag this window onto the bat stim monitor, then go fullscreen</div>
<script>""" + GEOMETRY_JS + r"""
let C, S = null, cv = document.getElementById('c'), ctx = cv.getContext('2d');
let azGrid, elGrid, nextId = 1;
let cur = null;           // event currently on screen
let timer = 0, phase = 'off', flash = null, lastMode = -1, lastPaused = false;

document.body.addEventListener('click', () => {
  document.documentElement.requestFullscreen().catch(() => {});
  document.getElementById('msg').style.display = 'none';
  document.body.style.cursor = 'none';
});
function resize() {
  cv.width = Math.round(window.innerWidth * devicePixelRatio);
  cv.height = Math.round(window.innerHeight * devicePixelRatio);
}
window.addEventListener('resize', resize); resize();

function post(url, obj) {
  fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify(obj), keepalive: true});
}
function startEv(ev) { ev.id = nextId++ + '_' + Date.now(); cur = ev; post('/api/stim_on', ev); }
function endEv() { if (cur) { post('/api/stim_off', {id: cur.id}); cur = null; } }

function toPx(az, el) {
  const [x, y] = degToCm(C, az, el);
  return [cv.width / 2 + x * cv.width / C.SCREEN_WIDTH_CM,
          cv.height / 2 - y * cv.height / C.SCREEN_HEIGHT_CM];
}
function drawSquare(az, el, size, color) {
  ctx.fillStyle = color === 'white' ? C.WHITE : C.BLACK;
  ctx.beginPath();
  squareDeg(az, el, size).forEach(([a, e], i) => {
    const [x, y] = toPx(a, e); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
  });
  ctx.closePath(); ctx.fill();
}
const rnd = (a, b) => a + Math.random() * (b - a);
const pick = arr => arr[Math.floor(Math.random() * arr.length)];

function frame(nowMs) {
  const now = nowMs / 1000;
  ctx.fillStyle = C.BACKGROUND; ctx.fillRect(0, 0, cv.width, cv.height);
  let on = false;

  if (S && (S.mode !== lastMode || S.paused !== lastPaused)) {   // mode/pause change -> reset
    if (!flash) endEv();
    phase = 'off'; timer = now; lastMode = S.mode; lastPaused = S.paused;
  }

  if (flash) {                                         // modes 3/4: one-shot full-screen flash
    if (!flash.started) { endEv(); startEv({mode: flash.mode, kind: 'full', az: null, el: null,
                                            color: flash.color, size: null});
                          flash.started = now; }
    if (now - flash.started < C.FLASH_DURATION_S) {
      ctx.fillStyle = flash.color === 'white' ? C.WHITE : C.BLACK;
      ctx.fillRect(0, 0, cv.width, cv.height); on = true;
    } else { endEv(); flash = null; phase = 'off'; timer = now; }
  } else if (S && S.mode === 0) {                      // manual
    const want = S.manual_color;
    const key = want ? [S.cursor[0], S.cursor[1], S.size, want].join() : null;
    if (!cur || cur.key !== key) {
      endEv();
      if (want) startEv({mode: 0, kind: 'static', az: S.cursor[0], el: S.cursor[1],
                         color: want, size: S.size, key: key});
    }
    if (cur) { drawSquare(cur.az, cur.el, cur.size, cur.color); on = true; }
  } else if (S && S.mode === 1 && !S.paused) {         // sparse noise
    if (phase === 'off' && now - timer >= C.SPARSE_OFF_S) {
      startEv({mode: 1, kind: 'static', az: pick(azGrid), el: pick(elGrid),
               color: Math.random() < C.SPARSE_P_WHITE ? 'white' : 'black', size: S.size});
      phase = 'on'; timer = now;
    } else if (phase === 'on' && now - timer >= C.SPARSE_ON_S) {
      endEv(); phase = 'off'; timer = now;
    }
    if (phase === 'on' && cur) { drawSquare(cur.az, cur.el, cur.size, cur.color); on = true; }
  } else if (S && S.mode === 2 && !S.paused) {         // motion noise
    if (phase === 'off' && now - timer >= C.MOTION_ISI_S) {
      const [a0, a1] = C.AZ_RANGE, [e0, e1] = C.EL_RANGE;
      const dir = rnd(0, 360), th = dir * Math.PI / 180;
      const half = Math.hypot(a1 - a0, e1 - e0) / 2 + S.size;
      const cx = rnd(a0, a1), cy = rnd(e0, e1);
      const start = [cx - Math.cos(th) * half, cy - Math.sin(th) * half];
      startEv({mode: 2, kind: 'motion', az: start[0], el: start[1], start: start,
               direction: dir, speed: C.MOTION_SPEED_DEG_S, size: S.size,
               color: Math.random() < C.MOTION_P_WHITE ? 'white' : 'black'});
      cur.dur = 2 * half / C.MOTION_SPEED_DEG_S; phase = 'on'; timer = now;
    }
    if (phase === 'on' && cur) {
      const dt = now - timer;
      if (dt >= cur.dur) { endEv(); phase = 'off'; timer = now; }
      else {
        const th = cur.direction * Math.PI / 180;
        const az = cur.start[0] + Math.cos(th) * cur.speed * dt;
        const el = cur.start[1] + Math.sin(th) * cur.speed * dt;
        if (Math.abs(az) + cur.size / 2 < 89 && Math.abs(el) + cur.size / 2 < 89) {
          drawSquare(az, el, cur.size, cur.color); on = true;
        }
      }
    }
  }

  if (C.PHOTODIODE) {
    const s = C.PHOTODIODE_SIZE_PX * devicePixelRatio;
    ctx.fillStyle = on ? '#ffffff' : '#000000';
    ctx.fillRect(0, cv.height - s, s, s);
  }
  requestAnimationFrame(frame);
}

fetch('/api/config').then(r => r.json()).then(d => {
  C = d.config; azGrid = d.az_grid; elGrid = d.el_grid; S = d.state;
  const es = new EventSource('/api/stream');
  es.onmessage = m => {
    const msg = JSON.parse(m.data);
    if (msg.type === 'state') S = msg.state;
    else if (msg.type === 'flash') flash = {color: msg.color, mode: msg.mode};
  };
  requestAnimationFrame(frame);
});
</script></body></html>"""

# ---------------------------------------------------------------------
# Control page (laptop)
# ---------------------------------------------------------------------
CONTROL_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>RF stim - control</title>
<style>
body{margin:0;background:#222;color:#eee;font:14px/1.4 system-ui,sans-serif}
#wrap{display:flex;gap:16px;padding:12px}
#left{flex:1;min-width:0}
canvas{background:#333;width:100%;border:1px solid #555}
#status{font-size:18px;margin-bottom:6px}
.mode{display:inline-block;padding:2px 8px;border-radius:4px;background:#444;margin-right:4px}
.mode.on{background:#2a7;color:#000}
#side{width:340px}
table{border-collapse:collapse;width:100%;font-size:12px}
td,th{border-bottom:1px solid #444;padding:2px 4px;text-align:left}
button{font-size:14px;padding:6px 10px;margin-top:8px}
#focus{color:#f66}
kbd{background:#444;border-radius:3px;padding:0 4px}
</style></head><body>
<div id="wrap">
 <div id="left">
  <div id="status"></div>
  <div id="modes"></div>
  <canvas id="plot" width="1000" height="560"></canvas>
  <div id="focus"></div>
 </div>
 <div id="side">
  <h3>Keys</h3>
  <div><kbd>0</kbd> manual: arrows move, hold <kbd>Shift</kbd> white, hold <kbd>/</kbd> black</div>
  <div><kbd>1</kbd> sparse noise &nbsp; <kbd>2</kbd> motion noise</div>
  <div><kbd>3</kbd> white flash &nbsp; <kbd>4</kbd> black flash</div>
  <div><kbd>P</kbd> play/pause &nbsp; <kbd>V</kbd> overlay &nbsp; <kbd>Space</kbd> hotspot</div>
  <div><kbd>=</kbd>/<kbd>-</kbd> size</div>
  <button id="copy">Copy logs to server</button> <span id="copymsg"></span>
  <h3>Hotspots (<span id="nh">0</span>)</h3>
  <table><thead><tr><th>t (s)</th><th>mode</th><th>az</th><th>el</th><th>color</th><th>size</th></tr></thead>
  <tbody id="hl"></tbody></table>
 </div>
</div>
<script>
let C, S, names, azGrid, elGrid, hotspots = [], overlay = true;
const live = {};                     // stimuli currently on screen, by id
const cv = document.getElementById('plot'), ctx = cv.getContext('2d');
let held = {shift: false, slash: false}, sentColor = null;

const cmd = (c, v) => fetch('/api/cmd', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                         body: JSON.stringify({cmd: c, value: v})});

function sendHeldColor() {
  const c = held.slash ? 'black' : (held.shift ? 'white' : null);
  if (c !== sentColor) { sentColor = c; cmd('manual_color', c); }
}

document.addEventListener('keydown', e => {
  const k = e.key;
  if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', ' ', '/', '?'].includes(k)) e.preventDefault();
  if (k === 'Shift') { held.shift = true; sendHeldColor(); return; }
  if (k === '/' || k === '?') { held.slash = true; sendHeldColor(); return; }
  if (e.repeat) return;
  if ('01234'.includes(k) && k.length === 1) cmd('mode', +k);
  else if (k === 'p' || k === 'P') cmd('pause');
  else if (k === 'v' || k === 'V') overlay = !overlay;
  else if (k === ' ') fetch('/api/hotspot', {method: 'POST'});
  else if (k === '=' || k === '+') cmd('size', 1);
  else if (k === '-' || k === '_') cmd('size', -1);
  else if (k.startsWith('Arrow')) cmd('move', k.slice(5).toLowerCase());
});
document.addEventListener('keyup', e => {
  if (e.key === 'Shift') { held.shift = false; sendHeldColor(); }
  if (e.key === '/' || e.key === '?') { held.slash = false; sendHeldColor(); }
});
window.addEventListener('blur', () => {      // never leave a square stuck on
  held = {shift: false, slash: false}; sendHeldColor();
  document.getElementById('focus').textContent = 'Click this page to give it keyboard focus';
});
window.addEventListener('focus', () => { document.getElementById('focus').textContent = ''; });

// ---- plot: grid in degrees ----
let sc, ox, oy;
function setupPlot() {
  const [a0, a1] = C.AZ_RANGE, [e0, e1] = C.EL_RANGE, m = 40;
  sc = Math.min((cv.width - 2 * m) / (a1 - a0), (cv.height - 2 * m) / (e1 - e0));
  ox = cv.width / 2 - (a0 + a1) / 2 * sc; oy = cv.height / 2 + (e0 + e1) / 2 * sc;
}
const px = (az, el) => [ox + az * sc, oy - el * sc];
function rectDeg(az, el, size) { const [x, y] = px(az - size / 2, el + size / 2); return [x, y, size * sc, size * sc]; }

function draw() {
  const [a0, a1] = C.AZ_RANGE, [e0, e1] = C.EL_RANGE;
  ctx.clearRect(0, 0, cv.width, cv.height);
  ctx.fillStyle = C.BACKGROUND;
  let [x0, y0] = px(a0, e1), [x1, y1] = px(a1, e0);
  ctx.fillRect(x0, y0, x1 - x0, y1 - y0);
  ctx.strokeStyle = '#6a6a6a'; ctx.lineWidth = 1; ctx.fillStyle = '#aaa'; ctx.font = '11px sans-serif';
  azGrid.forEach(a => { const [x] = px(a, 0); ctx.beginPath(); ctx.moveTo(x, y0); ctx.lineTo(x, y1); ctx.stroke();
                        ctx.fillText((a + C.AZ_OFFSET_DEG).toFixed(0), x - 8, y1 + 14); });
  elGrid.forEach(e => { const [, y] = px(0, e); ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(x1, y); ctx.stroke();
                        ctx.fillText((e + C.EL_OFFSET_DEG).toFixed(0), x0 - 28, y + 4); });

  if (overlay) hotspots.forEach(h => {
    if (h.az === null) return;
    ctx.globalAlpha = 0.35; ctx.fillStyle = h.color === 'white' ? '#fff' : '#000';
    ctx.fillRect(...rectDeg(h.az, h.el, h.size)); ctx.globalAlpha = 1;
    ctx.strokeStyle = h.color === 'white' ? '#fff' : '#39f'; ctx.lineWidth = 2;
    ctx.strokeRect(...rectDeg(h.az, h.el, h.size));
  });

  const nowS = performance.now() / 1000;
  Object.values(live).forEach(ev => {               // what the bat is seeing now
    if (ev.kind === 'full') {
      ctx.fillStyle = ev.color === 'white' ? 'rgba(255,255,255,.5)' : 'rgba(0,0,0,.5)';
      ctx.fillRect(x0, y0, x1 - x0, y1 - y0); return;
    }
    let az = ev.az, el = ev.el;
    if (ev.kind === 'motion') {
      const dt = nowS - ev.seen, th = ev.direction * Math.PI / 180;
      az = ev.start[0] + Math.cos(th) * ev.speed * dt; el = ev.start[1] + Math.sin(th) * ev.speed * dt;
    }
    ctx.fillStyle = ev.color === 'white' ? '#fff' : '#000';
    ctx.fillRect(...rectDeg(az, el, ev.size));
  });

  if (S && S.mode === 0) {
    ctx.strokeStyle = '#f33'; ctx.lineWidth = 3; ctx.strokeRect(...rectDeg(S.cursor[0], S.cursor[1], S.size));
  }
  requestAnimationFrame(draw);
}

function renderStatus() {
  const st = S.mode === 1 || S.mode === 2 ? (S.paused ? ' — PAUSED' : ' — playing') : '';
  document.getElementById('status').textContent =
    `Mode ${S.mode}: ${names[S.mode]}${st}   |   size ${S.size} deg   |   overlay ${overlay ? 'on' : 'off'}`;
  document.getElementById('modes').innerHTML = [0, 1, 2, 3, 4].map(m =>
    `<span class="mode ${m === S.mode ? 'on' : ''}">${m} ${names[m]}</span>`).join('');
}
function addHotRow(h) {
  const f = v => v === null || v === undefined ? '' : (+v).toFixed(1);
  const tr = document.createElement('tr');
  tr.innerHTML = `<td>${h.t.toFixed(1)}</td><td>${names[h.mode]}</td><td>${f(h.az_out)}</td>
                  <td>${f(h.el_out)}</td><td>${h.color}</td><td>${h.size ?? ''}</td>`;
  document.getElementById('hl').prepend(tr);
  document.getElementById('nh').textContent = hotspots.length;
}

document.getElementById('copy').onclick = () =>
  fetch('/api/copy', {method: 'POST'}).then(r => r.json())
    .then(d => document.getElementById('copymsg').textContent = d.msg);

fetch('/api/config').then(r => r.json()).then(d => {
  C = d.config; S = d.state; names = d.mode_names; azGrid = d.az_grid; elGrid = d.el_grid;
  hotspots = d.hotspots; hotspots.forEach(addHotRow);
  setupPlot(); renderStatus(); requestAnimationFrame(draw);
  setInterval(renderStatus, 250);
  const es = new EventSource('/api/stream');
  es.onmessage = m => {
    const msg = JSON.parse(m.data);
    if (msg.type === 'state') { S = msg.state; renderStatus(); }
    else if (msg.type === 'stim_on') { msg.ev.seen = performance.now() / 1000; live[msg.ev.id] = msg.ev; }
    else if (msg.type === 'stim_off') delete live[msg.id];
    else if (msg.type === 'hotspot') { hotspots.push(msg.h); addHotRow(msg.h); }
  };
});
</script></body></html>"""

if __name__ == "__main__":
    print(f"Stimulus page: http://localhost:{PORT}/stim")
    print(f"Control page : http://localhost:{PORT}/control")
    print(f"Logging to   : {LOCAL_DIR}")
    app.run(host=HOST, port=PORT, threaded=True, debug=False)