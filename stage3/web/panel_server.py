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
 .map{display:flex;align-items:center;justify-content:center;color:var(--muted);text-align:center}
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
 <!-- CENTER: map -->
 <div class="panel map" style="padding:10px;position:relative">
   <canvas id="mapCanvas" style="width:100%;height:100%;display:block"></canvas>
   <div id="mapHint" class="sub" style="position:absolute;top:12px;left:14px">Карта: ждём данные… (стримится во время уборки)</div>
 </div>
 <!-- RIGHT: modes + manual (Phase 2) -->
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
// ---- map rendering ----
const PAL={5:[70,170,100],13:[230,100,90],2:[90,120,210],9:[220,190,80],1:[150,150,160],6:[190,130,210],4:[90,205,205],3:[120,200,120],7:[200,160,120]};
function b64bytes(s){const bin=atob(s);const a=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)a[i]=bin.charCodeAt(i);return a;}
let lastMap=null, curGrid=null, MT=null;         // MT = {ox,oy,sc,w,h} screen transform
const selRooms=new Set();                        // selected room ids
let drawMode=null, dragStart=null, dragNow=null; // zone/wall drawing
let pendZones=[], pendWalls=[], editHist=[];     // pending forbidden edits (cell coords)

function renderMap(m){
  lastMap=m; const hint=$('mapHint'); if(hint) hint.style.display='none';
  const w=m.w,h=m.h, grid=b64bytes(m.grid); curGrid=grid;
  const off=document.createElement('canvas'); off.width=w; off.height=h;
  const octx=off.getContext('2d'); const img=octx.createImageData(w,h); const d=img.data;
  for(let gy=0;gy<h;gy++){for(let gx=0;gx<w;gx++){
    const v=grid[gy*w+gx]; const py=(h-1-gy); const o=(py*w+gx)*4;
    if(v===0){d[o+3]=0;} else {let c=PAL[v]||[120,120,130];
      if(selRooms.has(v)){c=[Math.min(255,c[0]+70),Math.min(255,c[1]+70),Math.min(255,c[2]+70)];}
      d[o]=c[0];d[o+1]=c[1];d[o+2]=c[2];d[o+3]=255;}
  }}
  octx.putImageData(img,0,0);
  const cv=$('mapCanvas'); const dpr=window.devicePixelRatio||1;
  const cw=cv.clientWidth, ch=cv.clientHeight; cv.width=cw*dpr; cv.height=ch*dpr;
  const ctx=cv.getContext('2d'); ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,cw,ch);
  const sc=Math.min(cw/w,ch/h); const dw=w*sc, dh=h*sc; const ox=(cw-dw)/2, oy=(ch-dh)/2;
  MT={ox,oy,sc,w,h};
  ctx.imageSmoothingEnabled=false; ctx.drawImage(off,ox,oy,dw,dh);
  const P=(x,y)=>[ox+x*sc, oy+(h-1-y)*sc];
  const poly=(pts,fill,stroke,dash)=>{ctx.setLineDash(dash||[]);ctx.beginPath();pts.forEach((p,i)=>{const[sx,sy]=P(p[0],p[1]);i?ctx.lineTo(sx,sy):ctx.moveTo(sx,sy);});ctx.closePath();if(fill){ctx.fillStyle=fill;ctx.fill();}ctx.strokeStyle=stroke;ctx.lineWidth=2;ctx.stroke();ctx.setLineDash([]);};
  const line=(l,stroke,dash)=>{ctx.setLineDash(dash||[]);const a=P(l[0],l[1]),b=P(l[2],l[3]);ctx.beginPath();ctx.moveTo(a[0],a[1]);ctx.lineTo(b[0],b[1]);ctx.strokeStyle=stroke;ctx.lineWidth=3;ctx.stroke();ctx.setLineDash([]);};
  if(m.forbidden) for(const pg of m.forbidden) poly(pg,'rgba(229,72,77,.25)','#e5484d');
  if(m.walls) for(const l of m.walls) line(l,'#e0a21a');
  // pending (not yet applied) edits in cyan/dashed
  for(const pg of pendZones) poly(pg,'rgba(90,205,205,.25)','#4ad',[6,4]);
  for(const l of pendWalls) line(l,'#4ad',[6,4]);
  // live drag preview
  if(dragStart&&dragNow){ if(drawMode==='zone'){poly(rectPts(dragStart,dragNow),'rgba(90,205,205,.18)','#4ad',[4,3]);}
    else if(drawMode==='wall'){line([dragStart[0],dragStart[1],dragNow[0],dragNow[1]],'#4ad',[4,3]);} }
  if(m.charger){const[cx,cy]=P(m.charger.x,m.charger.y);ctx.fillStyle='#2fbf71';ctx.fillRect(cx-5,cy-5,10,10);ctx.strokeStyle='#fff';ctx.strokeRect(cx-5,cy-5,10,10);}
  if(m.robot){const[rx,ry]=P(m.robot.x,m.robot.y);ctx.beginPath();ctx.arc(rx,ry,7,0,7);ctx.fillStyle='#2f6bff';ctx.fill();ctx.lineWidth=2;ctx.strokeStyle='#fff';ctx.stroke();
    const ang=(m.robot.a||0)*Math.PI/180;ctx.beginPath();ctx.moveTo(rx,ry);ctx.lineTo(rx+12*Math.cos(-ang),ry+12*Math.sin(-ang));ctx.strokeStyle='#fff';ctx.stroke();}
  renderRooms(m.rooms);
}
function rectPts(a,b){return [[a[0],a[1]],[b[0],a[1]],[b[0],b[1]],[a[0],b[1]]];}
// ---- rooms ----
function renderRooms(rooms){
  const el=$('rooms'); if(!rooms||!rooms.length){el.textContent='нет комнат в карте';return;}
  el.innerHTML=''; rooms.forEach(r=>{
    const b=document.createElement('button'); b.className='btn'+(selRooms.has(r.id)?' ':' sec'); b.style.margin='4px 0';b.style.padding='8px';b.style.fontSize='13px';
    b.textContent=(selRooms.has(r.id)?'☑ ':'☐ ')+(r.name||('комната '+r.id))+' (#'+r.id+')';
    b.onclick=()=>toggleRoom(r.id); el.appendChild(b);
  });
  $('roomBtn').disabled = selRooms.size===0;
}
function toggleRoom(id){ if(selRooms.has(id))selRooms.delete(id); else selRooms.add(id); if(lastMap)renderMap(lastMap); }
async function roomClean(){
  const ids=[...selRooms]; if(!ids.length)return;
  log('room_clean '+ids.join(','));
  const j=await post({action:'room_clean',rooms:ids});
  log((j.ok?'ok ':'ERR ')+JSON.stringify(j.sent||j.error));
}
// ---- screen <-> cell ----
function evCell(e){ if(!MT)return null; const r=$('mapCanvas').getBoundingClientRect();
  const sx=e.clientX-r.left, sy=e.clientY-r.top;
  const x=(sx-MT.ox)/MT.sc, y=MT.h-1-(sy-MT.oy)/MT.sc;
  if(x<0||y<0||x>=MT.w||y>=MT.h)return null; return [x,y];
}
function sampleRoom(cell){ if(!curGrid||!MT)return 0; const gx=Math.floor(cell[0]), gy=Math.floor(cell[1]); return curGrid[gy*MT.w+gx]||0; }
// ---- forbidden editing ----
function setDraw(mode,el){
  drawMode = (drawMode===mode)?null:mode;
  $('drawZone').classList.toggle('active', drawMode==='zone');
  $('drawWall').classList.toggle('active', drawMode==='wall');
  $('zoneHint').textContent = drawMode? ('рисуйте '+(drawMode==='zone'?'прямоугольник зоны':'линию стены')+' мышью на карте') : 'выберите «Зона» или «Стена» и нарисуйте на карте';
}
function undoEdit(){ const last=editHist.pop(); if(!last){return;} if(last==='zone')pendZones.pop(); else pendWalls.pop(); if(lastMap)renderMap(lastMap); }
async function applyForbidden(){
  // FULL replace: existing (from map) + pending
  const walls=[...(lastMap&&lastMap.walls||[]), ...pendWalls];
  const zones=[...(lastMap&&lastMap.forbidden||[]), ...pendZones];
  log('forbidden_set walls='+walls.length+' zones='+zones.length);
  const j=await post({action:'forbidden_set',walls,zones});
  if(j.ok){ pendZones=[];pendWalls=[];editHist=[]; log('ok '+JSON.stringify(j.sent)); } else log('ERR '+JSON.stringify(j.error));
}
async function clearForbidden(){
  if(!confirm('Удалить ВСЕ запретные зоны и виртуальные стены с устройства?'))return;
  pendZones=[];pendWalls=[];editHist=[];
  const j=await post({action:'forbidden_clear'}); log((j.ok?'ok cleared ':'ERR ')+JSON.stringify(j.sent||j.error));
}
// ---- canvas mouse ----
const cvEl=$('mapCanvas');
cvEl.addEventListener('mousedown',e=>{ const c=evCell(e); if(!c)return;
  if(drawMode){ dragStart=c; dragNow=c; } });
