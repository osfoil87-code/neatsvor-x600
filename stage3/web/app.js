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
let manOn=false, manBusy=false, manHoldDir=null, manHoldSource=null, manHeldKeys={}, joyX=0, joyY=0, stickDrag=null;
const STICK_R=44;
const MAN_DIRS={fwd:'ВПЕРЁД',back:'НАЗАД',left:'ВЛЕВО',right:'ВПРАВО'};
function lcarsStatus(text,cls){
  const el=$('lcarsStatus'); if(!el) return;
  el.textContent=text; el.classList.remove('is-error','is-engaged'); if(cls) el.classList.add(cls);
}
function manCoord(n){ return (n<0?'-':'+')+String(Math.abs(Math.round(n))).padStart(2,'0'); }
// Визуал стика: x,y в диапазоне [-1..1] (y вверх = вперёд), dir — подсветка направления
function stickRender(x,y,dir){
  const k=$('stickKnob'), base=$('stickBase');
  if(k) k.style.transform='translate('+(x*STICK_R).toFixed(1)+'px,'+(-y*STICK_R).toFixed(1)+'px)';
  if(base) base.classList.toggle('is-deflected', Math.hypot(x,y)>.06);
  document.querySelectorAll('.stick-dir').forEach(b=>b.classList.toggle('is-active', !!dir && b.dataset.man===dir));
  const tx=$('lcarsTl'), ty=$('lcarsTr');
  if(tx) tx.textContent='X:'+manCoord(x*99);
  if(ty) ty.textContent='Y:'+manCoord(y*99);
  $('lcarsStatus').dataset.dir=dir||'';
}
function stickHighlight(dir){
  document.querySelectorAll('.stick-dir').forEach(b=>b.classList.toggle('is-active', !!dir && b.dataset.man===dir));
}
function stickDirOf(x,y){
  if(Math.hypot(x,y)<.30) return null;
  if(Math.abs(x)>=Math.abs(y)) return x>0?'right':'left';
  return y>0?'fwd':'back';
}
function dirVector(dir){
  return {x:dir==='right'?1:dir==='left'?-1:0, y:dir==='fwd'?1:dir==='back'?-1:0};
}
function lcarsTelemetry(dir){
  const v=dirVector(dir);
  stickRender(v.x,v.y,dir);
}
function lcarsDpadUI(active){
  const c=$('lcarsCenter'); if(!c) return;
  c.classList.toggle('is-engaged',active);
  $('lcarsCenterTop').textContent=active?'АКТИВЕН':'РУЧНОЙ';
  $('lcarsCenterSub').textContent=active?'СТОП':'ВЫКЛ';
  $('lcarsBr').textContent=active?'АКТИВ':'ОЖИД';
  ['lcarsBr','lcarsTl','lcarsTr'].forEach(id=>$(id).classList.toggle('active-telemetry',active));
  $('manTag').textContent=active?'режим ВКЛЮЧЁН':'режим выключен';
  if(!active) stickRender(0,0,null); else stickHighlight(null);
}
function lcarsClearHold(){
  manHoldDir=null; manHoldSource=null; manHeldKeys={}; stickDrag=null;
  const base=$('stickBase'); if(base) base.classList.remove('dragging');
  stickRender(0,0,null);
}
async function manSend(dir){
  try{
    const j=await post({action:'manual',dir});
    if(j&&j.ok===false){ lcarsStatus('ОШИБКА КОМАНДЫ','is-error'); }
    return j;
  }catch(_){
    lcarsStatus('НЕТ СВЯЗИ С СЕРВЕРОМ','is-error'); return null;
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
      manOn=true; lcarsDpadUI(true); lcarsStatus('РУЧНОЕ УПРАВЛЕНИЕ АКТИВНО','is-engaged');
      log('manual enter (5)');
    }else{
      lcarsClearHold();
      try{ await post({action:'manual',dir:'stop'}); }catch(_){}
      await post({action:'manual',dir:'exit'});
      manOn=false; lcarsDpadUI(false); lcarsStatus('СИСТЕМА: ОЖИДАНИЕ','');
      log('manual exit (6)');
    }
  }catch(_){
    lcarsStatus('НЕТ СВЯЗИ С СЕРВЕРОМ','is-error');
  }finally{ manBusy=false; }
}
function manPress(dir,source){
  if(!manOn){
    lcarsStatus('ЗАБЛОКИРОВАНО — ВКЛЮЧИТЕ РУЧНОЙ РЕЖИМ','is-error');
    if(source!=='stick') stickRender(0,0,null);
    return;
  }
  if(manHoldSource===source && manHoldDir===dir) return;
  manHoldDir=dir; manHoldSource=source;
  if(source!=='stick') lcarsTelemetry(dir); else stickHighlight(dir);
  lcarsStatus('ДВИЖЕНИЕ: '+MAN_DIRS[dir],'is-engaged');
  manQueue(dir); log('manual '+dir);
}
function manRelease(source, keepVisual){
  if(manHoldSource!==source) return;
  manHoldDir=null; manHoldSource=null;
  if(keepVisual) stickHighlight(null); else stickRender(0,0,null);
  if(!manOn) return;
  manQueue('stop'); log('manual stop');
  lcarsStatus('РУЧНОЕ УПРАВЛЕНИЕ АКТИВНО','is-engaged');
}
// Кнопки-направления по краям стика: удержание = едем, отпускание = стоп
document.querySelectorAll('.stick-dir').forEach(btn=>{
  const dir=btn.dataset.man;
  btn.addEventListener('pointerdown',e=>{
    e.preventDefault(); e.stopPropagation(); const src='dbtn'+e.pointerId;
    try{ btn.setPointerCapture(e.pointerId); }catch(_){}
    manPress(dir,src);
  });
  const release=e=>manRelease('dbtn'+e.pointerId);
  btn.addEventListener('pointerup',release);
  btn.addEventListener('pointercancel',release);
  btn.addEventListener('lostpointercapture',release);
});
// Сам стик: захват и перетаскивание (аналоговый визуал, направление — по доминирующей оси)
(function(){
  const base=$('stickBase'); if(!base) return;
  const geom=()=>{ const r=base.getBoundingClientRect(); return {cx:r.left+r.width/2, cy:r.top+r.height/2, R:Math.max(24,r.width*0.29)}; };
  function applyDrag(e){
    const g=geom(); let nx=(e.clientX-g.cx)/g.R, ny=-(e.clientY-g.cy)/g.R;
    const len=Math.hypot(nx,ny); if(len>1){ nx/=len; ny/=len; }
    const dir=stickDirOf(nx,ny);
    stickRender(nx,ny,dir);
    if(dir){
      if(manHoldSource!=='stick' || manHoldDir!==dir) manPress(dir,'stick');
      else lcarsStatus('ДВИЖЕНИЕ: '+MAN_DIRS[dir],'is-engaged');
    } else if(manHoldSource==='stick'){
      manRelease('stick',true);
    }
  }
  base.addEventListener('pointerdown',e=>{
    if(e.target.closest && e.target.closest('.stick-dir')) return;
    e.preventDefault();
    try{ base.setPointerCapture(e.pointerId); }catch(_){}
    stickDrag={id:e.pointerId};
    base.classList.add('dragging');
    applyDrag(e);
  });
  base.addEventListener('pointermove',e=>{
    if(!stickDrag || e.pointerId!==stickDrag.id) return;
    applyDrag(e);
  });
  const end=e=>{
    if(!stickDrag || e.pointerId!==stickDrag.id) return;
    stickDrag=null; base.classList.remove('dragging');
    if(manHoldSource==='stick') manRelease('stick');
    else stickRender(0,0,null);
  };
  base.addEventListener('pointerup',end);
  base.addEventListener('pointercancel',end);
  base.addEventListener('lostpointercapture',end);
})();
// Центральная кнопка — включение/выключение ручного режима
$('lcarsCenter').addEventListener('click',()=>manToggle());
// Клавиатура: стрелки / WASD (работает при включённом ручном режиме)
const MAN_KEYS={ArrowUp:'fwd',KeyW:'fwd',ArrowDown:'back',KeyS:'back',ArrowLeft:'left',KeyA:'left',ArrowRight:'right',KeyD:'right'};
window.addEventListener('keydown',e=>{
  const dir=MAN_KEYS[e.code]; if(!dir) return;
  const tag=(e.target&&e.target.tagName)||''; if(/INPUT|TEXTAREA|SELECT/.test(tag)||e.ctrlKey||e.metaKey||e.altKey) return;
  if(e.target&&e.target.closest&&e.target.closest('#throttle')) return;
  if(!manOn){ if(!e.repeat){ lcarsStatus('ЗАБЛОКИРОВАНО — ВКЛЮЧИТЕ РУЧНОЙ РЕЖИМ','is-error'); } return; }
  if(e.repeat) return; e.preventDefault();
  manHeldKeys[e.code]=dir;
  if(manHoldSource && (manHoldSource.indexOf('ptr')===0 || manHoldSource.indexOf('dbtn')===0 || manHoldSource==='stick')) return;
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
  const hint=$('mapHint'); if(hint && !pointPlaceMode) hint.style.display='none';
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
let points=[], pointPlaceMode=null, pointSig='';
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
  for(const pt of points){
    const q=P(pt.x,pt.y);
    ctx.beginPath(); ctx.arc(q[0],q[1],6,0,Math.PI*2);
    ctx.fillStyle=(pointPlaceMode===pt.id)?'#ff5c4d':'#ffb347'; ctx.fill();
    ctx.lineWidth=2; ctx.strokeStyle='#fff5df'; ctx.stroke();
    ctx.font='700 11px "Share Tech Mono", monospace'; ctx.textAlign='center'; ctx.fillStyle='#fff3d0';
    ctx.fillText('T'+pt.id,q[0],q[1]-11);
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
  drawTactical2D();
}
function rectPts(a,b){return [[a[0],a[1]],[b[0],a[1]],[b[0],b[1]],[a[0],b[1]]];}

// ---- rooms UI ----
let cleanMode='normal';
function setCleanMode(m){
  cleanMode=(m==='squares')?'squares':'normal';
  const n=$('cleanModeNormal'), q=$('cleanModeSquares');
  if(n){ n.classList.toggle('active',cleanMode==='normal'); n.setAttribute('aria-pressed',cleanMode==='normal'?'true':'false'); }
  if(q){ q.classList.toggle('active',cleanMode==='squares'); q.setAttribute('aria-pressed',cleanMode==='squares'?'true':'false'); }
}
async function startHouseClean(){
  log('house_clean '+cleanMode);
  try{
    const j=await post({action:'house_clean',mode:cleanMode});
    if(j.ok && cleanMode==='squares'){
      const job=j.sent&&j.sent.job;
      log('ok house 2x2: '+JSON.stringify(job?{rooms:job.rooms,total:job.total,size:job.size_m,overlap:job.overlap_m}:j.sent));
    } else log((j.ok?'ok ':'ERR ')+'house_clean '+JSON.stringify(j.sent||j.error));
  }catch(_){ log('ERR house_clean'); }
}
function renderRooms(rooms){
  const el=$('rooms');
  if(!rooms||!rooms.length){el.textContent='нет комнат в карте'; $('roomBtn').disabled=true; return;}
  el.innerHTML=''; rooms.forEach(r=>{
    const b=document.createElement('button');
    b.className='btn'+(selRooms.has(r.id)?'':' sec');
    b.style.margin='4px 0';b.style.padding='8px';b.style.fontSize='13px';
    b.title=selRooms.has(r.id)?'Нажмите, чтобы убрать из выбора':'Нажмите, чтобы выбрать комнату';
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
  if(cleanMode==='squares'){
    log('room_clean 2x2 '+ids.join(','));
    try{
      const j=await post({action:'room_clean',mode:'squares',rooms:ids});
      if(j.ok){ const job=j.sent&&j.sent.job; log('ok 2x2: '+JSON.stringify(job?{rooms:job.rooms,total:job.total,size:job.size_m,overlap:job.overlap_m}:j.sent)); }
      else log('ERR '+JSON.stringify(j.error||j));
    }catch(_){ log('ERR room_clean 2x2'); }
    return;
  }
  log('room_clean '+ids.join(','));
  const j=await post({action:'room_clean',rooms:ids});
  log((j.ok?'ok ':'ERR ')+JSON.stringify(j.sent||j.error));
}
// ---- точки (3 слота): клик — поставить/ехать, Shift+клик — переставить, правый клик — удалить ----
function pointById(id){ return points.find(p=>p.id===id)||null; }
async function loadPoints(){
  try{ const r=await fetch('/points'); const j=await r.json(); if(j&&Array.isArray(j.points)){ points=j.points; renderPoints(); } }catch(_){}
}
function renderPoints(){
  document.querySelectorAll('.point-btn').forEach(b=>{
    const id=+b.dataset.point, p=pointById(id), active=!!p;
    b.classList.toggle('sec',!active);
    b.classList.toggle('point-set',active);
    b.classList.toggle('point-placing',pointPlaceMode===id);
    b.textContent='Т'+id+(active?' ✈':'');
    b.title=active
      ? ('Точка '+id+': '+p.x.toFixed(1)+', '+p.y.toFixed(1)+' — клик: ехать; Shift+клик: переставить; правый клик: удалить')
      : ('Точка '+id+' не задана — клик, затем кликните по карте');
  });
  pointSig='';
  requestDraw();
}
function startPointPlacement(id){
  if(!mapData){ log('ERR map not loaded'); return; }
  if(mapMode!=='2d') setMapMode('2d');
  pointPlaceMode=id;
  if(typeof drawMode!=='undefined' && drawMode){ try{ setDraw(null); }catch(_){} }
  cvEl.classList.add('point-placing');
  const h=$('mapHint'); if(h){ h.textContent='Кликните по карте — точка '+id+' (Esc — отмена)'; h.style.display='block'; }
  renderPoints();
}
function cancelPointPlacement(){
  pointPlaceMode=null; cvEl.classList.remove('point-placing');
  const h=$('mapHint'); if(h) h.style.display='none';
  renderPoints();
}
async function placePoint(id,mp){
  const x=Math.max(0,Math.min(mapData.w,mp[0])), y=Math.max(0,Math.min(mapData.h,mp[1]));
  pointPlaceMode=null; cvEl.classList.remove('point-placing');
  const h=$('mapHint'); if(h) h.style.display='none';
  log('point_set T'+id+' '+x.toFixed(1)+','+y.toFixed(1));
  try{
    const j=await post({action:'points_set',id,x,y});
    if(j.ok){ if(Array.isArray(j.sent)) points=j.sent; log('ok point T'+id); }
    else log('ERR '+JSON.stringify(j.error||j));
  }catch(_){ log('ERR points_set'); }
  renderPoints();
}
async function pointClick(id,ev){
  if(ev && ev.shiftKey){ startPointPlacement(id); return; }
  const p=pointById(id);
  if(!p){ startPointPlacement(id); return; }
  try{
    const j=await post({action:'point_go',id});
    if(j.ok) log('point_go T'+id+' started'); else log('ERR '+JSON.stringify(j.error||j));
  }catch(_){ log('ERR point_go'); }
  renderPoints();
}
async function pointClear(id,ev){
  if(ev){ ev.preventDefault(); ev.stopPropagation(); }
  try{
    const j=await post({action:'point_clear',id});
    if(j.ok){ if(Array.isArray(j.sent)) points=j.sent; log('point_clear T'+id); }
  }catch(_){}
  if(pointPlaceMode===id) cancelPointPlacement(); else renderPoints();
  return false;
}
window.addEventListener('keydown',e=>{ if(e.code==='Escape' && pointPlaceMode){ cancelPointPlacement(); } });
loadPoints();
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
      if(pointPlaceMode){ placePoint(pointPlaceMode, toMap(sx,sy)); }
      else { const id=sampleRoomAtScreen(sx,sy); if(id>0){toggleRoom(id);} }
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
const S3={height:1.35, transparency:0.75, autoRotate:true, showPath:true, showGrid:true};
let mapLabelAlpha=1;
let mapMode='3d', modeApplied=false, settings3dOpen=false;
try{ const _qv=new URLSearchParams(location.search).get('view'); if(location.hash==='#2d'||_qv==='2d') mapMode='2d'; }catch(_){}
let three=null, static3dSig='', camAnim3d=null, labels3d=[], trail3dCount=-1, last3dTime=0, dims3dCache=null;
let followOn=true, followYawOffset=0, followPos=null, followYaw=null, followInit=false, userOrbit=false;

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
  const base=new THREE.Mesh(new THREE.BoxGeometry(d.W+0.45,0.06,d.D+0.45),new THREE.MeshStandardMaterial({color:'#0c1322',roughness:.95,metalness:.05,transparent:true}));
  base.position.y=-0.035; base.receiveShadow=true; grp.add(base);
  const bpts=[[-d.W/2,-d.D/2],[d.W/2,-d.D/2],[d.W/2,d.D/2],[-d.W/2,d.D/2],[-d.W/2,-d.D/2]].map(p=>new THREE.Vector3(p[0],0.012,p[1]));
  grp.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(bpts),new THREE.LineBasicMaterial({color:'#38bdf8',transparent:true,opacity:.22})));
  const gp=[];
  for(let x=-d.W/2;x<=d.W/2+1e-6;x+=1) gp.push(x,0.014,-d.D/2,x,0.014,d.D/2);
  for(let z=-d.D/2;z<=d.D/2+1e-6;z+=1) gp.push(-d.W/2,0.014,z,d.W/2,0.014,z);
  const gridGeo=new THREE.BufferGeometry(); gridGeo.setAttribute('position',new THREE.Float32BufferAttribute(gp,3));
  const gridLines=new THREE.LineSegments(gridGeo,new THREE.LineBasicMaterial({color:'#38bdf8',transparent:true,opacity:.13}));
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
  const wallMat=new THREE.MeshStandardMaterial({color:'#6f95ff',vertexColors:true,transparent:true,opacity:1,roughness:.35,metalness:.15,side:THREE.DoubleSide,depthWrite:false});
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
  applyMapTransparency();
  update3DInfo();
}

// ---- dynamic 3D objects: robot, charger, trail ----
function makeRobot3D(){
  const g=new THREE.Group();
  const body=new THREE.Mesh(new THREE.CylinderGeometry(.26,.28,.07,40),new THREE.MeshStandardMaterial({color:'#e2e8f0',roughness:.32,metalness:.22,emissive:'#3b82c4',emissiveIntensity:.22}));
  body.position.y=.05; body.castShadow=true; g.add(body);
  const top=new THREE.Mesh(new THREE.CylinderGeometry(.15,.18,.028,32),new THREE.MeshStandardMaterial({color:'#334155',roughness:.35,metalness:.3,emissive:'#0e7490',emissiveIntensity:.25}));
  top.position.y=.102; g.add(top);
  const sensor=new THREE.Mesh(new THREE.CylinderGeometry(.055,.065,.014,24),new THREE.MeshStandardMaterial({color:'#38bdf8',emissive:'#38bdf8',emissiveIntensity:1.1,roughness:.2,metalness:.1}));
  sensor.position.y=.122; g.add(sensor);
  const arrow=new THREE.Mesh(new THREE.ConeGeometry(.075,.16,3),new THREE.MeshStandardMaterial({color:'#e0f6ff',emissive:'#38bdf8',emissiveIntensity:.75}));
  arrow.rotation.z=-Math.PI/2; arrow.position.set(.2,.09,0); g.add(arrow);
  const ring=new THREE.Mesh(new THREE.RingGeometry(.31,.345,40),new THREE.MeshBasicMaterial({color:'#38bdf8',transparent:true,opacity:.45,side:THREE.DoubleSide,depthWrite:false}));
  ring.rotation.x=-Math.PI/2; ring.position.y=.012; g.add(ring);
  // светящееся кольцо-ореол вокруг робота
  const halo=new THREE.Mesh(new THREE.RingGeometry(.42,.50,48),new THREE.MeshBasicMaterial({color:'#32d6ff',transparent:true,opacity:.42,side:THREE.DoubleSide,depthWrite:false,blending:THREE.AdditiveBlending}));
  halo.rotation.x=-Math.PI/2; halo.position.y=.018; g.add(halo);
  const halo2=new THREE.Mesh(new THREE.RingGeometry(.62,.665,48),new THREE.MeshBasicMaterial({color:'#ffb347',transparent:true,opacity:.20,side:THREE.DoubleSide,depthWrite:false,blending:THREE.AdditiveBlending}));
  halo2.rotation.x=-Math.PI/2; halo2.position.y=.02; g.add(halo2);
  g.userData.halo=halo; g.userData.halo2=halo2;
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
  applyMapTransparency();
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
    lb.el.style.opacity=(vis && mapLabelAlpha>0.001)?String(mapLabelAlpha):'0';
    if(vis) lb.el.style.transform='translate('+((v.x*.5+.5)*W).toFixed(1)+'px,'+((-v.y*.5+.5)*H).toFixed(1)+'px) translate(-50%,-50%)';
  }
  updatePoints3D();
}
function updatePoints3D(){
  if(!three||!three.projVec||!mapData) return;
  const el=$('points3d'); if(!el) return;
  const sig=points.map(p=>p.id+':'+p.x.toFixed(1)+':'+p.y.toFixed(1)).join('|');
  if(sig!==pointSig){
    pointSig=sig; el.innerHTML='';
    for(const pt of points){
      const [wx,wz]=cellToWorld3D(pt.x,pt.y);
      const d=document.createElement('div'); d.className='point-label3d'; d.textContent='Т'+pt.id;
      el.appendChild(d); pt._el=d; pt._wx=wx; pt._wz=wz;
    }
  }
  const [W,H]=size3D(); const v=three.projVec;
  for(const pt of points){
    if(!pt._el) continue;
    v.set(pt._wx,0.18,pt._wz).project(three.camera);
    const vis=v.z>-1 && v.z<1 && v.x>-1.08 && v.x<1.08 && v.y>-1.08 && v.y<1.08;
    pt._el.style.opacity=(vis && mapLabelAlpha>0.001)?String(Math.max(0.55,mapLabelAlpha)):'0';
    if(vis) pt._el.style.transform='translate('+((v.x*.5+.5)*W).toFixed(1)+'px,'+((-v.y*.5+.5)*H).toFixed(1)+'px) translate(-50%,-50%)';
  }
}

