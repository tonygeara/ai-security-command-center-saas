"""Every device on any map (served as /devicelayer.js; needs Leaflet first).

deviceLayer(map, {skip, except, edges}) draws this PC's drones, DJI Docks, robots and cameras (the ones with a map
position) on `map` from /api/fleet every 4 s, each with its name; click one to open its page. Devices out of view show
as chips at the map's edge (edgemarks.js, loaded when missing). Offline devices are drawn grey.
  skip:   kinds the page already draws itself: "drone", "dock", "robot", "camera"
  except: a drone slot not to draw (the Drone page's own drone)
  skipVirtual: true = no virtual drones (the Virtual drones page draws them)
  edges:  false = no edge chips
Returns {layer, reload}.
"""
JS = r"""
(function(){
  const COL={patrol:'#25c7ff',response:'#ff9f43',watching:'#c18bff',backup:'#ffcf7a',standby:'#ffcf7a',flying:'#e9f8ff',ready:'#26ee89',offline:'#6d8b9d'};
  const GREY='#6d8b9d';
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
  const st=document.createElement('style');
  st.textContent='.leaflet-tooltip.dvl-lbl{background:rgba(3,16,26,.88);border:1px solid #1d6a91;color:#e9f8ff;font:bold 10px Arial;padding:1px 5px;border-radius:3px;box-shadow:none}.leaflet-tooltip.dvl-lbl::before{display:none}';
  document.head.appendChild(st);
  function needEdges(){return window.edgeMarks?Promise.resolve():new Promise(ok=>{const js=document.createElement('script');js.src='/edgemarks.js';js.onload=ok;js.onerror=ok;document.head.appendChild(js)})}
  function icon(it){
    if(it.kind==='drone')return L.divIcon({className:'',iconSize:[24,24],iconAnchor:[12,12],html:`<div style="transform:rotate(${it.heading||0}deg);color:${it.color};font-size:20px;line-height:24px;text-align:center;text-shadow:0 0 5px #000,0 0 2px #000">▲</div>`});
    if(it.kind==='robot')return L.divIcon({className:'',iconSize:[20,20],iconAnchor:[10,10],html:`<svg width="20" height="20" viewBox="-10 -10 20 20" style="transform:rotate(${it.heading||0}deg)"><rect x="-6" y="-6" width="12" height="12" rx="3" fill="${it.color}" stroke="#02131d" stroke-width="2"/><path d="M0 -9 L4 -4 L-4 -4 Z" fill="#fff"/></svg>`});
    const g=it.kind==='dock'?'⌂':'▣';
    return L.divIcon({className:'',iconSize:[20,20],iconAnchor:[10,10],html:`<div style="width:16px;height:16px;border-radius:4px;background:#031a0e;border:2px solid ${it.color};color:${it.color};font:bold 10px/13px Arial;text-align:center">${g}</div>`})}
  window.deviceLayer=function(map,o){
    o=o||{};const skip=new Set(o.skip||[]);const layer=L.layerGroup().addTo(map);
    async function load(){let d;try{d=await fetch('/api/fleet',{cache:'no-store'}).then(r=>r.json())}catch(e){return}
      if(!d||!d.ok)return;const items=[];
      if(!skip.has('drone'))(d.drones||[]).forEach(x=>{if(x.lat==null||x.slot===o.except||(o.skipVirtual&&x.virtual))return;
        items.push({kind:'drone',label:'✈ '+x.label,lat:x.lat,lon:x.lon,heading:x.heading,color:COL[x.job]||'#e9f8ff',open:'/drone-control?drone='+encodeURIComponent(x.slot)})});
      if(!skip.has('dock'))(d.docks||[]).forEach(k=>{if(k.lat==null)return;
        items.push({kind:'dock',label:'⌂ '+k.name,lat:k.lat,lon:k.lon,color:k.online?'#26ee89':GREY,open:'/drone-control#docks'})});
      if(!skip.has('robot'))(d.robots||[]).forEach(r=>{if(r.lat==null)return;
        items.push({kind:'robot',label:'⬣ '+r.name,lat:r.lat,lon:r.lon,heading:r.heading,color:!r.connected?GREY:r.job?'#25c7ff':'#26ee89',zoom:19,open:'/robots'})});
      if(!skip.has('camera'))(d.cameras||[]).forEach(c=>{if(c.lat==null)return;
        items.push({kind:'camera',label:'▣ '+c.name,lat:c.lat,lon:c.lon,color:c.online?'#9edfff':GREY,open:'/'})});
      layer.clearLayers();
      items.forEach(it=>L.marker([it.lat,it.lon],{icon:icon(it),zIndexOffset:-100,title:it.label})
        .bindTooltip(esc(it.label),{permanent:it.kind!=='camera',direction:'right',offset:[10,0],className:'dvl-lbl'})
        .on('click',()=>{(window.top||window).location.href=it.open}).addTo(layer));
      if(o.edges!==false){await needEdges();if(window.edgeMarks)edgeMarks(map,items.map(it=>({label:it.label,lat:it.lat,lon:it.lon,color:it.color,zoom:it.zoom})),'devices')}}
    // Paused while the browser tab is hidden; refreshed as soon as it is shown again.
    load();const t=setInterval(()=>{if(!document.hidden)load()},o.every||4000);
    document.addEventListener('visibilitychange',()=>{if(!document.hidden)load()});
    return {layer,reload:load,stop:()=>clearInterval(t)}};
})();
"""
