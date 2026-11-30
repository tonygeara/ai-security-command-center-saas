"""The Robots tab: every ground robot (Spot, Unitree Go2 / B2, virtual) on one map, with its controls: put it on the map,
stand, sit, stop, send it to a point, draw and walk a patrol route, walk home, its camera picture, and the E-Stop."""
BODY = r"""
<link rel="stylesheet" href="/vendor/leaflet/leaflet.css">
<style>
.rb-grid{display:grid;grid-template-columns:minmax(0,1fr) 420px;gap:14px;align-items:start}
#rbMap{height:calc(100vh - 230px);min-height:520px;border:1px solid #155879;border-radius:5px;background:#020a10}
#rbMap.picking{cursor:crosshair}
.rb-list{max-height:calc(100vh - 230px);min-height:520px;overflow:auto}
.rb-card{border:1px solid #155879;border-radius:5px;background:#05131d;padding:12px;margin-bottom:10px}
.rb-card.sel{border-color:#36cfff;box-shadow:0 0 12px rgba(53,203,255,.18)}
.rb-card h4{margin:0 0 4px;display:flex;justify-content:space-between;gap:8px;align-items:center;font-size:14px;color:#e9f8ff}
.rb-tag{font:bold 9px Arial;letter-spacing:1.2px;padding:2px 6px;border-radius:3px;border:1px solid}
.rb-tag.ok{color:#26ee89;border-color:#1e7d46}.rb-tag.walk{color:#25c7ff;border-color:#155879}.rb-tag.off{color:#ff9ea8;border-color:#7a2a2a}.rb-tag.idle{color:#9edfff;border-color:#155879}
.rb-card .muted{font-size:11.5px}
.rb-btns{display:flex;flex-wrap:wrap;gap:5px;margin-top:8px}.rb-btns button{min-height:28px;padding:4px 9px;font-size:10px}
.rb-pic{width:100%;margin-top:8px;border:1px solid #123d55;border-radius:4px;display:none;background:#020a10}
.rb-lbl{background:rgba(3,16,26,.85);border:1px solid #155879;color:#e9f8ff;font:11px Arial;padding:2px 6px;border-radius:3px;box-shadow:none}
.rb-ed{margin-top:8px;padding:8px;border:1px dashed #36cfff;border-radius:4px;font-size:12px}
@media(max-width:1100px){.rb-grid{grid-template-columns:1fr}#rbMap{height:60vh}.rb-list{max-height:none}}
</style>
<main class="hud-main">
<div class="page-head"><div><div class="page-kicker">Robots</div><h1 class="page-title">Robots</h1>
<div class="page-sub">Ground robots on the map: Boston Dynamics Spot, Unitree Go2 / B2 and virtual robots. Put each robot on the map once (where it stands and which way it faces), then send it to a point, give it a patrol route, or call it home. No-fly zones are no-go zones for robots too.</div></div>
<div class="actions"><span class="state" id="rbState"><i class="dot warn"></i>LOADING</span><button class="hud-btn" onclick="location.href='/setup/add#robots'">＋ Add robot</button></div></div>
<div id="rbMsg" class="hud-msg"></div>
<div class="rb-grid">
<section class="panel"><div class="panel-body"><div id="rbMap"></div>
<div class="muted" style="margin-top:6px;font-size:11px">■ robot (points the way it faces) · dashed: where it is walking · dotted: its patrol route · ○ where it was put on the map (home) · red areas: no-go zones</div></div></section>
<div class="rb-list" id="rbList"><div class="muted">Loading…</div></div>
</div>
</main>
<script src="/vendor/leaflet/leaflet.js"></script><script src="/devicelayer.js"></script><script src="/mapsearch.js"></script><script src="/edgemarks.js"></script>
<script>
const $=id=>document.getElementById(id);
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
const jq=v=>esc(JSON.stringify(String(v??"")));  // a value as a JS string inside an onclick="…" attribute
const map=L.map('rbMap',{maxZoom:21}).setView([20,0],2);if(window.deviceLayer)deviceLayer(map,{skip:['robot']});
L.tileLayer('/tiles/sat/{z}/{x}/{y}',{maxZoom:21,maxNativeZoom:19}).addTo(map);
if(window.addMapSearch)try{addMapSearch(map)}catch(e){}
const zoneL=L.layerGroup().addTo(map),botL=L.layerGroup().addTo(map),edL=L.layerGroup().addTo(map);
let R=[],allowed=true,sel=null,pick=null,edit=null,fitted=false,pics={},dragging=null;
function msg(t,ok){const e=$('rbMsg');e.className='hud-msg '+(ok===true?'ok':ok===false?'bad':'');e.textContent=t||''}
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body||{})});
  const d=await r.json().catch(()=>({}));if(r.status===403&&!d.error)d.error='Only operators and admins can control robots.';return d}
function arrow(h,c){return L.divIcon({className:'',iconSize:[26,26],iconAnchor:[13,13],html:`<svg width="26" height="26" viewBox="-13 -13 26 26" style="transform:rotate(${h||0}deg)"><rect x="-8" y="-8" width="16" height="16" rx="3" fill="${c}" stroke="#02131d" stroke-width="2"/><path d="M0 -12 L5 -5 L-5 -5 Z" fill="#fff"/></svg>`})}
function tag(r){if(!r.connected)return '<span class="rb-tag off">OFFLINE</span>';if(r.job)return `<span class="rb-tag walk">${esc(r.job.toUpperCase())}</span>`;return r.standing?'<span class="rb-tag ok">STANDING</span>':'<span class="rb-tag idle">SITTING</span>'}
function color(r){return !r.connected?'#6d8b9d':r.job?'#25c7ff':r.standing?'#26ee89':'#9edfff'}
function draw(){botL.clearLayers();
  R.forEach(r=>{if(r.home)L.circleMarker([r.home.lat,r.home.lon],{radius:5,color:'#9edfff',weight:1.5,fill:false,interactive:false}).addTo(botL);
    if(r.lat==null)return;
    if(r.route){const pts=r.route.points.map(p=>[p.lat,p.lon]);L.polyline(pts.concat(r.route.loop&&pts.length>1?[pts[0]]:[]),{color:'#25c7ff',weight:2,dashArray:'2 6',opacity:.8,interactive:false}).addTo(botL);
      const t=r.route.points[r.route.index];if(t)L.polyline([[r.lat,r.lon],[t.lat,t.lon]],{color:'#25c7ff',weight:2,dashArray:'8 6',interactive:false}).addTo(botL)}
    const m=L.marker([r.lat,r.lon],{icon:arrow(r.heading,color(r)),draggable:allowed&&r.connected,zIndexOffset:500}).addTo(botL);
    m.bindTooltip(`${esc(r.name)} · ${r.battery!=null?r.battery+'%':'–'}`,{permanent:true,direction:'right',offset:[12,0],className:'rb-lbl'});
    m.on('click',()=>{sel=r.slot;render()}).on('dragstart',()=>{dragging=r.slot}).on('dragend',e=>dropRobot(r,e.target.getLatLng()))})}
// Drag a robot: walk there, or move where the map shows it (virtual: put it there; real: correct a drifted position).
async function dropRobot(r,ll){const lat=+ll.lat.toFixed(7),lon=+ll.lng.toFixed(7);const virt=r.kind==="virtual";
  try{const far=Math.round(map.distance([r.lat,r.lon],ll));
    const how=await uiChoose(virt?`${r.name} (virtual): ${far} m to this spot.`:`${r.name}: ${far} m to this spot.\n\nWalk there (it stands up if sitting; keep the area clear), or correct where the map shows it (the robot does not move; use this when its position has drifted).`,
      ["Walk there",virt?"Move it there now":"It is really here"],{title:virt?"Virtual robot":"Robot"});
    if(how===null)return;
    const d=await post("/api/robots/"+encodeURIComponent(r.slot)+"/command",how===0?{cmd:"goto",lat,lon}:{cmd:"place",lat,lon,heading:r.heading||0});
    msg(d.ok?d.message:(d.error||"Not done."),!!d.ok)}finally{dragging=null;await load()}}
function card(r){const sdkNote=!r.connected&&r.error?`<div class="muted" style="color:#ff9ea8">${esc(r.error)}</div>`:'';
  const busy=!allowed?'disabled title="Not included in this licence"':'';
  return `<div class="rb-card ${sel===r.slot?'sel':''}" id="card-${esc(r.slot)}" onclick="sel=${jq(r.slot)};render()"><h4><span>${esc(r.name)} <span class="muted" style="font-weight:normal">${esc(r.kind_name)}${r.model?' '+esc(r.model):''}</span></span>${tag(r)}</h4>
  <div class="muted">${r.placed?(r.lat!=null?`Battery ${r.battery!=null?r.battery+'%':'–'} · facing ${r.heading}°`:''):'<b style="color:#ffcf7a">Not on the map yet:</b> press Put on map.'}${r.route?` · ${esc(r.route.name)}, stop ${r.route.index+1} of ${r.route.points.length}${r.route.loop?' (repeating)':''}`:''}</div>${sdkNote}
  <div class="rb-btns" onclick="event.stopPropagation()">
   <button class="hud-btn" ${busy} onclick="placeStart('${r.slot}')">📍 Put on map</button>
   <button class="hud-btn" ${busy} onclick="cmd('${r.slot}','stand')">Stand</button><button class="hud-btn" ${busy} onclick="cmd('${r.slot}','sit')">Sit</button>
   <button class="hud-btn" ${busy} onclick="cmd('${r.slot}','stop')">■ Stop</button><button class="hud-btn" ${busy} onclick="cmd('${r.slot}','home')">⌂ Home</button>
   <button class="hud-btn" ${busy} onclick="sendStart('${r.slot}')">➤ Send to…</button><button class="hud-btn" ${busy} onclick="patrolStart('${r.slot}')">✎ Patrol route</button>
   <button class="hud-btn" onclick="togglePic('${r.slot}')">📷 Picture</button><button class="hud-btn" onclick="find('${r.slot}')">⌖ Find</button>
   <button class="hud-btn danger" ${busy} onclick="cut('${r.slot}')" title="Stops the motors at once">⏻ E-Stop</button></div>
  ${edit&&edit.slot===r.slot?`<div class="rb-ed" onclick="event.stopPropagation()">Click the map to add stops (${edit.pts.length} so far).
    <label style="display:flex;gap:6px;align-items:center;margin:6px 0"><input type="checkbox" id="edLoop" ${edit.loop?'checked':''} onchange="edit.loop=this.checked"> Repeat until stopped</label>
    <div class="rb-btns"><button class="hud-btn primary" onclick="walkPatrol()">▶ Walk it</button><button class="hud-btn" onclick="edit.pts.pop();drawEdit();render()">Undo</button><button class="hud-btn" onclick="edit=null;drawEdit();render()">Cancel</button></div></div>`:''}
  <img class="rb-pic" id="pic-${esc(r.slot)}" alt="Camera picture" style="display:${pics[r.slot]?'block':'none'}"></div>`}
function render(){draw();if(window.edgeMarks)edgeMarks(map,R.filter(r=>r.lat!=null).map(r=>({label:'⬣ '+r.name,lat:r.lat,lon:r.lon,color:color(r),zoom:19})));const L2=$('rbList');
  L2.innerHTML=R.length?R.map(card).join(''):'<div class="muted">No robot yet. Add one in Devices → Robots (Spot, Unitree Go2 / B2 or a virtual robot to try it).</div>';
  Object.keys(pics).forEach(s=>{const im=$('pic-'+s);if(im)im.src=pics[s]})}
async function load(){let d;try{d=await fetch('/api/robots',{cache:'no-store'}).then(r=>r.json())}catch(e){$('rbState').innerHTML='<i class="dot bad"></i>PC NOT ANSWERING';return}
  R=d.robots||[];allowed=d.allowed!==false;const on=R.filter(r=>r.connected).length;
  $('rbState').innerHTML=`<i class="dot ${on?'good':'warn'}"></i>${on} OF ${R.length} CONNECTED`;
  if(!fitted){const pts=R.filter(r=>r.lat!=null).map(r=>[r.lat,r.lon]);if(pts.length){fitted=true;map.fitBounds(L.latLngBounds(pts).pad(0.6),{maxZoom:19})}
    else{const f=window.mapFocus&&mapFocus.get&&mapFocus.get();if(f){fitted=true;map.setView([f.lat,f.lon],17)}}}
  const focused=document.activeElement&&['INPUT','SELECT'].includes(document.activeElement.tagName);if(!focused&&!dragging)render()}
fetch('/api/fleet').then(r=>r.json()).then(d=>(d.nofly||[]).forEach(z=>L.polygon(z.points.map(p=>[p.lat,p.lon]),{color:'#ff4d6a',weight:1.5,fillOpacity:.15,interactive:false}).addTo(zoneL))).catch(()=>{});
async function cmd(slot,c,extra){const d=await post('/api/robots/'+encodeURIComponent(slot)+'/command',{cmd:c,...(extra||{})});msg(d.ok?d.message:(d.error||'Not done.'),!!d.ok);load();return d}
async function cut(slot){const r=R.find(x=>x.slot===slot);if(!await uiConfirm(`E-STOP ${r?r.name:''}: its motors stop at once and it may drop where it stands. Use only in an emergency.`,{title:'E-Stop',ok:'Stop the motors',danger:true}))return;cmd(slot,'cut')}
function placeStart(slot){pick={mode:'place',slot,step:1};edit=null;$('rbMap').classList.add('picking');msg('Click where the robot stands now, then click a second point in the direction it faces.')}
function sendStart(slot){pick={mode:'send',slot};edit=null;$('rbMap').classList.add('picking');msg('Click the map where the robot should walk.')}
function patrolStart(slot){pick=null;edit={slot,pts:[],loop:true};$('rbMap').classList.add('picking');msg('Click the map to add the patrol stops, then Walk it.');render()}
function drawEdit(){edL.clearLayers();if(!edit)return;const pts=edit.pts.map(p=>[p.lat,p.lon]);
  pts.forEach((p,i)=>L.marker(p,{icon:L.divIcon({className:'',html:`<div style="background:#25c7ff;color:#02131d;border-radius:50%;width:18px;height:18px;text-align:center;font:bold 11px/18px Arial">${i+1}</div>`,iconSize:[18,18],iconAnchor:[9,9]})}).addTo(edL));
  if(pts.length>1)L.polyline(pts.concat(edit.loop?[pts[0]]:[]),{color:'#25c7ff',weight:2,dashArray:'4 6'}).addTo(edL)}
async function walkPatrol(){if(!edit||!edit.pts.length){msg('Add at least one stop.',false);return}const r=R.find(x=>x.slot===edit.slot);
  if(!r||!r.placed){msg('Put the robot on the map first.',false);return}
  if(!await uiConfirm(`${r.name}: walk ${edit.pts.length} stop${edit.pts.length>1?'s':''}${edit.loop?', repeating until stopped':''}? It stands up if it is sitting. Keep the area clear.`))return;
  const d=await cmd(edit.slot,'patrol',{points:edit.pts,loop:edit.loop,name:'Patrol',end:'stay'});if(d.ok){edit=null;drawEdit();$('rbMap').classList.remove('picking')}}
function find(slot){const r=R.find(x=>x.slot===slot);if(r&&r.lat!=null)map.setView([r.lat,r.lon],Math.max(map.getZoom(),19));else msg('Put the robot on the map first.',false)}
async function togglePic(slot){if(pics[slot]){delete pics[slot];render();return}pics[slot]='/api/robots/'+encodeURIComponent(slot)+'/snapshot?t='+Date.now();render()}
setInterval(()=>{for(const s of Object.keys(pics))pics[s]='/api/robots/'+encodeURIComponent(s)+'/snapshot?t='+Date.now();Object.keys(pics).forEach(s=>{const im=$('pic-'+s);if(im)im.src=pics[s]})},2000);
map.on('click',async e=>{const p={lat:e.latlng.lat,lon:e.latlng.lng};
  if(edit){edit.pts.push(p);drawEdit();render();return}
  if(!pick)return;
  if(pick.mode==='send'){const s=pick.slot;pick=null;$('rbMap').classList.remove('picking');
    const r=R.find(x=>x.slot===s);if(!r||!r.placed){msg('Put the robot on the map first.',false);return}cmd(s,'goto',p);return}
  if(pick.mode==='place'){if(pick.step===1){pick.at=p;pick.step=2;edL.clearLayers();L.circleMarker([p.lat,p.lon],{radius:6,color:'#ffcf7a'}).addTo(edL);msg('Now click a point in the direction the robot faces.');return}
    const a=pick.at,s=pick.slot;pick=null;$('rbMap').classList.remove('picking');edL.clearLayers();
    const y=Math.sin((p.lon-a.lon)*Math.PI/180)*Math.cos(p.lat*Math.PI/180),x=Math.cos(a.lat*Math.PI/180)*Math.sin(p.lat*Math.PI/180)-Math.sin(a.lat*Math.PI/180)*Math.cos(p.lat*Math.PI/180)*Math.cos((p.lon-a.lon)*Math.PI/180);
    const heading=(Math.atan2(y,x)*180/Math.PI+360)%360;cmd(s,'place',{lat:a.lat,lon:a.lon,heading})}});
load();setInterval(load,1500);
</script>
"""
