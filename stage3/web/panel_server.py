#!/usr/bin/env python3
"""
panel_server.py - web control panel for Neatsvor X600 Pro via local Mosquitto broker.
Backend holds a persistent MQTT client (STATE/ALIVE + map later), pushes live status to
the browser over WebSocket, and accepts commands over HTTP. All protobuf/gzip lives here;
the browser never talks to the broker directly.

Phase 1: skeleton + verified control (start/pause/stop/dock) + live status/battery.
Phase 2 hooks (fan/tank/manual) are present and marked best-effort / to be tuned live.
"""
import os, sys, json, time, threading, pathlib, gzip, base64, glob

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))          # import robot_control from stage3/
import robot_control as rc                      # build_base_control, decode_state, enc_*, MAC, BROKER...
try:
    import blackboxprotobuf
except Exception:
    blackboxprotobuf = None

import paho.mqtt.client as mqtt
from flask import Flask, request, jsonify, Response, send_from_directory
from flask_sock import Sock

MAC   = rc.MAC
TOPIC_STATE = f"STATE_{MAC}"
TOPIC_ALIVE = f"ALIVE_{MAC}"
TOPIC_DP_DEV = f"DP_DEV_{MAC}"
TOPIC_CMD   = f"DP_APP_{MAC}"
TOPIC_MAP   = f"MAP_{MAC}"
TOPIC_APP_ONLINE = f"APP_ON_LINE_{MAC}"

def app_online_payload(flag=True):
    # bvsdk.MqttMsgOnline{ header{mac,cmd_type=1,cmd_id=[0]}, body=OnlineInfo{type=1 kAppOnline, online_flag} }
    hdr = rc.enc_header(cmd_ids=[0], cmd_type=1)
    body = rc.fvarint(1, 1) + rc.fvarint(2, 1 if flag else 0)
    return gzip.compress(rc.flen(1, hdr) + rc.flen(2, body))

# ---- verified command map (Stage 3) ----
COMMANDS = {
    "start": (1, 2, False),   # Relocation -> Working (VERIFIED moved)
    "pause": (1, 1, False),
    "stop" : (1, 0, False),
    "dock" : (2, 2, False),   # BackCharging (VERIFIED returned)
}
# ---- Phase 2 (best-effort, tuned live) ----
FAN_CMD_ID  = 9            # proc_int_command -> fan_to_robot()
FAN_LEVELS  = {"quiet": 1, "normal": 2, "strong": 3, "max": 4}   # FanLevel enum
TANK_CMD_ID = 10           # CONFIRMED live: int=2 -> WaterTankShift "Middle"
TANK_LEVELS = {"low": 1, "mid": 2, "high": 3}                    # TankLevel enum

# Manual drive — CAPTURED from the real app (device temporarily on vendor cloud, logs read):
#   DP_APP cmd_id=12, int_value = action:
#     5 = ENTER remote mode (voice "включено"), 6 = EXIT (voice "выключено"),
#     0 = STOP (sent on button release), 1 = forward, 2 = back, 3 = left, 4 = right.
#   Works even from the dock, provided ENTER(5) is sent first. Each direction press is
#   followed by STOP(0) on release (as the app does).
MANUAL_CMD_ID = 12
MANUAL_CODES = {"enter": 5, "exit": 6, "stop": 0, "fwd": 1, "back": 2, "left": 3, "right": 4}

# ---------------- shared state ----------------
STATE = {"state": None, "battery": None, "online": False, "ts": 0, "raw": None}
_clients = set()
_lock = threading.Lock()

def _send_all(msg):
    dead = []
    with _lock:
        for ws in list(_clients):
            try:
                ws.send(msg)
            except Exception:
                dead.append(ws)
        for d in dead:
            _clients.discard(d)

def _broadcast():
    _send_all(json.dumps({"type": "state", **{k: STATE[k] for k in ("state", "battery", "online", "ts")}}))

# ---------------- live map ----------------
LATEST_MAP = {"json": None}   # cached map JSON string for new WS clients

def decode_map(payload):
    """gzip(MqttMsgMap) -> dict for the browser. Coords are in 0.5cm units; grid cell = coord/10."""
    if blackboxprotobuf is None:
        return None
    raw = gzip.decompress(payload) if payload[:3] == b"\x1f\x8b\x08" else payload
    m, _ = blackboxprotobuf.decode_message(raw)
    md = m["2"]["2"]                      # MapData (nested)
    w = int(md["2"]); h = int(md["3"]); res = int(md["4"])
    info = md["5"]
    grid = info["2"]                      # occupancy bytes, len = w*h; value = room/cell type
    out = {"type": "map", "w": w, "h": h, "res": res,
           "grid": base64.b64encode(grid).decode()}
    # robot position (TraceInfo.robot_position Point3D), charger (MapInfo.charger_position)
    try:
        rp = md["6"]["2"]; out["robot"] = {"x": rp["1"] / 10.0, "y": rp["2"] / 10.0, "a": rp.get("3", 0)}
    except Exception: pass
    try:
        ch = info["5"]; out["charger"] = {"x": ch["1"] / 10.0, "y": ch["2"] / 10.0}
    except Exception: pass
    # forbidden zones / virtual walls (ForbiddenInfo field 9)
    def pt_list(poly):
        pts = poly.get("2", []); pts = pts if isinstance(pts, list) else [pts]
        return [[p["1"] / 10.0, p["2"] / 10.0] for p in pts]
    try:
        fi = md.get("9", {})
        vw = fi.get("1")
        if vw:
            vw = vw if isinstance(vw, list) else [vw]
            out["walls"] = [[l["1"]/10.0, l["2"]/10.0, l["3"]/10.0, l["4"]/10.0] for l in vw]
        fz = fi.get("2")
        if fz:
            fz = fz if isinstance(fz, list) else [fz]
            out["forbidden"] = [pt_list(p) for p in fz]
    except Exception: pass
    # rooms (RoomInfo.room_names: id -> name); cell value in the grid == room id
    try:
        rn = md.get("8", {}).get("1")
        if rn:
            rn = rn if isinstance(rn, list) else [rn]
            rooms = []
            for r in rn:
                nm = r.get("2", b"")
                if isinstance(nm, (bytes, bytearray)):
                    nm = nm.decode("utf-8", "replace")
                rooms.append({"id": r.get("1"), "name": nm})
            out["rooms"] = rooms
    except Exception: pass
    return out

def on_map(payload):
    try:
        d = decode_map(payload)
        if d:
            s = json.dumps(d)
            LATEST_MAP["json"] = s
            _send_all(s)
    except Exception as e:
        print("[map] decode err", e)

def _load_initial_map():
    # seed the panel with the most recent captured block so a map shows before any live run
    try:
        caps = sorted(glob.glob(str(HERE.parent / "map_capture" / f"MAP_{MAC}__*.bin")))
        if caps:
            on_map(open(caps[-1], "rb").read())
            print("[map] seeded from", os.path.basename(caps[-1]))
    except Exception as e:
        print("[map] seed err", e)

# ---------------- MQTT ----------------
def on_connect(c, u, f, rc_, props=None):
    c.subscribe([(TOPIC_STATE, 0), (TOPIC_ALIVE, 0), (TOPIC_DP_DEV, 0), (TOPIC_MAP, 0)])
    print("[mqtt] connected, subscribed STATE/ALIVE/DP_DEV/MAP")

def on_message(c, u, m):
    now = time.time()
    if m.topic == TOPIC_MAP:
        on_map(m.payload); STATE["online"] = True; STATE["ts"] = int(now); return
    if m.topic == TOPIC_STATE:
        try:
            st = rc.decode_state(m.payload)
            STATE.update(state=st.get("state"), battery=st.get("battery"))
        except Exception as e:
            print("[mqtt] state decode err", e)
    STATE["online"] = True
    STATE["ts"] = int(now)
    _broadcast()

mqc = rc.mk_client("web-panel")
mqc.on_connect = on_connect
mqc.on_message = on_message
mqc.connect(rc.BROKER, rc.PORT, 30)
mqc.loop_start()

# keep "app online" so the robot streams MAP_ blocks while it cleans
_AO = {"payload": None, "n": 0}
def _app_online_keepalive():
    while True:
        try:
            if _AO["payload"] is None:
                _AO["payload"] = app_online_payload(True)
            mqc.publish(TOPIC_APP_ONLINE, _AO["payload"], qos=1)
            _AO["n"] += 1
            if _AO["n"] % 12 == 1:
                print("[keepalive] app-online sent x%d" % _AO["n"], flush=True)
        except Exception as e:
            print("[keepalive] ERROR:", repr(e), flush=True)
        time.sleep(5)
threading.Thread(target=_app_online_keepalive, daemon=True).start()
_load_initial_map()

def publish_cmd(cmd_id, int_value, bool_value=False):
    payload = rc.build_base_control(cmd_id, int_value, bool_value)
    info = mqc.publish(TOPIC_CMD, payload, qos=1)
    info.wait_for_publish()
    return {"topic": TOPIC_CMD, "cmd_id": cmd_id, "int": int_value, "bytes": len(payload)}

def publish_raw(payload, cmd_id=None, **extra):
    info = mqc.publish(TOPIC_CMD, payload, qos=1)
    info.wait_for_publish()
    return {"topic": TOPIC_CMD, "cmd_id": cmd_id, "bytes": len(payload), **extra}

# UI works in map-cell units (same as decode_map output, = device 0.5cm units / 10).
# Device structured commands want raw 0.5cm units -> multiply cell coords by 10.
def _cells_to_units_poly(z):  return [[int(round(p[0]*10)), int(round(p[1]*10))] for p in z]
def _cells_to_units_line(w):  return [int(round(c*10)) for c in w]  # [x0,y0,x1,y1]

# ---------------- web ----------------
app = Flask(__name__)
sock = Sock(app)

@app.route("/vendor/<path:fname>")
def vendor(fname):
    # локальные three.min.js / OrbitControls.js — 3D-вид работает без интернета
    return send_from_directory(str(HERE / "vendor"), fname, max_age=86400)

@app.route("/")
def index():
    return Response(PAGE, mimetype="text/html")

@app.route("/cmd", methods=["POST"])
def cmd():
    d = request.get_json(force=True, silent=True) or {}
    action = d.get("action")
    try:
        if action in COMMANDS:
            r = publish_cmd(*COMMANDS[action]); return jsonify(ok=True, sent=r)
        if action == "fan":
            lvl = FAN_LEVELS.get(d.get("level"))
            if lvl is None: return jsonify(ok=False, error="bad fan level"), 400
            return jsonify(ok=True, sent=publish_cmd(FAN_CMD_ID, lvl))
        if action == "tank":
            lvl = TANK_LEVELS.get(d.get("level"))
            if lvl is None: return jsonify(ok=False, error="bad tank level"), 400
            return jsonify(ok=True, sent=publish_cmd(TANK_CMD_ID, lvl))
        if action == "manual":
            code = MANUAL_CODES.get(d.get("dir"))
            if code is None: return jsonify(ok=False, error="bad manual action"), 400
            return jsonify(ok=True, sent=publish_cmd(MANUAL_CMD_ID, code))
        if action == "room_clean":   # Phase 4: cmd_id=31 sweeper.Rooms (room_ids only -> robot uses stored per-room attrs)
            rooms = [int(x) for x in (d.get("rooms") or [])]
            if not rooms: return jsonify(ok=False, error="no rooms selected"), 400
            payload = rc.build_room_clean(rooms, d.get("fan"), d.get("water"), d.get("mode"))
            return jsonify(ok=True, sent=publish_raw(payload, 31, rooms=rooms))
        if action == "forbidden_set":   # Phase 4: cmd_id=46 sweeper.ForbiddenInfo (FULL replace)
            walls = [_cells_to_units_line(w) for w in (d.get("walls") or [])]
            zones = [_cells_to_units_poly(z) for z in (d.get("zones") or [])]
            mopz  = [_cells_to_units_poly(z) for z in (d.get("mop_zones") or [])]
            payload = rc.build_forbidden(walls=walls, zones=zones, mop_zones=mopz)
            return jsonify(ok=True, sent=publish_raw(payload, 46, walls=len(walls), zones=len(zones)))
        if action == "forbidden_clear":   # rollback: send empty ForbiddenInfo
            return jsonify(ok=True, sent=publish_raw(rc.build_forbidden(), 46, cleared=True))
        if action == "zone_clean":   # Phase 4: cmd_id=32 sweeper.ZoneClean
            zones = [_cells_to_units_poly(z) for z in (d.get("zones") or [])]
            if not zones: return jsonify(ok=False, error="no zones"), 400
            payload = rc.build_zone_clean(int(d.get("times", 1)), zones)
            return jsonify(ok=True, sent=publish_raw(payload, 32, zones=len(zones)))
        if action == "raw":   # debugging: arbitrary cmd_id/int
            return jsonify(ok=True, sent=publish_cmd(int(d["cmd_id"]), int(d.get("int", 0)), bool(d.get("bool", False))))
        return jsonify(ok=False, error="unknown action"), 400
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500

