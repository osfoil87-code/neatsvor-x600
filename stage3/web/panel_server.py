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
from flask import Flask, request, jsonify, Response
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
