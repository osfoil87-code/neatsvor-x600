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
 .mbtn.active{background:var(--accent);border-color:var(--accent);color:#fff}
 .tiltbox{display:inline-flex;align-items:center;gap:6px;cursor:default}
 .tiltbox input[type=range]{width:84px;accent-color:var(--accent);cursor:pointer}
 .tiltbox span{min-width:30px;text-align:right;font-variant-numeric:tabular-nums}
 .map-hint{position:absolute;left:14px;right:14px;top:52%;text-align:center;pointer-events:none;z-index:2;text-shadow:0 1px 4px #000}
 .map-status{position:absolute;left:12px;right:12px;bottom:9px;font-size:11px;color:var(--muted);pointer-events:none;z-index:2;text-shadow:0 1px 3px #000;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 /* ===== встроенная 3D-диорама в панели карты ===== */
 .tbgroup{display:contents}
 .panel.map.mode3d #mapCanvas{display:none}
 .panel.map.mode3d #mapHint,.panel.map.mode3d #mapStatus{display:none}
 .panel.map.mode3d #tb2d{display:none}
 .panel.map.mode2d #tb3d{display:none}
 .map3d{position:absolute;inset:0;z-index:2;background:#0b0f19;color:#f8fafc;font-family:Inter,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;overflow:hidden;user-select:none;-webkit-tap-highlight-color:transparent;display:none}
 .panel.map.mode3d .map3d{display:block}
 .map3d canvas{position:absolute;inset:0;width:100%;height:100%;display:block;z-index:1;outline:none;touch-action:none}
 .ov3d-glow{position:absolute;inset:0;pointer-events:none;z-index:0;background:radial-gradient(circle at 50% 45%,rgba(56,189,248,.12) 0%,rgba(15,23,42,0) 58%,rgba(11,15,25,.95) 100%)}
 .labels3d{position:absolute;inset:0;pointer-events:none;z-index:5;overflow:hidden}
 .room-label3d{position:absolute;left:0;top:0;pointer-events:none;padding:4px 10px;border-radius:999px;font-size:11px;font-weight:600;letter-spacing:.02em;background:rgba(15,23,42,.58);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);border:1px solid rgba(255,255,255,.12);color:#f1f5f9;white-space:nowrap;display:flex;align-items:center;gap:5px;text-shadow:0 1px 2px rgba(0,0,0,.8);will-change:transform;transition:opacity .2s}
 .room-label3d i{width:7px;height:7px;border-radius:50%;display:inline-block}
 .glass3d{background:rgba(15,23,42,.65);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);border:1px solid rgba(255,255,255,.1);box-shadow:0 20px 40px -15px rgba(0,0,0,.6),inset 0 1px 0 rgba(255,255,255,.08)}
 .card3d{position:absolute;left:10px;bottom:10px;z-index:20;width:300px;max-width:calc(100% - 20px);max-height:calc(100% - 62px);overflow:auto;border-radius:16px;padding:13px;display:none;flex-direction:column;gap:10px}
 .panel.map.settingsOpen .card3d{display:flex}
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
 .map3d input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:5px;border-radius:999px;background:rgba(148,163,184,.25);outline:none;cursor:pointer;accent-color:#38bdf8}
 .map3d input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;appearance:none;width:16px;height:16px;border-radius:50%;background:#38bdf8;border:2px solid #0b0f19;box-shadow:0 0 10px rgba(56,189,248,.7);transition:transform .15s}
 .map3d input[type=range]::-webkit-slider-thumb:hover{transform:scale(1.15)}
 .map3d input[type=range]::-moz-range-thumb{width:14px;height:14px;border-radius:50%;background:#38bdf8;border:2px solid #0b0f19;box-shadow:0 0 10px rgba(56,189,248,.7)}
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
   .card3d{left:8px;right:8px;bottom:8px;width:auto;max-width:none;padding:11px;gap:8px}
 }
 /* ===== Тема «Консоль звездолёта»: тёмный корпус, янтарные рамки, циановые экраны ===== */
 @font-face{font-family:'Play';font-style:normal;font-weight:400;font-display:swap;src:url('/vendor/fonts/play-cyrillic-400-normal.woff2') format('woff2');unicode-range:U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116}
 @font-face{font-family:'Play';font-style:normal;font-weight:400;font-display:swap;src:url('/vendor/fonts/play-latin-400-normal.woff2') format('woff2');unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
 @font-face{font-family:'Play';font-style:normal;font-weight:700;font-display:swap;src:url('/vendor/fonts/play-cyrillic-700-normal.woff2') format('woff2');unicode-range:U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116}
 @font-face{font-family:'Play';font-style:normal;font-weight:700;font-display:swap;src:url('/vendor/fonts/play-latin-700-normal.woff2') format('woff2');unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
 @font-face{font-family:'Share Tech Mono';font-style:normal;font-weight:400;font-display:swap;src:url('/vendor/fonts/share-tech-mono-latin-400-normal.woff2') format('woff2')}
 :root{--bg:#04080f;--panel:#0a1624;--line:#17364d;--txt:#d9efff;--muted:#7ba3bf;--accent:#ff9e2c;--ok:#37f5c4;--warn:#ff9e2c;--err:#ff5c4d;--amber:#ff9e2c;--amber2:#ffbe6b;--cyan:#32d6ff;--cyan2:#8be9ff;--deep:#07121f}
 html{background:#04080f}
 body{background:radial-gradient(900px 420px at 50% -10%,rgba(255,158,44,.10),transparent 60%),radial-gradient(1200px 700px at 82% 112%,rgba(18,150,190,.11),transparent 65%),linear-gradient(180deg,#050b13,#03070d);color:var(--txt);font-family:'Play',system-ui,Segoe UI,Arial,sans-serif;letter-spacing:.01em}
 body::before{content:"";position:fixed;inset:0;pointer-events:none;z-index:0;opacity:.42;background-image:radial-gradient(rgba(140,220,255,.30) .7px,transparent .8px),radial-gradient(rgba(255,180,80,.20) .6px,transparent .8px);background-size:190px 150px,270px 230px;background-position:24px 34px,96px 76px}
 header,.grid{position:relative;z-index:1}
 header{height:56px;padding:0 18px;gap:14px;background:linear-gradient(180deg,rgba(12,25,38,.97),rgba(6,14,24,.97));border-bottom:1px solid rgba(255,158,44,.48);box-shadow:0 1px 0 rgba(50,214,255,.14),0 8px 24px rgba(0,0,0,.45)}
 header::before{content:"";width:86px;height:24px;border-radius:999px;background:linear-gradient(90deg,#ff9e2c 0 36%,#0d2030 36% 44%,#32d6ff 44% 72%,#0b1825 72% 80%,#ffb347 80% 100%);box-shadow:0 0 14px rgba(255,158,44,.32),inset 0 0 6px rgba(0,0,0,.6);flex-shrink:0}
 header h1{font-size:15px;font-weight:700;letter-spacing:.16em;text-transform:uppercase;color:#ffd596;text-shadow:0 0 12px rgba(255,158,44,.5);white-space:nowrap}
 .dot{width:9px;height:9px;background:var(--err);box-shadow:0 0 8px rgba(255,92,77,.7)}
 .dot.on{background:var(--ok);box-shadow:0 0 10px var(--ok)}
 header .sub{color:#86b3cf;font-size:12px}
 #mac{font-family:'Share Tech Mono',ui-monospace,Consolas,monospace;letter-spacing:.06em;color:#7fd9f6;border:1px solid rgba(50,214,255,.24);padding:3px 9px;border-radius:999px;background:rgba(7,24,38,.65)}
 header #closeBtn{background:linear-gradient(180deg,#ff7164,#cf3b33)!important;border:1px solid #ff9c93!important;border-radius:999px!important;color:#fff!important;font-family:'Play';font-size:12px!important;letter-spacing:.04em;box-shadow:0 0 14px rgba(255,92,77,.25),inset 0 1px 0 rgba(255,255,255,.25)}
 .grid{gap:12px;padding:12px;height:calc(100vh - 56px)}
 .panel{position:relative;background:linear-gradient(180deg,rgba(10,24,39,.95),rgba(5,12,21,.97));border:1px solid #16384f;border-radius:16px;padding:16px;box-shadow:inset 0 0 0 1px rgba(255,255,255,.02),inset 0 0 28px rgba(12,120,160,.08),0 10px 26px rgba(0,0,0,.35);scrollbar-color:#1e5a77 #07121d}
 .grid>.panel:not(.map){border-left:4px solid #d98a2c}
 h2{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.16em;color:var(--amber2);margin:0 0 10px;display:flex;align-items:center;gap:7px;text-shadow:0 0 10px rgba(255,158,44,.28)}
 h2::before{content:"";display:inline-block;width:17px;height:8px;border-radius:999px;background:linear-gradient(90deg,#ff9e2c,#ffd08a);box-shadow:0 0 8px rgba(255,158,44,.5);flex-shrink:0}
 h2 .tag{font-family:'Share Tech Mono',ui-monospace,monospace;font-size:10px;letter-spacing:.04em;color:#6fd3ee;background:rgba(50,214,255,.08);border:1px solid rgba(50,214,255,.2);border-radius:999px;padding:2px 6px}
 .sub{color:var(--muted);font-size:12px}
 .stat{font-size:36px;font-weight:700;letter-spacing:.05em;color:#ecf9ff;text-transform:uppercase;line-height:1.12;margin:6px 0;text-shadow:0 0 16px rgba(50,214,255,.45)}
 .bat{height:12px;background:#071622;border:1px solid #1c4a64;border-radius:4px;padding:2px;box-shadow:inset 0 0 8px rgba(0,0,0,.6);overflow:hidden;margin:8px 0}
 .bat>i{height:100%;border-radius:2px;background:repeating-linear-gradient(90deg,#32d6ff 0 10px,#0f7ea0 10px 12px);box-shadow:0 0 10px rgba(50,214,255,.5)}
 .btn{position:relative;width:100%;margin:8px 0;padding:11px 12px;border:1px solid rgba(53,214,255,.55);border-radius:10px;background:linear-gradient(180deg,#1cc4e6,#0b7c9b);color:#04141c;font-family:'Play';font-weight:700;font-size:14px;letter-spacing:.02em;cursor:pointer;box-shadow:0 0 0 1px rgba(7,20,30,.8),0 0 14px rgba(44,200,240,.18),inset 0 1px 0 rgba(255,255,255,.3)}
 .btn:hover{filter:brightness(1.08);box-shadow:0 0 0 1px rgba(7,20,30,.8),0 0 18px rgba(44,200,240,.32),inset 0 1px 0 rgba(255,255,255,.35)}
 .btn:active{transform:translateY(1px)}
 .btn.sec{background:linear-gradient(180deg,#0d283b,#081826);color:#8be9ff;border-color:#1f5a78;box-shadow:inset 0 0 12px rgba(50,214,255,.08)}
 .btn.warn{background:linear-gradient(180deg,#ffb347,#e98a16);color:#1b1002;border-color:#ffd28a}
 .btn.err{background:linear-gradient(180deg,#ff6b5e,#c9342d);color:#fff;border-color:#ff9c93}
 .btn:disabled{opacity:.45;filter:saturate(.6);cursor:default}
 .seg .btn{margin:0;background:linear-gradient(180deg,#0d2233,#081724);color:#9cc9df;border:1px solid #1b465e;font-size:12px;padding:9px 6px;font-weight:700;box-shadow:none;text-shadow:none}
 .seg .btn:hover{border-color:#32d6ff;color:#d6f7ff}
 .seg .btn.active{background:linear-gradient(180deg,rgba(50,214,255,.26),rgba(20,120,160,.22));border-color:#32d6ff;color:#e6fbff;box-shadow:0 0 14px rgba(50,214,255,.25),inset 0 0 12px rgba(50,214,255,.14)}
 .pad .btn{margin:0;font-size:18px;background:linear-gradient(180deg,#0d2233,#081724);color:#8be9ff;border:1px solid #1b465e;box-shadow:none}
 .pad .btn:hover{border-color:var(--amber);color:#ffd596}
 #log{font-family:'Share Tech Mono',ui-monospace,Consolas,monospace;font-size:11px;color:#79a9c4;border-top:1px dashed rgba(50,214,255,.16);padding-top:6px}
 .tag{color:var(--warn)}
 .panel.map{background:#040b13;border:1px solid #245a76;box-shadow:0 0 0 1px rgba(255,158,44,.22),0 0 24px rgba(0,170,220,.12),inset 0 0 0 1px rgba(50,214,255,.08);border-radius:16px}
 .panel.map::before,.panel.map::after{content:"";position:absolute;width:26px;height:26px;border:2px solid var(--amber);z-index:4;pointer-events:none;opacity:.85;filter:drop-shadow(0 0 4px rgba(255,158,44,.55))}
 .panel.map::before{top:6px;left:6px;border-right:0;border-bottom:0;border-top-left-radius:10px}
 .panel.map::after{bottom:6px;right:6px;border-left:0;border-top:0;border-bottom-right-radius:10px}
 .mbtn{background:rgba(6,18,30,.88);color:#a9d8ec;border:1px solid #1b4a63;border-radius:999px;padding:6px 11px;font-family:'Play';font-size:11px;letter-spacing:.03em;box-shadow:inset 0 0 10px rgba(50,214,255,.05)}
 .mbtn:hover{color:#fff;border-color:var(--amber);background:rgba(15,36,52,.95);box-shadow:0 0 12px rgba(255,158,44,.18)}
 .mbtn.active{background:linear-gradient(180deg,#ffb347,#e98a16);border-color:#ffd28a;color:#1b1002}
 .tiltbox input[type=range]{accent-color:var(--cyan)}
 .map-status{color:#79a9c4;font-family:'Share Tech Mono',ui-monospace,monospace;font-size:10px;letter-spacing:.02em}
 .map-hint{color:#7db5cf}
 .map3d{font-family:'Play',system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif}
 .map3d>canvas{position:absolute;inset:0;width:100%;height:100%;display:block;z-index:1;outline:none;touch-action:none}
 .glass-viewscreen{position:absolute;inset:0;z-index:2;pointer-events:none;background:linear-gradient(112deg,rgba(170,235,255,.095) 0%,rgba(170,235,255,.022) 13%,transparent 27%,transparent 76%,rgba(170,235,255,.045) 92%,transparent 100%),repeating-linear-gradient(0deg,rgba(255,255,255,.022) 0 1px,transparent 1px 4px);box-shadow:inset 0 0 50px rgba(0,5,12,.55),inset 0 0 0 1px rgba(150,230,255,.10);border-radius:12px;opacity:.95}
 .glass3d{background:rgba(6,16,28,.80);border:1px solid rgba(50,214,255,.24);box-shadow:0 0 0 1px rgba(255,158,44,.18),0 18px 40px -15px rgba(0,0,0,.72),inset 0 0 22px rgba(20,140,180,.08)}
 .card3d{border-radius:14px}
 .cardhead3d h2{font-size:12px;font-weight:700;color:var(--amber2);margin:0;text-transform:uppercase;letter-spacing:.12em;display:flex;align-items:center;gap:7px}
 .cardhead3d h2::before{content:"";display:inline-block;width:14px;height:7px;border-radius:999px;background:var(--amber);box-shadow:0 0 8px rgba(255,158,44,.5)}
 .cardhead3d p{font-size:11px;color:#7ba3bf;margin:4px 0 0}
 .playbtn{background:linear-gradient(180deg,#ffb347,#e98a16);color:#1b1002;border:1px solid #ffd28a;border-radius:999px;padding:6px 13px;font-family:'Play';font-weight:700;font-size:12px;cursor:pointer;box-shadow:0 0 14px rgba(255,158,44,.3),inset 0 1px 0 rgba(255,255,255,.3);white-space:nowrap}
 .playbtn:hover{filter:brightness(1.08)}
 .playbtn.paused3d{background:rgba(50,214,255,.12);color:#9be9ff;border:1px solid rgba(50,214,255,.35);box-shadow:none}
 .sliders3d,.toggles3d,.info3d{border-top-color:rgba(50,214,255,.15)}
 .sl3d .sllab span:first-child{color:#9cc9df}
 .sl3d .sllab .val{color:var(--amber2);font-family:'Share Tech Mono',ui-monospace,monospace;font-weight:400}
 .toggles3d label{color:#d2ebfa}
 .map3d input[type=range]{background:rgba(28,86,116,.5)}
 .map3d input[type=range]::-webkit-slider-thumb{background:#ffb347;border:2px solid #0b0f19;box-shadow:0 0 10px rgba(255,158,44,.7)}
 .map3d input[type=range]::-moz-range-thumb{background:#ffb347;border:2px solid #0b0f19;box-shadow:0 0 10px rgba(255,158,44,.7)}
 .track3d{background:rgba(30,80,105,.55);border:1px solid rgba(50,214,255,.18)}
 .switch3d input:checked + .track3d{background:rgba(255,158,44,.85);border-color:rgba(255,208,138,.6)}
 .thumb3d{background:#cfe9f7}
 .info3d{color:#7fa8c2;font-size:10.5px}
 .note3d{color:var(--amber2)}
 /* встроенный тактический 2D-монитор (синхронизируется с 3D-камерой) */
 .monitor2d{position:absolute;right:10px;bottom:10px;z-index:6;width:clamp(128px,31%,196px);padding:6px 7px 7px;border-radius:10px;background:linear-gradient(180deg,rgba(5,19,31,.93),rgba(3,10,18,.96));border:1px solid #1d627f;box-shadow:0 0 0 1px rgba(255,158,44,.32),0 0 16px rgba(40,200,245,.22),inset 0 0 16px rgba(0,130,180,.12);pointer-events:none;overflow:hidden}
 .monitor2d::after{content:"";position:absolute;inset:0;pointer-events:none;background:repeating-linear-gradient(0deg,rgba(120,230,255,.04) 0 1px,transparent 1px 3px);mix-blend-mode:screen}
 .mon-head{display:flex;justify-content:space-between;align-items:center;gap:6px;font:10px/1.2 'Share Tech Mono',ui-monospace,Consolas,monospace;color:var(--amber2);letter-spacing:.08em;margin-bottom:4px;padding-bottom:3px;border-bottom:1px solid rgba(255,158,44,.22);text-transform:uppercase;white-space:nowrap;position:relative;z-index:1}
 .mon-head span:last-child{color:#7de5ff}
 .monitor2d canvas{display:block;width:100%;height:auto;aspect-ratio:180/150;background:#04111c;border-radius:4px;box-shadow:inset 0 0 10px rgba(0,0,0,.8);outline:none;position:relative;z-index:1}
 /* LCARS-джойстик ручного пульта (центральная кнопка — включение/выход) */
 .lcars-dpad-wrap{--lc-amber:#ff9900;--lc-peach:#ffcc99;--lc-blue:#99ccff;--lc-lav:#cc99cc;--lc-red:#cc6666;display:flex;flex-direction:column;align-items:center;width:100%;max-width:246px;margin:8px auto 2px;user-select:none;-webkit-tap-highlight-color:transparent}
 .lcars-dpad-frame{position:relative;width:100%;max-width:224px;aspect-ratio:1/1;padding:12px;border-radius:30px;border:2px solid var(--lc-amber);background:#080b11;box-shadow:0 0 22px rgba(255,153,0,.16),inset 0 0 14px rgba(255,153,0,.06);display:grid;grid-template-columns:1fr 1fr 1fr;grid-template-rows:1fr 1fr 1fr;gap:6px}
 .lcars-tag{position:absolute;font:700 9px/1 'Share Tech Mono','Play',ui-monospace,monospace;letter-spacing:.12em;background:#050b13;padding:0 6px;white-space:nowrap}
 .lcars-tag.top{top:-6px;left:24px;color:var(--lc-amber)}
 .lcars-tag.bottom{bottom:-6px;right:24px;color:var(--lc-blue)}
 .dpad-btn{border:0;cursor:pointer;display:flex;flex-direction:column;align-items:center;justify-content:center;font-weight:700;letter-spacing:.08em;color:#000;transition:transform .08s ease,filter .1s ease,background-color .1s ease,box-shadow .15s ease;outline:none;padding:0;min-width:0;min-height:0;font-family:"Arial Narrow","Roboto Condensed","Helvetica Neue",Arial,sans-serif;-webkit-tap-highlight-color:transparent;touch-action:none}
 .dpad-btn:hover{filter:brightness(1.15)}
 .dpad-btn:active,.dpad-btn.is-active{background-color:#fff!important;transform:scale(.95);box-shadow:0 0 14px rgba(255,255,255,.55)}
 .dpad-btn svg{width:20px;height:20px;fill:#000;flex-shrink:0}
 .dpad-btn span{font-size:9px;margin-top:1px;line-height:1}
 .lcars-dpad-frame .btn-up{grid-column:2;grid-row:1;background:var(--lc-blue);border-radius:22px 22px 6px 6px}
 .lcars-dpad-frame .btn-down{grid-column:2;grid-row:3;background:var(--lc-blue);border-radius:6px 6px 22px 22px}
 .lcars-dpad-frame .btn-left{grid-column:1;grid-row:2;background:var(--lc-lav);border-radius:22px 6px 6px 22px}
 .lcars-dpad-frame .btn-right{grid-column:3;grid-row:2;background:var(--lc-lav);border-radius:6px 22px 22px 6px}
 .lcars-dpad-frame .btn-center{grid-column:2;grid-row:2;background:var(--lc-amber);border-radius:50%;border:3px solid #000;box-shadow:0 0 0 2px var(--lc-peach);font-size:10px;text-align:center;line-height:1.15}
 .lcars-dpad-frame .btn-center span{font-size:10px;margin-top:0}
 .lcars-dpad-frame .btn-center #lcarsCenterSub{font-size:8.5px;opacity:.8}
 .lcars-dpad-frame .btn-center.is-engaged{background:var(--lc-red);box-shadow:0 0 16px rgba(204,102,102,.85),0 0 0 2px #fff;color:#000}
 .lcars-dpad-frame .corner{display:flex;align-items:center;justify-content:center;font:700 9px/1 'Share Tech Mono','Play',ui-monospace,monospace;letter-spacing:.04em;color:#556070;border-radius:10px;border:1px solid #1e2430;background:rgba(255,255,255,.02);transition:color .15s ease,border-color .15s ease;min-width:0;overflow:hidden;white-space:nowrap}
 .lcars-dpad-frame .corner.active-telemetry{color:var(--lc-peach);border-color:var(--lc-amber)}
 .lcars-status{margin-top:11px;font:700 10.5px/1.3 'Share Tech Mono','Play',ui-monospace,monospace;letter-spacing:.06em;text-transform:uppercase;color:var(--lc-blue);text-align:center;min-height:15px}
 .lcars-status.is-error{color:var(--lc-red)}
 .lcars-status.is-engaged{color:var(--lc-amber)}
 .lcars-hint{margin-top:4px;font-size:10px;letter-spacing:.01em;color:#667085;text-align:center;line-height:1.35}
 /* Рукоятка тяги: слева всасывание, справа мойка (по 3 положения) */
 .throttle{position:relative;margin:4px auto 2px;max-width:246px;padding:7px 8px 4px;border:1px solid #1c465e;border-radius:14px;background:linear-gradient(180deg,rgba(8,20,32,.95),rgba(4,10,18,.98));box-shadow:inset 0 0 18px rgba(0,0,0,.6),0 0 14px rgba(50,214,255,.06);user-select:none;-webkit-tap-highlight-color:transparent}
 .thr-head{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:3px}
 .thr-cap{display:flex;flex-direction:column;gap:2px;padding:4px 7px;border-radius:8px;background:rgba(8,22,36,.55);border:1px solid rgba(50,214,255,.16);text-align:center}
 .thr-cap span{font:700 9px/1.1 'Play',sans-serif;letter-spacing:.1em;color:#7ba3bf;text-transform:uppercase}
 .thr-cap b{font:700 12px/1.2 'Play',sans-serif;letter-spacing:.04em;color:#9befff}
 .thr-cap:last-child b{color:#ffcc99}
 .thr-stage{position:relative;max-width:232px;margin:0 auto}
 .thr-stage svg{display:block;width:100%;height:auto}
 .thr-zone{position:absolute;top:0;bottom:0;width:50%;cursor:ns-resize;touch-action:none;outline:none;border-radius:12px}
 .thr-zone-fan{left:0}
 .thr-zone-tank{right:0}
 .thr-zone.dragging{cursor:grabbing}
 .thr-zone:focus-visible{box-shadow:inset 0 0 0 1px rgba(50,214,255,.6)}
 .thr-tick{stroke:#4d6a80;stroke-width:2.4;stroke-linecap:round;transition:stroke .15s,filter .15s}
 .thr-lbl{font:700 10px 'Share Tech Mono','Play',monospace;fill:#7d99ae;dominant-baseline:middle;letter-spacing:.04em;transition:fill .15s}
 .thr-tick.active{stroke:#9befff;filter:drop-shadow(0 0 4px rgba(50,214,255,.9))}
 .thr-lbl.active{fill:#e6fbff}
 [id^="thrTankTick"].active{stroke:#ffcc99;filter:drop-shadow(0 0 4px rgba(255,204,153,.85))}
 [id^="thrTankLbl"].active{fill:#ffe1b8}
 .thr-handle{transition:transform .16s cubic-bezier(.22,.9,.32,1)}
 .throttle.dragging .thr-handle{transition:none}
 .thr-hint{margin-top:1px;font-size:9.5px;letter-spacing:.01em;color:#667085;text-align:center;line-height:1.3}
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
 <!-- CENTER: встроенная 3D-диорама (по умолчанию) / 2D-карта для рисования зон -->
 <div class="panel map mode3d" id="mapPanel">
   <canvas id="mapCanvas" tabindex="0"></canvas>
   <div id="map3d" class="map3d">
     <div class="ov3d-glow"></div>
     <div class="glass-viewscreen"></div>
     <div id="labels3d" class="labels3d"></div>
     <div id="monitor2d" class="monitor2d" aria-hidden="true">
       <div class="mon-head"><span>2D-КАРТА</span><span>СИНХРО</span></div>
       <canvas id="miniMapCanvas" width="180" height="150"></canvas>
     </div>
     <aside class="card3d glass3d" id="card3d">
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
         <label><span>Сетка пола</span><span class="switch3d"><input id="v3d-tg-grid" type="checkbox" checked><span class="track3d"><span class="thumb3d"></span></span></span></label>
       </div>
       <div id="v3d-info" class="info3d"></div>
       <div id="v3d-note" class="note3d"></div>
     </aside>
   </div>
   <div class="map-toolbar">
     <span id="tb2d" class="tbgroup">
       <button class="mbtn" id="fitBtn" title="Вписать карту в окно и выровнять по северу">⤢ Сброс вида</button>
       <button class="mbtn" id="topBtn" title="Выровнять карту: север вверх, поворот и наклон 0°">⬆ Вид сверху</button>
       <button class="mbtn" id="pivotBtn" title="Точка, вокруг которой вращается карта (Shift + перетаскивание)">⟳ Ось: центр</button>
       <button class="mbtn" id="rotL" title="Повернуть на 15° против часовой">↺</button>
       <button class="mbtn" id="rotR" title="Повернуть на 15° по часовой">↻</button>
       <label class="mbtn tiltbox" title="Наклон карты — третья ось (0° = вид сверху); также Alt+перетаскивание на карте">⟂ Наклон
         <input type="range" id="tiltRange" min="0" max="82" step="1" value="0">
         <span id="tiltVal">0°</span>
       </label>
       <button class="mbtn" id="btn3d" title="Вернуться к 3D-диораме">🧊 3D</button>
     </span>
     <span id="tb3d" class="tbgroup">
       <button class="mbtn" id="v3d-reset" title="Сброс камеры (вписать диораму в окно)">⤢ Сброс вида</button>
       <button class="mbtn" id="v3d-top" title="Вид сверху">⬆ Вид сверху</button>
       <button class="mbtn" id="v3d-center" title="Центрировать на роботе">◎ Центр</button>
       <button class="mbtn" id="v3d-settingsBtn" title="Настройки диорамы: высота стен, прозрачность, наклон">⚙ Настройки</button>
       <button class="mbtn" id="btn2d" title="Перейти на 2D-карту (рисование зон и комнат)">2D</button>
     </span>
   </div>
   <div id="mapHint" class="map-hint sub">Карта: ждём данные… (стримится во время уборки)</div>
   <div id="mapStatus" class="map-status"></div>
 </div>
 <!-- RIGHT: modes + manual -->
 <div class="panel">
   <h2 style="margin-top:16px">Тяга <span class="tag">всасывание · мойка</span></h2>
   <div class="throttle" id="throttle">
     <div class="thr-head">
       <div class="thr-cap"><span>ВСАСЫВАНИЕ</span><b id="thrFanVal">СТАНДАРТ</b></div>
       <div class="thr-cap"><span>МОЙКА</span><b id="thrTankVal">2</b></div>
     </div>
     <div class="thr-stage">
       <svg viewBox="0 0 260 172" aria-hidden="true">
         <defs>
           <linearGradient id="thrDrum" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#2a394c"/><stop offset=".45" stop-color="#101923"/><stop offset="1" stop-color="#04070c"/></linearGradient>
           <linearGradient id="thrBase" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#1a2836"/><stop offset="1" stop-color="#05080d"/></linearGradient>
           <linearGradient id="thrSilver" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#6a7a8a"/><stop offset=".35" stop-color="#f2f8fd"/><stop offset=".65" stop-color="#a3b4c5"/><stop offset="1" stop-color="#596879"/></linearGradient>
           <linearGradient id="thrGrip" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#6b8096"/><stop offset=".32" stop-color="#263442"/><stop offset="1" stop-color="#0a1118"/></linearGradient>
           <clipPath id="thrClip"><rect x="0" y="0" width="260" height="140"/></clipPath>
         </defs>
         <rect x="30" y="44" width="200" height="96" rx="34" fill="url(#thrDrum)" stroke="#3b5f7a" stroke-width="1.3"/>
         <path d="M42 58 Q130 48 218 58" fill="none" stroke="rgba(170,230,255,.34)" stroke-width="1"/>
         <rect x="54" y="58" width="152" height="68" rx="24" fill="rgba(8,20,32,.55)" stroke="rgba(120,205,245,.22)"/>
         <rect x="119" y="49" width="22" height="4" rx="2" fill="#38bdf8" opacity=".55"/>
         <line x1="90" y1="60" x2="90" y2="132" stroke="#2a5d7a" stroke-width="8" stroke-linecap="round"/>
         <line x1="170" y1="60" x2="170" y2="132" stroke="#2a5d7a" stroke-width="8" stroke-linecap="round"/>
         <g class="thr-ticks">
           <line x1="60" y1="68" x2="48" y2="68" class="thr-tick" id="thrFanTick2"/><text x="42" y="71" text-anchor="end" class="thr-lbl" id="thrFanLbl2">3</text>
           <line x1="60" y1="96" x2="48" y2="96" class="thr-tick" id="thrFanTick1"/><text x="42" y="99" text-anchor="end" class="thr-lbl" id="thrFanLbl1">2</text>
           <line x1="60" y1="124" x2="48" y2="124" class="thr-tick" id="thrFanTick0"/><text x="42" y="127" text-anchor="end" class="thr-lbl" id="thrFanLbl0">1</text>
           <line x1="200" y1="68" x2="212" y2="68" class="thr-tick" id="thrTankTick2"/><text x="218" y="71" text-anchor="start" class="thr-lbl" id="thrTankLbl2">3</text>
           <line x1="200" y1="96" x2="212" y2="96" class="thr-tick" id="thrTankTick1"/><text x="218" y="99" text-anchor="start" class="thr-lbl" id="thrTankLbl1">2</text>
           <line x1="200" y1="124" x2="212" y2="124" class="thr-tick" id="thrTankTick0"/><text x="218" y="127" text-anchor="start" class="thr-lbl" id="thrTankLbl0">1</text>
         </g>
         <g clip-path="url(#thrClip)">
           <g id="thrFanHandle" class="thr-handle" transform="translate(0,0)">
             <rect x="87" y="96" width="6" height="68" rx="3" fill="url(#thrSilver)"/>
             <rect x="67" y="88.5" width="46" height="15" rx="7.5" fill="url(#thrGrip)" stroke="#8aa4bb" stroke-width="1"/>
             <rect x="70" y="91" width="40" height="2" rx="1" fill="rgba(225,245,255,.55)"/>
           </g>
           <g id="thrTankHandle" class="thr-handle" transform="translate(0,0)">
             <rect x="167" y="96" width="6" height="68" rx="3" fill="url(#thrSilver)"/>
             <rect x="147" y="88.5" width="46" height="15" rx="7.5" fill="url(#thrGrip)" stroke="#8aa4bb" stroke-width="1"/>
             <rect x="150" y="91" width="40" height="2" rx="1" fill="rgba(225,245,255,.55)"/>
           </g>
         </g>
         <rect x="8" y="132" width="244" height="30" rx="8" fill="url(#thrBase)" stroke="#3b5f7a" stroke-width="1.2"/>
         <rect x="20" y="137" width="46" height="5" rx="2.5" fill="#ff9e2c" opacity=".85"/>
         <rect x="72" y="139" width="116" height="2" rx="1" fill="rgba(120,200,240,.32)"/>
         <rect x="194" y="137" width="46" height="5" rx="2.5" fill="#5b7fa3" opacity=".8"/>
         <circle cx="20" cy="151" r="2" fill="#6d8498"/><circle cx="240" cy="151" r="2" fill="#6d8498"/>
       </svg>
       <div class="thr-zone thr-zone-fan" id="thrZoneFan" role="slider" tabindex="0" aria-label="Всасывание" aria-valuemin="1" aria-valuemax="3" aria-valuenow="2" aria-valuetext="Средний"></div>
       <div class="thr-zone thr-zone-tank" id="thrZoneTank" role="slider" tabindex="0" aria-label="Мойка" aria-valuemin="1" aria-valuemax="3" aria-valuenow="2" aria-valuetext="Средний"></div>
     </div>
     <div class="thr-hint">Тяните рукоятки или ↑ ↓ на выбранной стороне</div>
   </div>
   <h2 style="margin-top:16px">Ручное <span class="tag" id="manTag">режим выключен</span></h2>
   <div class="lcars-dpad-wrap">
     <div class="lcars-dpad-frame" id="lcarsDpad">
       <div class="lcars-tag top">ПУЛЬТ 04</div>
       <div class="lcars-tag bottom">ПЫЛЕСОС</div>
       <div class="corner" id="lcarsTl">X:00</div>
       <button class="dpad-btn btn-up" data-man="fwd" aria-label="Вперёд"><svg viewBox="0 0 24 24"><path d="M12 5l8 12H4z"/></svg><span>ВПЕРЁД</span></button>
       <div class="corner" id="lcarsTr">Y:00</div>
       <button class="dpad-btn btn-left" data-man="left" aria-label="Влево"><svg viewBox="0 0 24 24"><path d="M5 12l12-8v16z"/></svg><span>ВЛЕВО</span></button>
       <button class="dpad-btn btn-center" id="lcarsCenter" aria-label="Включить/выключить ручной режим"><span id="lcarsCenterTop">РУЧНОЙ</span><span id="lcarsCenterSub">ВЫКЛ</span></button>
       <button class="dpad-btn btn-right" data-man="right" aria-label="Вправо"><svg viewBox="0 0 24 24"><path d="M19 12L7 20V4z"/></svg><span>ВПРАВО</span></button>
       <div class="corner" id="lcarsBl">ПУЛЬТ</div>
       <button class="dpad-btn btn-down" data-man="back" aria-label="Назад"><span>НАЗАД</span><svg viewBox="0 0 24 24"><path d="M12 19L4 7h16z"/></svg></button>
       <div class="corner" id="lcarsBr">ОЖИД</div>
     </div>
     <div class="lcars-status" id="lcarsStatus">СИСТЕМА: ОЖИДАНИЕ</div>
     <div class="lcars-hint">Нажмите РУЧНОЙ для включения · Стрелки / WASD</div>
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
// ---- Рукоятка тяги: левая сторона = всасывание, правая = мойка (по 3 положения) ----
const THROTTLE={
  fan:{zone:'thrZoneFan',handle:'thrFanHandle',val:'thrFanVal',ticks:['thrFanTick0','thrFanTick1','thrFanTick2'],labels:['thrFanLbl0','thrFanLbl1','thrFanLbl2'],
       idx:1,sent:1,ys:[124,96,68],levels:['quiet','normal','strong'],names:['ТИХИЙ','СТАНДАРТ','ТУРБО'],aria:['Низкий','Средний','Высокий']},
  tank:{zone:'thrZoneTank',handle:'thrTankHandle',val:'thrTankVal',ticks:['thrTankTick0','thrTankTick1','thrTankTick2'],labels:['thrTankLbl0','thrTankLbl1','thrTankLbl2'],
        idx:1,sent:1,ys:[124,96,68],levels:['low','mid','high'],names:['1','2','3'],aria:['Низкий','Средний','Высокий']}
};
function thrVisual(side){
  const t=THROTTLE[side], y=t.ys[t.idx], base=t.ys[1];
  $(t.handle).setAttribute('transform','translate(0,'+(y-base)+')');
  $(t.val).textContent=t.names[t.idx];
  t.ticks.forEach((id,i)=>$(id).classList.toggle('active',i===t.idx));
  t.labels.forEach((id,i)=>$(id).classList.toggle('active',i===t.idx));
  const z=$(t.zone); z.setAttribute('aria-valuenow',String(t.idx+1)); z.setAttribute('aria-valuetext',t.aria[t.idx]);
}
async function thrSend(side){
  const t=THROTTLE[side], level=t.levels[t.idx], action=side==='fan'?'fan':'tank';
  log(action+' '+level);
  try{ const j=await post({action,level}); log(JSON.stringify(j.sent||j.error||j)); }
  catch(_){ log('ERR '+action+' '+level); }
}
Object.keys(THROTTLE).forEach(side=>{
  const t=THROTTLE[side], zone=$(t.zone), stage=zone.parentElement;
  let dragId=null;
  const idxFromEvent=e=>{
    const r=stage.getBoundingClientRect();
    const yv=Math.max(0,Math.min(1,(e.clientY-r.top)/Math.max(1,r.height)))*172;
    let best=0,bd=1e9; for(let i=0;i<3;i++){ const dd=Math.abs(yv-t.ys[i]); if(dd<bd){bd=dd;best=i;} } return best;
  };
  const finish=e=>{
    if(dragId!==e.pointerId) return;
    dragId=null; zone.classList.remove('dragging'); $('throttle').classList.remove('dragging');
    if(t.idx!==t.sent){ t.sent=t.idx; thrSend(side); }
  };
  zone.addEventListener('pointerdown',e=>{
    e.preventDefault(); dragId=e.pointerId;
    try{ zone.setPointerCapture(e.pointerId); }catch(_){}
    zone.classList.add('dragging'); $('throttle').classList.add('dragging');
    const idx=idxFromEvent(e); if(idx!==t.idx){ t.idx=idx; thrVisual(side); }
  });
  zone.addEventListener('pointermove',e=>{
    if(dragId!==e.pointerId) return;
    const idx=idxFromEvent(e); if(idx!==t.idx){ t.idx=idx; thrVisual(side); }
  });
  zone.addEventListener('pointerup',finish);
  zone.addEventListener('pointercancel',finish);
  zone.addEventListener('lostpointercapture',finish);
  zone.addEventListener('keydown',e=>{
    let d=0; if(e.key==='ArrowUp'||e.key==='ArrowRight') d=1; else if(e.key==='ArrowDown'||e.key==='ArrowLeft') d=-1; else return;
    e.preventDefault(); e.stopPropagation();
    const ni=Math.max(0,Math.min(2,t.idx+d));
    if(ni!==t.idx){ t.idx=ni; thrVisual(side); if(ni!==t.sent){ t.sent=ni; thrSend(side); } }
  });
  thrVisual(side);
});
let manOn=false, manBusy=false, manHoldDir=null, manHoldSource=null, manHeldKeys={}, joyX=0, joyY=0;
let audioCtx=null;
const MAN_DIRS={fwd:'ВПЕРЁД',back:'НАЗАД',left:'ВЛЕВО',right:'ВПРАВО'};
const MAN_PITCH={fwd:987,back:659,left:784,right:880};
function lcarsAudio(){
  try{
    const AC=window.AudioContext||window.webkitAudioContext; if(!AC) return null;
    if(!audioCtx) audioCtx=new AC();
    if(audioCtx.state==='suspended') audioCtx.resume();
    return audioCtx;
  }catch(_){ return null; }
}
function lcarsBeep(freq=880,dur=.07,type='sine'){
  try{
    const ctx=lcarsAudio(); if(!ctx) return;
    const osc=ctx.createOscillator(), gain=ctx.createGain();
    osc.type=type; osc.frequency.setValueAtTime(freq,ctx.currentTime);
    gain.gain.setValueAtTime(.05,ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(.001,ctx.currentTime+dur);
    osc.connect(gain); gain.connect(ctx.destination);
    osc.start(); osc.stop(ctx.currentTime+dur);
  }catch(_){}
}
function lcarsStatus(text,cls){
  const el=$('lcarsStatus'); if(!el) return;
  el.textContent=text; el.classList.remove('is-error','is-engaged'); if(cls) el.classList.add(cls);
}
function manCoord(n){ return (n<0?'-':'')+String(Math.abs(n)).padStart(2,'0'); }
function lcarsTelemetry(dir){
  if(dir==='fwd') joyY+=1; else if(dir==='back') joyY-=1; else if(dir==='left') joyX-=1; else if(dir==='right') joyX+=1;
  $('lcarsTl').textContent='X:'+manCoord(joyX); $('lcarsTr').textContent='Y:'+manCoord(joyY);
}
function lcarsDpadUI(active){
  const c=$('lcarsCenter'); if(!c) return;
  c.classList.toggle('is-engaged',active);
  $('lcarsCenterTop').textContent=active?'АКТИВЕН':'РУЧНОЙ';
  $('lcarsCenterSub').textContent=active?'СТОП':'ВЫКЛ';
  $('lcarsBr').textContent=active?'АКТИВ':'ОЖИД';
  ['lcarsBr','lcarsTl','lcarsTr'].forEach(id=>$(id).classList.toggle('active-telemetry',active));
  $('manTag').textContent=active?'режим ВКЛЮЧЁН':'режим выключен';
  document.querySelectorAll('.lcars-dpad-frame [data-man]').forEach(b=>b.classList.remove('is-active'));
}
function lcarsClearHold(){
  manHoldDir=null; manHoldSource=null; manHeldKeys={};
  document.querySelectorAll('.lcars-dpad-frame [data-man]').forEach(b=>b.classList.remove('is-active'));
}
async function manSend(dir){
  try{
    const j=await post({action:'manual',dir});
    if(j&&j.ok===false){ lcarsStatus('ОШИБКА КОМАНДЫ','is-error'); }
    return j;
  }catch(_){
    lcarsStatus('НЕТ СВЯЗИ С СЕРВЕРОМ','is-error'); lcarsBeep(220,.15,'sawtooth'); return null;
  }
}
let manChain=Promise.resolve();
function manQueue(dir){ manChain=manChain.then(()=>manSend(dir),()=>manSend(dir)); return manChain; }
async function manToggle(){
  if(manBusy) return; manBusy=true;
  const next=!manOn;
  try{
    if(next){
      await post({action:'manual',dir:'enter'});
      manOn=true; lcarsDpadUI(true); lcarsStatus('РУЧНОЕ УПРАВЛЕНИЕ АКТИВНО','is-engaged'); lcarsBeep(1046,.12);
      log('manual enter (5)');
    }else{
      lcarsClearHold();
      try{ await post({action:'manual',dir:'stop'}); }catch(_){}
      await post({action:'manual',dir:'exit'});
      manOn=false; lcarsDpadUI(false); lcarsStatus('СИСТЕМА: ОЖИДАНИЕ',''); lcarsBeep(523,.12);
      log('manual exit (6)');
    }
  }catch(_){
    lcarsStatus('НЕТ СВЯЗИ С СЕРВЕРОМ','is-error'); lcarsBeep(220,.15,'sawtooth');
  }finally{ manBusy=false; }
}
function manPress(dir,source){
  if(!manOn){
    lcarsStatus('ЗАБЛОКИРОВАНО — ВКЛЮЧИТЕ РУЧНОЙ РЕЖИМ','is-error'); lcarsBeep(220,.15,'sawtooth'); return;
  }
  if(manHoldSource===source && manHoldDir===dir) return;
  manHoldDir=dir; manHoldSource=source;
  document.querySelectorAll('.lcars-dpad-frame [data-man]').forEach(b=>b.classList.toggle('is-active',b.dataset.man===dir));
  lcarsTelemetry(dir);
  lcarsStatus('ДВИЖЕНИЕ: '+MAN_DIRS[dir],'is-engaged');
  lcarsBeep(MAN_PITCH[dir]||800,.07);
  manQueue(dir); log('manual '+dir);
}
function manRelease(source){
  if(manHoldSource!==source) return;
  manHoldDir=null; manHoldSource=null;
  document.querySelectorAll('.lcars-dpad-frame [data-man]').forEach(b=>b.classList.remove('is-active'));
  if(!manOn) return;
  manQueue('stop'); log('manual stop');
  lcarsStatus('РУЧНОЕ УПРАВЛЕНИЕ АКТИВНО','is-engaged');
}
// Кнопки-направления джойстика: удержание = едем, отпускание = стоп
document.querySelectorAll('.lcars-dpad-frame [data-man]').forEach(btn=>{
  const dir=btn.dataset.man;
  btn.addEventListener('pointerdown',e=>{
    e.preventDefault(); const src='ptr'+e.pointerId;
    try{ btn.setPointerCapture(e.pointerId); }catch(_){}
    manPress(dir,src);
  });
  const release=e=>manRelease('ptr'+e.pointerId);
  btn.addEventListener('pointerup',release);
  btn.addEventListener('pointercancel',release);
  btn.addEventListener('lostpointercapture',release);
  btn.addEventListener('pointerleave',release);
});
// Центральная кнопка джойстика — включение/выключение ручного режима (старая кнопка убрана)
$('lcarsCenter').addEventListener('click',()=>manToggle());
// Клавиатура: стрелки / WASD (работает при включённом ручном режиме)
const MAN_KEYS={ArrowUp:'fwd',KeyW:'fwd',ArrowDown:'back',KeyS:'back',ArrowLeft:'left',KeyA:'left',ArrowRight:'right',KeyD:'right'};
window.addEventListener('keydown',e=>{
  const dir=MAN_KEYS[e.code]; if(!dir) return;
  const tag=(e.target&&e.target.tagName)||''; if(/INPUT|TEXTAREA|SELECT/.test(tag)||e.ctrlKey||e.metaKey||e.altKey) return;
  if(e.target&&e.target.closest&&e.target.closest('#throttle')) return;
  if(!manOn){ if(!e.repeat){ lcarsStatus('ЗАБЛОКИРОВАНО — ВКЛЮЧИТЕ РУЧНОЙ РЕЖИМ','is-error'); lcarsBeep(220,.15,'sawtooth'); } return; }
  if(e.repeat) return; e.preventDefault();
  manHeldKeys[e.code]=dir;
  if(manHoldSource && manHoldSource.indexOf('ptr')===0) return;
  manPress(dir,'kb');
});
window.addEventListener('keyup',e=>{
  if(!MAN_KEYS[e.code]||!manHeldKeys[e.code]) return;
  delete manHeldKeys[e.code];
  if(manHoldSource!=='kb') return;
  const rest=Object.values(manHeldKeys);
  if(rest.length) manPress(rest[rest.length-1],'kb'); else manRelease('kb');
});
window.addEventListener('blur',()=>{ manHeldKeys={}; if(manHoldSource) manRelease(manHoldSource); });
document.addEventListener('visibilitychange',()=>{ if(document.hidden&&manHoldSource){ manHeldKeys={}; manRelease(manHoldSource); } });

/* ======================================================================
   КАРТА: интерактивный 2D-вьюпорт + текстуры + оверлей
   Централизованный пересчёт экран <-> координаты карты (клетки, Y вверх):
     mapToScreen(view,x,y), screenToMap(view,sx,sy), toScreen(x,y), toMap(sx,sy)
   view = {cx, cy, scale (px/клетка), rot (рад, + = против часовой)}
   ====================================================================== */
const PAL={5:[70,170,100],13:[230,100,90],2:[90,120,210],9:[220,190,80],1:[150,150,160],6:[190,130,210],4:[90,205,205],3:[120,200,120],7:[200,160,120]};
// (PAL — исходная палитра для справки; актуальные цвета/текстуры задаёт MAP_STYLE)
const MAP_FLIP_Y=true;   // отразить карту сверху вниз (зеркало по вертикали)
const TILT_MAX=82*Math.PI/180;   // третья ось: макс. наклон (рад), 0 = вид сверху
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
let view2dShown=false;
let fitScale=1, viewReady=false, anim=null, rafId=0;
let mapData=null, staticLayer=null;
let selRooms=new Set();
let robotTrail=[];
let pivotMode='center';       // 'center' | 'robot'
let drawMode=null, dragStart=null, dragNow=null;
let pendZones=[], pendWalls=[], editHist=[];
let pointers=new Map(), dragState=null, pinch=null;

function cloneView(v){return {cx:v.cx,cy:v.cy,scale:v.scale,rot:v.rot,tilt:v.tilt||0};}
function mapToScreen(v,x,y,ww,hh){
  const W=ww||cw, H=hh||ch;
  const dx=x-v.cx; let dy=y-v.cy; const c=Math.cos(v.rot), s=Math.sin(v.rot), ct=Math.cos(v.tilt||0);
  if(MAP_FLIP_Y) dy=-dy;
  return [W/2 + (dx*c - dy*s)*v.scale, H/2 - (dx*s + dy*c)*v.scale*ct];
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
  if(!modeApplied && mapData){
    modeApplied=true;
    setMapMode(mapMode);
  } else if(mapMode==='3d'){
    sync3DOnMapUpdate();
  }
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
  if(mapMode==='3d' && three){ dims3dCache=null; rebuildStatic3D(true); syncDyn3D(false); }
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
  if(mode && mapMode!=='2d') setMapMode('2d');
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
function onMapPanelResize(){ resizeCanvas(); if(mapMode==='3d' && three) resize3D(); }
if(window.ResizeObserver){ new ResizeObserver(onMapPanelResize).observe($('mapPanel')); }
window.addEventListener('resize',onMapPanelResize);
resizeCanvas();

// ======================================================================
// 3D-ДИОРАМА КАРТЫ (Three.js r128 + OrbitControls, локально /vendor)
// ======================================================================
const S3={height:1.35, opacity:0.28, autoRotate:true, showPath:true, showGrid:true};
let mapMode='3d', modeApplied=false, settings3dOpen=false;
try{ const _qv=new URLSearchParams(location.search).get('view'); if(location.hash==='#2d'||_qv==='2d') mapMode='2d'; }catch(_){}
let three=null, static3dSig='', camAnim3d=null, labels3d=[], trail3dCount=-1, last3dTime=0, dims3dCache=null;

// 3D-сцена обрезается по реально отрисованным клеткам (комнаты + примыкающие к ним стены),
// а не по отфильтрованным серым точкам — тогда диорама и основание центрируются точно по карте
function getDims3D(){
  if(dims3dCache) return dims3dCache;
  const S=(mapData&&mapData.res?mapData.res:5)/100, w=mapData.w, h=mapData.h, g=mapData.grid;
  const isFloor=v=>v!==0 && !!MAP_STYLE.roomStyles[v];
  let x0=w,y0=h,x1=-1,y1=-1;
  for(let gy=0;gy<h;gy++){
    const row=gy*w;
    for(let gx=0;gx<w;gx++){
      const v=g[row+gx]; if(!v) continue;
      let take=isFloor(v);
      if(!take){
        if(gx>0 && isFloor(g[row+gx-1])) take=true;
        else if(gx<w-1 && isFloor(g[row+gx+1])) take=true;
        else if(gy>0 && isFloor(g[(gy-1)*w+gx])) take=true;
        else if(gy<h-1 && isFloor(g[(gy+1)*w+gx])) take=true;
      }
      if(take){ if(gx<x0)x0=gx; if(gx>x1)x1=gx; if(gy<y0)y0=gy; if(gy>y1)y1=gy; }
    }
  }
  if(x1<0){ // запасной вариант: есть только не-комнатные клетки
    for(let gy=0;gy<h;gy++){ const row=gy*w; for(let gx=0;gx<w;gx++){ if(g[row+gx]){ if(gx<x0)x0=gx; if(gx>x1)x1=gx; if(gy<y0)y0=gy; if(gy>y1)y1=gy; } } }
  }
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
  const st=three.stats||{rooms:0,walls:0};
  const trail=robotTrail.length;
  el.textContent='Карта '+mapData.w+'×'+mapData.h+' · '+((mapData.res||5))+' см/клетка · комнат: '+st.rooms+' · стен: '+st.walls+' · точек следа: '+trail;
}

// ---- static 3D geometry: floor texture, walls, zones, labels ----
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
  const wallCells=[], roomCounts=new Map(); let floorCount=0;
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
        if(adj) wallCells.push(gx,gy);
        // одиночные серые точки-«мусор», не примыкающие к комнатам, в 3D не отображаем
      }
    }
  }
  // walls (glass, gradient via vertex colors)
  const wallMat=new THREE.MeshStandardMaterial({color:'#6f95ff',vertexColors:true,transparent:true,opacity:S3.opacity,roughness:.35,metalness:.15,side:THREE.DoubleSide,depthWrite:false});
  const wallMesh=makeInstanced3D(wallCells,wallMat,S);
  if(wallMesh){ wallMesh.scale.y=S3.height; wallMesh.renderOrder=2; grp.add(wallMesh); }
  three.wallMesh=wallMesh; three.wallMat=wallMat;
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
  three.stats={rooms:roomCounts.size,walls:wallCells.length/2,floor:floorCount};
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
function size3D(){ const b=$('map3d'); return [Math.max(1,b.clientWidth),Math.max(1,b.clientHeight)]; }
function updateLabels3D(){
  if(!three||!three.projVec) return;
  const [W,H]=size3D();
  const v=three.projVec;
  for(const lb of labels3d){
    v.set(lb.wx,.1,lb.wz).project(three.camera);
    const vis=v.z>-1 && v.z<1 && v.x>-1.08 && v.x<1.08 && v.y>-1.08 && v.y<1.08;
    lb.el.style.opacity=vis?'1':'0';
    if(vis) lb.el.style.transform='translate('+((v.x*.5+.5)*W).toFixed(1)+'px,'+((-v.y*.5+.5)*H).toFixed(1)+'px) translate(-50%,-50%)';
  }
}

// ---- тактический 2D-монитор: 2D-карта, синхронная с камерой 3D-диорамы ----
function drawTactical2D(){
  if(!mapData||!staticLayer||!three) return;
  const cv=$('miniMapCanvas'); if(!cv) return;
  const mw=cv.clientWidth, mh=cv.clientHeight; if(mw<2||mh<2) return;
  const dpr=Math.min(window.devicePixelRatio||1,2);
  const W=Math.round(mw*dpr), H=Math.round(mh*dpr);
  if(cv.width!==W||cv.height!==H){ cv.width=W; cv.height=H; }
  const ctx=cv.getContext('2d'); ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.fillStyle='#04111c'; ctx.fillRect(0,0,mw,mh);
  const off=three.camera.position.clone().sub(three.controls.target);
  const r=off.length()||1;
  const az=Math.atan2(off.x,off.z);
  const polar=Math.acos(Math.max(-1,Math.min(1,off.y/r)));
  const tilt=Math.max(0,Math.min(TILT_MAX,polar)), ct=Math.cos(tilt), rot=-az;
  const w=mapData.w, h=mapData.h, pad=7, d=getDims3D();
  // кадрируем 2D-карту по тем же границам, что и 3D-диораму (комнаты + стены), чтобы она заполняла монитор
  const extX=Math.abs(d.cw*Math.cos(rot))+Math.abs(d.ch*Math.sin(rot));
  const extY=(Math.abs(d.cw*Math.sin(rot))+Math.abs(d.ch*Math.cos(rot)))*ct;
  const scale=Math.min((mw-2*pad)/Math.max(1,extX),(mh-2*pad)/Math.max(1,extY));
  const v={cx:d.cx,cy:d.cy,scale,rot,tilt};
  // слой 2D-карты (пол с текстурами + стены) с тем же поворотом/наклоном, что у 3D-камеры
  ctx.save();
  ctx.translate(mw/2,mh/2); ctx.scale(1,ct); ctx.rotate(-rot);
  ctx.scale(scale, MAP_FLIP_Y ? -scale : scale); ctx.translate(-v.cx, -(h - v.cy));
  ctx.imageSmoothingEnabled=true; ctx.imageSmoothingQuality='high';
  const LS=staticLayer.width/w, syc=h-(d.y1+1);
  ctx.drawImage(staticLayer, d.x0*LS, syc*LS, d.cw*LS, d.ch*LS, d.x0, syc, d.cw, d.ch);
  ctx.restore();
  const P=(x,y)=>mapToScreen(v,x,y,mw,mh);
  const poly=(pts,fill,stroke,dash)=>{ctx.setLineDash(dash||[]);ctx.beginPath();pts.forEach((p,i)=>{const q=P(p[0],p[1]);i?ctx.lineTo(q[0],q[1]):ctx.moveTo(q[0],q[1]);});ctx.closePath();if(fill){ctx.fillStyle=fill;ctx.fill();}ctx.strokeStyle=stroke;ctx.lineWidth=1.3;ctx.stroke();ctx.setLineDash([]);};
  const line=(l,stroke,dash,width)=>{ctx.setLineDash(dash||[]);const a=P(l[0],l[1]),b=P(l[2],l[3]);ctx.beginPath();ctx.moveTo(a[0],a[1]);ctx.lineTo(b[0],b[1]);ctx.strokeStyle=stroke;ctx.lineWidth=width||1.6;ctx.stroke();ctx.setLineDash([]);};
  if(robotTrail.length>1){
    ctx.beginPath(); robotTrail.forEach((p,i)=>{const q=P(p[0],p[1]);i?ctx.lineTo(q[0],q[1]):ctx.moveTo(q[0],q[1]);});
    ctx.strokeStyle='rgba(110,190,255,.6)'; ctx.lineWidth=1.2; ctx.lineJoin='round'; ctx.setLineDash([]); ctx.stroke();
  }
  if(mapData.forbidden) for(const pg of mapData.forbidden) poly(pg,'rgba(255,92,77,.22)','#ff6b5e');
  if(mapData.walls) for(const l of mapData.walls) line(l,'#ffb347');
  if(mapData.charger){const q=P(mapData.charger.x,mapData.charger.y);ctx.fillStyle='#37f5c4';ctx.fillRect(q[0]-2.5,q[1]-2.5,5,5);}
  if(mapData.robot){
    const q=P(mapData.robot.x,mapData.robot.y);
    ctx.beginPath(); ctx.arc(q[0],q[1],3.2,0,Math.PI*2); ctx.fillStyle='#32d6ff'; ctx.fill();
    ctx.lineWidth=1.2; ctx.strokeStyle='#e6fbff'; ctx.stroke();
    const a=(mapData.robot.a||0)*Math.PI/180;
    const q2=P(mapData.robot.x+Math.cos(a),mapData.robot.y+Math.sin(a));
    let hx=q2[0]-q[0], hy=q2[1]-q[1]; const hl=Math.hypot(hx,hy)||1; hx/=hl; hy/=hl;
    ctx.beginPath(); ctx.moveTo(q[0],q[1]); ctx.lineTo(q[0]+hx*6,q[1]+hy*6); ctx.strokeStyle='#e6fbff'; ctx.lineWidth=1.2; ctx.stroke();
  }
  ctx.strokeStyle='rgba(50,214,255,.32)'; ctx.lineWidth=1; ctx.strokeRect(1.5,1.5,mw-3,mh-3);
}

// ---- camera / controls ----
function defaultCam3D(top){
  const d=mapDims3D(); const [w3,h3]=size3D(); const aspect=Math.max(.25,w3/Math.max(1,h3));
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
  if(three.gridLines) three.gridLines.visible=S3.showGrid;
  if(three.trailLine) three.trailLine.visible=S3.showPath&&robotTrail.length>1;
  $('v3d-tg-path').checked=S3.showPath; $('v3d-tg-grid').checked=S3.showGrid;
  syncTiltUI3D();
}

// ---- init / open / close / loop ----
function init3D(){
  if(three) return true;
  if(typeof THREE==='undefined' || !THREE.OrbitControls){
    const n=$('v3d-note'); if(n) n.textContent='Three.js не загрузился: проверьте /vendor/three.min.js и /vendor/OrbitControls.js';
    return false;
  }
  const box=$('map3d');
  const renderer=new THREE.WebGLRenderer({antialias:true,powerPreference:'high-performance'});
  renderer.setPixelRatio(Math.min(window.devicePixelRatio||1,2));
  const [w3i,h3i]=size3D();
  renderer.setSize(w3i,h3i);
  renderer.shadowMap.enabled=true; renderer.shadowMap.type=THREE.PCFSoftShadowMap;
  renderer.toneMapping=THREE.ACESFilmicToneMapping; renderer.toneMappingExposure=1.15;
  box.insertBefore(renderer.domElement,box.firstChild);
  const scene=new THREE.Scene(); scene.background=new THREE.Color('#0b0f19'); scene.fog=new THREE.FogExp2('#0b0f19',0.014);
  const camera=new THREE.PerspectiveCamera(42,w3i/Math.max(1,h3i),0.1,300);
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
  bind3DControls();
  return true;
}
function bind3DControls(){
  if(!three||three.wired) return; three.wired=true;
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
  });
  $('v3d-opacity').addEventListener('input',e=>{
    S3.opacity=Math.max(.05,Math.min(.85,parseFloat(e.target.value)||.28));
    $('v3d-val-opacity').textContent=Math.round(S3.opacity*100)+'%';
    if(three.wallMat) three.wallMat.opacity=S3.opacity;
  });
  $('v3d-tilt').addEventListener('input',e=>{
    const deg=parseFloat(e.target.value)||0;
    $('v3d-val-tilt').textContent=Math.round(deg)+'°';
    camAnim3d=null; setCamPolar3D(deg);
  });
  $('v3d-tg-path').addEventListener('change',e=>{ S3.showPath=e.target.checked; if(three.trailLine) three.trailLine.visible=S3.showPath&&robotTrail.length>1; });
  $('v3d-tg-grid').addEventListener('change',e=>{ S3.showGrid=e.target.checked; if(three.gridLines) three.gridLines.visible=S3.showGrid; });
}
function start3DLoop(){
  if(!three||three.raf) return;
  last3dTime=performance.now();
  three.raf=requestAnimationFrame(loop3D);
}
function loop3D(now){
  if(!three) return;
  three.raf=null;
  if(mapMode!=='3d') return;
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
  drawTactical2D();
}
function resize3D(){
  if(!three) return;
  const [w,h]=size3D();
  three.camera.aspect=w/Math.max(1,h); three.camera.updateProjectionMatrix();
  three.renderer.setSize(w,h);
}
function setMapMode(mode){
  mapMode=(mode==='2d')?'2d':'3d';
  const mp=$('mapPanel');
  mp.classList.toggle('mode3d',mapMode==='3d');
  mp.classList.toggle('mode2d',mapMode==='2d');
  if(mapMode==='3d'){
    if(!mapData) return;
    if(!init3D()) return;
    resize3D();
    if(!three.camReady){
      dims3dCache=null; static3dSig='';
      const c=defaultCam3D(false);
      three.camera.position.copy(c.position); three.controls.target.copy(c.target); three.camera.lookAt(c.target); three.controls.update();
      three.camReady=true;
    }
    rebuildStatic3D(true);
    syncDyn3D(!three.dynSnapped); three.dynSnapped=true;
    apply3DSettings(); setAutoRotate3D(S3.autoRotate);
    $('v3d-note').textContent='';
    start3DLoop();
  } else {
    camAnim3d=null;
    if(three&&three.raf){ cancelAnimationFrame(three.raf); three.raf=null; }
    if(!view2dShown){
      view2dShown=true;
      cw=Math.max(1,cvEl.clientWidth); ch=Math.max(1,cvEl.clientHeight);
      fitScale=computeFitScale(); view=fitTarget(); viewReady=true;
      updateMapStatus(); requestDraw();
    } else {
      resizeCanvas();
    }
  }
}
function sync3DOnMapUpdate(){
  if(mapMode!=='3d'||!three){ static3dSig=''; return; }
  rebuildStatic3D(false);
  syncDyn3D(false);
}
(function(){
  const mp=$('mapPanel');
  if(mp){ mp.classList.toggle('mode3d',mapMode==='3d'); mp.classList.toggle('mode2d',mapMode==='2d'); }
})();
$('btn3d').onclick=()=>setMapMode('3d');
$('btn2d').onclick=()=>setMapMode('2d');
$('v3d-settingsBtn').onclick=()=>{
  settings3dOpen=!settings3dOpen;
  $('mapPanel').classList.toggle('settingsOpen',settings3dOpen);
  $('v3d-settingsBtn').classList.toggle('active',settings3dOpen);
  if(settings3dOpen && !three && mapData) init3D();
};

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