cvEl.addEventListener('mousemove',e=>{ if(!drawMode||!dragStart)return; const c=evCell(e); if(c){dragNow=c; if(lastMap)renderMap(lastMap);} });
window.addEventListener('mouseup',e=>{
  if(drawMode&&dragStart&&dragNow){
    if(drawMode==='zone'){ const a=dragStart,b=dragNow; if(Math.abs(a[0]-b[0])>2&&Math.abs(a[1]-b[1])>2){ pendZones.push(rectPts(a,b)); editHist.push('zone'); } }
    else if(drawMode==='wall'){ const a=dragStart,b=dragNow; if(Math.hypot(a[0]-b[0],a[1]-b[1])>2){ pendWalls.push([a[0],a[1],b[0],b[1]]); editHist.push('wall'); } }
    dragStart=null;dragNow=null; if(lastMap)renderMap(lastMap);
  } });
cvEl.addEventListener('click',e=>{ if(drawMode)return; const c=evCell(e); if(!c)return; const id=sampleRoom(c); if(id>0){toggleRoom(id);} });
window.addEventListener('resize',()=>{if(lastMap)renderMap(lastMap);});
let ws, closing=false;
async function shutdownAll(){
  if(!confirm('Остановить сервер и закрыть панель?'))return;
  closing=true;
  try{ await fetch('/shutdown',{method:'POST'}); }catch(e){}
  if(ws){try{ws.close();}catch(e){}}
  document.body.innerHTML='<div style="display:flex;height:100vh;align-items:center;justify-content:center;flex-direction:column;gap:8px"><div style="font-size:20px;color:#e7e9ee">Сервер остановлен</div><div class="sub">Эту вкладку можно закрыть.</div></div>';
}
function connect(){
  ws=new WebSocket('ws://'+location.host+'/ws');
  ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='state')applyState(m);else if(m.type==='map')renderMap(m);};
  ws.onclose=()=>{ if(closing)return; $('dot').className='dot';$('conn').textContent='переподключение…';setTimeout(connect,1500);};
}
connect();
</script></body></html>"""

if __name__ == "__main__":
    rc.check_config()
    print(f"Panel on http://127.0.0.1:8080  (broker {rc.BROKER}:{rc.PORT})")
    app.run(host="0.0.0.0", port=8080, debug=False, threaded=True)
