#!/usr/bin/env python3
"""
robot_control.py - local control + status for Neatsvor X600 Pro (BlackVision firmware)
via the local Mosquitto broker. Plaintext MQTT, gzip(protobuf) payloads.

Transport (reverse-engineered):
  broker   : ROBOT_BROKER:ROBOT_PORT  (configured via environment variables)
  command  : publish to  DP_APP_<MAC>   payload = gzip( MqttMsg )
  status   : subscribe    STATE_<MAC>   payload = gzip( MqttMsgDevState )
             heartbeat    ALIVE_<MAC>   payload = gzip( 'a' )

Required environment variables (credentials are NOT stored in the repo):
  ROBOT_MAC   - device MAC as it appears in MQTT topics, e.g. AA-BB-CC-DD-EE-FF
  ROBOT_USER  - MQTT username
  ROBOT_PW    - MQTT password
Optional:
  ROBOT_BROKER (default 127.0.0.1), ROBOT_PORT (default 8011)

MqttMsg        = {1: header, 2: [Any ...]}
MqttMsgHeader  = {1: version, 2: mac, 3: login_name, 4: [cmd_id...], 5: cmd_type}
Any            = {1: type_url, 2: value_bytes}
MqttMsgBody    = {1: int_value, 2: bool_value, 3: string_value}

proc_base_control_cmd dispatches on header.cmd_id (1..39).  cmd_type=1 (kAppCmd).
"""
import os, sys, gzip, struct, time, argparse, binascii
import paho.mqtt.client as mqtt

BROKER = os.environ.get('ROBOT_BROKER', '127.0.0.1')
PORT   = int(os.environ.get('ROBOT_PORT', '8011'))
USER   = os.environ.get('ROBOT_USER', '')
PW     = os.environ.get('ROBOT_PW', '')
MAC    = os.environ.get('ROBOT_MAC', '')

def check_config():
    missing = [name for name, val in (('ROBOT_MAC', MAC), ('ROBOT_USER', USER), ('ROBOT_PW', PW)) if not val]
    if missing:
        raise SystemExit('Missing required environment variables: ' + ', '.join(missing) + ' (see README.md)')

# ---- protobuf wire encoding (hand-rolled, no .proto needed) ----
def varint(n):
    out=b''
    n &= (1<<64)-1 if n>=0 else n
    if n<0: n += 1<<64
    while True:
        b=n&0x7f; n>>=7
        out+=bytes([b|0x80]) if n else bytes([b]);
        if not n: break
    return out
def tag(f,w): return varint((f<<3)|w)
def fvarint(f,v): return tag(f,0)+varint(v)
def flen(f,data): return tag(f,2)+varint(len(data))+data

def enc_body(int_value=None, bool_value=None, string_value=None):
    b=b''
    if int_value is not None: b+=fvarint(1,int_value)
    if bool_value is not None: b+=fvarint(2,1 if bool_value else 0)
    if string_value is not None: b+=flen(3,string_value.encode())
    return b
def enc_any(type_name, value):
    return flen(1,('type.googleapis.com/'+type_name).encode())+flen(2,value)
def enc_header(mac=MAC, cmd_ids=(), cmd_type=1, version=2, login=''):
    h=b''
    if version is not None: h+=fvarint(1,version)
    h+=flen(2,mac.encode())
    if login: h+=flen(3,login.encode())
    for c in cmd_ids: h+=fvarint(4,c)
    h+=fvarint(5,cmd_type)
    return h
def enc_mqttmsg(header, anys):
    m=flen(1,header)
    for a in anys: m+=flen(2,a)
    return m

def build_base_control(cmd_id, int_value=0, bool_value=False):
    body=enc_body(int_value=int_value, bool_value=bool_value)
    any_=enc_any('bvsdk.MqttMsgBody', body)
    hdr=enc_header(cmd_ids=[cmd_id], cmd_type=1)
    return gzip.compress(enc_mqttmsg(hdr,[any_]))

