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

@app.route("/assets/<path:fname>")
def assets(fname):
    # index.html, app.css, app.js (редактируются как обычные файлы)
    return send_from_directory(str(HERE), fname, max_age=0)

@app.route("/vendor/<path:fname>")
def vendor(fname):
    # локальные three.min.js / OrbitControls.js — 3D-вид работает без интернета
    return send_from_directory(str(HERE / "vendor"), fname, max_age=86400)

@app.route("/")
def index():
    return Response((HERE / "index.html").read_text(encoding="utf-8"), mimetype="text/html")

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


if __name__ == "__main__":
    rc.check_config()
    print(f"Panel on http://127.0.0.1:8080  (broker {rc.BROKER}:{rc.PORT})")
    app.run(host="0.0.0.0", port=8080, debug=False, threaded=True)
