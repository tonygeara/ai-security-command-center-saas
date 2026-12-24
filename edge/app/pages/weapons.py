"""Visible weapon detections and review controls."""
BODY = r"""
<style>
.weapon-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:14px}
.weapon-row{display:flex;gap:10px;align-items:center;justify-content:space-between;padding:10px 0;border-bottom:1px solid #234256}
.weapon-event{display:grid;grid-template-columns:100px 1fr;gap:12px;padding:12px;border-bottom:1px solid #234256}
.weapon-photo{width:100%;height:76px;object-fit:contain;background:#07121c;border-radius:4px}
.weapon-title{font-weight:700;color:#ffb370}.weapon-state{font-size:17px;font-weight:700}
.weapon-caption{font-size:12px;color:#99aeb9;line-height:1.5}
</style>
<main class="hud-main">
<div class="page-head"><div><div class="page-kicker">AI video monitoring</div>
<h1 class="page-title">Weapon detection</h1>
<p class="page-sub">Local analysis of fixed security cameras for possible visible weapons.</p></div></div>
<div class="panel"><div class="panel-body">
<div class="weapon-row"><div><div id="wState" class="weapon-state">Loading…</div>
<div id="wModel" class="weapon-caption"></div></div>
<button id="wToggle" class="hud-btn primary" hidden disabled>Loading…</button></div>
<p class="weapon-caption">Experimental model. Every suspected detection needs human verification. Camera-only analysis cannot see through coverings. No automatic emergency or drone response is triggered.</p>
<div id="wMessage" role="status" class="hud-msg"></div></div></div>
<div class="weapon-grid" style="margin-top:16px">
<section class="panel"><div class="panel-head"><b>Camera checks</b></div>
<div class="panel-body">
<div style="display:flex;gap:8px;margin-bottom:12px" role="tablist" aria-label="Camera source">
<button id="wFixedTab" role="tab" aria-selected="true" aria-controls="wCameras" class="hud-btn primary">Configured cameras</button>
<button id="wLaptopTab" role="tab" aria-selected="false" aria-controls="wLaptop" class="hud-btn">Laptop camera</button></div>
<div id="wCameras" role="tabpanel"><span class="muted">Loading cameras…</span></div>
<div id="wLaptop" role="tabpanel" hidden>
<div style="position:relative;background:#07121c;aspect-ratio:16/9">
<video id="wVideo" autoplay muted playsinline style="width:100%;height:100%;object-fit:contain"></video>
<canvas id="wOverlay" style="position:absolute;inset:0;width:100%;height:100%;object-fit:contain;pointer-events:none"></canvas></div>
<div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
<button id="wStart" class="hud-btn primary" disabled>Start camera</button><button id="wStop" class="hud-btn" disabled>Stop</button></div>
<p id="wLaptopStatus" role="status" class="weapon-caption">Start the camera to test the local model. Test frames are processed locally and discarded.</p>
</div></div></section>
<section class="panel"><div class="panel-head"><b>Recent suspected weapons</b></div>
<div class="panel-body" id="wEvents"><span class="muted">Loading history…</span></div></section>
</div></main>
<script>
(function(){
const $=id=>document.getElementById(id);
const toggle=$('wToggle'), msg=$('wMessage');
let enabled=false, busy=false;
let stream=null, cameraRun=0, cameraStarting=false, canTest=false;
const video=$('wVideo'), overlay=$('wOverlay'), capture=document.createElement('canvas');
function stopCamera(){
  cameraRun++; cameraStarting=false;
  if(stream)stream.getTracks().forEach(track=>track.stop());
  stream=null;video.srcObject=null;overlay.getContext('2d').clearRect(0,0,overlay.width,overlay.height);
  $('wStart').disabled=!enabled||!canTest;$('wStop').disabled=true;
  $('wLaptopStatus').textContent='Camera stopped.';
}
function cameraTab(laptop){
  $('wCameras').hidden=laptop;$('wLaptop').hidden=!laptop;
  $('wFixedTab').setAttribute('aria-selected',String(!laptop));$('wLaptopTab').setAttribute('aria-selected',String(laptop));
  $('wFixedTab').classList.toggle('primary',!laptop);$('wLaptopTab').classList.toggle('primary',laptop);
  if(!laptop)stopCamera();
}
$('wFixedTab').onclick=()=>cameraTab(false);$('wLaptopTab').onclick=()=>cameraTab(true);
$('wStop').onclick=stopCamera;
async function scanCamera(run){
  if(run!==cameraRun||!stream)return;
  try{
    if(video.videoWidth&&video.videoHeight){
      const scale=Math.min(1,960/video.videoWidth,720/video.videoHeight);
      capture.width=Math.round(video.videoWidth*scale);capture.height=Math.round(video.videoHeight*scale);
      capture.getContext('2d').drawImage(video,0,0,capture.width,capture.height);
      const frame=await new Promise(resolve=>capture.toBlob(resolve,'image/jpeg',0.8));
      if(run!==cameraRun)return;
      const response=await fetch('/api/weapons/laptop-test',{method:'POST',headers:{'Content-Type':'image/jpeg'},body:frame});
      const result=await response.json();if(run!==cameraRun)return;
      if(!response.ok||!result.ok)throw Error(result.error||'Camera test failed.');
      overlay.width=capture.width;overlay.height=capture.height;const ctx=overlay.getContext('2d');
      ctx.strokeStyle='#ff9a4d';ctx.fillStyle='#ffb370';ctx.lineWidth=3;ctx.font='16px sans-serif';
      for(const detection of result.detections){const [x,y,w,h]=detection.box;ctx.strokeRect(x,y,w,h);ctx.fillText('Possible weapon '+Math.round(detection.score*100)+'%',x,Math.max(16,y-5));}
      $('wLaptopStatus').textContent=result.detections.length?'Possible weapon detected — human review required.':'Frame checked — no suspected weapon.';
    }
  }catch(error){if(run===cameraRun){stopCamera();$('wLaptopStatus').textContent=error.message;}return;}
  if(run===cameraRun)setTimeout(()=>scanCamera(run),700);
}
$('wStart').onclick=async()=>{
  if(!enabled||!canTest||cameraStarting||stream)return;
  if(!navigator.mediaDevices?.getUserMedia){$('wLaptopStatus').textContent='Camera access requires localhost or HTTPS in a supported browser.';return;}
  const run=++cameraRun;cameraStarting=true;$('wStart').disabled=true;$('wStop').disabled=false;
  $('wLaptopStatus').textContent='Waiting for camera permission…';
  try{
    const opened=await navigator.mediaDevices.getUserMedia({video:{width:{ideal:960},height:{ideal:720}},audio:false});
    if(run!==cameraRun){opened.getTracks().forEach(track=>track.stop());return;}
    stream=opened;cameraStarting=false;video.srcObject=stream;await video.play();
    if(run!==cameraRun)return;
    stream.getVideoTracks().forEach(track=>track.addEventListener('ended',stopCamera,{once:true}));
    $('wLaptopStatus').textContent='Analyzing camera frames…';scanCamera(run);
  }catch(error){if(run===cameraRun){stopCamera();$('wLaptopStatus').textContent='Camera unavailable: '+error.message;}}
};
window.addEventListener('pagehide',stopCamera);
function element(tag,text,cls){
  const node=document.createElement(tag); if(text!==undefined)node.textContent=text;
  if(cls)node.className=cls;return node;
}
function message(text,ok){msg.textContent=text;msg.className='hud-msg '+(ok?'':'bad')}
function draw(d){
  enabled=d.enabled;
  canTest=d.can_review;
  if((!enabled||!canTest)&&(stream||cameraStarting))stopCamera();
  $('wStart').disabled=!enabled||!canTest||cameraStarting||!!stream;
  $('wState').textContent=enabled?'Detection enabled':'Detection disabled';
  $('wState').style.color=enabled?'#7de8ab':'#aab9c5';
  const m=d.model;
  $('wModel').textContent=!m.available?'Model unavailable':m.error?'Model error: '+m.error:
     m.loaded?'YOLOX-Nano · model ready':'YOLOX-Nano · waiting for camera';
  toggle.hidden=!d.can_manage;toggle.disabled=busy;
  toggle.textContent=enabled?'Disable detection':'Enable detection';
  const cameras=$('wCameras');cameras.replaceChildren();
  for(const [name,c] of Object.entries(d.cameras||{})){
    const row=element('div',undefined,'weapon-row'), left=element('div');
    left.append(element('b',name),element('div',new Date(c.at*1000).toLocaleTimeString(),'weapon-caption'));
    row.append(left,element('span',c.error|| (c.detections.length?'Possible weapon – review':'Checked'),'weapon-caption'));
    cameras.append(row);
  }
  if(!cameras.children.length)cameras.append(element('p',enabled?'Waiting for configured camera checks.':'Detection is disabled.','muted'));
  const events=$('wEvents');events.replaceChildren();
  for(const e of d.events){
    const row=element('div',undefined,'weapon-event');
    if(e.photo){
      const a=element('a');a.href=e.photo;a.target='_blank';a.rel='noopener';
      const img=element('img');img.src=e.photo;img.alt='Annotated camera evidence';img.loading='lazy';img.className='weapon-photo';
      a.append(img);row.append(a);
    }else row.append(element('span','No image','muted'));
    const right=element('div');
    right.append(element('div','Possible visible weapon','weapon-title'),
      element('div',e.Camera+' · '+e.Date+' '+e.Time+' · '+e.Identifier+' confidence','weapon-caption'),
      element('div',e.review_status==='reviewed'?'Reviewed':'Human review required','weapon-caption'));
    if(e.incident && e.review_status!=='reviewed' && d.can_review){
      const review=element('button','Mark reviewed','hud-btn');
      review.onclick=async()=>{
        review.disabled=true;
        try{
          const result=await fetch('/api/incidents/'+e.incident,{method:'POST',
            headers:{'content-type':'application/json'},body:JSON.stringify({status:'reviewed',note:'Weapon detection reviewed'})});
          const answer=await result.json();
          if(!result.ok||!answer.ok)throw Error(answer.error||'Unable to review');
          await refresh();
        }catch(error){message(error.message,false);review.disabled=false}
      };
      right.append(review);
    }
    row.append(right);events.append(row);
  }
  if(!events.children.length)events.append(element('p','No suspected weapons recorded.','muted'));
}
async function refresh(){
  try{
    const r=await fetch('/api/weapons');const d=await r.json();
    if(!r.ok||!d.ok)throw Error(d.error||'Unable to load detector');
    if(!busy)draw(d);
  }catch(error){message(error.message,false)}
}
toggle.onclick=async()=>{
  busy=true;toggle.disabled=true;
  try{
    const r=await fetch('/api/weapons/settings',{method:'POST',headers:{'content-type':'application/json'},
      body:JSON.stringify({enabled:!enabled})});const d=await r.json();
    if(!r.ok||!d.ok)throw Error(d.error||'Unable to change detector');
    message('Setting saved.',true);
  }catch(error){message(error.message,false)}
  finally{busy=false;await refresh();toggle.disabled=false}
};
refresh();setInterval(refresh,4000);
})();
</script>
"""
