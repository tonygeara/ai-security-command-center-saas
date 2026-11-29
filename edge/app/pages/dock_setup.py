"""Devices → Docks: setting up DJI Docks (admins): DJI Cloud API keys, the Pilot 2 link that connects a dock, launching
without asking, registering found docks, renaming / removing docks, and simulated docks. Using the docks (launches, live
video, flights, health, photos) stays on the Drone page."""
BODY = r"""
<main class="hud-main narrow">
<div class="page-head"><div><div class="page-kicker">Devices</div><h1 class="page-title">Set up DJI Docks</h1>
<div class="page-sub">A dock launches its drone with no pilot on site (DJI Dock 2, 3 and 4, through DJI Cloud API). Set it up here once; then use it on the Drone page (DJI Docks): launches, live video, flights, health and photos.</div></div>
<div class="actions"><button class="hud-btn" onclick="(window.top||window).location.href='/drone-control#docks'">🛬 Use the docks</button></div></div>
<style>
.ds-form{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:10px 0}
.ds-form label{display:flex;flex-direction:column;gap:4px;font-size:11px;color:#6d8b9d;letter-spacing:.5px}
.ds-pilot{display:flex;gap:16px;flex-wrap:wrap;align-items:flex-start;margin-top:10px}
.ds-pilot .qr{width:150px;background:#fff;padding:6px;border-radius:4px}.ds-pilot .qr svg{display:block;width:100%;height:auto}
.ds-dock{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;padding:10px 12px;border:1px solid #123d55;border-radius:4px;margin-top:8px}
.ds-dock b{color:#e9f8ff}.ds-dock input{min-width:180px}
@media(max-width:800px){.ds-form{grid-template-columns:1fr}}
</style>
<div id="dsAdmin" class="hud-msg" style="display:none">Only admins set up docks. Ask an admin of this PC.</div>
<div id="dsBody">
<section class="panel"><div class="panel-head"><div class="panel-title">🛬 Docks</div><div class="live" id="dsState">…</div></div><div class="panel-body">
<div id="dsFound"></div><div id="dsDocks"></div>
<div class="muted" style="margin-top:12px"><b>No dock yet?</b> Add a simulated Dock 3 with a Matrice 4TD (or a Dock 4 with a Matrice 5TD, which swaps batteries) to try the steps: it appears under Found in a moment.</div>
<div class="actions" style="margin-top:8px"><button class="hud-btn" id="dsSim" onclick="simulate()">+ Simulated dock</button><button class="hud-btn" id="dsSim4" onclick="simulate('dock4')">+ Simulated Dock 4</button></div>
<div id="dsMsg" class="hud-msg"></div>
</div></section>
<section class="panel"><div class="panel-head"><div class="panel-title">1 · DJI Cloud API keys</div><div class="live" id="dsKeys"></div></div><div class="panel-body">
<div class="muted">Once: developer.dji.com → Apps → Create App, App Type <b>Cloud API</b>. Paste the three values here.</div>
<div class="ds-form"><label>App ID<input id="dkAppId" autocomplete="off"></label>
<label>App Key<input id="dkAppKey" type="password" autocomplete="new-password" placeholder="unchanged"></label>
<label>App License<input id="dkAppLic" type="password" autocomplete="new-password" placeholder="unchanged"></label></div>
<div class="actions"><button class="hud-btn primary" onclick="saveKeys()">Save keys</button></div></div></section>
<section class="panel"><div class="panel-head"><div class="panel-title">2 · Connect the dock</div></div><div class="panel-body">
<div class="muted">On the dock's DJI RC Plus (connected to the dock and to this site's network), open <b>DJI Pilot 2 → Cloud Service → Open Platform</b> and enter this link, or scan the QR code. Pilot 2 then sends this PC's address to the dock, and the dock appears under <b>Found</b> above.</div>
<div class="ds-pilot"><div class="qr" id="dkQr"></div><div style="flex:1;min-width:240px">
<div class="muted">Link: <code id="dkLink">…</code></div><div class="muted" style="margin-top:6px">Dock broker: <code id="dkBroker">…</code></div>
<div class="muted" style="margin-top:6px">Keep this link private: it carries the dock password. Making a new link stops the old one working (docks already connected stay connected).</div>
<div class="actions" style="margin-top:10px"><button class="hud-btn danger" onclick="newLink()">New link</button></div></div></div></div></section>
<section class="panel"><div class="panel-head"><div class="panel-title">3 · Alarm launches</div></div><div class="panel-body">
<div class="muted">When a drone is sent to a camera (automatic dispatch, handoff, Telegram, the dashboard), the nearest ready dock can go. By default the system asks first (Telegram and the Drone page, “Launch / Don't”, expires after 5 min).</div>
<div class="hud-row" style="margin-top:8px"><div><b>Launch docks without asking</b><div class="muted">The drone takes off by itself as soon as an alarm needs it.</div></div><input class="toggle" type="checkbox" id="dkNoAsk" onchange="noAsk(this)"></div>
</div></section>
</div>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
const jq=v=>esc(JSON.stringify(String(v??"")));  // a value as a JS string inside an onclick="…" attribute
function msg(t,ok){const e=$('dsMsg');e.className='hud-msg '+(ok===true?'ok':ok===false?'bad':'');e.textContent=t||''}
async function post(url,body,method){const r=await fetch(url,{method:method||'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body||{})});
  const d=await r.json().catch(()=>({}));if(r.status===403&&!d.error)d.error='Only admins set up docks.';return d}
let full=false;
async function loadDocks(){const d=await fetch('/api/docks',{cache:'no-store'}).then(r=>r.json()).catch(()=>({}));if(!d.ok)return;
  full=d.limit!=null&&d.used>=d.limit;
  $('dsState').textContent=(!d.allowed?'NOT LICENSED':d.broker.connected?'BROKER READY':d.broker.running?'BROKER STARTING':'BROKER OFF')+(d.allowed&&d.limit!=null?` · ${d.used} OF ${d.limit} DOCK${d.limit===1?'':'S'}`:'');
  const typing=document.activeElement&&document.activeElement.id&&document.activeElement.id.startsWith('dsName_');
  if(!typing)$('dsFound').innerHTML=(d.found||[]).length?'<b style="color:#5bd9ff;font-size:11px;letter-spacing:1px">FOUND (NOT REGISTERED YET)</b>'+d.found.map(x=>`<div class="ds-dock"><div><b>${esc(x.model||'Dock')}</b> <span class="muted">${esc(x.sn)}${x.simulated?' · simulated':''}</span></div>
    <span><input id="dsName_${esc(x.sn)}" placeholder="Name, e.g. Roof dock"> <button class="hud-btn primary" onclick="register(${jq(x.sn)})" ${full&&!x.simulated?'disabled title="The licence\'s dock count is used up"':''}>Register</button></span></div>`).join(''):'';
  $('dsDocks').innerHTML=(d.docks||[]).length?'<b style="color:#5bd9ff;font-size:11px;letter-spacing:1px;display:block;margin-top:10px">REGISTERED</b>'+d.docks.map(x=>`<div class="ds-dock"><div><b>${esc(x.name)}</b> <span class="muted">${esc(x.model||'')} · ${esc(x.sn)}${x.simulated?' · simulated':''} · ${x.online?'● online':'○ offline'}${x.over_limit?' · over the licence':''}</span></div>
    <span><button class="hud-btn" onclick="rename(${jq(x.sn)},${jq(x.name)})">Rename</button> <button class="hud-btn danger" onclick="removeDock(${jq(x.sn)},${jq(x.name)})">Remove</button></span></div>`).join('')
    :((d.found||[]).length?'':'<div class="muted">No dock yet: do steps 1 and 2 below, or add a simulated dock to try.</div>');
  $('dsSim').disabled=$('dsSim4').disabled=!d.can_simulate||!d.allowed;$('dkNoAsk').checked=!!d.launch_without_asking}
async function loadSetup(){const r=await fetch('/api/docks/setup',{cache:'no-store'});if(r.status===403){$('dsAdmin').style.display='';$('dsBody').style.display='none';return false}
  const d=await r.json().catch(()=>({}));if(!d.ok)return true;
  $('dkAppId').value=d.app_id||'';$('dsKeys').textContent=d.cloud_ready?'✓ KEYS SAVED':'KEYS MISSING'+(d.app_key_set?'':' · APP KEY')+(d.app_license_set?'':' · APP LICENSE');
  $('dkQr').innerHTML=d.qr||'';$('dkLink').textContent=d.pilot_link;$('dkBroker').textContent=d.broker;
  if(d.pilot_page&&d.pilot_page!=='ok')msg('Pilot 2 setup page: '+d.pilot_page,false);return true}
async function saveKeys(){const b={app_id:$('dkAppId').value.trim()};if($('dkAppKey').value.trim())b.app_key=$('dkAppKey').value.trim();
  if($('dkAppLic').value.trim())b.app_license=$('dkAppLic').value.trim();const d=await post('/api/docks/setup',b);
  msg(d.ok?'Cloud API keys saved.':d.error,d.ok);if(d.ok){$('dkAppKey').value='';$('dkAppLic').value='';loadSetup()}}
async function newLink(){if(!await uiConfirm('Make a new Pilot 2 link? The old link stops working.'))return;await post('/api/docks/setup',{new_link:true});loadSetup()}
async function noAsk(el){if(el.checked&&!await uiConfirm('Launch docks without asking?\n\nWhen an alarm needs a drone, a ready dock\'s drone will take off by itself with nobody confirming. Only for sites with permission for automated flights and a safe area.')){el.checked=false;return}
  const d=await post('/api/docks/setup',{launch_without_asking:el.checked});msg(d.ok?(el.checked?'Docks launch without asking.':'Docks ask before launching.'):d.error,d.ok);if(!d.ok)el.checked=!el.checked}
async function register(sn){const n=$('dsName_'+sn);const d=await post('/api/docks/register',{sn,name:n?n.value:''});if(n)n.blur();msg(d.ok?`Registered as ${d.dock.name}.`:d.error,d.ok);loadDocks()}
async function rename(sn,old){const name=await uiPrompt('New name for this dock:',old);if(!name)return;const d=await post('/api/docks/'+encodeURIComponent(sn),{name});msg(d.ok?'Renamed.':d.error,d.ok);loadDocks()}
async function removeDock(sn,name){if(!await uiConfirm(`Remove ${name}? It stops being part of this system${sn.startsWith('SIMDOCK')?' and the simulated dock is deleted':''}. A real dock can be registered again when it connects.`,{danger:true,ok:'Remove'}))return;
  const d=await post('/api/docks/'+encodeURIComponent(sn),{},'DELETE');msg(d.ok?'Removed.':d.error,d.ok);loadDocks()}
async function simulate(model){const d=await post('/api/docks/simulate',model?{model}:{});
  msg(d.ok?`Simulated dock ${d.sn} added: it shows under Found in a moment. Register it to try the steps.`:d.error,d.ok);setTimeout(loadDocks,1500)}
loadSetup().then(ok=>{if(ok){loadDocks();setInterval(loadDocks,4000)}});
</script>
"""
