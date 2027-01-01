"use client";

// Per-campaign "Test agent" — talk to the SAME agent a real phone call runs.
//
// This opens ONE WebSocket to the backend's /ws/campaign-test/{campaignId}
// endpoint, which builds the session through the identical
// telephony_session_config -> voice_orchestrator path a live call uses (so the
// tenant's AI Options: pipeline_mode / LLM / STT / TTS / persona are honored,
// and change live). The only per-call choice is first-speaker, asked here
// exactly like the Start flow.
//
// The mic-capture / jitter-buffered playback / barge-in logic mirrors the
// proven Ask-AI client (voice-agent-popup.tsx). The one addition: the mic
// AudioContext is created at the backend-advertised `input_sample_rate` (16 kHz
// cascaded, 8 kHz realtime) so caller audio is never speed-shifted.

import { useCallback, useEffect, useRef, useState } from "react";
import { Play, Loader2, Mic, PhoneOff } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Modal } from "@/components/ui/modal";
import { apiBaseUrl } from "@/lib/env";
import { useAuth } from "@/lib/auth-context";
import { useAccessToken } from "@/lib/auth-hooks";
import { sharedHttpClient } from "@/lib/api";
import { adoptSiblingTabRotation } from "@/lib/http-client";
import {
    buildCampaignTestWsUrl,
    describeReplyTime,
    describeTestSession,
    parseTurnLatency,
    type TurnLatency,
} from "@/components/campaigns/test-agent-session";

function resolveBackendWsBaseUrl(): string {
    try {
        const u = new URL(apiBaseUrl());
        u.protocol = u.protocol === "https:" ? "wss:" : "ws:";
        u.search = "";
        u.hash = "";
        return u.toString().replace(/\/+$/, "");
    } catch {
        if (typeof window !== "undefined") {
            const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
            return `${wsProto}//${window.location.hostname}:8000/api/v1`;
        }
        return "ws://127.0.0.1:8000/api/v1";
    }
}

const MIC_WORKLET_PATH = "/worklets/pcm16-capture-processor.js";

type Phase = "idle" | "connecting" | "listening" | "processing" | "speaking";

