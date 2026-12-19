#!/usr/bin/env python3
"""
audio_server.py - two-button web test of the robot's two-way audio channel.
Plays a WAV on the robot's speaker (card0) and records from its mic to the server.
Only touches /tmp on the device; does NOT touch bvrobot. Local-only web server.
"""
import os, subprocess, time, pathlib
from flask import Flask, request, jsonify, send_from_directory, Response

# ---------------- CONFIG ----------------
SSH_HOST   = os.environ.get("ROBOT_SSH_HOST", "robot")            # ~/.ssh/config alias (legacy algos)
ASKPASS    = os.environ.get("SSH_ASKPASS", "")                    # optional askpass helper for password auth
HERE       = pathlib.Path(__file__).resolve().parent
TEST_WAV   = str(HERE / "test_tone.wav")   # local WAV uploaded for /play
REC_DIR    = HERE / "recordings"; REC_DIR.mkdir(exist_ok=True)

ALSA_DEV   = "hw:0,0"                 # card0 sun8iw18codec
REC_FMT    = "S16_LE"
REC_RATE   = 16000
REC_CH     = 1
REC_DEFAULT_SECS = 5
DEV_TMP    = "/tmp"
# ----------------------------------------

ENV = dict(os.environ, SSH_ASKPASS=ASKPASS, SSH_ASKPASS_REQUIRE="force", DISPLAY="localhost:0")

def run(cmd, timeout=60):
    p = subprocess.run(cmd, capture_output=True, text=True, env=ENV, timeout=timeout)
    return p.returncode, p.stdout, p.stderr

def ssh(remote_cmd, timeout=60):
    return run(["ssh", SSH_HOST, remote_cmd], timeout)

def scp_to(local, remote, timeout=60):
    return run(["scp", "-O", local, f"{SSH_HOST}:{remote}"], timeout)

def scp_from(remote, local, timeout=60):
    return run(["scp", "-O", f"{SSH_HOST}:{remote}", local], timeout)

app = Flask(__name__)

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<title>Аудио-тест пылесоса</title>
<style>
 body{font-family:system-ui,Segoe UI,Arial,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;color:#1a1a1a}
 h1{font-size:22px} .card{border:1px solid #ddd;border-radius:10px;padding:18px;margin:14px 0}
 button{font-size:16px;padding:10px 18px;border:0;border-radius:8px;background:#2563eb;color:#fff;cursor:pointer}
 button:disabled{background:#9ca3af;cursor:wait}
 input{font-size:16px;padding:6px 8px;width:70px}
 #status{white-space:pre-wrap;background:#f6f6f6;border-radius:8px;padding:10px;min-height:22px;font-family:ui-monospace,Consolas,monospace;font-size:13px}
 .muted{color:#666;font-size:13px} audio{width:100%;margin-top:10px}
</style></head><body>
<h1>Аудио-тест пылесоса (card0 · hw:0,0)</h1>
<div class="card">
  <b>1. Проиграть на пылесосе</b>
  <p class="muted">Зальёт тестовый тон в /tmp и проиграет через динамик робота.</p>
  <button id="playBtn" onclick="doPlay()">▶ Проиграть на пылесосе</button>
</div>
<div class="card">
  <b>2. Записать с пылесоса</b>
  <p class="muted">Запишет с микрофона робота и вернёт файл сюда.</p>
  Секунд: <input id="secs" type="number" value="5" min="1" max="30">
  <button id="recBtn" onclick="doRecord()">● Записать с пылесоса</button>
  <div id="player"></div>
</div>
<div class="card"><b>Статус устройства</b><div id="status">—</div></div>
<script>
function st(t){document.getElementById('status').textContent=t;}
async function doPlay(){
  const b=document.getElementById('playBtn'); b.disabled=true; st('Играю на пылесосе…');
  try{const r=await fetch('/play',{method:'POST'}); const j=await r.json();
    st((j.ok?'✅ Проиграно':'❌ Ошибка')+'\\nrc='+j.rc+'\\n'+(j.stderr||j.error||''));}
  catch(e){st('❌ '+e);} b.disabled=false;
}
async function doRecord(){
  const b=document.getElementById('recBtn'); b.disabled=true;
  const s=document.getElementById('secs').value; st('Записываю '+s+' c с пылесоса…');
  try{const r=await fetch('/record?secs='+s,{method:'POST'}); const j=await r.json();
    if(j.ok){st('✅ Записано ('+j.rms_info+')\\nrc='+j.rc+'\\n'+(j.stderr||''));
      document.getElementById('player').innerHTML=
        '<audio controls autoplay src="'+j.url+'?t='+Date.now()+'"></audio>'+
        '<div><a href="'+j.url+'" download>Скачать '+j.file+'</a></div>';}
    else st('❌ Ошибка\\nrc='+j.rc+'\\n'+(j.stderr||j.error||''));}
  catch(e){st('❌ '+e);} b.disabled=false;
}
</script></body></html>"""

@app.route("/")
def index():
    return Response(PAGE, mimetype="text/html")

@app.route("/play", methods=["POST"])
def play():
    if not os.path.exists(TEST_WAV):
        return jsonify(ok=False, error=f"TEST_WAV not found: {TEST_WAV}", rc=-1)
    rc, o, e = scp_to(TEST_WAV, f"{DEV_TMP}/test.wav")
    if rc != 0:
        return jsonify(ok=False, error="scp upload failed: "+e, rc=rc, stderr=e)
    rc, o, e = ssh(f"aplay -D {ALSA_DEV} {DEV_TMP}/test.wav", timeout=30)
    return jsonify(ok=(rc == 0), rc=rc, stdout=o, stderr=e)

@app.route("/record", methods=["POST"])
def record():
    try:
        secs = max(1, min(30, int(request.args.get("secs", REC_DEFAULT_SECS))))
    except ValueError:
        secs = REC_DEFAULT_SECS
    rc, o, e = ssh(f"arecord -D {ALSA_DEV} -f {REC_FMT} -r {REC_RATE} -c {REC_CH} -d {secs} {DEV_TMP}/rec.wav",
                   timeout=secs + 20)
    if rc != 0:
        return jsonify(ok=False, rc=rc, stderr=e, error="arecord failed")
    fname = time.strftime("rec_%Y%m%d_%H%M%S.wav")
    local = REC_DIR / fname
    rc2, o2, e2 = scp_from(f"{DEV_TMP}/rec.wav", str(local))
    if rc2 != 0 or not local.exists():
        return jsonify(ok=False, rc=rc2, stderr=e2, error="scp download failed")
    return jsonify(ok=True, rc=rc, stderr=e, file=fname, url=f"/recordings/{fname}",
                   rms_info=_wav_level(local))

def _wav_level(path):
    import wave, struct, math
    try:
        w = wave.open(str(path), "rb"); n = w.getnframes(); d = w.readframes(n)
        cnt = len(d)//2; v = struct.unpack("<%dh" % cnt, d[:cnt*2])
        if not v: return "empty"
        peak = max(abs(x) for x in v); rms = int(math.sqrt(sum(x*x for x in v)/len(v)))
        return f"RMS={rms} PEAK={peak}"
    except Exception as ex:
        return f"level?({ex})"

@app.route("/recordings/<path:fname>")
def recordings(fname):
    return send_from_directory(REC_DIR, fname)

if __name__ == "__main__":
    print("Audio test server on http://127.0.0.1:8077")
    app.run(host="127.0.0.1", port=8077, debug=False)