@app.route("/state")
def state():
    return jsonify({k: STATE[k] for k in ("state", "battery", "online", "ts")})

@app.route("/shutdown", methods=["POST"])
def shutdown():
    # stop the whole process (web panel + MQTT client) from the "Close" button
    def _die():
        time.sleep(0.3)
        try: mqc.loop_stop(); mqc.disconnect()
        except Exception: pass
        os._exit(0)
    threading.Thread(target=_die, daemon=True).start()
    return jsonify(ok=True, msg="shutting down")

@sock.route("/ws")
def ws(ws):
    with _lock:
        _clients.add(ws)
    try:
        ws.send(json.dumps({"type": "state", **{k: STATE[k] for k in ("state", "battery", "online", "ts")}}))
        if LATEST_MAP["json"]:
            ws.send(LATEST_MAP["json"])
        while True:
            if ws.receive(timeout=30) is None:   # keepalive / detect close
                pass
    except Exception:
        pass
    finally:
        with _lock:
            _clients.discard(ws)

# ---------------- page ----------------
PAGE = r"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<title>Пульт пылесоса</title>
<style>
 :root{--bg:#0f1115;--panel:#181b22;--line:#272b35;--txt:#e7e9ee;--muted:#9aa2b1;--accent:#2f6bff;--ok:#2fbf71;--warn:#e0a21a;--err:#e5484d}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--txt);font-family:system-ui,Segoe UI,Arial,sans-serif}
 header{padding:14px 20px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:16px}
 header h1{font-size:18px;margin:0} .dot{width:10px;height:10px;border-radius:50%;background:var(--err);display:inline-block}
 .dot.on{background:var(--ok)} .grid{display:grid;grid-template-columns:300px 1fr 300px;gap:14px;padding:14px;height:calc(100vh - 52px)}
 .panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;overflow:auto}
 .panel.map{position:relative;padding:0!important;overflow:hidden;background:#11141a;min-height:0}
 #mapCanvas{position:absolute;inset:0;width:100%;height:100%;display:block;touch-action:none;cursor:grab;outline:none}
 #mapCanvas.dragging{cursor:grabbing}
 #mapCanvas.drawing{cursor:crosshair}
 h2{font-size:13px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:0 0 10px}
 .btn{display:block;width:100%;margin:8px 0;padding:12px;border:0;border-radius:10px;background:var(--accent);color:#fff;font-size:15px;cursor:pointer}
 .btn.sec{background:#2a2f3a} .btn.warn{background:var(--warn);color:#1a1a1a} .btn.err{background:var(--err)}
 .btn:active{transform:translateY(1px)}
 .row{display:flex;gap:8px} .row .btn{margin:8px 0}
 .stat{font-size:40px;font-weight:700;margin:6px 0} .sub{color:var(--muted);font-size:13px}
 .bat{height:14px;background:#2a2f3a;border-radius:8px;overflow:hidden;margin:8px 0}
 .bat>i{display:block;height:100%;background:var(--ok)}
 .seg{display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px;margin:6px 0}
 .seg .btn{margin:0;background:#2a2f3a;font-size:13px;padding:10px} .seg .btn.active{background:var(--accent)}
 .pad{display:grid;grid-template-columns:repeat(3,56px);grid-template-rows:repeat(3,56px);gap:6px;justify-content:center;margin:8px 0}
 .pad .btn{margin:0;font-size:20px;background:#2a2f3a}
 #log{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:var(--muted);white-space:pre-wrap;margin-top:8px}
 .tag{font-size:11px;color:var(--warn)}
 .map-toolbar{position:absolute;top:10px;left:10px;right:10px;display:flex;flex-wrap:wrap;gap:6px;z-index:3;pointer-events:none}
 .mbtn{pointer-events:auto;background:rgba(24,27,34,.9);color:var(--txt);border:1px solid var(--line);border-radius:8px;padding:6px 10px;font-size:12px;cursor:pointer;backdrop-filter:blur(4px);white-space:nowrap}
 .mbtn:hover{border-color:#3b4252;background:rgba(34,39,50,.96)}
 .mbtn:active{transform:translateY(1px)}
 .tiltbox{display:inline-flex;align-items:center;gap:6px;cursor:default}
 .tiltbox input[type=range]{width:84px;accent-color:var(--accent);cursor:pointer}
 .tiltbox span{min-width:30px;text-align:right;font-variant-numeric:tabular-nums}
 .map-hint{position:absolute;left:14px;right:14px;top:52%;text-align:center;pointer-events:none;z-index:2;text-shadow:0 1px 4px #000}
 .map-status{position:absolute;left:12px;right:12px;bottom:9px;font-size:11px;color:var(--muted);pointer-events:none;z-index:2;text-shadow:0 1px 3px #000;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 /* ===== 3D-диорама (полноэкранный оверлей) ===== */
 #overlay3d{position:fixed;inset:0;z-index:1000;background:#0b0f19;color:#f8fafc;font-family:Inter,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;overflow:hidden;user-select:none;-webkit-tap-highlight-color:transparent}
 #overlay3d.hidden{display:none}
 #overlay3d canvas{position:absolute;inset:0;width:100%;height:100%;display:block;z-index:1;outline:none;touch-action:none}
 .ov3d-glow{position:absolute;inset:0;pointer-events:none;z-index:0;background:radial-gradient(circle at 50% 45%,rgba(56,189,248,.12) 0%,rgba(15,23,42,0) 58%,rgba(11,15,25,.95) 100%)}
 .labels3d{position:fixed;inset:0;pointer-events:none;z-index:5;overflow:hidden}
 .room-label3d{position:absolute;left:0;top:0;pointer-events:none;padding:4px 10px;border-radius:999px;font-size:11px;font-weight:600;letter-spacing:.02em;background:rgba(15,23,42,.58);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);border:1px solid rgba(255,255,255,.12);color:#f1f5f9;white-space:nowrap;display:flex;align-items:center;gap:5px;text-shadow:0 1px 2px rgba(0,0,0,.8);will-change:transform;transition:opacity .2s}
 .room-label3d i{width:7px;height:7px;border-radius:50%;display:inline-block}
 .glass3d{background:rgba(15,23,42,.65);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);border:1px solid rgba(255,255,255,.1);box-shadow:0 20px 40px -15px rgba(0,0,0,.6),inset 0 1px 0 rgba(255,255,255,.08)}
 .bar3d{position:absolute;top:16px;left:50%;transform:translateX(-50%);z-index:20;display:flex;align-items:center;flex-wrap:wrap;justify-content:center;gap:4px;padding:7px 10px;border-radius:999px;width:max-content;max-width:95vw}
 .brand3d{display:flex;align-items:center;gap:8px;padding:2px 12px 2px 6px;border-right:1px solid rgba(255,255,255,.1);font-size:12px;font-weight:600;letter-spacing:.02em;color:#e2e8f0;white-space:nowrap}
 .dot3d{width:8px;height:8px;border-radius:50%;background:#38bdf8;box-shadow:0 0 8px #38bdf8}
 .pill3d{border:0;background:transparent;color:#e2e8f0;padding:7px 13px;border-radius:999px;font:500 12px/1.2 inherit;cursor:pointer;white-space:nowrap;transition:background .15s,color .15s}
 .pill3d:hover{background:rgba(255,255,255,.1);color:#fff}
 .pill3d:active{transform:scale(.95)}
 .pill3d.active3d{color:#7dd3fc;background:rgba(56,189,248,.15);border:1px solid rgba(56,189,248,.22)}
 .pill3d.exit3d{color:#fca5a5;border:1px solid rgba(239,68,68,.2)}
 .pill3d.exit3d:hover{background:rgba(239,68,68,.15);color:#fff}
 .card3d{position:absolute;left:16px;bottom:16px;z-index:20;width:320px;max-width:calc(100vw - 24px);border-radius:18px;padding:16px;display:flex;flex-direction:column;gap:12px}
 .cardhead3d{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}
 .cardhead3d h2{font-size:14px;font-weight:600;color:#f8fafc;margin:0;text-transform:none;letter-spacing:0}
 .cardhead3d p{font-size:11px;color:#94a3b8;margin:4px 0 0}
 .playbtn{border:0;border-radius:10px;padding:7px 13px;font:600 12px/1.2 inherit;background:#0ea5e9;color:#07121e;cursor:pointer;box-shadow:0 0 16px rgba(56,189,248,.35);white-space:nowrap}
 .playbtn:hover{background:#38bdf8}
 .playbtn:active{transform:scale(.95)}
 .playbtn.paused3d{background:rgba(56,189,248,.18);color:#7dd3fc;border:1px solid rgba(56,189,248,.25);box-shadow:none}
 .sliders3d{display:flex;flex-direction:column;gap:10px;padding-top:10px;border-top:1px solid rgba(255,255,255,.1)}
 .sl3d .sllab{display:flex;justify-content:space-between;font-size:11px;margin-bottom:5px}
 .sl3d .sllab span:first-child{color:#cbd5e1}
 .sl3d .sllab .val{color:#7dd3fc;font-weight:500}
 #overlay3d input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:5px;border-radius:999px;background:rgba(148,163,184,.25);outline:none;cursor:pointer;accent-color:#38bdf8}
 #overlay3d input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;appearance:none;width:16px;height:16px;border-radius:50%;background:#38bdf8;border:2px solid #0b0f19;box-shadow:0 0 10px rgba(56,189,248,.7);transition:transform .15s}
 #overlay3d input[type=range]::-webkit-slider-thumb:hover{transform:scale(1.15)}
 #overlay3d input[type=range]::-moz-range-thumb{width:14px;height:14px;border-radius:50%;background:#38bdf8;border:2px solid #0b0f19;box-shadow:0 0 10px rgba(56,189,248,.7)}
 .toggles3d{display:flex;flex-direction:column;gap:8px;padding-top:10px;border-top:1px solid rgba(255,255,255,.1)}
 .toggles3d label{display:flex;align-items:center;justify-content:space-between;cursor:pointer;font-size:12px;color:#e2e8f0}
 .switch3d{position:relative;display:inline-block;flex-shrink:0;width:38px;height:21px}
 .switch3d input{position:absolute;opacity:0;width:0;height:0}
 .track3d{display:block;position:absolute;inset:0;border-radius:999px;background:rgba(148,163,184,.28);transition:background .2s}
 .thumb3d{position:absolute;width:15px;height:15px;border-radius:50%;background:#e2e8f0;top:3px;left:3px;transition:transform .2s cubic-bezier(.34,1.56,.64,1),background .2s}
 .switch3d input:checked + .track3d{background:rgba(56,189,248,.85)}
 .switch3d input:checked + .track3d .thumb3d{transform:translateX(17px);background:#fff}
 .info3d{font-size:11px;color:#94a3b8;padding-top:8px;border-top:1px solid rgba(255,255,255,.1);line-height:1.45}
 .note3d{font-size:11px;color:#fbbf24;padding-top:6px}
 .note3d:empty{display:none}
 @media (max-width:640px){
   .card3d{left:10px;right:10px;bottom:10px;width:auto;max-width:none;padding:12px;gap:8px}
   .bar3d{top:8px;gap:2px}
   .brand3d{display:none}
   .pill3d{padding:6px 10px}
 }
</style></head><body>
<header>
 <h1>Пульт пылесоса</h1>
 <span><span id="dot" class="dot"></span> <span id="conn" class="sub">нет связи</span></span>
 <span class="sub" id="mac"></span>
 <button id="closeBtn" onclick="shutdownAll()" title="Остановить сервер и панель" style="margin-left:auto;background:var(--err);color:#fff;border:0;border-radius:8px;padding:8px 14px;font-size:14px;cursor:pointer">✕ Закрыть сервер</button>
</header>
<div class="grid">
 <!-- LEFT: status + commands -->
 <div class="panel">
   <h2>Статус</h2>
   <div class="stat" id="state">—</div>
   <div class="sub">Заряд: <span id="batt">—</span></div>
   <div class="bat"><i id="batbar" style="width:0%"></i></div>
   <h2 style="margin-top:20px">Управление</h2>
   <button class="btn" onclick="cmd('start')">▶ Старт уборки</button>
   <div class="row"><button class="btn warn" onclick="cmd('pause')">⏸ Пауза</button>
     <button class="btn err" onclick="cmd('stop')">⏹ Стоп</button></div>
   <button class="btn sec" onclick="cmd('dock')">⌂ На базу</button>
   <h2 style="margin-top:20px">Комнаты</h2>
   <div id="rooms" class="sub">карта не загружена</div>
   <button class="btn" id="roomBtn" onclick="roomClean()" disabled style="margin-top:6px">🧹 Убрать выбранные</button>
   <div class="sub" style="font-size:11px;margin-top:4px">можно кликать комнату прямо на карте</div>
 </div>
 <!-- CENTER: interactive map -->
 <div class="panel map" id="mapPanel">
   <canvas id="mapCanvas" tabindex="0"></canvas>
   <div class="map-toolbar">
     <button class="mbtn" id="fitBtn" title="Вписать карту в окно и выровнять по северу">⤢ Сброс вида</button>
     <button class="mbtn" id="topBtn" title="Выровнять карту: север вверх, поворот и наклон 0°">⬆ Вид сверху</button>
     <button class="mbtn" id="btn3d" title="Открыть объёмную 3D-диораму карты">🧊 3D-вид</button>
     <button class="mbtn" id="pivotBtn" title="Точка, вокруг которой вращается карта (Shift + перетаскивание)">⟳ Ось: центр</button>
     <button class="mbtn" id="rotL" title="Повернуть на 15° против часовой">↺</button>
     <button class="mbtn" id="rotR" title="Повернуть на 15° по часовой">↻</button>
     <label class="mbtn tiltbox" title="Наклон карты — третья ось (0° = вид сверху); также Alt+перетаскивание на карте">⟂ Наклон
       <input type="range" id="tiltRange" min="0" max="70" step="1" value="0">
       <span id="tiltVal">0°</span>
     </label>
   </div>
   <div id="mapHint" class="map-hint sub">Карта: ждём данные… (стримится во время уборки)</div>
   <div id="mapStatus" class="map-status"></div>
 </div>
 <!-- RIGHT: modes + manual -->
 <div class="panel">
   <h2>Всасывание <span class="tag">подбор</span></h2>
   <div class="seg" id="fan">
     <button class="btn" data-l="quiet" onclick="fan('quiet',this)">Тихий</button>
     <button class="btn" data-l="normal" onclick="fan('normal',this)">Стандарт</button>
     <button class="btn" data-l="strong" onclick="fan('strong',this)">Турбо</button>
   </div>
   <h2 style="margin-top:16px">Мойка <span class="tag">подбор</span></h2>
   <div class="seg" id="tank">
     <button class="btn" data-l="low" onclick="tank('low',this)">1</button>
     <button class="btn" data-l="mid" onclick="tank('mid',this)">2</button>
     <button class="btn" data-l="high" onclick="tank('high',this)">3</button>
   </div>
   <h2 style="margin-top:16px">Ручное <span class="tag" id="manTag">режим выключен</span></h2>
   <button class="btn sec" id="manToggle" onclick="manToggle()">🎮 Включить режим пульта</button>
   <div class="pad" id="manPad" style="opacity:.45;pointer-events:none">
     <span></span><button class="btn" onpointerdown="man('fwd')" onpointerup="man('stop')" onpointerleave="man('stop')">▲</button><span></span>
     <button class="btn" onpointerdown="man('left')" onpointerup="man('stop')" onpointerleave="man('stop')">◀</button><button class="btn" onclick="man('stop')">■</button><button class="btn" onpointerdown="man('right')" onpointerup="man('stop')" onpointerleave="man('stop')">▶</button>
     <span></span><button class="btn" onpointerdown="man('back')" onpointerup="man('stop')" onpointerleave="man('stop')">▼</button><span></span>
   </div>
   <h2 style="margin-top:16px">Запретные зоны</h2>
   <div class="seg" style="grid-template-columns:1fr 1fr">
     <button class="btn" id="drawZone" onclick="setDraw('zone',this)">▭ Зона</button>
     <button class="btn" id="drawWall" onclick="setDraw('wall',this)">／ Стена</button>
   </div>
   <div class="row"><button class="btn sec" onclick="undoEdit()">↶ Отмена</button>
     <button class="btn" onclick="applyForbidden()">✓ Применить</button></div>
   <button class="btn err" onclick="clearForbidden()">⌫ Очистить все зоны</button>
   <div class="sub" id="zoneHint" style="font-size:11px">выберите «Зона» или «Стена» и нарисуйте на карте мышью</div>
   <div id="log"></div>
 </div>
</div>
<!-- 3D-диорама карты (полноэкранный оверлей) -->
<div id="overlay3d" class="hidden" aria-hidden="true">
  <div class="ov3d-glow"></div>
  <div id="labels3d" class="labels3d"></div>
  <header class="bar3d glass3d">
    <div class="brand3d"><span class="dot3d"></span><span>3D-Карта квартиры</span></div>
    <button class="pill3d" id="v3d-reset">Сброс вида</button>
    <button class="pill3d" id="v3d-top">Вид сверху</button>
    <button class="pill3d active3d" id="v3d-center" title="Центрировать на роботе">Центр</button>
    <button class="pill3d exit3d" id="v3d-exit" title="Вернуться к 2D-пульту (Esc)">✕ 2D-пульт</button>
  </header>
  <aside class="card3d glass3d">
    <div class="cardhead3d">
      <div><h2>Настройки диорамы</h2><p>Крутите сцену мышью или пальцем</p></div>
      <button id="v3d-play" class="playbtn">Пауза</button>
    </div>
    <div class="sliders3d">
      <div class="sl3d">
        <div class="sllab"><span>Высота стен</span><span id="v3d-val-height" class="val">1.35 м</span></div>
        <input id="v3d-height" type="range" min="0.15" max="2.6" step="0.05" value="1.35">
      </div>
      <div class="sl3d">
        <div class="sllab"><span>Прозрачность стен</span><span id="v3d-val-opacity" class="val">28%</span></div>
        <input id="v3d-opacity" type="range" min="0.05" max="0.85" step="0.01" value="0.28">
      </div>
      <div class="sl3d">
        <div class="sllab"><span>Наклон</span><span id="v3d-val-tilt" class="val">48°</span></div>
        <input id="v3d-tilt" type="range" min="0" max="82" step="1" value="48">
      </div>
    </div>
    <div class="toggles3d">
      <label><span>Траектория уборки</span><span class="switch3d"><input id="v3d-tg-path" type="checkbox" checked><span class="track3d"><span class="thumb3d"></span></span></span></label>
      <label><span>Мебель (силуэты)</span><span class="switch3d"><input id="v3d-tg-furn" type="checkbox" checked><span class="track3d"><span class="thumb3d"></span></span></span></label>
      <label><span>Сетка пола</span><span class="switch3d"><input id="v3d-tg-grid" type="checkbox" checked><span class="track3d"><span class="thumb3d"></span></span></span></label>
    </div>
    <div id="v3d-info" class="info3d"></div>
    <div id="v3d-note" class="note3d"></div>
  </aside>
</div>
<script src="/vendor/three.min.js"></script>
<script src="/vendor/OrbitControls.js"></script>
<script>
const $=id=>document.getElementById(id);
$('mac').textContent="MAC … (локальный брокер)";
const DEVNAMES={Standby:'Ожидание',Charging:'Зарядка',Working:'Уборка',Malfunction:'Ошибка',Upgrading:'Обновление'};
function log(t){const l=$('log');l.textContent=(new Date().toLocaleTimeString()+'  '+t+'\n'+l.textContent).slice(0,1500);}
function applyState(s){
  $('state').textContent = DEVNAMES[s.state]||s.state||'—';
  $('batt').textContent = (s.battery==null?'—':s.battery+'%');
  $('batbar').style.width=(s.battery||0)+'%';
  const on=s.online && (Date.now()/1000 - s.ts < 120);
  $('dot').className='dot'+(on?' on':''); $('conn').textContent=on?'на связи':'нет связи';
}
async function post(body){const r=await fetch('/cmd',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});return r.json();}
async function cmd(a){log('cmd '+a+' …');const j=await post({action:a});log((j.ok?'ok ':'ERR ')+a+' '+JSON.stringify(j.sent||j.error));}
async function fan(l,el){mark('fan',el);log('fan '+l);const j=await post({action:'fan',level:l});log(JSON.stringify(j.sent||j.error));}
async function tank(l,el){mark('tank',el);log('tank '+l);const j=await post({action:'tank',level:l});log(JSON.stringify(j.sent||j.error));}
function mark(grp,el){document.querySelectorAll('#'+grp+' .btn').forEach(b=>b.classList.remove('active'));if(el)el.classList.add('active');}
let manOn=false;
async function manToggle(){
  manOn=!manOn;
  await post({action:'manual',dir: manOn?'enter':'exit'});
  $('manToggle').textContent = manOn?'⏹ Выключить режим пульта':'🎮 Включить режим пульта';
  $('manToggle').className = manOn?'btn err':'btn sec';
  $('manTag').textContent = manOn?'режим ВКЛЮЧЁН':'режим выключен';
  $('manPad').style.opacity = manOn?'1':'.45';
  $('manPad').style.pointerEvents = manOn?'auto':'none';
  log('manual '+(manOn?'enter (5)':'exit (6)'));
}
async function man(d){ if(!manOn && d!=='stop') return; await post({action:'manual',dir:d}); log('manual '+d); }

/* ======================================================================
   КАРТА: интерактивный 2D-вьюпорт + текстуры + оверлей
   Централизованный пересчёт экран <-> координаты карты (клетки, Y вверх):
     mapToScreen(view,x,y), screenToMap(view,sx,sy), toScreen(x,y), toMap(sx,sy)
   view = {cx, cy, scale (px/клетка), rot (рад, + = против часовой)}
   ====================================================================== */
const PAL={5:[70,170,100],13:[230,100,90],2:[90,120,210],9:[220,190,80],1:[150,150,160],6:[190,130,210],4:[90,205,205],3:[120,200,120],7:[200,160,120]};
// (PAL — исходная палитра для справки; актуальные цвета/текстуры задаёт MAP_STYLE)
const MAP_FLIP_Y=true;   // отразить карту сверху вниз (зеркало по вертикали)
const TILT_MAX=70*Math.PI/180;   // третья ось: макс. наклон (рад), 0 = вид сверху
/* Сменный слой текстур: меняйте цвета/виды здесь, не трогая рендер. */
const MAP_STYLE={
  layerScale: 8,                 // px на клетку в статическом offscreen-слое
  roomStyles: {                  // области пола (значение клетки != 0 и не стена)
    5:  {name:'Комната 1', color:'#2e8a62', texture:'wood'},
    13: {name:'Комната 2', color:'#b4534b', texture:'tile'},
    9:  {name:'Комната 3', color:'#b8922a', texture:'carpet'},
    3:  {name:'Комната 4', color:'#3d8f5a', texture:'wood'}
  },
  wall: {name:'Стены', color:'#3f63b8', texture:'brick'},
  // виды текстур: wood | tile | carpet | brick | flat (или null)
  textures: {
    wood:   {tilePx:64, plankRows:4, plankCols:1, seam:'rgba(0,0,0,.30)', grain:.12},
    tile:   {tilePx:64, grid:2, grout:'rgba(0,0,0,.28)', shine:.12},
    carpet: {tilePx:48, dots:260, noise:.16},
    brick:  {tilePx:64, rows:4, cols:2, mortar:'rgba(190,210,255,.30)', shade:.14},
    flat:   null
  }
};
function hexToRgb(h){h=h.replace('#','');if(h.length===3)h=h.split('').map(x=>x+x).join('');return [parseInt(h.slice(0,2),16),parseInt(h.slice(2,4),16),parseInt(h.slice(4,6),16)];}
function shadeHex(hex,amt){const [r,g,b]=hexToRgb(hex);const f=v=>Math.max(0,Math.min(255,Math.round(amt>=0?v+(255-v)*amt:v*(1+amt))));const t=x=>Math.max(0,Math.min(255,Math.round(x))).toString(16).padStart(2,'0');return '#'+t(f(r))+t(f(g))+t(f(b));}
function makeRnd(seed){return function(){seed=(seed*1664525+1013904223)>>>0;return seed/4294967296;};}
const tileCache=new Map();
function makeTextureTile(kind,colorHex,key){
  const cfg=MAP_STYLE.textures[kind]; if(!cfg) return null;
  const ck=kind+'|'+colorHex; if(tileCache.has(ck)) return tileCache.get(ck);
  const size=cfg.tilePx||64;
  const cv=document.createElement('canvas'); cv.width=size; cv.height=size;
  const g=cv.getContext('2d'); const rnd=makeRnd(((key|0)*2654435761 + size*97)>>>0 || 1);
  g.fillStyle=colorHex; g.fillRect(0,0,size,size);
  if(kind==='wood'){
    const rows=cfg.plankRows||4, cols=cfg.plankCols||1, rh=size/rows, cw=size/cols;
    for(let r=0;r<rows;r++){
      const off=(r%2)*cw/2;
      for(let c=-1;c<=cols;c++){
        const x=c*cw+off, y=r*rh;
        g.fillStyle=shadeHex(colorHex,(rnd()-.5)*cfg.grain*2);
        g.fillRect(x,y,cw,rh);
        g.strokeStyle='rgba(0,0,0,.10)'; g.lineWidth=1;
        for(let k=0;k<2;k++){const yy=y+2+rnd()*(rh-4);g.beginPath();g.moveTo(x+2,yy);g.lineTo(x+cw-2,yy+(rnd()-.5)*2);g.stroke();}
        g.fillStyle=cfg.seam; g.fillRect(x,y,cw,1); g.fillRect(x,y,1,rh);
      }
    }
  } else if(kind==='tile'){
    const n=cfg.grid||2, ts=size/n;
    for(let y=0;y<n;y++)for(let x=0;x<n;x++){
      g.fillStyle=shadeHex(colorHex,((x+y)%2?.07:-.05)+(rnd()-.5)*.04);
      g.fillRect(x*ts,y*ts,ts,ts);
      g.strokeStyle='rgba(255,255,255,'+cfg.shine+')'; g.lineWidth=1;
      g.beginPath();g.moveTo(x*ts+2,y*ts+ts-2);g.lineTo(x*ts+ts-2,y*ts+2);g.stroke();
    }
    g.strokeStyle=cfg.grout; g.lineWidth=2;
    for(let i=0;i<=n;i++){g.beginPath();g.moveTo(i*ts,0);g.lineTo(i*ts,size);g.stroke();g.beginPath();g.moveTo(0,i*ts);g.lineTo(size,i*ts);g.stroke();}
  } else if(kind==='carpet'){
    const dots=cfg.dots||200;
    for(let i=0;i<dots;i++){
      g.fillStyle=shadeHex(colorHex,(rnd()-.5)*cfg.noise*2);
      g.fillRect(rnd()*size,rnd()*size,1.5,1.5);
    }
  } else if(kind==='brick'){
    const rows=cfg.rows||4, cols=cfg.cols||2, bh=size/rows, bw=size/cols;
    for(let r=0;r<rows;r++){
      const off=(r%2)*bw/2;
      for(let c=-1;c<=cols;c++){
        g.fillStyle=shadeHex(colorHex,(rnd()-.5)*cfg.shade*2);
        g.fillRect(c*bw+off+1,r*bh+1,bw-2,bh-2);
      }
    }
    g.strokeStyle=cfg.mortar; g.lineWidth=2;
    for(let r=0;r<=rows;r++){g.beginPath();g.moveTo(0,r*bh);g.lineTo(size,r*bh);g.stroke();}
    for(let r=0;r<rows;r++){const off=(r%2)*bw/2;for(let c=0;c<=cols;c++){g.beginPath();g.moveTo(c*bw+off,r*bh);g.lineTo(c*bw+off,(r+1)*bh);g.stroke();}}
  }
  tileCache.set(ck,cv); return cv;
}

// ---- view state ----
const cvEl=$('mapCanvas');
let cw=1, ch=1;
let view={cx:0,cy:0,scale:1,rot:0,tilt:0};
let fitScale=1, viewReady=false, anim=null, rafId=0;
let mapData=null, staticLayer=null;
let selRooms=new Set();
let robotTrail=[];
let pivotMode='center';       // 'center' | 'robot'
let drawMode=null, dragStart=null, dragNow=null;
let pendZones=[], pendWalls=[], editHist=[];
let pointers=new Map(), dragState=null, pinch=null;

function cloneView(v){return {cx:v.cx,cy:v.cy,scale:v.scale,rot:v.rot,tilt:v.tilt||0};}
function mapToScreen(v,x,y){
  const dx=x-v.cx; let dy=y-v.cy; const c=Math.cos(v.rot), s=Math.sin(v.rot), ct=Math.cos(v.tilt||0);
  if(MAP_FLIP_Y) dy=-dy;
  return [cw/2 + (dx*c - dy*s)*v.scale, ch/2 - (dx*s + dy*c)*v.scale*ct];
}
function screenToMap(v,sx,sy){
  const ct=Math.max(0.05,Math.cos(v.tilt||0));
  const rx=(sx-cw/2)/v.scale, ry=-(sy-ch/2)/(v.scale*ct), c=Math.cos(v.rot), s=Math.sin(v.rot);
  const x=v.cx + rx*c + ry*s, y=v.cy - rx*s + ry*c;
  return [x, MAP_FLIP_Y ? 2*v.cy - y : y];
}
function toScreen(x,y){return mapToScreen(view,x,y);}
function toMap(sx,sy){return screenToMap(view,sx,sy);}
function computeFitScale(){
  if(!mapData) return 1;
  const availW=Math.max(40,cw-48), availH=Math.max(40,ch-88);
  return Math.min(availW/mapData.w, availH/mapData.h);
}
function clampView(v){
  const minS=fitScale*0.55, maxS=fitScale*12;
  v.scale=Math.max(minS,Math.min(maxS,v.scale));
  v.cx=Math.max(0,Math.min(mapData?mapData.w:0,v.cx));
  v.cy=Math.max(0,Math.min(mapData?mapData.h:0,v.cy));
  v.rot=Math.atan2(Math.sin(v.rot),Math.cos(v.rot));
  v.tilt=Math.max(0,Math.min(TILT_MAX,v.tilt||0));
}
function fitTarget(){return {cx:mapData.w/2, cy:mapData.h/2, scale:fitScale, rot:0, tilt:0};}
function zoomViewAt(v,sx,sy,factor){
  if(!mapData) return;
  const anchor=screenToMap(v,sx,sy);
  v.scale=Math.max(fitScale*0.55,Math.min(fitScale*12,v.scale*factor));
  const now=screenToMap(v,sx,sy);
  v.cx += anchor[0]-now[0];
  v.cy += anchor[1]-now[1];
  clampView(v);
}
function panViewByScreen(v,dxPx,dyPx){
  const a=screenToMap(v,cw/2,ch/2), b=screenToMap(v,cw/2+dxPx,ch/2+dyPx);
  v.cx -= (b[0]-a[0]);
  v.cy -= (b[1]-a[1]);
  clampView(v);
}
function rotateViewAroundPivot(v,dAngle,pivot){
  const ps=mapToScreen(v,pivot[0],pivot[1]);
  v.rot+=dAngle;
  const q=screenToMap(v,ps[0],ps[1]);
  v.cx += pivot[0]-q[0];
  v.cy += pivot[1]-q[1];
  v.rot=Math.atan2(Math.sin(v.rot),Math.cos(v.rot));
  clampView(v);
}
function pivotWorld(){
  if(pivotMode==='robot' && mapData && mapData.robot) return [mapData.robot.x,mapData.robot.y];
  return [mapData?mapData.w/2:0, mapData?mapData.h/2:0];
}

// ---- animation + draw scheduling ----
function animateTo(target,dur){
  if(!mapData) return;
  const from=cloneView(view);
  if(target.tilt==null) target.tilt=from.tilt;
  // кратчайший путь по углу
  let dr=target.rot-from.rot; dr=Math.atan2(Math.sin(dr),Math.cos(dr));
  target.rot=from.rot+dr;
  anim={t0:performance.now(),dur:dur||220,from,to:target};
  requestDraw();
}
function requestDraw(){ if(!rafId) rafId=requestAnimationFrame(tick); }
function tick(now){
  rafId=0;
  if(anim){
    const k=Math.min(1,(now-anim.t0)/anim.dur);
    const e=k<.5?2*k*k:1-Math.pow(-2*k+2,2)/2;
    const f=anim.from,t=anim.to;
    view.cx=f.cx+(t.cx-f.cx)*e; view.cy=f.cy+(t.cy-f.cy)*e;
    view.scale=f.scale+(t.scale-f.scale)*e; view.rot=f.rot+(t.rot-f.rot)*e;
    view.tilt=f.tilt+(t.tilt-f.tilt)*e;
    if(k>=1){ view={...t}; view.rot=Math.atan2(Math.sin(view.rot),Math.cos(view.rot)); clampView(view); anim=null; }
    updateMapStatus();
    drawScene();
    if(anim) requestDraw();
    return;
  }
  drawScene();
}

// ---- static map layer (textures; rebuild only when grid/selection changes) ----
function buildStaticLayer(){
  if(!mapData) return;
  const w=mapData.w,h=mapData.h,g=mapData.grid,LS=MAP_STYLE.layerScale;
  if(!staticLayer) staticLayer=document.createElement('canvas');
  if(staticLayer.width!==w*LS||staticLayer.height!==h*LS){staticLayer.width=w*LS;staticLayer.height=h*LS;}
  const lc=staticLayer.getContext('2d');
  lc.setTransform(1,0,0,1,0,0); lc.clearRect(0,0,staticLayer.width,staticLayer.height);
  const styles=new Map();
  function styleFor(v){
    if(styles.has(v)) return styles.get(v);
    const rs=MAP_STYLE.roomStyles[v];
    let kind,color;
    if(rs){ kind=rs.texture||'flat'; color=selRooms.has(v)?shadeHex(rs.color,0.30):rs.color; }
    else  { kind=MAP_STYLE.wall.texture||'flat'; color=MAP_STYLE.wall.color; }
    const st={kind,color,pattern:null};
    if(kind!=='flat'){
      const tile=makeTextureTile(kind,color,v);
      if(tile) st.pattern=lc.createPattern(tile,'repeat');
    }
    if(!st.pattern) st.pattern=color;
    styles.set(v,st); return st;
  }
  for(let gy=0;gy<h;gy++){
    const py=(h-1-gy)*LS, row=gy*w; let x=0;
    while(x<w){
      const v=g[row+x];
      if(v===0){x++;continue;}
      let x2=x+1; while(x2<w && g[row+x2]===v) x2++;
      lc.fillStyle=styleFor(v).pattern;
      lc.fillRect(x*LS,py,(x2-x)*LS,LS);
      x=x2;
    }
  }
}

function b64bytes(s){const bin=atob(s);const a=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)a[i]=bin.charCodeAt(i);return a;}

function renderMap(m){
  if(!m || !m.grid || !m.w || !m.h) return;
  const grid=b64bytes(m.grid);
  const prevW=mapData&&mapData.w, prevH=mapData&&mapData.h;
  let gridChanged=!mapData || !mapData.grid || mapData.grid.length!==grid.length;
  if(!gridChanged){ for(let i=0;i<grid.length;i++){ if(grid[i]!==mapData.grid[i]){gridChanged=true;break;} } }
  mapData={
    w:m.w,h:m.h,res:m.res||5,grid,
    rooms:m.rooms||[], forbidden:m.forbidden||[], walls:m.walls||[],
    charger:m.charger||null, robot:m.robot||null
  };
  if(prevW!==m.w || prevH!==m.h){
    fitScale=computeFitScale();
    if(viewReady && mapData) animateTo(fitTarget(),220);
  }
  if(gridChanged) buildStaticLayer();
  if(m.robot){
    const r=[m.robot.x,m.robot.y];
    if(!robotTrail.length || Math.hypot(r[0]-robotTrail[robotTrail.length-1][0], r[1]-robotTrail[robotTrail.length-1][1])>0.6){
      robotTrail.push(r); if(robotTrail.length>4000) robotTrail.splice(0,robotTrail.length-4000);
    }
  }
  renderRooms(mapData.rooms);
  if(!viewReady){
    cw=Math.max(1,cvEl.clientWidth); ch=Math.max(1,cvEl.clientHeight);
    fitScale=computeFitScale();
    view=fitTarget();
    // стартовый вид из URL: ?rot=30&tilt=58&pivot=robot&zoom=1.15
    try{
      const Q=new URLSearchParams(location.search);
      const qRot=parseFloat(Q.get('rot')), qTilt=parseFloat(Q.get('tilt')), qZoom=parseFloat(Q.get('zoom'));
      if(isFinite(qRot)) view.rot=qRot*Math.PI/180;
      if(isFinite(qTilt)) view.tilt=Math.max(0,Math.min(TILT_MAX,qTilt*Math.PI/180));
      if(isFinite(qZoom)) view.scale=fitScale*Math.max(0.55,Math.min(12,qZoom));
      if(Q.get('pivot')==='robot'){pivotMode='robot';const pb=$('pivotBtn');if(pb)pb.textContent='⟳ Ось: робот';}
    }catch(_){}
    clampView(view);
    viewReady=true;
  }
  const hint=$('mapHint'); if(hint) hint.style.display='none';
  updateMapStatus();
  requestDraw();
  if(location.hash==='#3d' && !overlay3dOpen) open3D();
  else sync3DOnMapUpdate();
}

// ---- overlay drawing (each frame is cheap: cached layer transform + vector overlay) ----
function drawScene(){
  const dpr=window.devicePixelRatio||1;
  const W=Math.max(1,Math.round(cw*dpr)), H=Math.max(1,Math.round(ch*dpr));
  if(cvEl.width!==W||cvEl.height!==H){cvEl.width=W;cvEl.height=H;}
  const ctx=cvEl.getContext('2d');
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.fillStyle='#11141a'; ctx.fillRect(0,0,cw,ch);
  if(!mapData) return;
  if(staticLayer){
    ctx.save();
    ctx.translate(cw/2,ch/2);
    ctx.scale(1, Math.cos(view.tilt||0));
    ctx.rotate(-view.rot);
    ctx.scale(view.scale, MAP_FLIP_Y ? -view.scale : view.scale);
    ctx.translate(-view.cx,-(mapData.h-view.cy));
    ctx.imageSmoothingEnabled=true; ctx.imageSmoothingQuality='high';
    ctx.drawImage(staticLayer,0,0,mapData.w,mapData.h);
    ctx.restore();
  }
  const P=(x,y)=>toScreen(x,y);
  const poly=(pts,fill,stroke,dash)=>{ctx.setLineDash(dash||[]);ctx.beginPath();pts.forEach((p,i)=>{const q=P(p[0],p[1]);i?ctx.lineTo(q[0],q[1]):ctx.moveTo(q[0],q[1]);});ctx.closePath();if(fill){ctx.fillStyle=fill;ctx.fill();}ctx.strokeStyle=stroke;ctx.lineWidth=2;ctx.stroke();ctx.setLineDash([]);};
  const line=(l,stroke,dash,width)=>{ctx.setLineDash(dash||[]);const a=P(l[0],l[1]),b=P(l[2],l[3]);ctx.beginPath();ctx.moveTo(a[0],a[1]);ctx.lineTo(b[0],b[1]);ctx.strokeStyle=stroke;ctx.lineWidth=width||3;ctx.stroke();ctx.setLineDash([]);};
  // trail (client-side accumulation of incoming robot positions)
  if(robotTrail.length>1){
    ctx.beginPath();
    robotTrail.forEach((p,i)=>{const q=P(p[0],p[1]);i?ctx.lineTo(q[0],q[1]):ctx.moveTo(q[0],q[1]);});
    ctx.strokeStyle='rgba(110,190,255,.55)'; ctx.lineWidth=2; ctx.lineJoin='round'; ctx.setLineDash([]); ctx.stroke();
  }
  if(mapData.forbidden) for(const pg of mapData.forbidden) poly(pg,'rgba(229,72,77,.25)','#e5484d');
  if(mapData.walls) for(const l of mapData.walls) line(l,'#e0a21a');
  for(const pg of pendZones) poly(pg,'rgba(90,205,205,.25)','#4ad',[6,4]);
  for(const l of pendWalls) line(l,'#4ad',[6,4]);
  if(dragStart&&dragNow){
    if(drawMode==='zone') poly(rectPts(dragStart,dragNow),'rgba(90,205,205,.18)','#4ad',[4,3]);
    else if(drawMode==='wall') line([dragStart[0],dragStart[1],dragNow[0],dragNow[1]],'#4ad',[4,3]);
  }
  if(mapData.charger){
    const q=P(mapData.charger.x,mapData.charger.y);
    ctx.fillStyle='#2fbf71'; ctx.fillRect(q[0]-5,q[1]-5,10,10);
    ctx.strokeStyle='#fff'; ctx.lineWidth=1.5; ctx.strokeRect(q[0]-5,q[1]-5,10,10);
  }
  if(mapData.robot){
    const q=P(mapData.robot.x,mapData.robot.y);
    ctx.beginPath(); ctx.arc(q[0],q[1],7,0,Math.PI*2); ctx.fillStyle='#2f6bff'; ctx.fill();
    ctx.lineWidth=2; ctx.strokeStyle='#fff'; ctx.stroke();
    const a=(mapData.robot.a||0)*Math.PI/180;
    const hp=P(mapData.robot.x+Math.cos(a),mapData.robot.y+Math.sin(a));
    let fx=hp[0]-q[0], fy=hp[1]-q[1]; const fl=Math.hypot(fx,fy)||1; fx/=fl; fy/=fl;
    ctx.beginPath(); ctx.moveTo(q[0],q[1]); ctx.lineTo(q[0]+fx*13,q[1]+fy*13); ctx.strokeStyle='#fff'; ctx.lineWidth=2; ctx.stroke();
  }
  // indicator of rotation pivot while rotating
  if(dragState && dragState.mode==='rotate'){
    const pv=pivotWorld(), q=P(pv[0],pv[1]);
    ctx.beginPath(); ctx.arc(q[0],q[1],5,0,Math.PI*2); ctx.strokeStyle='#e0a21a'; ctx.lineWidth=2; ctx.stroke();
  }
}
function rectPts(a,b){return [[a[0],a[1]],[b[0],a[1]],[b[0],b[1]],[a[0],b[1]]];}

// ---- rooms UI ----
function renderRooms(rooms){
  const el=$('rooms'); if(!rooms||!rooms.length){el.textContent='нет комнат в карте';return;}
  el.innerHTML=''; rooms.forEach(r=>{
    const b=document.createElement('button'); b.className='btn'+(selRooms.has(r.id)?' ':' sec'); b.style.margin='4px 0';b.style.padding='8px';b.style.fontSize='13px';
    b.textContent=(selRooms.has(r.id)?'☑ ':'☐ ')+(r.name||('комната '+r.id))+' (#'+r.id+')';
    b.onclick=()=>toggleRoom(r.id); el.appendChild(b);
  });
  $('roomBtn').disabled = selRooms.size===0;
}
function toggleRoom(id){
  if(selRooms.has(id)) selRooms.delete(id); else selRooms.add(id);
  buildStaticLayer(); renderRooms(mapData?mapData.rooms:[]); requestDraw();
}
async function roomClean(){
  const ids=[...selRooms]; if(!ids.length)return;
  log('room_clean '+ids.join(','));
  const j=await post({action:'room_clean',rooms:ids});
  log((j.ok?'ok ':'ERR ')+JSON.stringify(j.sent||j.error));
}
function syncTiltUI(){
  const deg=Math.round((view.tilt||0)*180/Math.PI);
  const r=$('tiltRange'); if(r && document.activeElement!==r) r.value=deg;
  const s=$('tiltVal'); if(s) s.textContent=deg+'°';
}
function updateMapStatus(){
  syncTiltUI();
  const el=$('mapStatus'); if(!el) return;
  if(!mapData){el.textContent='';return;}
  const zoom=Math.round(view.scale/fitScale*100);
  const deg=Math.round(view.rot*180/Math.PI);
  const tilt=Math.round((view.tilt||0)*180/Math.PI);
  el.textContent='Масштаб '+zoom+'% · поворот '+deg+'° · наклон '+tilt+'° · ось: '+(pivotMode==='center'?'центр карты':'робот')+' · колесо — зум, тянуть — сдвиг, Shift — поворот, Alt — наклон';
}

// ---- screen <-> map for mouse/pointer editing ----
function evMapXY(e){const r=cvEl.getBoundingClientRect();return toMap(e.clientX-r.left,e.clientY-r.top);}
function evCell(e){
  if(!mapData) return null;
  const [x,y]=evMapXY(e);
  return [Math.max(0,Math.min(mapData.w,Math.round(x))),Math.max(0,Math.min(mapData.h,Math.round(y)))];
}
function sampleRoomAtScreen(sx,sy){
  if(!mapData) return 0;
  const [x,y]=toMap(sx,sy);
  if(x<0||y<0||x>=mapData.w||y>=mapData.h) return 0;
  const gx=Math.floor(x), gy=Math.floor(y);
  return mapData.grid[gy*mapData.w+gx]||0;
}
// ---- forbidden zones editing ----
function setDraw(mode,el){
  drawMode=(drawMode===mode)?null:mode;
  $('drawZone').classList.toggle('active',drawMode==='zone');
  $('drawWall').classList.toggle('active',drawMode==='wall');
  cvEl.classList.toggle('drawing',!!drawMode);
  $('zoneHint').textContent=drawMode?('рисуйте '+(drawMode==='zone'?'прямоугольник зоны':'линию стены')+' мышью на карте'):'выберите «Зона» или «Стена» и нарисуйте на карте';
}
function undoEdit(){const last=editHist.pop();if(!last){return;}if(last==='zone')pendZones.pop();else pendWalls.pop();requestDraw();}
async function applyForbidden(){
  const walls=[...(mapData&&mapData.walls||[]),...pendWalls];
  const zones=[...(mapData&&mapData.forbidden||[]),...pendZones];
  log('forbidden_set walls='+walls.length+' zones='+zones.length);
  const j=await post({action:'forbidden_set',walls,zones});
  if(j.ok){pendZones=[];pendWalls=[];editHist=[];log('ok '+JSON.stringify(j.sent));}else log('ERR '+JSON.stringify(j.error));
}
async function clearForbidden(){
  if(!confirm('Удалить ВСЕ запретные зоны и виртуальные стены с устройства?'))return;
  pendZones=[];pendWalls=[];editHist=[];
  const j=await post({action:'forbidden_clear'});log((j.ok?'ok cleared ':'ERR ')+JSON.stringify(j.sent||j.error));
}

// ---- map controls ----
$('fitBtn').onclick=()=>{if(!mapData)return;fitScale=computeFitScale();animateTo(fitTarget(),260);};
$('topBtn').onclick=()=>{if(!mapData)return;const t=cloneView(view);t.rot=0;t.tilt=0;animateTo(t,220);};
$('pivotBtn').onclick=()=>{pivotMode=(pivotMode==='center')?'robot':'center';$('pivotBtn').textContent=pivotMode==='center'?'⟳ Ось: центр':'⟳ Ось: робот';updateMapStatus();};
$('rotL').onclick=()=>{if(!mapData)return;const t=cloneView(view);rotateViewAroundPivot(t,Math.PI/12,pivotWorld());animateTo(t,180);};
$('rotR').onclick=()=>{if(!mapData)return;const t=cloneView(view);rotateViewAroundPivot(t,-Math.PI/12,pivotWorld());animateTo(t,180);};
const tiltRangeEl=$('tiltRange');
tiltRangeEl.addEventListener('input',()=>{
  if(!mapData){syncTiltUI();return;}
  anim=null;
  view.tilt=Math.max(0,Math.min(TILT_MAX,(+tiltRangeEl.value||0)*Math.PI/180));
  clampView(view); updateMapStatus(); requestDraw();
});
tiltRangeEl.addEventListener('change',()=>{if(mapData){clampView(view);updateMapStatus();requestDraw();}});

// ---- pointer interaction: pan / zoom / rotate / draw / room click ----
function relXY(e){const r=cvEl.getBoundingClientRect();return [e.clientX-r.left,e.clientY-r.top];}
cvEl.addEventListener('contextmenu',e=>e.preventDefault());
cvEl.addEventListener('wheel',e=>{
  if(!mapData) return;
  e.preventDefault();
  const [sx,sy]=relXY(e);
  let dy=e.deltaY; if(e.deltaMode===1) dy*=32; else if(e.deltaMode===2) dy*=ch;
  const factor=Math.exp(-dy*0.0015);
  const base=anim?cloneView(anim.to):cloneView(view);
  zoomViewAt(base,sx,sy,factor);
  animateTo(base,140);
},{passive:false});

cvEl.addEventListener('pointerdown',e=>{
  if(!mapData) return;
  const [sx,sy]=relXY(e);
  pointers.set(e.pointerId,{x:sx,y:sy});
  try{cvEl.setPointerCapture(e.pointerId);}catch(_){}
  if(pointers.size===1){
    anim=null;
    const isDraw=(drawMode && e.button===0 && !e.shiftKey && !e.altKey);
    if(e.button===0 && e.shiftKey){
      const pv=pivotWorld();
      dragState={mode:'rotate',id:e.pointerId,pivotWorld:pv,lastX:sx};
    } else if(e.button===0 && e.altKey){
      e.preventDefault();
      dragState={mode:'tilt',id:e.pointerId,lastY:sy};
    } else if(isDraw){
      const c=evCell(e);
      if(c){dragStart=c;dragNow=c;dragState={mode:'draw',id:e.pointerId};}
    } else if(e.button===0 || e.button===1 || e.button===2){
      dragState={mode:'pan',id:e.pointerId,sx,sy,view:cloneView(view),moved:false};
    }
    cvEl.classList.toggle('dragging',!!(dragState&&dragState.mode==='pan'));
  } else if(pointers.size===2){
    dragState=null;dragStart=null;dragNow=null;cvEl.classList.remove('dragging');
    const pts=[...pointers.values()];
    const ids=[...pointers.keys()];
    pinch={ids,dist0:Math.max(1,Math.hypot(pts[0].x-pts[1].x,pts[0].y-pts[1].y)),
           mx0:(pts[0].x+pts[1].x)/2,my0:(pts[0].y+pts[1].y)/2,view:cloneView(view)};
    requestDraw();
  }
});
cvEl.addEventListener('pointermove',e=>{
  if(!mapData) return;
  const [sx,sy]=relXY(e);
  if(pointers.has(e.pointerId)) pointers.set(e.pointerId,{x:sx,y:sy});
  if(pinch && pinch.ids.includes(e.pointerId)){
    const p0=pointers.get(pinch.ids[0]), p1=pointers.get(pinch.ids[1]);
    if(p0&&p1){
      const dist=Math.max(1,Math.hypot(p0.x-p1.x,p0.y-p1.y));
      const mx=(p0.x+p1.x)/2, my=(p0.y+p1.y)/2;
      const v=cloneView(pinch.view);
      zoomViewAt(v,pinch.mx0,pinch.my0,dist/pinch.dist0);
      panViewByScreen(v,mx-pinch.mx0,my-pinch.my0);
      view=v; updateMapStatus(); requestDraw();
    }
    return;
  }
  if(!dragState || dragState.id!==e.pointerId) return;
  if(dragState.mode==='pan'){
    const v=cloneView(dragState.view);
    const a=screenToMap(v,dragState.sx,dragState.sy), b=screenToMap(v,sx,sy);
    v.cx -= (b[0]-a[0]); v.cy -= (b[1]-a[1]);
    clampView(v); view=v;
    if(Math.hypot(sx-dragState.sx,sy-dragState.sy)>3) dragState.moved=true;
    updateMapStatus(); requestDraw();
  } else if(dragState.mode==='tilt'){
    // третья ось: наклон по вертикальному движению мыши (Alt+перетаскивание)
    const dy=sy-dragState.lastY; dragState.lastY=sy;
    view.tilt=Math.max(0,Math.min(TILT_MAX,(view.tilt||0)-dy*0.006));
    clampView(view); updateMapStatus(); requestDraw();
  } else if(dragState.mode==='rotate'){
    // поворот по горизонтальному движению мыши (без скачков у точки пивота)
    const d=(sx-dragState.lastX)*0.012; dragState.lastX=sx;
    const pv=pivotWorld(); dragState.pivotWorld=pv;
    if(d) rotateViewAroundPivot(view,d,pv);
    updateMapStatus(); requestDraw();
  } else if(dragState.mode==='draw'){
    const c=evCell(e); if(c){dragNow=c;requestDraw();}
  }
});
function endPointer(e,isCancel){
  const had=pointers.has(e.pointerId);
  if(pinch && pinch.ids.includes(e.pointerId)){
    pointers.delete(e.pointerId);
    if(pointers.size<2) pinch=null;
    dragState=null; cvEl.classList.remove('dragging'); requestDraw(); return;
  }
  pointers.delete(e.pointerId);
  if(!had) return;
  if(dragState && dragState.id===e.pointerId){
    const st=dragState; dragState=null; cvEl.classList.remove('dragging');
    if(st.mode==='pan' && !st.moved && !isCancel && !drawMode){
      const [sx,sy]=relXY(e);
      const id=sampleRoomAtScreen(sx,sy);
      if(id>0){toggleRoom(id);}
    } else if(st.mode==='draw' && dragStart && dragNow && !isCancel){
      if(drawMode==='zone'){
        const a=dragStart,b=dragNow;
        if(Math.abs(a[0]-b[0])>2 && Math.abs(a[1]-b[1])>2){pendZones.push(rectPts(a,b));editHist.push('zone');}
      } else if(drawMode==='wall'){
        const a=dragStart,b=dragNow;
        if(Math.hypot(a[0]-b[0],a[1]-b[1])>2){pendWalls.push([a[0],a[1],b[0],b[1]]);editHist.push('wall');}
      }
    }
    dragStart=null; dragNow=null; requestDraw();
  }
}
cvEl.addEventListener('pointerup',e=>endPointer(e,false));
cvEl.addEventListener('pointercancel',e=>endPointer(e,true));

function resizeCanvas(){
  cw=Math.max(1,cvEl.clientWidth); ch=Math.max(1,cvEl.clientHeight);
  if(mapData){
    fitScale=computeFitScale();
    if(!viewReady){view=fitTarget();viewReady=true;}
    else clampView(view);
    updateMapStatus();
  }
  requestDraw();
}
if(window.ResizeObserver){ new ResizeObserver(resizeCanvas).observe($('mapPanel')); }
window.addEventListener('resize',resizeCanvas);
resizeCanvas();

// ======================================================================
// 3D-ДИОРАМА КАРТЫ (Three.js r128 + OrbitControls, локально /vendor)
// ======================================================================
const S3={height:1.35, opacity:0.28, autoRotate:true, showPath:true, showFurn:true, showGrid:true};
let three=null, overlay3dOpen=false, static3dSig='', camAnim3d=null, labels3d=[], trail3dCount=-1, last3dTime=0, dims3dCache=null;

// 3D-сцена обрезается по занятой части карты (+ поля), чтобы диорама занимала кадр целиком
function getDims3D(){
  if(dims3dCache) return dims3dCache;
  const S=(mapData&&mapData.res?mapData.res:5)/100, w=mapData.w, h=mapData.h, g=mapData.grid;
  let x0=w,y0=h,x1=-1,y1=-1;
  for(let gy=0;gy<h;gy++){ const row=gy*w; for(let gx=0;gx<w;gx++){ if(g[row+gx]){ if(gx<x0)x0=gx; if(gx>x1)x1=gx; if(gy<y0)y0=gy; if(gy>y1)y1=gy; } } }
  if(x1<0){x0=0;y0=0;x1=w-1;y1=h-1;}
  const m=Math.ceil(.55/S);
  x0=Math.max(0,x0-m); y0=Math.max(0,y0-m); x1=Math.min(w-1,x1+m); y1=Math.min(h-1,y1+m);
  const cw=x1-x0+1, ch=y1-y0+1, W=cw*S, D=ch*S;
  dims3dCache={S,W,D,max:Math.max(W,D),x0,x1,y0,y1,cw,ch,cx:(x0+x1+1)/2,cy:(y0+y1+1)/2};
  return dims3dCache;
}
function mapDims3D(){ return getDims3D(); }
// world: X вправо, Y вверх, Z — «вниз» экрана при виде сверху (как в 2D с MAP_FLIP_Y)
function cellToWorld3D(x,y){
  const d=getDims3D();
  return [(x-d.cx)*d.S, (y-d.cy)*d.S*(MAP_FLIP_Y?1:-1)];
}
function gridSig3D(grid){
  let h=2166136261>>>0;
  for(let i=0;i<grid.length;i++){ h^=grid[i]; h=Math.imul(h,16777619)>>>0; }
  return mapData.w+'x'+mapData.h+':'+h.toString(16)+':'+MAP_FLIP_Y+':'+[...selRooms].sort().join(',');
}
function roomNameForValue(v){
  const rs=MAP_STYLE.roomStyles[v];
  let name=rs?rs.name:('Область '+v);
  if(mapData&&mapData.rooms && (v-1)%4===0){
    const id=Math.round((v-1)/4);
    const r=mapData.rooms.find(x=>x.id===id);
    if(r&&r.name) name=r.name;
  }
  return name;
}
function update3DInfo(){
  if(!three) return;
  const el=$('v3d-info'); if(!el||!mapData) return;
  const st=three.stats||{rooms:0,walls:0,furn:0};
  const trail=robotTrail.length;
  el.textContent='Карта '+mapData.w+'×'+mapData.h+' · '+((mapData.res||5))+' см/клетка · комнат: '+st.rooms+' · стен: '+st.walls+' · силуэтов: '+st.furn+' · точек следа: '+trail;
}

// ---- static 3D geometry: floor texture, walls, furniture, zones, labels ----
function dispose3DTree(obj){
  obj.traverse(o=>{
    if(o.geometry) try{o.geometry.dispose();}catch(_){}
    if(o.material){ const mats=Array.isArray(o.material)?o.material:[o.material]; mats.forEach(m=>{ if(m.map) try{m.map.dispose();}catch(_){} if(m.dispose) try{m.dispose();}catch(_){} }); }
  });
}
function clear3DGroup(g){
  while(g.children.length){ const c=g.children.pop(); dispose3DTree(c); }
}
function buildFloorTexture3D(){
  const d=getDims3D(), w=mapData.w, FS=8;
  const cv=document.createElement('canvas'); cv.width=d.cw*FS; cv.height=d.ch*FS;
  const ctx=cv.getContext('2d');
  const pats=new Map();
  function patFor(v){
    if(pats.has(v)) return pats.get(v);
    const rs=MAP_STYLE.roomStyles[v];
    let pat=null;
    if(rs){
      const kind=rs.texture||'flat';
      const color=selRooms.has(v)?shadeHex(rs.color,0.30):rs.color;
      if(kind!=='flat'){ const tile=makeTextureTile(kind,color,v); if(tile) pat=ctx.createPattern(tile,'repeat'); }
      if(!pat) pat=color;
    }
    pats.set(v,pat); return pat;
  }
  const g=mapData.grid;
  for(let gy=d.y0; gy<=d.y1; gy++){
    const py=(MAP_FLIP_Y ? (gy-d.y0) : (d.y1-gy))*FS, row=gy*w; let x=d.x0;
    while(x<=d.x1){
      const v=g[row+x];
      if(!v||!MAP_STYLE.roomStyles[v]){ x++; continue; }
      let x2=x+1; while(x2<=d.x1 && g[row+x2]===v) x2++;
      ctx.fillStyle=patFor(v);
      ctx.fillRect((x-d.x0)*FS,py,(x2-x)*FS,FS);
      x=x2;
    }
  }
  const tex=new THREE.CanvasTexture(cv);
  tex.minFilter=THREE.LinearFilter; tex.magFilter=THREE.LinearFilter; tex.generateMipmaps=false;
  tex.anisotropy=Math.min(4, three.renderer.capabilities.getMaxAnisotropy());
  return tex;
}
function mergeCells3D(cells){
  // жадное слияние клеток в прямоугольники: стены выглядят цельными, а инстансов меньше
  const set=new Set();
  for(let i=0;i<cells.length;i+=2) set.add(cells[i+1]*4096+cells[i]);
  const keys=[...set].sort((a,b)=>a-b), out=[];
  for(const key of keys){
    if(!set.has(key)) continue;
    const gy=Math.floor(key/4096), gx=key%4096;
    let x2=gx+1; while(set.has(gy*4096+x2)) x2++;
    let y2=gy+1;
    expand: while(true){ for(let x=gx;x<x2;x++){ if(!set.has(y2*4096+x)) break expand; } y2++; }
    for(let y=gy;y<y2;y++) for(let x=gx;x<x2;x++) set.delete(y*4096+x);
    out.push({gx,gy,x2,y2});
  }
  return out;
}
function makeInstanced3D(cells, mat, S){
  const rects=mergeCells3D(cells), count=rects.length; if(!count) return null;
  const geo=new THREE.BoxGeometry(1,1,1); geo.translate(0,0.5,0);
  const pos=geo.attributes.position, cols=[];
  for(let i=0;i<pos.count;i++){
    const y=Math.max(0,Math.min(1,pos.getY(i))), b=0.45+0.55*y;
    cols.push(b,b,b);
  }
  geo.setAttribute('color', new THREE.Float32BufferAttribute(cols,3));
  const mesh=new THREE.InstancedMesh(geo,mat,count); mesh.frustumCulled=false;
  const dummy=new THREE.Object3D();
  for(let i=0;i<count;i++){
    const r=rects[i];
    const [wx,wz]=cellToWorld3D((r.gx+r.x2)/2,(r.gy+r.y2)/2);
    dummy.position.set(wx,0.006,wz);
    dummy.scale.set((r.x2-r.gx)*S*1.002,1,(r.y2-r.gy)*S*1.002);
    dummy.rotation.set(0,0,0); dummy.updateMatrix();
    mesh.setMatrixAt(i,dummy.matrix);
  }
  mesh.instanceMatrix.needsUpdate=true;
  return mesh;
}
function rebuildStatic3D(force){
  if(!three||!mapData) return;
  const sig=gridSig3D(mapData.grid);
  if(!force && sig===static3dSig && dims3dCache){ update3DInfo(); return; }
  static3dSig=sig;
  const grp=three.staticGroup;
  clear3DGroup(grp);
  $('labels3d').innerHTML=''; labels3d=[];
  dims3dCache=null;
  const d=getDims3D(), S=d.S, w=mapData.w, h=mapData.h, g=mapData.grid;
  const isFloor=v=>v!==0 && !!MAP_STYLE.roomStyles[v];
  // floor texture plane (only floor/room cells, transparent elsewhere)
  const floorTex=buildFloorTexture3D();
  const floorMat=new THREE.MeshStandardMaterial({map:floorTex,transparent:true,alphaTest:.01,roughness:.9,metalness:0});
  const floor=new THREE.Mesh(new THREE.PlaneGeometry(d.W,d.D),floorMat);
  floor.rotation.x=-Math.PI/2; floor.position.y=0.006; floor.receiveShadow=true; grp.add(floor);
  // base plate + border + grid
  const base=new THREE.Mesh(new THREE.BoxGeometry(d.W+0.45,0.06,d.D+0.45),new THREE.MeshStandardMaterial({color:'#0c1322',roughness:.95,metalness:.05}));
  base.position.y=-0.035; base.receiveShadow=true; grp.add(base);
  const bpts=[[-d.W/2,-d.D/2],[d.W/2,-d.D/2],[d.W/2,d.D/2],[-d.W/2,d.D/2],[-d.W/2,-d.D/2]].map(p=>new THREE.Vector3(p[0],0.012,p[1]));
  grp.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(bpts),new THREE.LineBasicMaterial({color:'#38bdf8',transparent:true,opacity:.22})));
  const gp=[];
  for(let x=-d.W/2;x<=d.W/2+1e-6;x+=1) gp.push(x,0.014,-d.D/2,x,0.014,d.D/2);
  for(let z=-d.D/2;z<=d.D/2+1e-6;z+=1) gp.push(-d.W/2,0.014,z,d.W/2,0.014,z);
  const gridGeo=new THREE.BufferGeometry(); gridGeo.setAttribute('position',new THREE.Float32BufferAttribute(gp,3));
  const gridLines=new THREE.LineSegments(gridGeo,new THREE.LineBasicMaterial({color:'#38bdf8',transparent:true,opacity:.075}));
  gridLines.visible=S3.showGrid; grp.add(gridLines); three.gridLines=gridLines;
  // classify cells
  const wallCells=[], furnCells=[], roomCounts=new Map(); let floorCount=0;
  for(let gy=0;gy<h;gy++){
    for(let gx=0;gx<w;gx++){
      const v=g[gy*w+gx]; if(!v) continue;
      if(MAP_STYLE.roomStyles[v]){
        floorCount++;
        const st=roomCounts.get(v)||{n:0,sx:0,sy:0};
        st.n++; st.sx+=gx+0.5; st.sy+=gy+0.5; roomCounts.set(v,st);
      } else {
        let adj=false;
        if(gx>0 && isFloor(g[gy*w+gx-1])) adj=true;
        else if(gx<w-1 && isFloor(g[gy*w+gx+1])) adj=true;
        else if(gy>0 && isFloor(g[(gy-1)*w+gx])) adj=true;
        else if(gy<h-1 && isFloor(g[(gy+1)*w+gx])) adj=true;
        if(adj) wallCells.push(gx,gy); else furnCells.push(gx,gy);
      }
    }
  }
  // walls (glass, gradient via vertex colors)
  const wallMat=new THREE.MeshStandardMaterial({color:'#6f95ff',vertexColors:true,transparent:true,opacity:S3.opacity,roughness:.35,metalness:.15,side:THREE.DoubleSide,depthWrite:false});
  const wallMesh=makeInstanced3D(wallCells,wallMat,S);
  if(wallMesh){ wallMesh.scale.y=S3.height; wallMesh.renderOrder=2; grp.add(wallMesh); }
  three.wallMesh=wallMesh; three.wallMat=wallMat;
  // furniture silhouettes (low blocks, not adjacent to floor)
  const furnMat=new THREE.MeshStandardMaterial({color:'#94a3b8',vertexColors:true,transparent:true,opacity:Math.min(.8,S3.opacity+.18),roughness:.8,metalness:.05,side:THREE.DoubleSide,depthWrite:false});
  const furnMesh=makeInstanced3D(furnCells,furnMat,S);
  if(furnMesh){ furnMesh.scale.y=Math.max(.22,S3.height*0.30); furnMesh.visible=S3.showFurn; furnMesh.renderOrder=1; grp.add(furnMesh); }
  three.furnMesh=furnMesh; three.furnMat=furnMat;
  // forbidden zones: translucent red volumes + outline
  if(mapData.forbidden && mapData.forbidden.length){
    const fmat=new THREE.MeshStandardMaterial({color:'#ef4444',transparent:true,opacity:.22,roughness:.6,side:THREE.DoubleSide,depthWrite:false});
    for(const poly of mapData.forbidden){
      if(!poly||poly.length<3) continue;
      const pts=poly.map(p=>{const [wx,wz]=cellToWorld3D(p[0],p[1]); return [wx,wz];});
      const shape=new THREE.Shape();
      pts.forEach((q,i)=> i?shape.lineTo(q[0],-q[1]):shape.moveTo(q[0],-q[1])); shape.closePath();
      const mesh=new THREE.Mesh(new THREE.ExtrudeGeometry(shape,{depth:.16,bevelEnabled:false}),fmat);
      mesh.rotation.x=-Math.PI/2; mesh.position.y=.01; mesh.renderOrder=1; grp.add(mesh);
      const op=pts.map(q=>new THREE.Vector3(q[0],.18,q[1])); op.push(op[0].clone());
      grp.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(op),new THREE.LineBasicMaterial({color:'#f87171',transparent:true,opacity:.85})));
    }
  }
  // virtual walls: orange bars
  if(mapData.walls && mapData.walls.length){
    const wm=new THREE.MeshStandardMaterial({color:'#f59e0b',transparent:true,opacity:.6,roughness:.4,emissive:'#b45309',emissiveIntensity:.5,depthWrite:false});
    for(const l of mapData.walls){
      const [x0,z0]=cellToWorld3D(l[0],l[1]), [x1,z1]=cellToWorld3D(l[2],l[3]);
      const dx=x1-x0, dz=z1-z0, len=Math.hypot(dx,dz); if(len<1e-4) continue;
      const m=new THREE.Mesh(new THREE.BoxGeometry(len,.28,.045),wm);
      m.position.set((x0+x1)/2,.146,(z0+z1)/2); m.rotation.y=Math.atan2(-dz,dx); m.renderOrder=2; grp.add(m);
    }
  }
  // room labels
  for(const [v,st] of roomCounts){
    const cx=st.sx/st.n, cy=st.sy/st.n; const [wx,wz]=cellToWorld3D(cx,cy);
    const el=document.createElement('div'); el.className='room-label3d';
    const col=(MAP_STYLE.roomStyles[v]&&MAP_STYLE.roomStyles[v].color)||'#94a3b8';
    const dot=document.createElement('i'); dot.style.background=col; dot.style.color=col;
    el.appendChild(dot); el.appendChild(document.createTextNode(roomNameForValue(v)));
    $('labels3d').appendChild(el);
    labels3d.push({el,wx,wz});
  }
  // light / shadow bounds for this map size
  if(three.dir){
    const span=Math.max(d.W,d.D)*0.72;
    three.dir.position.set(d.W*0.45, Math.max(d.W,d.D)*1.15, d.D*0.5);
    three.dir.target.position.set(0,0,0);
    const sc=three.dir.shadow.camera;
    sc.left=-span; sc.right=span; sc.top=span; sc.bottom=-span;
    sc.near=1; sc.far=Math.max(d.W,d.D)*4; sc.updateProjectionMatrix();
    three.dir.target.updateMatrixWorld();
  }
  three.stats={rooms:roomCounts.size,walls:wallCells.length/2,furn:furnCells.length/2,floor:floorCount};
  update3DInfo();
}

// ---- dynamic 3D objects: robot, charger, trail ----
function makeRobot3D(){
  const g=new THREE.Group();
  const body=new THREE.Mesh(new THREE.CylinderGeometry(.26,.28,.07,40),new THREE.MeshStandardMaterial({color:'#3b82f6',roughness:.35,metalness:.25,emissive:'#1d4ed8',emissiveIntensity:.35}));
  body.position.y=.05; body.castShadow=true; g.add(body);
  const top=new THREE.Mesh(new THREE.CylinderGeometry(.17,.19,.026,32),new THREE.MeshStandardMaterial({color:'#dbeafe',roughness:.4,metalness:.1}));
  top.position.y=.1; g.add(top);
  const arrow=new THREE.Mesh(new THREE.ConeGeometry(.075,.16,3),new THREE.MeshStandardMaterial({color:'#ffffff',emissive:'#93c5fd',emissiveIntensity:.35}));
  arrow.rotation.z=-Math.PI/2; arrow.position.set(.2,.106,0); g.add(arrow);
  const ring=new THREE.Mesh(new THREE.RingGeometry(.31,.345,40),new THREE.MeshBasicMaterial({color:'#38bdf8',transparent:true,opacity:.45,side:THREE.DoubleSide,depthWrite:false}));
  ring.rotation.x=-Math.PI/2; ring.position.y=.012; g.add(ring);
  return g;
}
function makeCharger3D(){
  const g=new THREE.Group();
  const base=new THREE.Mesh(new THREE.CylinderGeometry(.3,.32,.055,32),new THREE.MeshStandardMaterial({color:'#1e293b',roughness:.5,metalness:.35}));
  base.position.y=.028; base.castShadow=true; g.add(base);
  const pad=new THREE.Mesh(new THREE.CylinderGeometry(.2,.2,.018,32),new THREE.MeshStandardMaterial({color:'#10b981',emissive:'#059669',emissiveIntensity:.7}));
  pad.position.y=.062; g.add(pad);
  const ring=new THREE.Mesh(new THREE.RingGeometry(.24,.27,36),new THREE.MeshBasicMaterial({color:'#34d399',transparent:true,opacity:.6,side:THREE.DoubleSide,depthWrite:false}));
  ring.rotation.x=-Math.PI/2; ring.position.y=.066; g.add(ring);
  return g;
}
function updateTrail3D(){
  if(!three) return;
  if(!three.trailLine){
    three.trailLine=new THREE.Line(new THREE.BufferGeometry(),new THREE.LineBasicMaterial({color:'#38bdf8',transparent:true,opacity:.85}));
    three.dynGroup.add(three.trailLine);
  }
  const tr=three.trailLine;
  if(trail3dCount!==robotTrail.length){
    trail3dCount=robotTrail.length;
    const pts=robotTrail.map(p=>{const [wx,wz]=cellToWorld3D(p[0],p[1]); return new THREE.Vector3(wx,.045,wz);});
    tr.geometry.dispose(); tr.geometry=new THREE.BufferGeometry().setFromPoints(pts);
  }
  tr.visible=S3.showPath && robotTrail.length>1;
  update3DInfo();
}
function syncDyn3D(snap){
  if(!three||!mapData) return;
  if(three.chargerGroup){
    if(mapData.charger){
      const [x,z]=cellToWorld3D(mapData.charger.x,mapData.charger.y);
      three.chargerGroup.position.set(x,.01,z); three.chargerGroup.visible=true;
    } else three.chargerGroup.visible=false;
  }
  if(three.robotGroup){
    if(mapData.robot){
      const [x,z]=cellToWorld3D(mapData.robot.x,mapData.robot.y);
      three.robotTarget.set(x,.01,z);
      three.robotTargetRot=(MAP_FLIP_Y?-1:1)*(mapData.robot.a||0)*Math.PI/180;
      three.robotGroup.visible=true;
      if(snap){ three.robotGroup.position.copy(three.robotTarget); three.robotGroup.rotation.y=three.robotTargetRot; }
    } else three.robotGroup.visible=false;
  }
  updateTrail3D();
}
function updateDyn3D(dt){
  if(!three||!mapData||!three.robotGroup||!mapData.robot) return;
  const rg=three.robotGroup, tgt=three.robotTarget;
  const k=1-Math.exp(-Math.max(1,dt)*0.008);
  rg.position.x+=(tgt.x-rg.position.x)*k; rg.position.z+=(tgt.z-rg.position.z)*k;
  let dr=three.robotTargetRot-rg.rotation.y; dr=Math.atan2(Math.sin(dr),Math.cos(dr)); rg.rotation.y+=dr*k;
}
function updateLabels3D(){
  if(!three||!three.projVec) return;
  const v=three.projVec, W=window.innerWidth, H=window.innerHeight;
  for(const lb of labels3d){
    v.set(lb.wx,.1,lb.wz).project(three.camera);
    const vis=v.z>-1 && v.z<1 && v.x>-1.08 && v.x<1.08 && v.y>-1.08 && v.y<1.08;
    lb.el.style.opacity=vis?'1':'0';
    if(vis) lb.el.style.transform='translate('+((v.x*.5+.5)*W).toFixed(1)+'px,'+((-v.y*.5+.5)*H).toFixed(1)+'px) translate(-50%,-50%)';
  }
}

// ---- camera / controls ----
function defaultCam3D(top){
  const d=mapDims3D(), aspect=Math.max(.25,window.innerWidth/Math.max(1,window.innerHeight));
  const tanV=Math.tan(42*Math.PI/360);
  if(top){
    const r=Math.max((d.D*.5)/tanV,(d.W*.5)/(tanV*aspect))*1.12;
    return {target:new THREE.Vector3(0,.25,0),position:new THREE.Vector3(0,r,.0001)};
  }
  const r=Math.max(d.max*1.28,(d.D*.5)/tanV*1.18,(d.W*.5)/(tanV*aspect)*1.15);
  const tilt=48*Math.PI/180, az=.62, t=new THREE.Vector3(0,.35,0);
  return {target:t,position:new THREE.Vector3(t.x+r*Math.sin(tilt)*Math.sin(az),t.y+r*Math.cos(tilt),t.z+r*Math.sin(tilt)*Math.cos(az))};
}
function animateCam3D(pos,target,dur){
  if(!three) return;
  camAnim3d={t0:performance.now(),dur:dur||520,p0:three.camera.position.clone(),p1:pos.clone(),t0v:three.controls.target.clone(),t1v:target.clone()};
}
function setCamPolar3D(deg){
  if(!three) return;
  const cam=three.camera, ctl=three.controls;
  const off=cam.position.clone().sub(ctl.target), r=off.length()||1;
  const az=Math.atan2(off.x,off.z), pol=Math.max(.012,deg*Math.PI/180);
  cam.position.set(ctl.target.x+r*Math.sin(pol)*Math.sin(az), ctl.target.y+r*Math.cos(pol), ctl.target.z+r*Math.sin(pol)*Math.cos(az));
  cam.lookAt(ctl.target); ctl.update();
}
function syncTiltUI3D(){
  if(!three) return;
  const off=three.camera.position.clone().sub(three.controls.target), r=off.length();
  if(r<1e-4) return;
  let deg=Math.round(Math.acos(Math.max(-1,Math.min(1,off.y/r)))*180/Math.PI);
  deg=Math.max(0,Math.min(82,deg));
  const sl=$('v3d-tilt'); if(sl && document.activeElement!==sl) sl.value=deg;
  const vl=$('v3d-val-tilt'); if(vl) vl.textContent=deg+'°';
}
function setAutoRotate3D(on){
  S3.autoRotate=on;
  if(three){ three.controls.autoRotate=on; }
  const b=$('v3d-play');
  if(b){ b.textContent=on?'Пауза':'Пуск'; b.classList.toggle('paused3d',!on); }
}
function apply3DSettings(){
  if(!three) return;
  const hl=$('v3d-height'), ol=$('v3d-opacity'), tl=$('v3d-tilt');
  if(hl) hl.value=S3.height;
  if(ol) ol.value=S3.opacity;
  $('v3d-val-height').textContent=S3.height.toFixed(2)+' м';
  $('v3d-val-opacity').textContent=Math.round(S3.opacity*100)+'%';
  if(three.wallMesh) three.wallMesh.scale.y=S3.height;
  if(three.wallMat) three.wallMat.opacity=S3.opacity;
  if(three.furnMesh) three.furnMesh.scale.y=Math.max(.22,S3.height*0.30);
  if(three.furnMat) three.furnMat.opacity=Math.min(.8,S3.opacity+0.18);
  if(three.furnMesh) three.furnMesh.visible=S3.showFurn;
  if(three.gridLines) three.gridLines.visible=S3.showGrid;
  if(three.trailLine) three.trailLine.visible=S3.showPath&&robotTrail.length>1;
  $('v3d-tg-path').checked=S3.showPath; $('v3d-tg-furn').checked=S3.showFurn; $('v3d-tg-grid').checked=S3.showGrid;
  syncTiltUI3D();
}

// ---- init / open / close / loop ----
function init3D(){
  if(three) return true;
  if(typeof THREE==='undefined' || !THREE.OrbitControls){
    const n=$('v3d-note'); if(n) n.textContent='Three.js не загрузился: проверьте /vendor/three.min.js и /vendor/OrbitControls.js';
    return false;
  }
  const ov=$('overlay3d');
  const renderer=new THREE.WebGLRenderer({antialias:true,powerPreference:'high-performance'});
  renderer.setPixelRatio(Math.min(window.devicePixelRatio||1,2));
  renderer.setSize(window.innerWidth,window.innerHeight);
  renderer.shadowMap.enabled=true; renderer.shadowMap.type=THREE.PCFSoftShadowMap;
  renderer.toneMapping=THREE.ACESFilmicToneMapping; renderer.toneMappingExposure=1.15;
  ov.insertBefore(renderer.domElement,ov.firstChild);
  const scene=new THREE.Scene(); scene.background=new THREE.Color('#0b0f19'); scene.fog=new THREE.FogExp2('#0b0f19',0.014);
  const camera=new THREE.PerspectiveCamera(42,window.innerWidth/window.innerHeight,0.1,300);
  const ctl=new THREE.OrbitControls(camera,renderer.domElement);
  ctl.enableDamping=true; ctl.dampingFactor=.06; ctl.maxPolarAngle=Math.PI/2-.08;
  ctl.autoRotate=S3.autoRotate; ctl.autoRotateSpeed=.6;
  ctl.target.set(0,.35,0);
  scene.add(new THREE.AmbientLight('#94a3b8',.65));
  scene.add(new THREE.HemisphereLight('#bae6fd','#1e293b',.55));
  const dir=new THREE.DirectionalLight('#f8fafc',1.1);
  dir.castShadow=true; dir.shadow.mapSize.width=2048; dir.shadow.mapSize.height=2048; dir.shadow.bias=-0.0005;
  scene.add(dir); scene.add(dir.target);
  const staticGroup=new THREE.Group(), dynGroup=new THREE.Group();
  scene.add(staticGroup); scene.add(dynGroup);
  const robotGroup=makeRobot3D(), chargerGroup=makeCharger3D();
  robotGroup.visible=false; chargerGroup.visible=false;
  dynGroup.add(robotGroup); dynGroup.add(chargerGroup);
  three={renderer,scene,camera,controls:ctl,dir,staticGroup,dynGroup,robotGroup,chargerGroup,
         robotTarget:new THREE.Vector3(),robotTargetRot:0,projVec:new THREE.Vector3(),raf:null,wired:false};
  ctl.addEventListener('start',()=>{camAnim3d=null;});
  ctl.addEventListener('change',syncTiltUI3D);
  window.addEventListener('resize',resize3D);
  bind3DControls();
  return true;
}
function bind3DControls(){
  if(!three||three.wired) return; three.wired=true;
  $('v3d-exit').onclick=close3D;
  $('v3d-play').onclick=()=>setAutoRotate3D(!S3.autoRotate);
  $('v3d-reset').onclick=()=>{ if(!three) return; const c=defaultCam3D(false); animateCam3D(c.position,c.target,520); };
  $('v3d-top').onclick=()=>{ if(!three) return; const c=defaultCam3D(true); animateCam3D(c.position,c.target,560); };
  $('v3d-center').onclick=()=>{
    if(!three||!mapData) return;
    const d=mapDims3D(), t=new THREE.Vector3(0,.35,0);
    if(mapData.robot){ const [x,z]=cellToWorld3D(mapData.robot.x,mapData.robot.y); t.set(x,.35,z); }
    const off=three.camera.position.clone().sub(three.controls.target);
    animateCam3D(t.clone().add(off),t,520);
  };
  $('v3d-height').addEventListener('input',e=>{
    S3.height=parseFloat(e.target.value)||1.35;
    $('v3d-val-height').textContent=S3.height.toFixed(2)+' м';
    if(three.wallMesh) three.wallMesh.scale.y=S3.height;
    if(three.furnMesh) three.furnMesh.scale.y=Math.max(.22,S3.height*0.30);
  });
  $('v3d-opacity').addEventListener('input',e=>{
    S3.opacity=Math.max(.05,Math.min(.85,parseFloat(e.target.value)||.28));
    $('v3d-val-opacity').textContent=Math.round(S3.opacity*100)+'%';
    if(three.wallMat) three.wallMat.opacity=S3.opacity;
    if(three.furnMat) three.furnMat.opacity=Math.min(.8,S3.opacity+0.18);
  });
  $('v3d-tilt').addEventListener('input',e=>{
    const deg=parseFloat(e.target.value)||0;
    $('v3d-val-tilt').textContent=Math.round(deg)+'°';
    camAnim3d=null; setCamPolar3D(deg);
  });
  $('v3d-tg-path').addEventListener('change',e=>{ S3.showPath=e.target.checked; if(three.trailLine) three.trailLine.visible=S3.showPath&&robotTrail.length>1; });
  $('v3d-tg-furn').addEventListener('change',e=>{ S3.showFurn=e.target.checked; if(three.furnMesh) three.furnMesh.visible=S3.showFurn; });
  $('v3d-tg-grid').addEventListener('change',e=>{ S3.showGrid=e.target.checked; if(three.gridLines) three.gridLines.visible=S3.showGrid; });
  window.addEventListener('keydown',e=>{ if(e.key==='Escape'&&overlay3dOpen) close3D(); });
}
function start3DLoop(){
  if(!three||three.raf) return;
  last3dTime=performance.now();
  three.raf=requestAnimationFrame(loop3D);
}
function loop3D(now){
  if(!three) return;
  three.raf=null;
  if(!overlay3dOpen) return;
  three.raf=requestAnimationFrame(loop3D);
  const dt=Math.min(60,Math.max(1,now-last3dTime)); last3dTime=now;
  if(camAnim3d){
    const k=Math.min(1,(now-camAnim3d.t0)/camAnim3d.dur);
    const e=k<.5?2*k*k:1-Math.pow(-2*k+2,2)/2;
    three.camera.position.lerpVectors(camAnim3d.p0,camAnim3d.p1,e);
    three.controls.target.lerpVectors(camAnim3d.t0v,camAnim3d.t1v,e);
    three.camera.lookAt(three.controls.target);
    if(k>=1){ camAnim3d=null; three.controls.update(); }
  } else {
    three.controls.update();
  }
  updateDyn3D(dt);
  updateLabels3D();
  syncTiltUI3D();
  three.renderer.render(three.scene,three.camera);
}
function resize3D(){
  if(!three) return;
  const w=window.innerWidth,h=window.innerHeight;
  three.camera.aspect=w/Math.max(1,h); three.camera.updateProjectionMatrix();
  three.renderer.setSize(w,h);
}
function open3D(){
  if(!mapData){ alert('Карта ещё не загружена'); return; }
  if(!init3D()) return;
  overlay3dOpen=true;
  if(location.hash!=='#3d') history.replaceState(null,'','#3d');
  const ov=$('overlay3d'); ov.classList.remove('hidden'); ov.setAttribute('aria-hidden','false');
  resize3D();
  dims3dCache=null; static3dSig='';
  const c=defaultCam3D(false);
  three.camera.position.copy(c.position); three.controls.target.copy(c.target); three.camera.lookAt(c.target); three.controls.update();
  rebuildStatic3D(true); syncDyn3D(true); apply3DSettings(); setAutoRotate3D(S3.autoRotate);
  $('v3d-note').textContent='';
  start3DLoop();
}
function close3D(){
  overlay3dOpen=false; camAnim3d=null;
  if(location.hash==='#3d') history.replaceState(null,'',location.pathname+location.search);
  const ov=$('overlay3d'); ov.classList.add('hidden'); ov.setAttribute('aria-hidden','true');
  if(three&&three.raf){ cancelAnimationFrame(three.raf); three.raf=null; }
}
function sync3DOnMapUpdate(){
  if(!overlay3dOpen||!three){ static3dSig=''; return; }
  rebuildStatic3D(false);
  syncDyn3D(false);
}
$('btn3d').onclick=open3D;

// ---- websocket ----
let ws, closing=false;
async function shutdownAll(){
  if(!confirm('Остановить сервер и закрыть панель?'))return;
  closing=true;
  try{await fetch('/shutdown',{method:'POST'});}catch(e){}
  if(ws){try{ws.close();}catch(e){}}
  document.body.innerHTML='<div style="display:flex;height:100vh;align-items:center;justify-content:center;flex-direction:column;gap:8px"><div style="font-size:20px;color:#e7e9ee">Сервер остановлен</div><div class="sub">Эту вкладку можно закрыть.</div></div>';
}
function connect(){
  ws=new WebSocket('ws://'+location.host+'/ws');
  ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='state')applyState(m);else if(m.type==='map')renderMap(m);};
  ws.onclose=()=>{if(closing)return;$('dot').className='dot';$('conn').textContent='переподключение…';setTimeout(connect,1500);};
}
connect();
</script></body></html>"""

if __name__ == "__main__":
    rc.check_config()
    print(f"Panel on http://127.0.0.1:8080  (broker {rc.BROKER}:{rc.PORT})")
    app.run(host="0.0.0.0", port=8080, debug=False, threaded=True)
