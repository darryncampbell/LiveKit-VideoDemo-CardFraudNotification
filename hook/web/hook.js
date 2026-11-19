// Hook page: answer the "call", the scam agent speaks, and the ring follows its voice.
// Hang up at any time; otherwise the call ends when the agent finishes the script.
// Either way the phone goes back to the "Incoming call" screen, ready for another take.
const { Room, RoomEvent, Track } = LivekitClient;

const $ = (id) => document.getElementById(id);
const phone = $("phone");
let room = null;
let audioCtx = null;
let audioEls = [];
let finished = false;
let callStartedAt = null;

// ------------------------------------------------------------------ status bar clock and call timer

function tick() {
  $("clock").textContent = new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }).replace(/\s?[AP]M/i, "");
  if (callStartedAt && !finished) {
    const secs = Math.floor((Date.now() - callStartedAt) / 1000);
    $("call-state").textContent = `${String(Math.floor(secs / 60)).padStart(2, "0")}:${String(secs % 60).padStart(2, "0")}`;
  }
}
setInterval(tick, 500);
tick();

// ------------------------------------------------------------------ audio-reactive ring

function setLevel(level) {
  document.documentElement.style.setProperty("--level", level.toFixed(3));
}

function followAudio(mediaStreamTrack) {
  // Web Audio analyser on the agent's remote audio track.
  const ctx = (audioCtx = new AudioContext());
  ctx.resume();
  const analyser = ctx.createAnalyser();
  analyser.fftSize = 512;
  analyser.smoothingTimeConstant = 0.6;
  ctx.createMediaStreamSource(new MediaStream([mediaStreamTrack])).connect(analyser);
  const data = new Uint8Array(analyser.fftSize);
  let smoothed = 0;

  const loop = () => {
    if (finished) return;
    analyser.getByteTimeDomainData(data);
    let sum = 0;
    for (const v of data) sum += ((v - 128) / 128) ** 2;
    const level = Math.min(1, Math.sqrt(sum / data.length) * 4.5);
    smoothed = smoothed * 0.7 + level * 0.3;
    const speaking = smoothed > 0.03;
    phone.classList.toggle("idle", !speaking);
    if (speaking) setLevel(smoothed);
    requestAnimationFrame(loop);
  };
  loop();
}

// ------------------------------------------------------------------ call lifecycle

function showInCall() {
  $("answer-group").classList.add("hidden");
  $("hangup-group").classList.remove("hidden");
}

function end() {
  if (finished) return;
  finished = true;
  $("call-state").textContent = "Call ended";
  $("hangup").disabled = true;
  room?.disconnect();
  room = null;
  audioEls.forEach((el) => el.remove());
  audioEls = [];
  audioCtx?.close();
  audioCtx = null;
  setTimeout(resetToStart, 1200);
}

// Back to the "Incoming call" screen.
function resetToStart() {
  finished = false;
  callStartedAt = null;
  setLevel(0);
  phone.classList.add("idle");
  $("call-state").textContent = "Incoming call";
  $("status").textContent = "";
  $("hangup").disabled = false;
  $("hangup-group").classList.add("hidden");
  $("answer-group").classList.remove("hidden");
  $("answer").disabled = false;
}

$("answer").onclick = async () => {
  $("answer").disabled = true;
  $("status").textContent = "Connecting…";
  try {
    const res = await fetch("/api/hook/token");
    if (!res.ok) throw new Error((await res.json()).detail || "token request failed");
    const { url, token } = await res.json();

    room = new Room();
    room.on(RoomEvent.TrackSubscribed, (track) => {
      if (track.kind !== Track.Kind.Audio) return;
      const el = track.attach();
      document.body.appendChild(el);
      audioEls.push(el);
      followAudio(track.mediaStreamTrack);
      $("status").textContent = "";
      callStartedAt = Date.now();
    });
    // The agent leaves when the script ends.
    // Ignore late events from an earlier call's room so they can't end the next take.
    const thisRoom = room;
    const endThisCall = () => room === thisRoom && end();
    room.on(RoomEvent.ParticipantDisconnected, endThisCall);
    room.on(RoomEvent.TrackUnsubscribed, (track) => track.kind === Track.Kind.Audio && setTimeout(endThisCall, 300));

    await room.connect(url, token);
    await room.startAudio(); // we're inside the click handler, so the browser allows playback
    showInCall();
    $("call-state").textContent = "Connecting…";
    $("status").textContent = "";
  } catch (err) {
    console.error(err);
    $("status").textContent = `Couldn't connect: ${err.message}`;
    $("answer").disabled = false;
  }
};

// Hanging up disconnects from the room; the agent's session ends when the viewer leaves.
$("hangup").onclick = () => end();