# ---- Phase 4: structured commands (verified via bvclient reverse engineering) ----
# cmd_id=31 kDPRoomClean  -> AppMsgParser::proc_room_clean_command  -> sweeper.Rooms
# cmd_id=32 kDPZoneClean  -> proc_zone_clean_command                -> sweeper.ZoneClean
# cmd_id=46 kDPForbiddenZone -> proc_forbidden_info_command (FULL replace) -> sweeper.ForbiddenInfo
# Coordinates: bvsdk.Point/Line int32 in 0.5cm units  (meters = coord * 0.005, so coord = round(meters*200)).
CMD_ROOM_CLEAN=31; CMD_ZONE_CLEAN=32; CMD_FORBIDDEN=46

def packed_varints(f, vals):
    return flen(f, b''.join(varint(v) for v in vals))

def enc_rooms(room_ids, fan_level=None, water_level=None, mode=None):
    # sweeper.Rooms { repeated int32 room_ids=1; int32 fan_level=2; water_level=3; mode=4 }
    b=b''
    if room_ids: b+=packed_varints(1, list(room_ids))
    if fan_level  is not None: b+=fvarint(2, fan_level)
    if water_level is not None: b+=fvarint(3, water_level)
    if mode       is not None: b+=fvarint(4, mode)
    return b

def enc_point(x, y):                       # bvsdk.Point { x=1, y=2 }
    return fvarint(1, int(round(x))) + fvarint(2, int(round(y)))
def enc_line(x0, y0, x1, y1):              # bvsdk.Line { x0=1,y0=2,x1=3,y1=4 }
    return fvarint(1,int(round(x0)))+fvarint(2,int(round(y0)))+fvarint(3,int(round(x1)))+fvarint(4,int(round(y1)))
def enc_polygon(points):                   # bvsdk.Polygon { number=1, repeated Point points=2 }
    b=fvarint(1, len(points))
    for (x,y) in points: b+=flen(2, enc_point(x,y))
    return b
def enc_forbidden_info(walls=(), zones=(), mop_zones=()):
    # sweeper.ForbiddenInfo { virtual_walls:Line=1, forbidden_zones:Polygon=2, mop_forbidden_zones:Polygon=3 }
    b=b''
    for w in walls:     b+=flen(1, enc_line(*w))
    for z in zones:     b+=flen(2, enc_polygon(z))
    for z in mop_zones: b+=flen(3, enc_polygon(z))
    return b
def enc_zone_clean(times, zones):          # sweeper.ZoneClean { times=1, repeated Polygon zones=2 }
    b=fvarint(1, times)
    for z in zones: b+=flen(2, enc_polygon(z))
    return b

def build_room_clean(room_ids, fan_level=None, water_level=None, mode=None):
    any_=enc_any('sweeper.Rooms', enc_rooms(room_ids, fan_level, water_level, mode))
    return gzip.compress(enc_mqttmsg(enc_header(cmd_ids=[CMD_ROOM_CLEAN], cmd_type=1), [any_]))
def build_forbidden(walls=(), zones=(), mop_zones=()):
    any_=enc_any('sweeper.ForbiddenInfo', enc_forbidden_info(walls, zones, mop_zones))
    return gzip.compress(enc_mqttmsg(enc_header(cmd_ids=[CMD_FORBIDDEN], cmd_type=1), [any_]))
def build_zone_clean(times, zones):
    any_=enc_any('sweeper.ZoneClean', enc_zone_clean(times, zones))
    return gzip.compress(enc_mqttmsg(enc_header(cmd_ids=[CMD_ZONE_CLEAN], cmd_type=1), [any_]))

# meters <-> device 0.5cm units
def m_to_u(m): return int(round(m*200.0))
def u_to_m(u): return u/200.0

# ---- STATE decode ----
DEVSTATE={0:'Standby',1:'Charging',2:'Working',3:'Malfunction',4:'Upgrading'}
def _rv(buf,i):
    s=0;v=0
    while True:
        b=buf[i];i+=1;v|=(b&0x7f)<<s
        if not b&0x80: return v,i
        s+=7
