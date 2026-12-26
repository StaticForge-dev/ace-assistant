/**
 * The HUD's voice connection (M4 voice bar): WebRTC to the local M3 voice server. The offer goes through the
 * main process (window.ace.voice) — this page never holds the session token. Audio levels are real: the mic
 * while Noah talks, Ace's voice while it speaks.
 */
import { useVoice, type VoiceState, type VoiceStore } from "../state/voice";
import { createAudibleProbe, PROBE_MS } from "./audible";

type Patch = Partial<Omit<VoiceStore, "set">>;

/** Server data-channel message → voice store patch (null = nothing to change). */
export function patchFromMessage(message: unknown): Patch | null {
  if (typeof message !== "object" || message === null) return null;
  const m = message as Record<string, unknown>;
  const text = typeof m.text === "string" ? m.text.slice(0, 300) : "";
  switch (m.type) {
    case "state":
      if (m.state === "awake") return { state: "listening" };
      if (m.state === "sleeping") return { state: "sleeping" };
      return null;
    case "transcript":
      return { state: "thinking", heard: text };
    case "say":
    case "answer":
      return text ? { said: text } : null;
    case "private":
      return { privateMode: m.on === true };
    case "mic":
      // the server only ever switches it OFF ("Mikro aus"): "an" by voice cannot be heard while muted
      return m.on === false ? { muted: true } : null;
    default:
      return null;
  }
}

export function parseChannelData(data: unknown): unknown {
  if (typeof data !== "string" || data.length > 100_000) return null;
  try {
    const value: unknown = JSON.parse(data);
    const inner = (value as { data?: unknown; type?: unknown }) ?? null;
    return inner && inner.type === undefined && inner.data !== undefined
      ? inner.data
      : value;
  } catch {
    return null;
  }
}

const SPEAKING_LEVEL = 0.035;
const SPEAKING_HOLD_MS = 700;
const METER_MS = 33;

function rms(
  analyser: AnalyserNode,
  buffer: Float32Array<ArrayBuffer>,
): number {
  analyser.getFloatTimeDomainData(buffer);
  let sum = 0;
  for (const v of buffer) sum += v * v;
  return Math.sqrt(sum / buffer.length);
}

export interface VoiceConnection {
  close(): void;
  /** Frequency data of whoever is audible right now, for the waveform. */
  spectrum(target: Uint8Array<ArrayBuffer>): void;
}

/** Only the NEWEST setup may touch the shared voice state (Codex 43.10): a cancelled older one that finishes
 * late (StrictMode replay, reconnect) closes itself quietly instead of publishing "offline" — which made the
 * subscriber tear down the working connection. */
let generation = 0;