export function TestAgentButton({
    campaignId,
    disabled,
    agentName,
}: {
    campaignId: string;
    disabled?: boolean;
    /** First configured agent name, for the "who opens" description. */
    agentName?: string;
}) {
    const { status: authStatus } = useAuth();
    const accessToken = useAccessToken();
    const isAuthed = authStatus === "authenticated";

    const [modalOpen, setModalOpen] = useState(false);
    const [firstSpeaker, setFirstSpeaker] = useState<"agent" | "user">("agent");
    // OFF by default: without a carrier's echo cancellation the laptop mic hears
    // the agent and cuts it off every turn. Headphones make barge-in testable.
    const [allowBargeIn, setAllowBargeIn] = useState(false);
    const [activeEngine, setActiveEngine] = useState("");
    const [phase, setPhase] = useState<Phase>("idle");
    const [error, setError] = useState<string | null>(null);
    // How fast the agent answered the last turn (from the end of your speech).
    const [lastReply, setLastReply] = useState<TurnLatency | null>(null);
    const inCall = phase !== "idle";

    // WebSocket + audio refs (same shape as voice-agent-popup).
    const wsRef = useRef<WebSocket | null>(null);
    const micStreamRef = useRef<MediaStream | null>(null);
    const micCtxRef = useRef<AudioContext | null>(null);
    const micNodeRef = useRef<ScriptProcessorNode | AudioWorkletNode | null>(null);

    const playCtxRef = useRef<AudioContext | null>(null);
    const playSourcesRef = useRef<Set<AudioBufferSourceNode>>(new Set());
    const nextPlayTimeRef = useRef<number>(0);
    const playRateRef = useRef<number>(24000);
    const jitterRef = useRef<ArrayBuffer[]>([]);
    const playbackStartedRef = useRef<boolean>(false);
    const awaitingPlaybackRef = useRef<boolean>(false);
    const playbackUtteranceRef = useRef<string | undefined>(undefined);
    const dropAudioRef = useRef<boolean>(false);
    const genRef = useRef<number>(0);
    // Bumped by every connect() and by endSession()/unmount. Every await in the
    // connect and microphone paths re-checks it, so a session the user ended
    // (or left the page on) can never open a socket or keep a microphone.
    const sessionRef = useRef<number>(0);
    const JITTER_MS = 40;

    const mountedRef = useRef(true);
    useEffect(() => {
        mountedRef.current = true;
        return () => { mountedRef.current = false; };
    }, []);

    // ── Playback ────────────────────────────────────────────────────────
    const queueAudioChunk = useCallback((buf: ArrayBuffer, rate: number, flush = false) => {
        const ctx = playCtxRef.current;
        if (!ctx) return;
        if (new Int16Array(buf).length === 0 && !flush) return;
        if (buf.byteLength) jitterRef.current.push(buf);

        const totalSamples = jitterRef.current.reduce((s, b) => s + new Int16Array(b).length, 0);
        const bufferedMs = (totalSamples / rate) * 1000;
        if (!playbackStartedRef.current) {
            if (bufferedMs < JITTER_MS && !flush) return;
            playbackStartedRef.current = true;
        }
        const chunks = [...jitterRef.current];
        jitterRef.current = [];
        for (const cb of chunks) {
            const pcm = new Int16Array(cb);
            if (pcm.length === 0) continue;
            const f32 = new Float32Array(pcm.length);
            for (let i = 0; i < pcm.length; i++) f32[i] = pcm[i] / 32768.0;
            const ab = ctx.createBuffer(1, f32.length, rate);
            ab.getChannelData(0).set(f32);
            const src = ctx.createBufferSource();
            src.buffer = ab;
            src.connect(ctx.destination);
            const startAt = Math.max(ctx.currentTime + 0.01, nextPlayTimeRef.current || 0);
            const generation = genRef.current;
            const utterance = playbackUtteranceRef.current;
            src.onended = () => {
                if (generation !== genRef.current || utterance !== playbackUtteranceRef.current) return;
                playSourcesRef.current.delete(src);
                if (
                    awaitingPlaybackRef.current &&
                    playSourcesRef.current.size === 0 &&
                    wsRef.current?.readyState === WebSocket.OPEN
                ) {
                    awaitingPlaybackRef.current = false;
                    wsRef.current.send(JSON.stringify({ type: "playback_complete", utterance_id: utterance }));
                }
            };
            playSourcesRef.current.add(src);
            src.start(startAt);
            nextPlayTimeRef.current = startAt + ab.duration;
        }
    }, []);

    // Pause-then-decide barge-in: the server holds the agent the moment the
    // caller starts talking (tts_pause) and either continues it (tts_resume) or
    // interrupts it for good (tts_interrupted). Suspending the player freezes
    // every scheduled chunk in place, so a resume picks up mid-word.
    const setPlayerRunning = useCallback((running: boolean) => {
        const ctx = playCtxRef.current;
        const action = ctx ? (running ? ctx.resume : ctx.suspend) : undefined;
        if (!ctx || typeof action !== "function") return;
        void action.call(ctx).catch(() => undefined);
    }, []);

    const resetPlayback = useCallback(() => {
        awaitingPlaybackRef.current = false;
        playbackUtteranceRef.current = undefined;
        genRef.current += 1;
        playSourcesRef.current.forEach((s) => { try { s.stop(); } catch { /* */ } });
        playSourcesRef.current.clear();
        nextPlayTimeRef.current = 0;
        jitterRef.current = [];
        playbackStartedRef.current = false;
    }, []);

    // ── Microphone (started AFTER `ready`, at the backend's input rate) ──
    const startMicrophone = useCallback(async (inputRate: number, session: number): Promise<boolean> => {
        let stream: MediaStream | null = null;
        let ctx: AudioContext | null = null;
        // True once the session this microphone was requested for has ended.
        // Release only what THIS call acquired: a newer session may own the refs.
        const abandoned = () => {
            if (sessionRef.current === session) return false;
            stream?.getTracks().forEach((t) => t.stop());
            if (ctx) { try { void ctx.close(); } catch { /* */ } }
            if (micStreamRef.current === stream) micStreamRef.current = null;
            if (micCtxRef.current === ctx) micCtxRef.current = null;
            return true;
        };
        try {
            stream = micStreamRef.current ?? await navigator.mediaDevices.getUserMedia({
                audio: {
                    sampleRate: inputRate,
                    channelCount: 1,
                    echoCancellation: true,
                    noiseSuppression: true,
                    autoGainControl: true,
                },
            });
            if (abandoned()) return false;
            micStreamRef.current = stream;

            // AudioContext at the required rate: the browser resamples the mic
            // to `inputRate`, so the worklet emits PCM16 at exactly that rate.
            const audioCtx = new AudioContext({ sampleRate: inputRate });
            ctx = audioCtx;
            if (audioCtx.state === "suspended") await audioCtx.resume();
            if (abandoned()) return false;
            micCtxRef.current = audioCtx;
            const source = audioCtx.createMediaStreamSource(stream);

            const startScriptProcessor = () => {
                const proc = audioCtx.createScriptProcessor(1024, 1, 1);
                const silent = audioCtx.createGain();
                silent.gain.value = 0;
                micNodeRef.current = proc;
                proc.onaudioprocess = (ev) => {
                    if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return;
                    const input = ev.inputBuffer.getChannelData(0);
                    const pcm = new Int16Array(input.length);
                    for (let i = 0; i < input.length; i++) {
                        const s = Math.max(-1, Math.min(1, input[i]));
                        pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
                    }
                    wsRef.current.send(pcm.buffer);
                };
                source.connect(proc);
                proc.connect(silent);
                silent.connect(audioCtx.destination);
            };

            if (audioCtx.audioWorklet) {
                try {
                    const url = new URL(MIC_WORKLET_PATH, window.location.origin).toString();
                    await audioCtx.audioWorklet.addModule(url);
                    if (abandoned()) return false;
                    const node = new AudioWorkletNode(audioCtx, "pcm16-processor");
                    micNodeRef.current = node;
                    node.port.onmessage = (evt: MessageEvent<ArrayBuffer>) => {
                        if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return;
                        wsRef.current.send(evt.data);
                    };
                    source.connect(node);
                } catch {
                    startScriptProcessor();
                }
            } else {
                startScriptProcessor();
            }
            return true;
        } catch (err) {
            let msg = "Microphone access denied";
            if (err instanceof DOMException && err.name === "NotAllowedError") {
                msg = "Microphone permission denied. Allow access in your browser settings.";
            } else if (err instanceof Error) {
                msg = `Microphone error: ${err.message}`;
            }
            setError(msg);
            return false;
        }
    }, []);

    const stopMicrophone = useCallback(() => {
        if (micNodeRef.current) {
            if (micNodeRef.current instanceof AudioWorkletNode) micNodeRef.current.port.close();
            micNodeRef.current.disconnect();
            micNodeRef.current = null;
        }
        if (micCtxRef.current) { try { micCtxRef.current.close(); } catch { /* */ } micCtxRef.current = null; }
        if (micStreamRef.current) {
            micStreamRef.current.getTracks().forEach((t) => t.stop());
            micStreamRef.current = null;
        }
    }, []);

    const cleanupPlayback = useCallback(() => {
        awaitingPlaybackRef.current = false;
        playSourcesRef.current.forEach((s) => { try { s.stop(); } catch { /* */ } });
        playSourcesRef.current.clear();
        nextPlayTimeRef.current = 0;
        jitterRef.current = [];
        playbackStartedRef.current = false;
        if (playCtxRef.current) { try { playCtxRef.current.close(); } catch { /* */ } playCtxRef.current = null; }
    }, []);

    const endSession = useCallback(() => {
        sessionRef.current += 1;
        stopMicrophone();
        dropAudioRef.current = false;
        playRateRef.current = 24000;
        if (wsRef.current) {
            try { wsRef.current.send(JSON.stringify({ type: "end_call" })); } catch { /* */ }
            try { wsRef.current.close(); } catch { /* */ }
            wsRef.current = null;
        }
        cleanupPlayback();
        setPhase("idle");
    }, [stopMicrophone, cleanupPlayback]);

    // ── WS message handling ─────────────────────────────────────────────
    const handleMessage = useCallback(async (event: MessageEvent) => {
        const payload = event.data;

        if (payload instanceof ArrayBuffer || payload instanceof Blob) {
            if (dropAudioRef.current) return;
            const gen = genRef.current;
            const ab = payload instanceof Blob ? await payload.arrayBuffer() : payload;
            if (dropAudioRef.current || genRef.current !== gen) return;
            if (!playCtxRef.current) {
                try {
                    playCtxRef.current = new AudioContext({ latencyHint: "interactive" });
                    if (playCtxRef.current.state === "suspended") await playCtxRef.current.resume();
                } catch { return; }
            }
            if (dropAudioRef.current || genRef.current !== gen) return;
            queueAudioChunk(ab, playRateRef.current);
            setPhase("speaking");
            return;
        }
        if (typeof payload !== "string") return;

        let data: Record<string, unknown>;
        try { data = JSON.parse(payload) as Record<string, unknown>; } catch { return; }

        switch (data.type) {
            case "ready": {
                setActiveEngine(data.pipeline_mode === "realtime" ? "GPT Realtime" : "Traditional pipeline");
                playRateRef.current = typeof data.sample_rate === "number" && data.sample_rate > 0
                    ? data.sample_rate : 24000;
                const inRate = typeof data.input_sample_rate === "number" && data.input_sample_rate > 0
                    ? data.input_sample_rate : 16000;
                dropAudioRef.current = false;
                // Start capturing the moment the agent is ready (also lets the
                // user barge-in through an agent-first greeting).
                setPhase(firstSpeaker === "agent" ? "speaking" : "listening");
                {
                    // Without a microphone the agent cannot hear the person, and the
                    // reason is only shown once no test is running: end this one so the
                    // sentence set by startMicrophone is on screen with the button to retry.
                    const session = sessionRef.current;
                    void startMicrophone(inRate, session).then((started) => {
                        if (!started && sessionRef.current === session) endSession();
                    });
                }
                break;
            }
            case "transcript":
                if (data.is_final && data.text) setPhase("processing");
                break;
            case "llm_response":
                dropAudioRef.current = false;
                setPhase("speaking");
                break;
            case "turn_complete": {
                setPhase("listening");
                const latency = parseTurnLatency(data.latency);
                if (latency) setLastReply(latency);
                break;
            }
            case "playback_start":
                resetPlayback();
                setPlayerRunning(true);
                playbackUtteranceRef.current = typeof data.utterance_id === "string" ? data.utterance_id : undefined;
                dropAudioRef.current = false;
                break;
            case "tts_pause":
                setPlayerRunning(false);
                break;
            case "tts_resume":
                setPlayerRunning(true);
                break;
            case "tts_audio_complete":
                if (data.utterance_id !== playbackUtteranceRef.current) break;
                queueAudioChunk(new ArrayBuffer(0), playRateRef.current, true);
                awaitingPlaybackRef.current = true;
                if (playSourcesRef.current.size === 0 && wsRef.current?.readyState === WebSocket.OPEN) {
                    awaitingPlaybackRef.current = false;
                    wsRef.current.send(JSON.stringify({ type: "playback_complete", utterance_id: playbackUtteranceRef.current }));
                }
                break;
            case "barge_in":
            case "tts_interrupted":
                dropAudioRef.current = true;
                resetPlayback();
                // A hold may have suspended the player; the next reply must play.
                setPlayerRunning(true);
                setPhase("listening");
                break;
            case "error":
                setError(typeof data.message === "string" ? data.message : "Voice error");
                dropAudioRef.current = true;
                resetPlayback();
                // A server error frame is usually followed by a close, but not
                // always: end the session so the socket and mic never outlive it.
                endSession();
                break;
            default:
                break;
        }
    }, [endSession, firstSpeaker, queueAudioChunk, resetPlayback, setPlayerRunning, startMicrophone]);

    const connect = useCallback(async (fs: "agent" | "user") => {
        const session = ++sessionRef.current;
        setError(null);
        setLastReply(null);
        setPhase("connecting");

        const isLocalhost = window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1";
        if (!isLocalhost && window.location.protocol !== "https:") {
            setError("Microphone requires HTTPS. Open the app over https:// or localhost.");
            setPhase("idle");
            return;
        }
        if (!navigator.mediaDevices?.getUserMedia) {
            setError("This browser doesn't support microphone access.");
            setPhase("idle");
            return;
        }

        // THE PAGE AND THIS SOCKET DO NOT SHARE AN AUTH SURFACE (2026-08-23)
        //
        // REST can send `Authorization: Bearer …` and, on a 401, transparently
        // refreshes and retries. A browser cannot put a header on a WebSocket
        // upgrade, so this socket has exactly ONE credential — the talky_at
        // cookie — and exactly ONE attempt. talky_at lives 15 minutes
        // (ACCESS_TOKEN_MAX_AGE).
        //
        // So "I'm signed in" — the page renders, every other button works — does
        // not imply the cookie is still alive at the moment you click. Measured
        // in prod: a session connected fine at 21:57 and was refused at 22:01,
        // four minutes later, with nothing changed but the clock.
        //
        // Two defences, because one is not enough:
        //   1. a cheap authenticated call first, which rotates a stale cookie;
        //   2. one refresh-and-retry if the server still refuses — because (1)
        //      can be satisfied by the Bearer header WITHOUT ever touching the
        //      cookie, so a passing pre-flight does not prove the cookie is live.
        try {
            await sharedHttpClient().request({ path: "/auth/me", method: "GET" });
        } catch {
            /* refresh happens inside the client; a failure here is not fatal */
        }
        // End test / unmount while the pre-flight was in flight: stop here.
        if (sessionRef.current !== session) return;

        const openSocket = (attempt: number) => {
            const wsUrl = buildCampaignTestWsUrl(resolveBackendWsBaseUrl(), campaignId, {
                firstSpeaker: fs,
                allowBargeIn,
            });
            const ws = new WebSocket(wsUrl);
            ws.binaryType = "arraybuffer";
            wsRef.current = ws;

            let accepted = false;
            const fail = (message: string) => {
                try { ws.onclose = null; ws.onerror = null; ws.close(); } catch { /* */ }
                wsRef.current = null;
                stopMicrophone();
                cleanupPlayback();
                setError(message);
                setPhase("idle");
            };
            const timeout = window.setTimeout(() => {
                if (!accepted) fail("The test could not connect. Check your internet connection and try again.");
            }, 10000);

            ws.onopen = () => {
                // Cookie auth rides the handshake automatically. When a bearer
                // token is available (cookie-less environments) send it as the
                // first frame — the backend reads the cookie first and ignores
                // this otherwise.
                if (accessToken) {
                    try { ws.send(JSON.stringify({ type: "auth", token: accessToken })); } catch { /* */ }
                }
            };

            ws.onmessage = (event) => {
                // Frames that race an End test (socket close is asynchronous).
                if (sessionRef.current !== session) return;
                // An auth refusal arrives as an error FRAME and only then a
                // close(1008), so by the time onclose runs the socket already
                // counts as accepted and a close-code check never fires. Catch
                // it here, on the server's stable `code` slug rather than on
                // message text that any reword would break.
                if (attempt === 0 && typeof event.data === "string") {
                    let parsed: { type?: unknown; code?: unknown } | null = null;
                    try {
                        parsed = JSON.parse(event.data) as { type?: unknown; code?: unknown };
                    } catch {
                        parsed = null;
                    }
                    if (parsed?.type === "error" && parsed?.code === "auth_required") {
                        clearTimeout(timeout);
                        try {
                            ws.onclose = null; ws.onerror = null; ws.onmessage = null; ws.close();
                        } catch { /* */ }
                        wsRef.current = null;
                        void (async () => {
                            // Explicit rotation, not another /auth/me: this is
                            // the case where the cookie specifically is stale.
                            try {
                                const client = sharedHttpClient();
                                const before = client.getToken();
                                const renewed = await client.request({ path: "/auth/refresh", method: "POST" }) as { access_token?: unknown } | null;
                                // Keep the renewed token as the stored one, as the client does for its own
                                // renewals: recorded as a renewal of the token held before, so this page's
                                // other requests carry on instead of failing as a change of account.
                                if (typeof renewed?.access_token === "string" && renewed.access_token) {
                                    if (before) adoptSiblingTabRotation(before, renewed.access_token);
                                    client.setToken(renewed.access_token);
                                }
                            } catch {
                                /* the retry below reports the real outcome */
                            }
                            if (mountedRef.current && sessionRef.current === session) openSocket(1);
                        })();
                        return;
                    }
                }
                clearTimeout(timeout);
                accepted = true;
                void handleMessage(event);
            };

            ws.onerror = () => { /* onclose decides the message */ };
            ws.onclose = (ev) => {
                if (!accepted) {
                    // Without this the 10s timer still fires and overwrites a
                    // precise message with "Connection timeout".
                    clearTimeout(timeout);
                    if (ev.code === 1008) { fail("You need to be signed in to test the agent."); return; }
                    if (ev.code === 1013) { fail("The test service is busy — try again shortly."); return; }
                    fail(`Could not start the test (code ${ev.code}).`);
                    return;
                }
                clearTimeout(timeout);
                endSession();
            };
        };

        openSocket(0);
    }, [accessToken, allowBargeIn, campaignId, handleMessage, endSession, stopMicrophone, cleanupPlayback]);

    const handleStart = useCallback(() => {
        setModalOpen(false);
        void connect(firstSpeaker);
    }, [connect, firstSpeaker]);

    // Cleanup on unmount.
    useEffect(() => () => { endSession(); }, [endSession]);

    const statusLabel =
        phase === "connecting" ? "Connecting…"
        : phase === "listening" ? "Listening…"
        : phase === "processing" ? "Thinking…"
        : phase === "speaking" ? "Agent speaking…"
        : "";

    return (
        <>
            {inCall ? (
                <Button variant="outline" onClick={endSession}>
                    <PhoneOff className="w-4 h-4" />
                    {statusLabel || "End test"}
                </Button>
            ) : (
                <Button
                    variant="outline"
                    onClick={() => { setError(null); setModalOpen(true); }}
                    disabled={disabled || !isAuthed}
                    title={!isAuthed ? "Sign in to test the agent" : "Talk to this campaign's agent in your browser"}
                >
                    <Mic className="w-4 h-4" />
                    Test agent
                </Button>
            )}

            {activeEngine && <p className="text-xs text-muted-foreground">Running: {activeEngine}</p>}
            {lastReply && (
                <p className="text-xs text-muted-foreground" data-testid="test-reply-time">
                    {describeReplyTime(lastReply)}
                </p>
            )}
                {error && !inCall && (
                <span role="alert" className="text-xs text-red-600 dark:text-red-400 max-w-[220px]">
                    {error}
                </span>
            )}

            <Modal
                open={modalOpen}
                onOpenChange={setModalOpen}
                title="Test this campaign's agent"
                description="Talk to the same agent a real call uses: the same voice, instructions and company knowledge. No phone number is called. Pick who opens the conversation."
                size="sm"
                footer={
                    <div className="flex justify-end gap-2">
                        <Button variant="outline" onClick={() => setModalOpen(false)}>Cancel</Button>
                        <Button onClick={handleStart}>
                            {phase === "connecting" ? (
                                <Loader2 className="w-4 h-4 animate-spin" />
                            ) : (
                                <Play className="w-4 h-4" />
                            )}
                            Start test
                        </Button>
                    </div>
                }
            >
                <div className="space-y-2">
                    {(() => {
                        const d = describeTestSession({ firstSpeaker, agentName: agentName ?? "" });
                        return (
                            <div
                                className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-muted/30 px-3 py-2 text-xs"
                                data-testid="test-session-summary"
                            >
                                <span className="rounded bg-primary/15 px-2 py-0.5 font-semibold tracking-wide text-primary">
                                    {d.badge}
                                </span>
                                <span className="text-muted-foreground">
                                    Opening: <span className="text-foreground">{d.opening}</span>
                                </span>
                            </div>
                        );
                    })()}
                    <label
                        className={`flex cursor-pointer items-start gap-3 rounded-lg border p-3 transition-colors ${
                            firstSpeaker === "agent" ? "border-primary bg-primary/5" : "border-border hover:bg-muted/40"
                        }`}
                    >
                        <input
                            type="radio"
                            name="test-first-speaker"
                            value="agent"
                            checked={firstSpeaker === "agent"}
                            onChange={() => setFirstSpeaker("agent")}
                            className="mt-1"
                        />
                        <div>
                            <div className="text-sm font-medium text-foreground">AI agent speaks first</div>
                            <div className="text-xs text-muted-foreground">
                                The agent greets you the moment the session connects. Same as an agent-first outbound call.
                            </div>
                        </div>
                    </label>

                    <label
                        className={`flex cursor-pointer items-start gap-3 rounded-lg border p-3 transition-colors ${
                            firstSpeaker === "user" ? "border-primary bg-primary/5" : "border-border hover:bg-muted/40"
                        }`}
                    >
                        <input
                            type="radio"
                            name="test-first-speaker"
                            value="user"
                            checked={firstSpeaker === "user"}
                            onChange={() => setFirstSpeaker("user")}
                            className="mt-1"
                        />
                        <div>
                            <div className="text-sm font-medium text-foreground">You say hello first</div>
                            <div className="text-xs text-muted-foreground">
                                The agent waits for your &ldquo;hello&rdquo;, then introduces itself and why it is calling.
                                Still an outbound call &mdash; it will not answer like a receptionist.
                            </div>
                        </div>
                    </label>

                    <label className="flex cursor-pointer items-start gap-3 rounded-lg border border-border p-3 hover:bg-muted/40">
                        <input
                            type="checkbox"
                            checked={allowBargeIn}
                            onChange={(e) => setAllowBargeIn(e.target.checked)}
                            className="mt-1"
                            data-testid="allow-barge-in"
                        />
                        <div>
                            <div className="text-sm font-medium text-foreground">
                                I&rsquo;m wearing headphones &mdash; allow interruption
                            </div>
                            <div className="text-xs text-muted-foreground">
                                Lets you talk over the agent, like on a real phone line. On speakers the microphone
                                hears the agent&rsquo;s own voice and it will interrupt itself &mdash; leave this off, and
                                don&rsquo;t judge interruption quality from a speaker test.
                            </div>
                        </div>
                    </label>

                    <p className="pt-1 text-xs text-muted-foreground">
                        Your microphone is used only for this test. Nothing is dialed and no AI minutes are used.
                    </p>
                </div>
            </Modal>
        </>
    );
}
