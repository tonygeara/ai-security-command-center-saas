"""Devices outside a map's view (served as /edgemarks.js; needs Leaflet first).

edgeMarks(map, items[, key]) puts a chip at the map's edge for every item outside the view, pointing towards it with its name and
distance; clicking the chip moves the map to it. items: [{label, lat, lon, color, zoom}]. Call it again with the new list
whenever the positions change; the chips follow by themselves when the map is moved or zoomed.
"""
JS = r"""
(function(){
  const st=document.createElement('style');
  st.textContent=`.edge-host{position:absolute;inset:0;pointer-events:none;z-index:650;overflow:hidden}
.edge-mark{position:absolute;transform:translate(-50%,-50%);pointer-events:auto;display:flex;align-items:center;gap:5px;max-width:190px;
 padding:3px 8px 3px 5px;background:rgba(3,16,26,.92);border:1px solid #1d6a91;border-radius:12px;color:#e9f8ff;font:bold 10px Arial;
 cursor:pointer;white-space:nowrap;box-shadow:0 1px 6px rgba(0,0,0,.6)}
.edge-mark:hover{border-color:#36cfff;background:rgba(10,40,60,.95)}
.edge-mark i{font-style:normal;display:inline-block;font-size:12px;line-height:12px}
.edge-mark span{overflow:hidden;text-overflow:ellipsis}`;
  document.head.appendChild(st);
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
  const fmt=m=>m>=1000?(m/1000).toFixed(m>=10000?0:1)+' km':Math.round(m)+' m';
  function paint(map){
    const host=map._edgeHost,items=map._edgeItems||[];if(!host)return;host.innerHTML='';
    const size=map.getSize();if(!size.x||!size.y)return;
    const b=map.getBounds(),cx=size.x/2,cy=size.y/2,mx=Math.min(95,cx-4),my=Math.min(16,cy-4),used=[];
    items.forEach(it=>{
      if(it.lat==null||it.lon==null||!isFinite(it.lat)||!isFinite(it.lon)||b.contains([it.lat,it.lon]))return;
      const p=map.latLngToContainerPoint([it.lat,it.lon]),dx=p.x-cx,dy=p.y-cy;
      const k=Math.min((cx-mx)/Math.max(Math.abs(dx),1e-6),(cy-my)/Math.max(Math.abs(dy),1e-6));
      let x=cx+dx*k,y=cy+dy*k;
      for(let n=0;n<8&&used.some(u=>Math.abs(u[0]-x)<120&&Math.abs(u[1]-y)<20);n++)y+=(y>cy?-22:22);  // don't stack chips
      used.push([x,y]);
      const el=document.createElement('button');el.type='button';el.className='edge-mark';
      el.style.left=x+'px';el.style.top=y+'px';el.title='Go to '+(it.label||'');
      el.innerHTML=`<i style="transform:rotate(${Math.atan2(dy,dx)*180/Math.PI}deg);color:${esc(it.color||'#5bd9ff')}">➤</i><span>${esc(it.label)} · ${fmt(map.distance(map.getCenter(),[it.lat,it.lon]))}</span>`;
      L.DomEvent.disableClickPropagation(el);L.DomEvent.disableScrollPropagation(el);
      el.addEventListener('click',()=>map.setView([it.lat,it.lon],Math.max(map.getZoom(),it.zoom||17)));
      host.appendChild(el)})}
  // key: several layers of one map can each give their own list (the page's own devices, the all-devices layer).
  window.edgeMarks=function(map,items,key){
    if(!map._edgeHost){const h=document.createElement('div');h.className='edge-host';map.getContainer().appendChild(h);map._edgeHost=h;
      map._edgeSets={};map.on('move zoom resize',()=>paint(map))}
    map._edgeSets[key||'main']=items||[];
    const seen=new Set();map._edgeItems=[].concat(...Object.values(map._edgeSets)).filter(it=>{const k=it.label+'|'+it.lat+'|'+it.lon;if(seen.has(k))return false;seen.add(k);return true});
    paint(map)};
})();
"""