def decode_state(payload):
    raw=gzip.decompress(payload) if payload[:3]==b'\x1f\x8b\x08' else payload
    # minimal walk: field1=header(len), field2=body(len){1:state,2:battery}
    out={'state':None,'battery':None,'mac':None}
    i=0;n=len(raw)
    while i<n:
        t,i=_rv(raw,i); f=t>>3; w=t&7
        if w==2:
            ln,i=_rv(raw,i); sub=raw[i:i+ln]; i+=ln
            if f==1:  # header
                j=0
                while j<len(sub):
                    tt,j=_rv(sub,j); ff=tt>>3; ww=tt&7
                    if ww==2:
                        l2,j=_rv(sub,j); val=sub[j:j+l2]; j+=l2
                        if ff==2: out['mac']=val.decode('latin1')
                    elif ww==0:
                        _,j=_rv(sub,j)
            elif f==2:  # body
                j=0
                while j<len(sub):
                    tt,j=_rv(sub,j); ff=tt>>3; ww=tt&7
                    if ww==0:
                        v,j=_rv(sub,j)
                        if ff==1: out['state']=DEVSTATE.get(v,v)
                        elif ff==2: out['battery']=v
                    elif ww==2:
                        l2,j=_rv(sub,j); j+=l2
        elif w==0:
            _,i=_rv(raw,i)
    return out

def mk_client(cid):
    try:
        c=mqtt.Client(client_id=cid, protocol=mqtt.MQTTv311, callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    except Exception:
        c=mqtt.Client(client_id=cid)
    c.username_pw_set(USER,PW); return c

# Verified command map (Stage 3, confirmed on the live robot):
#   publish to DP_APP_<MAC>, header.cmd_id + body MqttMsgBody.int_value
#   cmd_id=1 int=2 -> START  (Relocation -> Working, robot leaves dock)   [VERIFIED moved]
#   cmd_id=2 int=2 -> DOCK   (BackCharging -> PileCharging)               [VERIFIED returned]
#   cmd_id=1/2 int=1 -> PAUSE/Standby
#   cmd_id=1/2 int=0 -> STOP
#   cmd_id=15 int=N -> set clean mode (CleanMod)
#   cmd_id=9  int=N -> fan level
#   cmd_id=39 bool  -> child lock
NAMED={
 'start': (1,2,False),
 'pause': (1,1,False),
 'stop' : (1,0,False),
 'dock' : (2,2,False),
 'home' : (2,2,False),
}

def cmd_send(cmd_id, int_value, bool_value):
    payload=build_base_control(cmd_id,int_value,bool_value)
    c=mk_client('ctl-send'); c.connect(BROKER,PORT,20); c.loop_start()
    topic=f'DP_APP_{MAC}'
    info=c.publish(topic, payload, qos=1); info.wait_for_publish()
    print(f'sent cmd_id={cmd_id} int={int_value} bool={bool_value} -> {topic} ({len(payload)} bytes, hex={binascii.hexlify(payload).decode()})')
    time.sleep(0.5); c.loop_stop(); c.disconnect()

def status_watch(seconds):
    c=mk_client('ctl-watch'); got=[]
    def on_c(cl,u,f,rc,p=None): cl.subscribe(f'STATE_{MAC}',1); cl.subscribe(f'ALIVE_{MAC}',1)
    def on_m(cl,u,m):
        if m.topic.startswith('STATE_'):
            st=decode_state(m.payload); print(time.strftime('%H:%M:%S'),'STATE', st); got.append(st)
        else:
            print(time.strftime('%H:%M:%S'),'ALIVE')
    c.on_connect=on_c; c.on_message=on_m
    c.connect(BROKER,PORT,20); c.loop_start(); time.sleep(seconds); c.loop_stop()

if __name__=='__main__':
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd')
    s = sub.add_parser('send'); s.add_argument('cmd_id',type=int); s.add_argument('--int',type=int,default=0); s.add_argument('--bool',action='store_true')
    w = sub.add_parser('watch'); w.add_argument('--secs',type=int,default=20)
    n = sub.add_parser('do'); n.add_argument('name',choices=list(NAMED))   # start/pause/stop/dock/home
    a = ap.parse_args()
    if a.cmd in ('send', 'watch', 'do'):
        check_config()
    if a.cmd=='send': cmd_send(a.cmd_id,a.int,a.bool)
    elif a.cmd=='watch': status_watch(a.secs)
    elif a.cmd=='do': cmd_send(*NAMED[a.name])
    else: ap.print_help()