// ---- тактический 2D-монитор: 2D-карта, синхронная с камерой 3D-диорамы ----
function drawTactical2D(){
  if(!mapData||!staticLayer) return;
  const cv=$('miniMapCanvas'); if(!cv) return;
  const mw=cv.clientWidth, mh=cv.clientHeight; if(mw<2||mh<2) return;
  const dpr=Math.min(window.devicePixelRatio||1,2);
  const W=Math.round(mw*dpr), H=Math.round(mh*dpr);
  if(cv.width!==W||cv.height!==H){ cv.width=W; cv.height=H; }
  const ctx=cv.getContext('2d'); ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.fillStyle='#04111c'; ctx.fillRect(0,0,mw,mh);
  let rot, tilt;
  if(mapMode==='2d' || !three){
    // в 2D-режиме монитор повторяет текущий вид 2D-карты (поворот/наклон)
    rot=view.rot||0; tilt=Math.max(0,Math.min(TILT_MAX,view.tilt||0));
  } else {
    const off=three.camera.position.clone().sub(three.controls.target);
    const r=off.length()||1;
    const az=Math.atan2(off.x,off.z);
    const polar=Math.acos(Math.max(-1,Math.min(1,off.y/r)));
    tilt=Math.max(0,Math.min(TILT_MAX,polar)); rot=-az;
  }
  const ct=Math.cos(tilt);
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
  for(const pt of points){ const q=P(pt.x,pt.y); ctx.beginPath(); ctx.arc(q[0],q[1],2.4,0,Math.PI*2); ctx.fillStyle='#ffb347'; ctx.fill(); ctx.lineWidth=.8; ctx.strokeStyle='#fff3d0'; ctx.stroke(); }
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

// ---- далёкий космос: звёзды, солнце и две планеты (фон, привязанный к камере) ----
function makeGlowTexture(inner, outer){
  const c=document.createElement('canvas'); c.width=c.height=128;
  const g=c.getContext('2d'); const gr=g.createRadialGradient(64,64,0,64,64,64);
  gr.addColorStop(0,inner); gr.addColorStop(.28,inner); gr.addColorStop(.55,outer); gr.addColorStop(1,'rgba(0,0,0,0)');
  g.fillStyle=gr; g.fillRect(0,0,128,128); return new THREE.CanvasTexture(c);
}
function makeStarLayer(n,size,rMin,rMax,seed){
  const pos=[], col=[];
  const palette=[[255,244,225],[200,232,255],[170,215,255],[255,224,178],[235,240,255]];
  const rnd=()=>{ seed=(seed*1664525+1013904223)>>>0; return seed/4294967296; };
  for(let i=0;i<n;i++){
    const u=rnd()*2-1, th=rnd()*Math.PI*2, s=Math.sqrt(Math.max(0,1-u*u));
    const r=rMin+rnd()*(rMax-rMin);
    pos.push(r*s*Math.cos(th), r*u, r*s*Math.sin(th));
    const c=palette[Math.floor(rnd()*palette.length)], b=.45+rnd()*.55;
    col.push(c[0]/255*b, c[1]/255*b, c[2]/255*b);
  }
  const geo=new THREE.BufferGeometry();
  geo.setAttribute('position', new THREE.Float32BufferAttribute(pos,3));
  geo.setAttribute('color', new THREE.Float32BufferAttribute(col,3));
  const mat=new THREE.PointsMaterial({size,sizeAttenuation:false,vertexColors:true,transparent:true,opacity:.92,depthWrite:false,fog:false,blending:THREE.AdditiveBlending});
  return new THREE.Points(geo,mat);
}
function makeSpaceBackdrop(camera){
  const sky=new THREE.Group();
  const stars1=makeStarLayer(1500,1.35,70,110,20261222);
  const stars2=makeStarLayer(180,2.5,60,100,777);
  sky.add(stars1,stars2);
  // Солнце
  const sunTex=makeGlowTexture('rgba(255,248,220,1)','rgba(255,145,35,.75)');
  const sun=new THREE.Sprite(new THREE.SpriteMaterial({map:sunTex,transparent:true,opacity:.95,depthWrite:false,fog:false,blending:THREE.AdditiveBlending}));
  sun.position.set(4,19,-78); sun.scale.set(12,12,1); sky.add(sun);
  // Планета 1 — голубой газовый гигант с кольцом
  const p1=new THREE.Group();
  const p1body=new THREE.Mesh(new THREE.SphereGeometry(4.0,32,24),new THREE.MeshStandardMaterial({color:'#2f77c8',emissive:'#0f3f7a',emissiveIntensity:.65,roughness:.85,metalness:0,fog:false}));
  const p1ring=new THREE.Mesh(new THREE.RingGeometry(5.3,7.6,48),new THREE.MeshBasicMaterial({color:'#8fd8ff',transparent:true,opacity:.35,side:THREE.DoubleSide,depthWrite:false,fog:false}));
  p1ring.rotation.x=1.12; p1ring.rotation.z=-.35; p1.add(p1body,p1ring);
  p1.position.set(31,17,-90); sky.add(p1);
  // Планета 2 — тёплый меньший шар
  const p2=new THREE.Mesh(new THREE.SphereGeometry(2.5,28,20),new THREE.MeshStandardMaterial({color:'#c36b3f',emissive:'#5a2412',emissiveIntensity:.5,roughness:.95,metalness:0,fog:false}));
  p2.position.set(-28,20,-88); sky.add(p2);
  camera.add(sky);
  return {sky,stars1,stars2,sun,p1,p2};
}
function updateSpaceBackdrop(dt,t){
  if(!three||!three.space) return;
  const s=three.space;
  s.stars1.rotation.z += dt*0.000012;
  s.stars2.rotation.z -= dt*0.000020;
  const pulse=.5+.5*Math.sin(t*1.4);
  s.sun.scale.setScalar(11.5+pulse*1.6);
  s.sun.material.opacity=.82+pulse*.15;
  s.p1.rotation.y += dt*0.00008;
  s.p2.rotation.y += dt*0.00005;
}

// ---- camera / controls ----
// ---- следование камеры за роботом (курс робота = «вперёд» на экране) ----
function robotFollowState(){
  if(!mapData||!mapData.robot||!three) return null;
  const [x,z]=cellToWorld3D(mapData.robot.x,mapData.robot.y);
  const a=(mapData.robot.a||0)*Math.PI/180;
  const hx=Math.cos(a), hz=Math.sin(a)*(MAP_FLIP_Y?1:-1);
  return {x,z,az:Math.atan2(-hx,-hz)};
}
function initFollowState(snap){
  const st=robotFollowState(); if(!st) return false;
  followPos=new THREE.Vector3(st.x,0,st.z); followYaw=st.az; followInit=true;
  if(snap) followYawOffset=0;
  return true;
}
function recalcFollowYawOffset(){
  if(!three) return;
  const off=three.camera.position.clone().sub(three.controls.target);
  const az=Math.atan2(off.x,off.z);
  const base=(followYaw!=null)?followYaw:az;
  followYawOffset=Math.atan2(Math.sin(az-base),Math.cos(az-base));
}
function updateFollowCamera(dt){
  if(!followOn||!three||!mapData||!mapData.robot) return false;
  if(!followPos||!followYaw){ if(!initFollowState(false)) return false; }
  const st=robotFollowState(); if(!st) return false;
  const k=1-Math.exp(-Math.max(1,dt)*0.0045);
  followPos.x+=(st.x-followPos.x)*k; followPos.z+=(st.z-followPos.z)*k;
  let dy=st.az-followYaw; dy=Math.atan2(Math.sin(dy),Math.cos(dy)); followYaw+=dy*k;
  const ctl=three.controls, cam=three.camera;
  const tgt=new THREE.Vector3(followPos.x,.42,followPos.z);
  ctl.target.lerp(tgt,1-Math.exp(-Math.max(1,dt)*0.008));
  const off=cam.position.clone().sub(ctl.target);
  const r=off.length()||1, pol=Math.acos(Math.max(-1,Math.min(1,off.y/r)));
  const az=followYaw+followYawOffset;
  off.set(r*Math.sin(pol)*Math.sin(az), r*Math.cos(pol), r*Math.sin(pol)*Math.cos(az));
  cam.position.copy(ctl.target).add(off);
  cam.lookAt(ctl.target);
  return true;
}
function defaultCam3D(top){
  const d=mapDims3D(); const [w3,h3]=size3D(); const aspect=Math.max(.25,w3/Math.max(1,h3));
  const tanV=Math.tan(42*Math.PI/360);
  let target=new THREE.Vector3(0,.35,0), az=.62;
  if(followOn){ const st=robotFollowState(); if(st){ target.set(st.x,.42,st.z); az=st.az+followYawOffset; } }
  if(top){
    const r=Math.max((d.D*.5)/tanV,(d.W*.5)/(tanV*aspect))*1.12;
    const pol=.02;
    target.y=.25;
    return {target,position:new THREE.Vector3(target.x+r*Math.sin(pol)*Math.sin(az),target.y+r*Math.cos(pol),target.z+r*Math.sin(pol)*Math.cos(az))};
  }
  const r=followOn
    ? Math.max(d.max*0.94,(d.D*.5)/tanV*.93,(d.W*.5)/(tanV*aspect)*.90)
    : Math.max(d.max*1.28,(d.D*.5)/tanV*1.18,(d.W*.5)/(tanV*aspect)*1.15);
  const tilt=(followOn?52:48)*Math.PI/180;
  return {target,position:new THREE.Vector3(target.x+r*Math.sin(tilt)*Math.sin(az),target.y+r*Math.cos(tilt),target.z+r*Math.sin(tilt)*Math.cos(az))};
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
  if(three){ three.controls.autoRotate=followOn?false:on; }
  const b=$('v3d-play');
  if(b){ b.textContent=on?'Пауза':'Пуск'; b.classList.toggle('paused3d',!on); }
}
// ---- прозрачность всей 3D-карты (кроме робота): 0% — непрозрачно, 100% — только пылесос ----
function tagMapMaterials(root){
  if(!root) return;
  root.traverse(o=>{
    if(!o.material) return;
    const mats=Array.isArray(o.material)?o.material:[o.material];
    for(const m of mats){
      if(m.userData.baseOpacity==null) m.userData.baseOpacity=(typeof m.opacity==='number')?m.opacity:1;
    }
  });
}
function applyMapTransparency(){
  if(!three) return;
  const t=Math.max(0,Math.min(1,S3.transparency||0));
  const f=1-t;
  mapLabelAlpha=f;
  for(const root of [three.staticGroup, three.chargerGroup, three.trailLine]){
    if(!root) continue;
    tagMapMaterials(root);
    root.traverse(o=>{
      if(!o.material) return;
      const mats=Array.isArray(o.material)?o.material:[o.material];
      for(const m of mats){
        if(m.userData.baseOpacity==null) m.userData.baseOpacity=(typeof m.opacity==='number')?m.opacity:1;
        m.transparent=true;
        m.opacity=m.userData.baseOpacity*f;
        m.visible=f>0.001;
      }
    });
  }
  for(const lb of labels3d){ if(lb.el) lb.el.style.opacity=(f>0.001)?String(f):'0'; }
}
function apply3DSettings(){
  if(!three) return;
  const hl=$('v3d-height'), ol=$('v3d-opacity'), tl=$('v3d-tilt');
  if(hl) hl.value=S3.height;
  const tPct=Math.round((S3.transparency||0)*100);
  if(ol) ol.value=tPct;
  $('v3d-val-height').textContent=S3.height.toFixed(2)+' м';
  $('v3d-val-opacity').textContent=tPct+'%';
  if(three.wallMesh) three.wallMesh.scale.y=S3.height;
  applyMapTransparency();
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
  renderer.toneMapping=THREE.ACESFilmicToneMapping; renderer.toneMappingExposure=1.3;
  box.insertBefore(renderer.domElement,box.firstChild);
  const scene=new THREE.Scene(); scene.background=new THREE.Color('#03060d'); scene.fog=new THREE.FogExp2('#03060d',0.012);
  const camera=new THREE.PerspectiveCamera(42,w3i/Math.max(1,h3i),0.1,300);
  const ctl=new THREE.OrbitControls(camera,renderer.domElement);
  ctl.enableDamping=true; ctl.dampingFactor=.06; ctl.maxPolarAngle=Math.PI/2-.08;
  ctl.autoRotate=followOn?false:S3.autoRotate; ctl.autoRotateSpeed=.6;
  ctl.enablePan=!followOn;
  ctl.target.set(0,.35,0);
  scene.add(new THREE.AmbientLight('#94a3b8',.78));
  scene.add(new THREE.HemisphereLight('#bae6fd','#1e293b',.62));
  const dir=new THREE.DirectionalLight('#f8fafc',1.32);
  dir.castShadow=true; dir.shadow.mapSize.width=2048; dir.shadow.mapSize.height=2048; dir.shadow.bias=-0.0005;
  scene.add(dir); scene.add(dir.target);
  const staticGroup=new THREE.Group(), dynGroup=new THREE.Group();
  scene.add(staticGroup); scene.add(dynGroup);
  scene.add(camera);
  const space=makeSpaceBackdrop(camera);
  const robotGroup=makeRobot3D(), chargerGroup=makeCharger3D();
  robotGroup.visible=false; chargerGroup.visible=false;
  dynGroup.add(robotGroup); dynGroup.add(chargerGroup);
  three={renderer,scene,camera,controls:ctl,dir,staticGroup,dynGroup,robotGroup,chargerGroup,space,
         robotTarget:new THREE.Vector3(),robotTargetRot:0,projVec:new THREE.Vector3(),raf:null,wired:false};
  followPos=null; followYaw=null; followInit=false;
  ctl.addEventListener('start',()=>{camAnim3d=null; userOrbit=true;});
  ctl.addEventListener('end',()=>{userOrbit=false; if(followOn) recalcFollowYawOffset();});
  ctl.addEventListener('change',syncTiltUI3D);
  bind3DControls();
  return true;
}
function bind3DControls(){
  if(!three||three.wired) return; three.wired=true;
  $('v3d-play').onclick=()=>setAutoRotate3D(!S3.autoRotate);
  $('v3d-reset').onclick=()=>{ if(!three) return; if(followOn){ followYawOffset=0; initFollowState(false); } const c=defaultCam3D(false); animateCam3D(c.position,c.target,520); };
  $('v3d-top').onclick=()=>{ if(!three) return; if(followOn){ followYawOffset=0; initFollowState(false); } const c=defaultCam3D(true); animateCam3D(c.position,c.target,560); };
  $('v3d-center').onclick=()=>{
    if(!three||!mapData) return;
    const t=new THREE.Vector3(0,.35,0);
    if(mapData.robot){ const [x,z]=cellToWorld3D(mapData.robot.x,mapData.robot.y); t.set(x,.42,z); }
    if(followOn){ followYawOffset=0; initFollowState(false); }
    const off=three.camera.position.clone().sub(three.controls.target);
    animateCam3D(t.clone().add(off),t,520);
  };
  const fbtn=$('v3d-follow');
  if(fbtn){
    fbtn.classList.toggle('active',followOn);
    fbtn.onclick=()=>{
      followOn=!followOn; fbtn.classList.toggle('active',followOn);
      if(!three) return;
      three.controls.autoRotate=followOn?false:S3.autoRotate;
      three.controls.enablePan=!followOn;
      if(followOn){
        followYawOffset=0; followPos=null; followYaw=null; initFollowState(true);
        const c=defaultCam3D(false); animateCam3D(c.position,c.target,460);
      }
    };
  }
  $('v3d-height').addEventListener('input',e=>{
    S3.height=parseFloat(e.target.value)||1.35;
    $('v3d-val-height').textContent=S3.height.toFixed(2)+' м';
    if(three.wallMesh) three.wallMesh.scale.y=S3.height;
  });
  $('v3d-opacity').addEventListener('input',e=>{
    const pct=Math.max(0,Math.min(100,parseFloat(e.target.value)||0));
    S3.transparency=pct/100;
    $('v3d-val-opacity').textContent=Math.round(pct)+'%';
    applyMapTransparency();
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
  } else if(followOn && !userOrbit && updateFollowCamera(dt)){
    // камера следует за роботом и его курсом (цель/азимут уже выставлены)
  } else {
    three.controls.update();
  }
  updateDyn3D(dt);
  updateSpaceBackdrop(dt,now*0.001);
  if(three.robotGroup && three.robotGroup.visible){
    const rg=three.robotGroup, tt=now*0.001;
    const pu=.5+.5*Math.sin(tt*3.2);
    if(rg.userData.halo){ rg.userData.halo.material.opacity=.28+.28*pu; rg.userData.halo.scale.setScalar(1+.05*pu); }
    if(rg.userData.halo2){ rg.userData.halo2.material.opacity=.10+.16*(1-pu); rg.userData.halo2.scale.setScalar(1+.10*(1-pu)); }
  }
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
let ws;
function connect(){
  ws=new WebSocket('ws://'+location.host+'/ws');
  ws.onopen=()=>{ log('канал связи установлен'); };
  ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='state')applyState(m);else if(m.type==='map')renderMap(m);};
  ws.onclose=()=>{log('канал связи потерян — переподключение');$('dot').className='dot';$('conn').textContent='переподключение…';setTimeout(connect,1500);};
}
connect();