export async function connectVoice(
  audioOut: HTMLAudioElement,
): Promise<VoiceConnection> {
  const mine = ++generation;
  const latest = () => mine === generation;
  const store = useVoice.getState();
  const mic = await navigator.mediaDevices.getUserMedia({
    audio: {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    },
  });
  const applyMute = (muted: boolean) =>
    mic.getAudioTracks().forEach((track) => (track.enabled = !muted));
  let unmuteWatch: () => void = () => {};
  let pc: RTCPeerConnection | null = null;
  let audio: AudioContext | null = null;
  let micAnalyser: AnalyserNode;
  let outAnalyser: AnalyserNode | null = null;
  let dataChannel: RTCDataChannel | null = null;
  const probe = createAudibleProbe((message) => {
    if (dataChannel?.readyState === "open")
      dataChannel.send(JSON.stringify(message));
  });
  let probeTimer: ReturnType<typeof setInterval> | null = null;
  const stopProbe = () => {
    if (probeTimer !== null) clearInterval(probeTimer);
    probeTimer = null;
  };
  try {
    applyMute(useVoice.getState().muted);
    unmuteWatch = useVoice.subscribe((s, before) => {
      if (s.muted !== before.muted) applyMute(s.muted);
    });
    pc = new RTCPeerConnection();
    const peer = pc;
    mic.getTracks().forEach((track) => peer.addTrack(track, mic));
    const channel = peer.createDataChannel("chat");
    dataChannel = channel;
    const probeBuffer = new Float32Array(512);
    channel.onmessage = (event) => {
      const message = parseChannelData(event.data);
      const latency = message as { type?: unknown; id?: unknown } | null;
      if (latency?.type === "latency" && typeof latency.id === "string") {
        probe.started(latency.id.slice(0, 64)); // the server's first audio left — wait until audible here
        if (probeTimer === null) {
          probeTimer = setInterval(() => {
            probe.sample(outAnalyser ? rms(outAnalyser, probeBuffer) : 0);
            if (!probe.waiting && probeTimer !== null) {
              clearInterval(probeTimer);
              probeTimer = null;
            }
          }, PROBE_MS);
        }
      }
      const patch = patchFromMessage(message);
      if (patch) useVoice.getState().set(patch);
    };
    audio = new AudioContext();
    const ctx = audio;
    micAnalyser = ctx.createAnalyser();
    micAnalyser.fftSize = 512;
    ctx.createMediaStreamSource(mic).connect(micAnalyser);
    peer.ontrack = (event) => {
      const stream = event.streams[0] ?? new MediaStream([event.track]);
      audioOut.srcObject = stream;
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 512;
      ctx.createMediaStreamSource(stream).connect(analyser);
      outAnalyser = analyser;
    };
    await peer.setLocalDescription(await peer.createOffer());
    await new Promise<void>((resolve) => {
      if (peer.iceGatheringState === "complete") return resolve();
      peer.addEventListener(
        "icegatheringstatechange",
        () => peer.iceGatheringState === "complete" && resolve(),
      );
      setTimeout(resolve, 3_000);
    });
    const local = peer.localDescription;
    if (!local) throw new Error("Kein WebRTC-Angebot");
    const answer = await window.ace.voice.offer({
      sdp: local.sdp,
      type: "offer",
    });
    await peer.setRemoteDescription(answer);
  } catch (exc) {
    // server not running (retried every few seconds): never leave the mic or a peer connection open
    stopProbe();
    unmuteWatch();
    pc?.close();
    mic.getTracks().forEach((t) => t.stop());
    void audio?.close();
    throw exc;
  }
  const peer = pc;
  const ctx = audio;
  if (latest()) store.set({ state: "sleeping" });

  const buffer = new Float32Array(512);
  let lastVoice = 0;
  let lastPush = 0;
  const loop = () => {
    const now = performance.now();
    const { state, set } = useVoice.getState();
    const out = outAnalyser ? rms(outAnalyser, buffer) : 0;
    probe.heard(out);
    const inLevel = rms(micAnalyser, buffer);
    let next: VoiceState = state;
    if (out > SPEAKING_LEVEL) {
      lastVoice = now;
      if (state !== "offline" && state !== "sleeping") next = "speaking";
    } else if (state === "speaking" && now - lastVoice > SPEAKING_HOLD_MS) {
      next = "listening";
    }
    if (now - lastPush > 33) {
      lastPush = now;
      const raw = Math.min(1, (next === "speaking" ? out : inLevel) * 6);
      const level = Math.round(raw * 100) / 100;
      // nothing changed: no store update (subscribers — the overlay report — stay quiet; the heartbeat covers it)
      if (next !== state) set({ state: next, level });
      else if (level !== useVoice.getState().level) set({ level });
    }
  };
  const timer = setInterval(loop, METER_MS);

  peer.onconnectionstatechange = () => {
    if (
      latest() &&
      ["failed", "disconnected", "closed"].includes(peer.connectionState)
    ) {
      useVoice.getState().set({ state: "offline", level: 0 });
    }
  };

  return {
    close() {
      clearInterval(timer);
      stopProbe();
      unmuteWatch();
      peer.close();
      mic.getTracks().forEach((t) => t.stop());
      void ctx.close();
      if (latest()) useVoice.getState().set({ state: "offline", level: 0 });
    },
    spectrum(target) {
      const { state } = useVoice.getState();
      const analyser =
        state === "speaking" && outAnalyser ? outAnalyser : micAnalyser;
      analyser.getByteFrequencyData(target);
    },
  };
}
