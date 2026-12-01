import './landing.css';
import Image from 'next/image';
import DemoForm from './DemoForm';
const features = [
 ['01','Drone fleet operations','See paired aircraft, connection state, battery and mission status in your local command center. Fleet capacity depends on your configuration.'],
 ['02','Scheduled patrols','Save a route, choose the days and time, and request operator confirmation through Telegram. Connected equipment and preflight checks are required.'],
 ['03','Live video & telemetry','Bring supported drone video, GPS, altitude and battery information into one operating view through the local Drone Link bridge.'],
 ['04','Assisted route flight','Execute saved routes on compatible aircraft through the flight-control bridge. A pilot must remain ready to take over.'],
 ['05','AI security intelligence','Review camera detections and events alongside drone operations. Person, vehicle, face and plate features depend on enabled local services.'],
 ['06','Local processing. Cloud access.','Run video processing on your Windows Edge Agent. Use the cloud portal for your organization, device pairing and account management.']
];
export default function Home(){return <main className="flightLanding" id="top">
<a className="skipLink" href="#content">Skip to content</a>
<header className="flightHeader"><a className="flightBrand" href="/" aria-label="AI Security Command Center home"><span className="brandMark" aria-hidden="true">⌘</span><span>AI SECURITY<small>COMMAND CENTER</small></span></a><nav aria-label="Main navigation"><a href="#operations">Operations</a><a href="#robot-fleet-management">Robot fleets</a><a href="#demo">See it in action</a><a href="#workflow">How it works</a><a href="#readiness">Compatibility</a><a className="flightButton compact" href="#request-demo">Request a demo ↗</a></nav></header>
<section className="flightHero" id="content"><div><p className="flightEyebrow">● DRONE OPERATIONS + AI SECURITY</p><h1>Your site.<br/>Your fleet.<br/><em>One command center.</em></h1><p className="flightLead">Bring drone patrols, live video, telemetry and AI security into one local operating picture. Plan with purpose. Stay in control.</p><div className="flightActions"><a className="flightButton" href="#request-demo">Request a demo ↗</a><a className="flightTextLink" href="#operations">Explore operations ↓</a></div><p className="heroFoot">WINDOWS EDGE AGENT / COMPATIBLE DRONE LINK / PILOT OVERSIGHT</p></div><figure className="operationsPreview dashboardHero"><div className="previewTop"><span>COMMAND CENTER DASHBOARD</span><b>ILLUSTRATIVE PREVIEW</b></div><a href="#demo" aria-label="Watch the Command center dashboard video"><Image src="/images/command-centre-dashboard-hero.jpg" alt="Command center dashboard from the video, showing drone video, site activity and AI identification panels" width={1280} height={720} priority sizes="(max-width: 800px) 90vw, 50vw"/></a><figcaption>Main dashboard from the Command center video. Illustrative concept.</figcaption></figure></section>
<div className="flightStrip" aria-label="Platform capabilities"><span>FLEET VISIBILITY</span><span>SAVED ROUTES</span><span>SCHEDULED PATROLS</span><span>LIVE TELEMETRY</span><span>LOCAL AI</span></div>
<section className="flightSection" id="operations"><div className="sectionIntro"><div><p className="flightEyebrow">01 / THE OPERATING PICTURE</p><h2>From the perimeter<br/>to the bigger picture.</h2></div><p>Connect the tools that help your team see, plan and respond. Drone operations live in the Windows dashboard; your cloud portal keeps account and device setup together.</p></div><div className="capabilityGrid">{features.map(([n,title,description])=><article key={n}><span className="capabilityNumber">{n}<span aria-hidden="true">↗</span></span><h3>{title}</h3><p>{description}</p></article>)}</div></section>
<section className="flightSection dockIntegration" id="drone-detection" aria-labelledby="drone-detection-title">
  <div className="dockIntegrationIntro">
    <h2 id="drone-detection-title">Detect drones near your site</h2>
    <p className="flightLead">Monitor for unfamiliar drones using configured detectors and camera-based AI. Map detector coverage, distinguish your registered fleet from unknown drones, and review detections in the command center.</p>
    <p className="flightLead">When the system detects an unknown drone in a monitored area, it can alert operators in the dashboard and through Telegram.</p>
  </div>
  <div className="droneDetectionVideos">
    <figure className="dockIntegrationVideo">
      <video controls playsInline preload="none" poster="/videos/drone-detection.jpg" aria-label="Illustrative drone detection demo">
        <source src="/videos/drone-detection.mp4" type="video/mp4"/>
        Your browser does not support embedded video. <a href="/videos/drone-detection.mp4">Download the drone detection video</a>
      </video>
      <figcaption className="droneDetectionCaption">Illustrative drone detection demo</figcaption>
    </figure>
    <figure className="dockIntegrationVideo">
      <video controls playsInline preload="none" poster="/videos/drone-detection-second-demo.jpg" aria-label="Illustrative drone detection demo 2">
        <source src="/videos/drone-detection-second-demo.mp4" type="video/mp4"/>
        Your browser does not support embedded video. <a href="/videos/drone-detection-second-demo.mp4">Download the second drone detection demo</a>
      </video>
      <figcaption className="droneDetectionCaption">Illustrative drone detection demo 2</figcaption>
    </figure>
  </div>
</section>
<section className="flightSection dockIntegration" id="robot-fleet-management" aria-labelledby="robot-fleet-management-title">
  <div className="dockIntegrationIntro">
    <p className="flightEyebrow">HUMANOID &amp; ROBOT DOG OPERATIONS</p>
    <h2 id="robot-fleet-management-title">Human &amp; Robot Fleet Management</h2>
    <p className="flightLead">Explore the concept of managing humanoid robots and quadruped robot fleets alongside security cameras and drones from one command center. Bring compatible robot status, video feeds, patrol planning and operator alerts into a unified view.</p>
    <p className="flightLead">Real-world robot integration, remote control and autonomous patrols depend on each manufacturer's API, approved hardware, site setup and human supervision.</p>
  </div>
  <figure className="dockIntegrationVideo">
    <video controls playsInline preload="metadata" aria-label="Illustrative human and robot fleet management video">
      <source src="https://media.base44.com/videos/public/6ae7dae3ab737cda4606646f/c39696c881e002860da711840b079322_gemini_generated_video_1b964b82.mp4" type="video/mp4"/>
      Your browser does not support embedded video. <a href="https://media.base44.com/videos/public/6ae7dae3ab737cda4606646f/c39696c881e002860da711840b079322_gemini_generated_video_1b964b82.mp4">Watch the robot fleet management video</a>
    </video>
    <figcaption className="droneDetectionCaption">Illustrative concept video — humanoid and quadruped robot fleet management</figcaption>
  </figure>
</section>
<section className="flightSection dockIntegration" id="dji-dock-4" aria-labelledby="dock-integration-title">
  <div className="dockIntegrationIntro">
    <h2 id="dock-integration-title">AI Security Command Center + DJI Dock 4</h2>
    <p className="dockIntegrationTagline">Smarter Drone Operations. One Central Command Center.</p>
    <p className="flightLead">Discover our vision for connecting DJI Dock 4 with the AI Security Command Center, bringing automated drone operations, live video monitoring, AI-powered detection, and centralized security management into one platform.</p>
    <a className="flightButton" href="#dji-dock-4-video">Explore the DJI Dock 4 Integration</a>
  </div>
  <figure id="dji-dock-4-video" className="dockIntegrationVideo">
    <video controls playsInline preload="metadata" aria-label="AI Security Command Center and DJI Dock 4 integration vision">
      <source src="/videos/dji-dock-4-integration.mp4" type="video/mp4"/>
      Your browser does not support embedded video. <a href="/videos/dji-dock-4-integration.mp4">Download the DJI Dock 4 integration video</a>
    </video>
  </figure>
</section>
<section className="flightSection videoSection" id="demo"><p className="flightEyebrow">SEE IT IN ACTION</p><h2>Security in motion.</h2><p className="flightLead">Explore object detection, alerts and the vision for drone patrol operations.</p><div className="productVideos"><figure><video controls playsInline preload="none" poster="/videos/object-detection-alerts.jpg" aria-label="Object detection and alerts"><source src="/videos/object-detection-alerts.mp4" type="video/mp4"/>Your browser does not support embedded video. <a href="/videos/object-detection-alerts.mp4">Download Object detection and alerts</a></video><figcaption><h3>Object detection and alerts</h3></figcaption></figure><figure><video controls playsInline preload="none" poster="/videos/autopilot-ce0e42dd.jpg" aria-label="Autopilot drones and patrol"><source src="/videos/autopilot-ce0e42dd.mp4" type="video/mp4"/>Your browser does not support embedded video. <a href="/videos/autopilot-ce0e42dd.mp4">Download Autopilot drones and patrol</a></video><figcaption><h3>Autopilot drones and patrol</h3></figcaption></figure><figure className="dashboardVideo"><video controls playsInline preload="none" poster="/videos/command-centre-a054e170.jpg" aria-label="Command center dashboard"><source src="/videos/command-centre-a054e170.mp4" type="video/mp4"/>Your browser does not support embedded video. <a href="/videos/command-centre-a054e170.mp4">Download Command center dashboard</a></video><figcaption><h3>Command center dashboard</h3><p>Drone video, site activity and AI security alerts in an illustrative command center view.</p></figcaption></figure>
<figure className="dashboardVideo" id="drone-alarm-verification">
  <video controls playsInline preload="none" poster="/videos/drone-alarm-verification.jpg" aria-label="Drone alarm verification demo">
    <source src="/videos/drone-alarm-verification.mp4" type="video/mp4"/>
    Your browser does not support embedded video. <a href="/videos/drone-alarm-verification.mp4">Download the drone alarm verification demo</a>
  </video>
  <figcaption>
    <h3>Drone alarm verification</h3>
    <p>When an alarm fires, the drone checks the site first. If it confirms an intrusion, the system sends a verified intrusion alert with live drone video, snapshots, and an evidence pack in the alarm monitoring centre’s standard format.</p>
  </figcaption>
</figure>
<figure className="dashboardVideo" id="incident-replay">
  <video controls playsInline preload="none" poster="/videos/incident-replay.jpg" aria-label="4D incident replay demo">
    <source src="/videos/incident-replay.mp4" type="video/mp4"/>
    Your browser does not support embedded video. <a href="/videos/incident-replay.mp4">Download the 4D incident replay demo</a>
  </video>
  <figcaption>
    <h3>4D incident replay</h3>
    <p>Replay an incident in the 3D site model. Follow the intruder’s path across cameras, see the drone’s flight and each detection as it happened, and scrub the timeline like a video.</p>
  </figcaption>
</figure>
<figure className="dashboardVideo" id="adaptive-drone-patrols">
  <video controls playsInline preload="none" poster="/videos/adaptive-drone-patrols.jpg" aria-label="Adaptive drone patrols demo">
    <source src="/videos/adaptive-drone-patrols.mp4" type="video/mp4"/>
    Your browser does not support embedded video. <a href="/videos/adaptive-drone-patrols.mp4">Download the adaptive drone patrols demo</a>
  </video>
  <figcaption>
    <h3>Adaptive drone patrols</h3>
    <p>The system builds patrol routes that fly over blind spots on the coverage map and prioritizes places and times where incidents have occurred. It updates the routes every week.</p>
  </figcaption>
</figure>
</div><p className="videoContext">Illustrative product videos. Drone route automation requires compatible hardware, a configured local flight-control bridge and pilot oversight. These clips do not verify autonomous flight capability. <a href="#readiness">Check compatibility and operating requirements →</a></p></section>
<section className="workflowBand" id="workflow"><div className="flightSection"><p className="flightEyebrow">02 / CONNECT. PLAN. MONITOR.</p><h2>A clear path from setup to patrol.</h2><ol className="workflowSteps">{[['Connect your site','We set up your account; install the Windows Edge Agent and pair it from your customer portal.'],['Prepare your fleet','Pair compatible drones through Drone Link. Check video, fresh telemetry and aircraft readiness locally.'],['Plan the patrol','Save waypoints and choose a schedule. Use confirmation-first patrols and validate the route in simulation.'],['Keep a pilot in control','Monitor the mission and AI events in the local dashboard. Keep the controller connected and a pilot ready to intervene.']].map(([title,body],i)=><li key={title}><span>0{i+1}</span><h3>{title}</h3><p>{body}</p></li>)}</ol></div></section>
<section className="flightSection readiness" id="readiness"><div><p className="flightEyebrow">03 / BUILT AROUND YOUR SETUP</p><h2>Automation with<br/><em>clear boundaries.</em></h2><p className="flightLead">Route automation is implemented in the local app. Real-world readiness depends on the aircraft, bridge, site configuration and operator validation.</p><a className="flightTextLink" href="#request-demo">Request a demo for your site ↗</a></div><div className="readinessList"><details open><summary>Does it support autopilot?</summary><p>The local app includes assisted route execution and an opt-in auto-start schedule mode through a compatible flight-control bridge. This website does not fly drones. Unattended operation, obstacle avoidance and universal aircraft compatibility are not verified.</p></details><details><summary>What equipment do I need?</summary><p>A Windows computer running the Edge Agent and local services, a supported aircraft and controller, and the configured Drone Link Android bridge on the same network. The repository documents a DJI Mini 3 Pro / RC-N1 setup; confirm your exact hardware and installed release before use.</p></details><details><summary>How do scheduled patrols work?</summary><p>A schedule runs a saved route on selected days using the Windows computer’s local time. Confirmation-first mode sends a Telegram Start/Skip request. Auto-start is opt-in. The computer, drone, controller and bridge must be running, connected and pass configured preflight checks.</p></details><details><summary>Where do video and flight control run?</summary><p>Video processing and drone control run on the local Windows system. The cloud portal handles organizations, pairing, device status and account access. Live video and flight controls are not hosted in this public website.</p></details><details><summary>What should be validated before flight?</summary><p>Test the installed release in simulation, verify hardware compatibility, link-loss behavior, battery and GPS checks, and confirm the site’s flight requirements. A qualified pilot must remain able to take over. Software checks do not establish permission to fly.</p></details></div></section>
<section className="flightCta" id="request-demo"><p className="flightEyebrow">YOUR NEXT OPERATION STARTS HERE</p><h2>Request a demo.</h2><p>Tell us about your site and we&apos;ll show you the command center working with your cameras and drones.</p><DemoForm/></section>
<footer className="flightFooter"><a className="flightBrand" href="#top"><span>AI SECURITY<small>COMMAND CENTER</small></span></a><p>Drone operations. Local intelligence. Human oversight.</p><nav aria-label="Footer navigation"><a href="#readiness">Compatibility</a><a href="#request-demo">Request a demo</a></nav><small>© {new Date().getFullYear()} AI Security Command Center</small></footer></main>}
