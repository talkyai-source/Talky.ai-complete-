"use client";

import { RealtimeControls } from "@/components/realtime/ai-options-controls";
import { Select } from "@/components/ui/select";
import { useEffect, useState, useRef, useCallback, useMemo } from "react";
import { DashboardLayout } from "@/components/layout/dashboard-layout";
import { ErrorState, LoadingState, failedReadRequestId } from "@/components/states/page-states";
import { ApplyToCampaignsModal } from "@/components/campaigns/apply-to-campaigns-modal";
import { VoiceCloneModal } from "@/components/ai-options/voice-clone-modal";
import { AI_OPTIONS_READ_ONLY_NOTICE, canEditAiOptions } from "@/components/ai-options/controls";
import { useAuth } from "@/hooks/useAuth";
import { AssemblyAIControls } from "@/components/ai-options/assemblyai-controls";
import { assemblyAISettingsError } from "@/lib/assemblyai-settings";
import {
    aiOptionsApi,
    AIProviderConfig,
    ProviderListResponse,
    VoiceInfo,
} from "@/lib/ai-options-api";
import {
    Cpu,
    Volume2,
    Mic,
    Zap,
    Play,
    Send,
    RefreshCw,
    Check,
    AlertCircle,
    MessageSquare,
    Save,
    Sparkles,
    SlidersHorizontal,
    AudioWaveform,
    Eye,
} from "lucide-react";
import { motion, AnimatePresence } from "framer-motion";
import {
    RadialKnob,
    Segmented,
    Equalizer,
    detectAccent,
    ACCENT_META,
    ACCENT_ORDER,
    ACCENT,
    type AccentBucket,
} from "@/components/ai-options/controls";
import { useQueryClient } from "@tanstack/react-query";
import { temperatureAdvice } from "@/lib/temperature-advice";
import {
    useProvidersQuery,
    useVoicesQuery,
    useConfigQuery,
    aiOptionsKeys,
    useAiOptionsScope,
} from "@/lib/queries/ai-options-queries";

interface LatencyMetrics {
    llm_first_token_ms?: number;
    llm_total_ms?: number;
    tts_first_audio_ms?: number;
    tts_total_ms?: number;
    total_pipeline_ms?: number;
}

const GOOGLE_TTS_MODEL = "Chirp3-HD";
const DEEPGRAM_TTS_MODEL = "aura-2";
const ELEVENLABS_TTS_MODEL = "eleven_flash_v2_5";
const CARTESIA_TTS_MODEL = "sonic-3";

function getFallbackDefaultTtsModel(provider: string): string {
    if (provider === "cartesia") return CARTESIA_TTS_MODEL;
    if (provider === "deepgram") return DEEPGRAM_TTS_MODEL;
    if (provider === "elevenlabs") return ELEVENLABS_TTS_MODEL;
    if (provider === "google") return GOOGLE_TTS_MODEL;
    return GOOGLE_TTS_MODEL;
}

function getProviderTtsModels(provider: string, providers: ProviderListResponse | null): Array<ProviderListResponse["tts"]["models"][number]> {
    return (providers?.tts.models ?? []).filter((model) => {
        if (!model.provider) return true;
        return model.provider === provider;
    });
}

function getDefaultTtsModel(provider: string, providers: ProviderListResponse | null): string {
    const providerModels = getProviderTtsModels(provider, providers);
    if (providerModels.length > 0) {
        const stableModel = providerModels.find((model) => !model.is_preview);
        return (stableModel ?? providerModels[0]).id;
    }
    return getFallbackDefaultTtsModel(provider);
}

function getDefaultTtsSampleRate(provider: string): number {
    if (provider === "cartesia" || provider === "google" || provider === "deepgram" || provider === "elevenlabs") return 24000;
    return 16000;
}

function dedupeVoicesById(input: VoiceInfo[]): VoiceInfo[] {
    const map = new Map<string, VoiceInfo>();
    for (const voice of input) {
        if (!map.has(voice.id)) map.set(voice.id, voice);
    }
    return Array.from(map.values());
}

// ── Realtime (gpt-realtime-2) fallback catalog ────────────────
// A Select option is a plain string, so the provider id gets in text the
// same first-letter capital the voice provider buttons get from `capitalize`.
const capitalizeProviderId = (id: string) => id.charAt(0).toUpperCase() + id.slice(1);
const DEFAULT_TURN_DETECTION = "high";
const DEFAULT_NOISE_REDUCTION = "far_field";

// ── theme-aware card / header ─────────────────────────────────
function Card({ children, className = "", delay = 0 }: { children: React.ReactNode; className?: string; delay?: number }) {
    return (
        <motion.section
            initial={{ opacity: 0, y: 16 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay, duration: 0.4, ease: "easeOut" }}
            className={`rounded-2xl border border-border bg-card p-5 shadow-sm ${className}`}
        >
            {children}
        </motion.section>
    );
}

function SectionHeader({ icon, title, subtitle, right }: { icon: React.ReactNode; title: string; subtitle?: string; right?: React.ReactNode }) {
    return (
        <div className="mb-5 flex flex-wrap items-start justify-between gap-3">
            <div className="flex items-center gap-3">
                <div className="grid h-10 w-10 place-items-center rounded-xl text-emerald-500" style={{ background: `${ACCENT}1a` }}>
                    {icon}
                </div>
                <div>
                    <h3 className="text-base font-semibold text-foreground sm:text-lg">{title}</h3>
                    {subtitle && <p className="text-xs text-muted-foreground sm:text-sm">{subtitle}</p>}
                </div>
            </div>
            {right}
        </div>
    );
}

export default function AIOptionsPage() {
    const scope = useAiOptionsScope();
    if (!scope) return <DashboardLayout><p role="status" className="p-6">Verifying your account before loading AI settings…</p></DashboardLayout>;
    return <AIOptionsEditor key={scope} scope={scope} />;
}

function AIOptionsEditor({ scope }: { scope: string }) {
    // Cached, deduped, stale-while-revalidate queries (global cache → instant
    // on revisit, warmed by the post-login prefetch). Catalogs are read-only;
    // the config is fetched here but EDITED via a local draft (below).
    const queryClient = useQueryClient();
    const { user: authUser } = useAuth();
    const canEdit = canEditAiOptions(authUser?.role);
    const providersQuery = useProvidersQuery();
    const voicesQuery = useVoicesQuery();
    const configQuery = useConfigQuery();
    const [cloneOpen, setCloneOpen] = useState(false);
    // Purely visual toggle for the creativity/max-length dials card — not
    // persisted anywhere, resets to visible on reload.
    const [llmDialsHidden, setLlmDialsHidden] = useState(false);

    const providers = providersQuery.data ?? null;
    const voices = useMemo(() => dedupeVoicesById(voicesQuery.data?.voices ?? []), [voicesQuery.data]);

    // Local editable DRAFT of the config (server state → form state). Seeded
    // once from the config query; a background refetch never clobbers edits.
    const [config, setConfig] = useState<AIProviderConfig | null>(null);

    function updateVoiceTuningField<K extends keyof NonNullable<AIProviderConfig["voice_tuning"]>>(
        field: K,
        value: NonNullable<AIProviderConfig["voice_tuning"]>[K],
    ) {
        setConfig((prev) => {
            if (!prev) return prev;
            const current = prev.voice_tuning ?? {};
            return { ...prev, voice_tuning: { ...current, [field]: value } };
        });
    }

    function resetVoiceTuningField(field: keyof NonNullable<AIProviderConfig["voice_tuning"]>) {
        setConfig((prev) => {
            if (!prev) return prev;
            const current = { ...(prev.voice_tuning ?? {}) };
            delete current[field];
            return { ...prev, voice_tuning: current };
        });
    }
    const [error, setError] = useState("");
    const [saveSuccess, setSaveSuccess] = useState(false);
    const [saving, setSaving] = useState(false);
    const [latencyWarnings, setLatencyWarnings] = useState<string[]>([]);

    // Derived from the cached queries (no local mirror to drift out of sync).
    const elevenLabsError = voicesQuery.data?.elevenlabs_error ?? null;
    const loadFailed = providersQuery.isError || configQuery.isError;
    const loading = providersQuery.isLoading || configQuery.isLoading;

    const [testMessage, setTestMessage] = useState("");
    const [testResponse, setTestResponse] = useState("");
    const [testing, setTesting] = useState(false);
    const [latencyMetrics, setLatencyMetrics] = useState<LatencyMetrics>({});
    const [benchmarking, setBenchmarking] = useState(false);

    const [previewingVoiceId, setPreviewingVoiceId] = useState<string | null>(null);

    const [ttsProvider, setTtsProvider] = useState<string>("");
    const [accentFilter, setAccentFilter] = useState<"All" | AccentBucket>("All");
    const [applyModal, setApplyModal] = useState<{ provider: string; voiceId: string; voiceLabel?: string } | null>(null);

    const activeRef = useRef(true);
    const previewRequestRef = useRef(0);
    const voicePreviewAudioRef = useRef<HTMLAudioElement | null>(null);
    const voicePreviewContextRef = useRef<AudioContext | null>(null);
    const saveInFlightRef = useRef(false);

    // Seed once from the saved record. A partial or unavailable catalog must
    // never silently replace a customer's selected voice, model or audio rate.
    const seededRef = useRef(false);
    useEffect(() => {
        if (seededRef.current || !configQuery.data) return;
        setConfig(configQuery.data);
        setTtsProvider(configQuery.data.tts_provider);
        seededRef.current = true;
    }, [configQuery.data]);

    async function handleSaveConfig() {
        if (!canEdit || !config || saveInFlightRef.current) return;
        // AssemblyAI controls only show while AssemblyAI is the standard engine;
        // a draft left invalid there must not block saving another engine.
        const assemblySelected = config.pipeline_mode !== "realtime" && config.stt_engine === "assemblyai";
        const assemblyError = assemblyAISettingsError(config.assemblyai_settings);
        if (assemblySelected && assemblyError) {
            setError(assemblyError);
            return;
        }
        // The backend validates assemblyai_settings for every engine, so send the
        // last saved settings instead of an unfinished hidden draft.
        const toSave = assemblyError
            ? { ...config, assemblyai_settings: configQuery.data?.assemblyai_settings ?? null }
            : config;
        const engine = providers?.stt.engines?.find((entry) => entry.id === config.stt_engine);
        if (config.pipeline_mode !== "realtime" && engine?.available === false) {
            setError(engine.unavailable_reason || "The selected transcription engine is unavailable.");
            return;
        }
        if (config.pipeline_mode === "realtime" && !providers?.realtime?.available) {
            setError(providers?.realtime?.unavailable_reason || "Realtime availability could not be verified.");
            return;
        }
        saveInFlightRef.current = true;
        setSaving(true);
        setError("");
        setSaveSuccess(false);
        setLatencyWarnings([]);
        try {
            const { config: saved, latency_warnings } = await aiOptionsApi.saveConfig(toSave);
            if (!activeRef.current) return;
            // Keep the query cache authoritative so other surfaces + a revisit
            // see the saved config without a refetch.
            queryClient.setQueryData(aiOptionsKeys.config(scope), saved);
            setConfig(saved);
            setTtsProvider(saved.tts_provider);
            setSaveSuccess(true);
            if (saved.pipeline_mode !== "realtime") setApplyModal({
                provider: saved.tts_provider,
                voiceId: saved.tts_voice_id,
                voiceLabel: voices.find((v) => v.id === saved.tts_voice_id)?.name,
            });
            setLatencyWarnings(latency_warnings);
            setTimeout(() => { if (activeRef.current) setSaveSuccess(false); }, 3000);
            if (latency_warnings.length > 0) setTimeout(() => { if (activeRef.current) setLatencyWarnings([]); }, 8000);
        } catch (err) {
            if (!activeRef.current) return;
            setError(err instanceof Error ? err.message : "Failed to save configuration");
        } finally {
            saveInFlightRef.current = false;
            if (activeRef.current) setSaving(false);
        }
    }

    async function handleTestLLM() {
        if (!canEdit || !config || !testMessage.trim()) return;
        try {
            setTesting(true);
            setError("");
            const response = await aiOptionsApi.testLLM({
                model: config.llm_model,
                message: testMessage,
                temperature: config.llm_temperature,
                max_tokens: config.llm_max_tokens,
            });
            if (!activeRef.current) return;
            setTestResponse(response.response);
            setLatencyMetrics((prev) => ({ ...prev, llm_first_token_ms: response.first_token_ms, llm_total_ms: response.latency_ms }));
        } catch (err) {
            if (!activeRef.current) return;
            setError(err instanceof Error ? err.message : "LLM test failed");
        } finally {
            if (activeRef.current) setTesting(false);
        }
    }

    async function handlePreviewVoiceById(voiceId: string, opts?: { provider?: string }) {
        if (!canEdit) return;
        const requestId = ++previewRequestRef.current;
        const isRealtime = opts?.provider === "realtime";
        const selectedVoice = voices.find((voice) => voice.id === voiceId);
        try {
            setPreviewingVoiceId(voiceId);
            setError("");
            if (voicePreviewContextRef.current) {
                void voicePreviewContextRef.current.close();
                voicePreviewContextRef.current = null;
            }
            if (voicePreviewAudioRef.current) {
                voicePreviewAudioRef.current.pause();
                voicePreviewAudioRef.current.currentTime = 0;
                voicePreviewAudioRef.current = null;
            }
            if (selectedVoice?.preview_url) {
                const audio = new Audio(selectedVoice.preview_url);
                voicePreviewAudioRef.current = audio;
                audio.onended = () => { if (voicePreviewAudioRef.current === audio) voicePreviewAudioRef.current = null; if (activeRef.current && requestId === previewRequestRef.current) setPreviewingVoiceId(null); };
                audio.onerror = () => { if (voicePreviewAudioRef.current === audio) voicePreviewAudioRef.current = null; if (activeRef.current && requestId === previewRequestRef.current) setPreviewingVoiceId(null); };
                await audio.play();
                return;
            }
            const response = await aiOptionsApi.previewVoice({ voice_id: voiceId, text: "Hello, I am your AI voice assistant. How can I help you today?", provider: opts?.provider });
            if (!activeRef.current || requestId !== previewRequestRef.current) return;
            const audioData = atob(response.audio_base64);
            const audioArray = new Float32Array(audioData.length / 4);
            const dataView = new DataView(new ArrayBuffer(audioData.length));
            for (let i = 0; i < audioData.length; i++) dataView.setUint8(i, audioData.charCodeAt(i));
            for (let i = 0; i < audioArray.length; i++) audioArray[i] = dataView.getFloat32(i * 4, true);
            if (audioArray.length === 0) throw new Error("This voice returned no audio — it may be deprecated or unavailable.");
            // Native Realtime preview and the cascaded samples are decoded at 24 kHz;
            // cascaded providers also emit 24 kHz float32, everything else 16 kHz.
            const sampleRate = isRealtime || selectedVoice?.provider === "cartesia" || selectedVoice?.provider === "google" || selectedVoice?.provider === "deepgram" || selectedVoice?.provider === "elevenlabs" ? 24000 : 16000;
            const audioContext = new AudioContext({ sampleRate });
            voicePreviewContextRef.current = audioContext;
            const audioBuffer = audioContext.createBuffer(1, audioArray.length, sampleRate);
            audioBuffer.getChannelData(0).set(audioArray);
            const source = audioContext.createBufferSource();
            source.buffer = audioBuffer;
            source.connect(audioContext.destination);
            source.start();
            source.onended = () => { if (voicePreviewContextRef.current === audioContext) voicePreviewContextRef.current = null; void audioContext.close(); if (activeRef.current && requestId === previewRequestRef.current) setPreviewingVoiceId(null); };
        } catch (err) {
            if (!activeRef.current) return;
            if (requestId !== previewRequestRef.current) return;
            setError(err instanceof Error ? err.message : "Voice preview failed");
            setPreviewingVoiceId(null);
        }
    }

    async function handleRunBenchmark() {
        if (!canEdit || !config) return;
        try {
            setBenchmarking(true);
            setError("");
            const result = await aiOptionsApi.runBenchmark(config);
            if (!activeRef.current) return;
            setLatencyMetrics(result);
        } catch (err) {
            if (!activeRef.current) return;
            setError(err instanceof Error ? err.message : "Benchmark failed");
        } finally {
            if (activeRef.current) setBenchmarking(false);
        }
    }

    useEffect(() => {
        activeRef.current = true;
        return () => {
            activeRef.current = false;
            previewRequestRef.current += 1;
            if (voicePreviewContextRef.current) {
                void voicePreviewContextRef.current.close();
                voicePreviewContextRef.current = null;
            }
            if (voicePreviewAudioRef.current) {
                voicePreviewAudioRef.current.pause();
                voicePreviewAudioRef.current = null;
            }
        };
    }, []);

    const availableTtsProviders = Array.from(new Set([...(providers?.tts.providers ?? []), ...voices.map((voice) => voice.provider)]));
    const voiceNameCounts = useMemo(() => {
        const counts = new Map<string, number>();
        for (const voice of voices) counts.set(voice.name, (counts.get(voice.name) ?? 0) + 1);
        return counts;
    }, [voices]);
    const getDisplayVoiceName = useCallback((voice: VoiceInfo): string => {
        const dup = voiceNameCounts.get(voice.name) ?? 0;
        return dup <= 1 ? voice.name : `${voice.name} (${(voice.language || "?").toUpperCase()})`;
    }, [voiceNameCounts]);

    const voicesForSelectedProvider = useMemo(() => voices.filter((voice) => voice.provider === ttsProvider), [voices, ttsProvider]);
    const ttsModelsForSelectedProvider = getProviderTtsModels(ttsProvider, providers);

    const accentBuckets = useMemo(() => {
        const present = new Set(voicesForSelectedProvider.map((v) => detectAccent(v.accent, v.language)));
        return ACCENT_ORDER.filter((b) => present.has(b));
    }, [voicesForSelectedProvider]);
    const showAccentFilter = accentBuckets.length >= 2;

    const filteredVoices = useMemo(() => {
        if (accentFilter === "All" || !showAccentFilter) return voicesForSelectedProvider;
        return voicesForSelectedProvider.filter((v) => detectAccent(v.accent, v.language) === accentFilter);
    }, [voicesForSelectedProvider, accentFilter, showAccentFilter]);

    function selectProvider(providerName: string) {
        setTtsProvider(providerName);
        setAccentFilter("All");
        setConfig((prev) => {
            if (!prev || prev.tts_provider === providerName) return prev;
            const providerVoices = voices.filter((voice) => voice.provider === providerName);
            const nextVoiceId = providerVoices.some((voice) => voice.id === prev.tts_voice_id) ? prev.tts_voice_id : (providerVoices[0]?.id ?? prev.tts_voice_id);
            return { ...prev, tts_provider: providerName, tts_model: getDefaultTtsModel(providerName, providers), tts_voice_id: nextVoiceId, tts_sample_rate: getDefaultTtsSampleRate(providerName) };
        });
    }

    // Phase 2 — realtime (speech-to-speech) pipeline catalog + mode switch.
    // Falls back to a small hardcoded catalog until the backend ships
    // `providers.realtime` (see getRealtimeCatalog above).
    const realtimeCatalog = providers?.realtime;
    const realtimeUnavailable = providers?.realtime?.available === false;
    const pipelineMode = config?.pipeline_mode ?? "cascaded";

    function setPipelineMode(mode: "cascaded" | "realtime") {
        if (mode === "realtime" && !providers?.realtime?.available) {
            setError(providers?.realtime?.unavailable_reason || "Realtime availability could not be verified.");
            return;
        }
        setConfig((prev) => {
            if (!prev) return prev;
            if (mode !== "realtime") return { ...prev, pipeline_mode: mode };
            // First switch into realtime — seed sensible defaults so an
            // immediate Save is valid without the user touching anything.
            return {
                ...prev,
                pipeline_mode: mode,
                realtime_model: prev.realtime_model || realtimeCatalog?.model,
                realtime_voice: prev.realtime_voice || realtimeCatalog?.voices[0]?.id || "marin",
                realtime_settings: {
                    ...prev.realtime_settings,
                    turn_detection: prev.realtime_settings?.turn_detection || DEFAULT_TURN_DETECTION,
                    noise_reduction: prev.realtime_settings?.noise_reduction || DEFAULT_NOISE_REDUCTION,
                },
            };
        });
    }

    const llmModelInfo = providers?.llm.models.find((m) => m.id === config?.llm_model);
    const llmModelUnavailable = Boolean(
        config && providers && !providers.llm.models.some((model) => model.id === config.llm_model),
    );
    const sttEngines = providers?.stt.engines ?? [];
    const sttEngineInfo = sttEngines.find((e) => e.id === config?.stt_engine);
    const ttsModelInfo = ttsModelsForSelectedProvider.find((model) => model.id === config?.tts_model);
    const selectCls = "w-full rounded-lg border border-border bg-background px-4 py-2.5 text-sm text-foreground outline-none transition focus:border-emerald-500 focus:ring-1 focus:ring-emerald-500/40";
    // Same sizing on the shared Select's trigger: h-auto lets py-2.5 set the
    // height like the old native control; pr-9 keeps text clear of the chevron.
    const sharedSelectCls = `${selectCls} h-auto pr-9`;

    // Compact Save button — rendered in a card header's `right` slot (top-right
    // of the Test LLM card in cascaded mode, beside the model badge in realtime
    // mode) so it scrolls with the page instead of hovering over the fixed
    // bottom-right chat launcher. Sized like the other header actions (see
    // "Run Benchmark"); label, icon, colour and action are unchanged.
    // In cascaded mode it renders twice — header (md and up) and inside the
    // Test LLM card next to Send (below md) — with display-based hiding, so
    // exactly one instance is in the accessibility tree at any width.
    const saveConfigButton = (className: string) => (
        <button
            type="button"
            onClick={handleSaveConfig}
            disabled={saving || !canEdit}
            aria-busy={saving}
            className={`${className} items-center gap-2 rounded-lg bg-emerald-700 font-semibold text-white transition hover:bg-emerald-800 disabled:cursor-wait disabled:opacity-70 disabled:hover:bg-emerald-700`}
        >
            {saving ? <RefreshCw className="h-4 w-4 animate-spin" aria-hidden /> : <Save className="h-4 w-4" aria-hidden />}
            <span>{saving ? "Saving…" : "Save Configuration"}</span>
        </button>
    );

    return (
        <DashboardLayout title="AI Options" description="Configure LLM, STT, and TTS providers">
            {loading || (!config && !loadFailed) ? (
                <LoadingState />
            ) : !providers || !config ? (
                <ErrorState requestId={failedReadRequestId(providersQuery.error ?? configQuery.error)} message={error || "AI options failed to load from the backend."} onRetry={() => { providersQuery.refetch(); voicesQuery.refetch(); configQuery.refetch(); }} />
            ) : (
                // A role that cannot change AI settings gets every control on
                // the page disabled, not only Save: a disabled fieldset turns
                // off each select, input, button and voice card inside it.
                // The two dials are not form controls and take `disabled`.
                <fieldset disabled={!canEdit} className="m-0 min-w-0 space-y-4 border-0 p-0">
                    {/* Slim brand strip — the page title/description already live in the
                        DashboardLayout header, so this stays compact instead of a tall hero. */}
                    <motion.div initial={{ opacity: 0, y: -8 }} animate={{ opacity: 1, y: 0 }} className="flex items-center gap-3 overflow-hidden rounded-xl border border-emerald-500/20 bg-gradient-to-r from-emerald-600 to-emerald-500 px-4 py-2.5 text-white">
                        <div className="grid h-8 w-8 shrink-0 place-items-center rounded-lg border border-white/25 bg-white/15"><Sparkles className="h-4 w-4" /></div>
                        <p className="text-sm font-medium text-white/90">Tune the brain, the voice, and the rhythm of every call.</p>
                    </motion.div>

                    {!canEdit && <p role="status" className="rounded-lg border border-border bg-muted/60 px-4 py-2 text-sm text-foreground">{AI_OPTIONS_READ_ONLY_NOTICE}</p>}

                    {/* Pipeline mode — the single switch that decides which card set
                        renders below. Prominent, top-of-page, own card so it reads as
                        a top-level choice rather than a buried setting. */}
                    <Card delay={0.02}>
                        <div className="flex flex-wrap items-center justify-between gap-3">
                            <div className="flex items-center gap-3">
                                <div className="grid h-10 w-10 place-items-center rounded-xl text-emerald-500" style={{ background: `${ACCENT}1a` }}>
                                    <AudioWaveform className="h-5 w-5" />
                                </div>
                                <div>
                                    <h3 className="text-base font-semibold text-foreground sm:text-lg">Pipeline Mode</h3>
                                    <p className="text-xs text-muted-foreground sm:text-sm">Choose how this tenant&apos;s calls are processed</p>
                                </div>
                            </div>
                            <Segmented
                                value={pipelineMode}
                                onChange={(v) => setPipelineMode(v as "cascaded" | "realtime")}
                                options={[
                                    { value: "cascaded", label: "Standard Pipeline" },
                                    // FX5: the server said Realtime is unavailable, so it is shown the way an
                                    // unavailable transcription engine is: disabled, with the server's reason.
                                    realtimeUnavailable
                                        ? { value: "realtime", label: "Realtime (speech-to-speech) (unavailable)", disabled: true, describedBy: "pipeline-realtime-unavailable" }
                                        : { value: "realtime", label: "Realtime (speech-to-speech)" },
                                ]}
                            />
                        </div>
                        {realtimeUnavailable && <p id="pipeline-realtime-unavailable" className="mt-3 text-xs text-muted-foreground">Realtime (speech-to-speech): {providers?.realtime?.unavailable_reason || "OpenAI is not configured"}</p>}
                    </Card>

                    {/* Banners */}
                    <AnimatePresence>
                        {error && (
                            <motion.div initial={{ opacity: 0, y: -8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -8 }} role="alert" className="rounded-xl border border-red-500/30 bg-red-500/10 p-4">
                                <div className="flex items-center gap-3 text-red-700 dark:text-red-400"><AlertCircle className="h-5 w-5" /><span>{error}</span></div>
                            </motion.div>
                        )}
                    </AnimatePresence>
                    <AnimatePresence>
                        {saveSuccess && (
                            <motion.div initial={{ opacity: 0, y: -8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -8 }} role="status" className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-4">
                                <div className="flex items-center gap-3 text-emerald-600 dark:text-emerald-400"><Check className="h-5 w-5" /><span>Configuration saved successfully!</span></div>
                            </motion.div>
                        )}
                    </AnimatePresence>
                    <AnimatePresence>
                        {latencyWarnings.length > 0 && (
                            <motion.div initial={{ opacity: 0, y: -8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -8 }} className="space-y-2">
                                {latencyWarnings.map((w, i) => (
                                    <div key={i} className="flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-sm text-amber-700 dark:text-amber-300"><span className="mt-0.5 shrink-0">⚠</span><span>{w}</span></div>
                                ))}
                            </motion.div>
                        )}
                    </AnimatePresence>

                    <AnimatePresence mode="wait">
                    {pipelineMode === "realtime" ? (
                        <div key="realtime" className="space-y-4">
                            {/* Save lives in the Test LLM card header in cascaded mode;
                                that card doesn't render here and RealtimeControls owns
                                its own header, so Save sits in a slim right-aligned row
                                above it (the button carries ml-auto). */}
                            <div className="flex">{saveConfigButton("ml-auto flex px-4 py-2")}</div>
                            <RealtimeControls config={config} catalog={providers?.realtime} onChange={setConfig}
                                onPreview={(voice) => { void handlePreviewVoiceById(voice, { provider: "realtime" }); }}
                                previewing={Boolean(previewingVoiceId) || !canEdit} />
                        </div>
                    ) : (
                        <motion.div key="cascaded" initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -8 }} transition={{ duration: 0.25 }}>
                    {/* Configuration grid — balanced 12-col so small cards pair up
                        instead of each taking a full-width row. */}
                    <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
                    {/* LLM */}
                    <Card delay={0.05} className="xl:col-span-7">
                        <SectionHeader icon={<Cpu className="h-5 w-5" />} title="LLM Model" subtitle={providers?.llm.providers?.join(" / ") || "Groq"} />
                        <div className="grid gap-5 lg:grid-cols-[1fr_auto]">
                            <div className="space-y-3">
                                <label htmlFor="ai-options-llm-model" className="block text-sm font-medium text-muted-foreground">Model</label>
                                <Select
                                    id="ai-options-llm-model"
                                    ariaLabel="Model"
                                    value={config.llm_model}
                                    onChange={(next) => {
                                        const picked = providers?.llm.models.find((m) => m.id === next);
                                        setConfig({ ...config, llm_model: next, llm_provider: (picked?.provider as typeof config.llm_provider) || config.llm_provider });
                                    }}
                                    ariaInvalid={llmModelUnavailable}
                                    ariaDescribedBy={llmModelUnavailable ? "ai-options-llm-model-warning" : undefined}
                                    valueTitle
                                    selectClassName={sharedSelectCls}
                                >
                                    {llmModelUnavailable && (
                                        <option value={config.llm_model} disabled>
                                            {`[${capitalizeProviderId(config.llm_provider)}] ${config.llm_model} (currently unavailable)`}
                                        </option>
                                    )}
                                    {providers?.llm.models.map((model) => (
                                        <option key={model.id} value={model.id}>{model.provider ? `[${capitalizeProviderId(model.provider)}] ${model.name}` : model.name}</option>
                                    ))}
                                </Select>
                                {llmModelUnavailable && (
                                    <div id="ai-options-llm-model-warning" role="status" className="flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-xs text-amber-700 dark:text-amber-300">
                                        <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
                                        <p>
                                            The saved model <span className="break-all font-semibold">{config.llm_model}</span> is not in the current provider catalog. Its value has been preserved; choose an available model to replace it.
                                        </p>
                                    </div>
                                )}
                                {llmModelInfo && (
                                    <div className="rounded-lg border border-border bg-muted/40 p-3">
                                        <p className="text-sm text-foreground">{llmModelInfo.description}</p>
                                        <p className="mt-1 text-xs text-muted-foreground">Speed: {llmModelInfo.speed ?? "n/a"}</p>
                                    </div>
                                )}
                            </div>
                            <div
                                role="button"
                                tabIndex={0}
                                aria-pressed={llmDialsHidden}
                                aria-label={llmDialsHidden ? "Show creativity and max length dials" : "Hide creativity and max length dials"}
                                onClick={() => setLlmDialsHidden((hidden) => !hidden)}
                                onKeyDown={(e) => {
                                    if (e.key !== "Enter" && e.key !== " ") return;
                                    e.preventDefault();
                                    setLlmDialsHidden((hidden) => !hidden);
                                }}
                                className="relative grid w-full cursor-pointer grid-cols-2 place-items-center gap-2 rounded-xl border border-border bg-muted/30 px-2 py-2 outline-none focus-visible:ring-2 focus-visible:ring-emerald-500 focus-visible:ring-offset-2 focus-visible:ring-offset-background sm:w-[274px] sm:justify-self-center sm:gap-4 sm:px-4"
                            >
                                <div className={llmDialsHidden ? "contents invisible" : "contents"} onClick={(e) => e.stopPropagation()}>
                                    <RadialKnob
                                        disabled={!canEdit}
                                        label="Temp" value={config.llm_temperature}
                                        min={0} max={2} step={0.1}
                                        format={(v) => v.toFixed(1)} hint="creativity"
                                        onChange={(v) => setConfig({ ...config, llm_temperature: v })}
                                        tip={
                                            <>
                                                <strong>Creativity</strong> — how much the agent varies its wording.
                                                <br />
                                                <strong>Lower</strong> is more consistent and predictable: it says
                                                nearly the same thing each time.
                                                <br />
                                                <strong>Higher</strong> is more varied, but more likely to
                                                improvise something wrong.
                                                <br />
                                                Validate the selected model with your campaign. Knowledge checks
                                                and caller confirmation remain required at every setting.
                                                Nothing is changed for you — the dial stays where you put it.
                                            </>
                                        }
                                    />
                                    <RadialKnob
                                        disabled={!canEdit}
                                        label="Tokens" value={config.llm_max_tokens}
                                        min={50} max={5000} step={50} hint="max length"
                                        onChange={(v) => setConfig({ ...config, llm_max_tokens: v })}
                                        tip={
                                            <>
                                                <strong>Tokens</strong> are pieces of text — roughly ¾ of a word
                                                each — counted across what the agent reads and what it says.
                                                <br />
                                                A higher limit allows longer replies, but usually costs more and
                                                can add latency before the caller hears anything.
                                                <br />
                                                On a phone call, replies should normally stay <strong>short</strong>;
                                                a long monologue is worse than a brief answer even when it is
                                                correct.
                                            </>
                                        }
                                    />
                                </div>
                                {llmDialsHidden && (
                                    <div className="pointer-events-none absolute inset-0 flex items-center justify-center" aria-hidden>
                                        <Eye className="h-6 w-6 text-muted-foreground" />
                                    </div>
                                )}
                            </div>
                            {(() => {
                                const advice = temperatureAdvice(config.llm_temperature);
                                const toneCls: Record<string, string> = {
                                    good: "border-emerald-500/40 bg-emerald-500/10 text-emerald-800 dark:text-emerald-300",
                                    ok: "border-border bg-muted/40 text-muted-foreground",
                                    warn: "border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-300",
                                    bad: "border-red-500/40 bg-red-500/10 text-red-700 dark:text-red-300",
                                };
                                return (
                                    <div className={`rounded-lg border p-2.5 text-xs ${toneCls[advice.tone]}`}>
                                        <span className="font-semibold">
                                            Temp {config.llm_temperature.toFixed(1)} · {advice.band}{advice.recommended ? " ✓" : ""}
                                        </span>
                                        <span className="mt-0.5 block opacity-90">{advice.message}</span>
                                    </div>
                                );
                            })()}
                        </div>
                    </Card>

                    {/* STT engine */}
                    <Card delay={0.08} className="xl:col-span-5">
                        <SectionHeader icon={<Mic className="h-5 w-5" />} title="Speech-to-Text" subtitle="The engine that hears the caller" />
                        <div className="space-y-3">
                            <label htmlFor="ai-options-stt-engine" className="block text-sm font-medium text-muted-foreground">Engine</label>
                            <Select
                                id="ai-options-stt-engine"
                                ariaLabel="Engine"
                                value={config.stt_engine}
                                onChange={(next) => setConfig({ ...config, stt_engine: next,
                                    ...(next === "assemblyai" ? {
                                        stt_provider: "assemblyai", stt_model: "universal-3-6-pro", stt_language: "en",
                                        assemblyai_settings: config.assemblyai_settings ?? { mode: "balanced" },
                                    } : {
                                        stt_provider: "deepgram", stt_model: next === "deepgram_nova" ? "nova-3" : "flux-general-en",
                                        // AssemblyAI forces English; leaving it must restore the saved language.
                                        stt_language: configQuery.data?.stt_language ?? config.stt_language,
                                    }),
                                })}
                                selectClassName={sharedSelectCls}
                            >
                                {!sttEngines.some((engine) => engine.id === config.stt_engine) && <option value={config.stt_engine}>{config.stt_engine} (saved selection)</option>}
                                {sttEngines.map((eng) => (
                                    <option key={eng.id} value={eng.id} disabled={eng.available === false}>{`${eng.name}${eng.is_preview ? " (beta)" : ""}${eng.available === false ? " (unavailable)" : ""}`}</option>
                                ))}
                            </Select>
                            {sttEngineInfo && (
                                <div className="rounded-lg border border-border bg-muted/40 p-3">
                                    <p className="text-sm text-foreground">{sttEngineInfo.description}</p>
                                    <p className="mt-1 text-xs text-muted-foreground">Turn detection: {sttEngineInfo.speed ?? "n/a"}</p>
                                    {sttEngineInfo.available === false && <p role="status" className="mt-2 text-xs text-amber-600 dark:text-amber-300">{sttEngineInfo.unavailable_reason || "This transcription engine is currently unavailable."}</p>}
                                </div>
                            )}
                            {sttEngines.filter((engine) => engine.available === false && engine.id !== config.stt_engine).map((engine) => <p key={engine.id} className="text-xs text-muted-foreground">{engine.name}: {engine.unavailable_reason || "currently unavailable"}</p>)}
                            {config.stt_engine === "assemblyai" && <AssemblyAIControls value={config.assemblyai_settings} onChange={(next) => setConfig({ ...config, assemblyai_settings: next })} />}
                        </div>
                    </Card>

                    {/* TTS */}
                    <Card delay={0.1} className="xl:col-span-12">
                        <SectionHeader
                            icon={<Volume2 className="h-5 w-5" />}
                            title={`TTS Voice · ${filteredVoices.length}`}
                            subtitle="Pick a provider, accent, and voice"
                            right={
                                <div className="flex items-center gap-2">
                                    {ttsProvider === "elevenlabs" && (
                                        <button
                                            onClick={() => setCloneOpen(true)}
                                            disabled={!canEdit}
                                            className="flex items-center gap-1 rounded-lg border border-emerald-600/40 px-2.5 py-1 text-xs font-semibold text-emerald-700 hover:bg-emerald-50 dark:text-emerald-300 dark:hover:bg-emerald-950/40"
                                            title="Clone a voice with ElevenLabs"
                                        >
                                            <Sparkles className="h-3.5 w-3.5" /> Clone a voice
                                        </button>
                                    )}
                                    <Segmented size="sm" value={ttsProvider} onChange={selectProvider}
                                        options={availableTtsProviders.map((p) => ({ value: p, label: <span className="capitalize">{p} <span className="opacity-60">({voices.filter((v) => v.provider === p).length})</span></span> }))} />
                                </div>
                            }
                        />

                        <p className="mb-4 text-xs text-muted-foreground sm:text-sm">This is the default for new campaigns. A campaign that already has its own voice keeps it; change it on the campaign, or use Apply to campaigns after saving.</p>

                        <div className={`mb-4 grid gap-3 ${showAccentFilter ? "sm:grid-cols-2" : ""}`}>
                            <div>
                                <label htmlFor="tts-model" className="mb-1.5 block text-sm font-medium text-muted-foreground">TTS Model</label>
                                <Select id="tts-model" ariaLabel="TTS model" value={config.tts_model} onChange={(next) => setConfig({ ...config, tts_model: next })} selectClassName={sharedSelectCls}>
                                    {!ttsModelsForSelectedProvider.some((model) => model.id === config.tts_model) && (
                                        <option value={config.tts_model}>{config.tts_model} (currently unavailable)</option>
                                    )}
                                    {ttsModelsForSelectedProvider.map((model) => (<option key={model.id} value={model.id}>{model.name}</option>))}
                                </Select>
                            </div>
                            {showAccentFilter && (
                                <div>
                                    <label className="mb-1.5 block text-sm font-medium text-muted-foreground">Accent</label>
                                    <Segmented size="sm" value={accentFilter} onChange={(v) => setAccentFilter(v as "All" | AccentBucket)}
                                        options={[{ value: "All", label: "All" }, ...accentBuckets.map((b) => ({ value: b, label: <span>{ACCENT_META[b].flag} {ACCENT_META[b].label}</span> }))]} />
                                </div>
                            )}
                        </div>

                        {ttsModelInfo && (
                            <div className="mb-4 rounded-lg border border-border bg-muted/40 p-3">
                                <p className="text-sm text-foreground">{ttsModelInfo.description}</p>
                                <p className="mt-1 text-xs text-muted-foreground">Speed: {ttsModelInfo.speed || "n/a"}</p>
                            </div>
                        )}

                        {!voicesQuery.isLoading && !voicesQuery.isError && !voices.some((voice) => voice.id === config.tts_voice_id && voice.provider === config.tts_provider) && (
                            <p role="status" className="mb-4 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm">
                                Saved voice {config.tts_voice_id} is currently unavailable in the catalog. Reload the catalog or select a voice explicitly. Your saved selection has been kept.
                            </p>
                        )}

                        {/* Voice grid — compact */}
                        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5">
                            {voicesQuery.isLoading ? (
                                <div className="col-span-full"><LoadingState /></div>
                            ) : voicesQuery.isError ? (
                                <div className="col-span-full"><ErrorState requestId={failedReadRequestId(voicesQuery.error)} message={(voicesQuery.error as { code?: unknown } | null)?.code === "timeout" ? "Voices took too long to load. Reload to fetch them." : "Voices could not be loaded."} onRetry={() => void voicesQuery.refetch()} /></div>
                            ) : filteredVoices.length === 0 && (
                                <div className="col-span-full rounded-lg border border-red-500/30 bg-red-500/10 p-4 text-sm text-red-700 dark:text-red-400">
                                    {ttsProvider === "elevenlabs" && elevenLabsError
                                        ? <><span className="font-semibold">ElevenLabs API error:</span>{" "}{elevenLabsError.includes("401") ? "API key invalid/expired. Update ELEVENLABS_API_KEY and restart the server." : elevenLabsError}</>
                                        : `No voices available for "${ttsProvider}". Check the provider key and reload.`}
                                </div>
                            )}
                            {filteredVoices.map((voice) => {
                                const selected = config.tts_voice_id === voice.id;
                                const bucket = detectAccent(voice.accent, voice.language);
                                const ac = voice.accent_color || ACCENT;
                                const isPlaying = previewingVoiceId === voice.id;
                                return (
                                    <motion.button
                                        type="button"
                                        key={voice.id}
                                        onClick={() => setConfig({
                                            ...config,
                                            tts_voice_id: voice.id,
                                            tts_provider: voice.provider,
                                            tts_model: voice.provider === config.tts_provider ? config.tts_model : getDefaultTtsModel(voice.provider, providers),
                                            tts_sample_rate: voice.provider === config.tts_provider ? config.tts_sample_rate : getDefaultTtsSampleRate(voice.provider),
                                        })}
                                        whileHover={{ y: -2 }}
                                        className={`relative rounded-xl border p-2.5 text-left transition-colors ${selected ? "border-emerald-500 bg-emerald-500/10 ring-1 ring-emerald-500/40" : "border-border bg-background hover:border-emerald-500/40 hover:bg-muted/50"}`}
                                    >
                                        <span
                                            role="button"
                                            tabIndex={0}
                                            onClick={(e) => { e.stopPropagation(); handlePreviewVoiceById(voice.id); }}
                                            onKeyDown={(e) => { if (e.key === "Enter") { e.stopPropagation(); handlePreviewVoiceById(voice.id); } }}
                                            className="absolute right-2 top-2 grid h-7 w-7 place-items-center rounded-full transition-transform hover:scale-110"
                                            style={{ backgroundColor: ac + "22" }}
                                            aria-label="Preview voice"
                                            aria-disabled={!canEdit}
                                        >
                                            {isPlaying ? <Equalizer active color={ac} /> : <Play className="h-3.5 w-3.5" style={{ color: ac }} />}
                                        </span>
                                        <div className="pr-8">
                                            <p className="truncate text-sm font-medium text-foreground">{getDisplayVoiceName(voice)}</p>
                                            <p className="mt-0.5 line-clamp-2 text-xs text-muted-foreground">{voice.description}</p>
                                            <div className="mt-2 flex flex-wrap gap-1">
                                                <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground" title={`${ACCENT_META[bucket].label} accent`}>{ACCENT_META[bucket].flag} {ACCENT_META[bucket].label}</span>
                                                {voice.gender && (
                                                    <span className={`rounded px-1.5 py-0.5 text-[11px] ${voice.gender === "female" ? "bg-pink-500/15 text-pink-500" : "bg-blue-500/15 text-blue-500"}`}>{voice.gender}</span>
                                                )}
                                            </div>
                                        </div>
                                        {selected && <Check className="absolute bottom-2 right-2 h-4 w-4 text-emerald-500" />}
                                    </motion.button>
                                );
                            })}
                        </div>

                        {(() => {
                            const selectedVoice = voices.find((v) => v.id === config.tts_voice_id);
                            if (!selectedVoice || selectedVoice.provider !== ttsProvider) return null;
                            const ac = selectedVoice.accent_color || ACCENT;
                            const isPlaying = previewingVoiceId === selectedVoice.id;
                            return (
                                <div className="mt-4 flex items-center gap-3 rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-3.5">
                                    <div className="grid h-10 w-10 place-items-center rounded-full" style={{ backgroundColor: ac + "2a" }}><Volume2 className="h-5 w-5" style={{ color: ac }} /></div>
                                    <div className="min-w-0 flex-1">
                                        <p className="truncate text-sm font-medium text-foreground">{getDisplayVoiceName(selectedVoice)}</p>
                                        <p className="truncate text-xs text-muted-foreground">{selectedVoice.description}</p>
                                    </div>
                                    <button onClick={() => handlePreviewVoiceById(selectedVoice.id)} disabled={isPlaying || !canEdit} className="flex items-center gap-2 rounded-lg bg-emerald-700 px-4 py-2 text-sm font-medium text-white transition hover:bg-emerald-800 disabled:opacity-60">
                                        {isPlaying ? <Equalizer active color="#fff" /> : <Play className="h-4 w-4" />}<span>Preview</span>
                                    </button>
                                </div>
                            );
                        })()}
                    </Card>

                    {/* Latency */}
                    <Card delay={0.15} className="xl:col-span-5">
                        <SectionHeader icon={<Zap className="h-5 w-5" />} title="Latency Metrics" subtitle="Real-time pipeline performance"
                            right={
                                <button onClick={handleRunBenchmark} disabled={benchmarking || !canEdit} className="flex items-center gap-2 rounded-lg bg-emerald-700 px-4 py-2 font-medium text-white transition hover:bg-emerald-800 disabled:opacity-50">
                                    {benchmarking ? <RefreshCw className="h-4 w-4 animate-spin" /> : <Zap className="h-4 w-4" />}<span>Run Benchmark</span>
                                </button>
                            }
                        />
                        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-2 2xl:grid-cols-3">
                            {([
                                ["LLM First Token", latencyMetrics.llm_first_token_ms],
                                ["LLM Total", latencyMetrics.llm_total_ms],
                                ["TTS First Audio", latencyMetrics.tts_first_audio_ms],
                                ["TTS Total", latencyMetrics.tts_total_ms],
                                ["Total Pipeline", latencyMetrics.total_pipeline_ms],
                            ] as const).map(([label, val], i) => (
                                <motion.div key={label} initial={{ opacity: 0, scale: 0.95 }} animate={{ opacity: 1, scale: 1 }} transition={{ delay: 0.04 * i }} whileHover={{ y: -2 }} className="rounded-xl border border-border bg-muted/30 p-4 text-center">
                                    <p className="text-2xl font-bold tabular-nums text-emerald-500">{val !== undefined ? val.toFixed(0) : "—"}</p>
                                    <p className="mt-1 text-xs text-muted-foreground">{label} <span>(ms)</span></p>
                                </motion.div>
                            ))}
                        </div>
                    </Card>

                    {/* Voice tuning */}
                    <Card delay={0.2} className="xl:col-span-7">
                        <SectionHeader icon={<SlidersHorizontal className="h-5 w-5" />} title="Voice tuning" subtitle="Optional · falls back to defaults when unset" />
                        <p className="mb-4 text-xs text-muted-foreground">Conversational rhythm tuning for this tenant. Each field is optional — “Reset to default” clears the override. Changes apply on the next call after Save.</p>
                        {config && (() => {
                            const fluxActive = config.stt_engine === "deepgram_flux" && ["en", "en-us", "en-gb", "en-au", "en-in", "en-nz"].includes(config.stt_language.toLowerCase());
                            const tuning = config.voice_tuning ?? {};
                            const eot = tuning.stt_eot_threshold;
                            const timeout = tuning.stt_eot_timeout_ms;
                            const eager = tuning.stt_eager_eot_threshold;
                            const eagerExplicit = "stt_eager_eot_threshold" in tuning;
                            const minConf = tuning.turn_0_min_confidence;
                            const minChars = tuning.turn_0_min_alpha_chars;
                            const resetLink = "inline-block px-1 py-1 -mx-1 -my-1 text-[11px] text-muted-foreground underline hover:text-foreground";
                            const rangeCls = "mt-1 w-full accent-emerald-500";
                            const numCls = "mt-1 w-full rounded border border-border bg-background px-3 py-2 text-sm text-foreground";
                            return (
                                <div className="grid gap-5 md:grid-cols-2">
                                    {!fluxActive && <p className="md:col-span-2 text-xs text-muted-foreground">Flux turn-detection controls apply only to Flux English calls. Saved overrides are kept for Flux calls.</p>}
                                    <fieldset disabled={!fluxActive} aria-label="Flux turn detection" className="contents disabled:opacity-50">
                                    <div>
                                        <div className="flex items-center justify-between text-xs"><span className="font-medium text-foreground">End-of-turn confidence <span className="ml-1 text-muted-foreground">default 0.85</span></span><span className="font-mono text-emerald-500">{eot !== undefined ? eot.toFixed(2) : "—"}</span></div>
                                        <input aria-label="Flux end-of-turn confidence" type="range" min={0.5} max={0.9} step={0.05} value={eot ?? 0.85} onChange={(e) => updateVoiceTuningField("stt_eot_threshold", parseFloat(e.target.value))} className={rangeCls} />
                                        {eot !== undefined && <button type="button" onClick={() => resetVoiceTuningField("stt_eot_threshold")} className={resetLink}>Reset to default</button>}
                                    </div>
                                    <div>
                                        <div className="flex items-center justify-between text-xs"><span className="font-medium text-foreground">End-of-turn silence timeout (ms) <span className="ml-1 text-muted-foreground">default 500</span></span><span className="font-mono text-emerald-500">{timeout !== undefined ? timeout : "—"}</span></div>
                                        <input aria-label="Flux silence timeout" type="number" min={500} max={10000} step={100} value={timeout ?? 500} onChange={(e) => { const v = parseInt(e.target.value, 10); if (!Number.isNaN(v)) updateVoiceTuningField("stt_eot_timeout_ms", v); }} className={numCls} />
                                        {timeout !== undefined && <button type="button" onClick={() => resetVoiceTuningField("stt_eot_timeout_ms")} className={resetLink}>Reset to default</button>}
                                    </div>
                                    <div>
                                        <div className="flex items-center justify-between text-xs"><span className="font-medium text-foreground">Eager-mode threshold <span className="ml-1 text-muted-foreground">default 0.7</span></span><span className="font-mono text-emerald-500">{!eagerExplicit ? "—" : eager === null ? "disabled" : (eager as number).toFixed(2)}</span></div>
                                        <input aria-label="Flux eager threshold" type="range" min={0.3} max={0.9} step={0.05} value={(eager ?? 0.7) as number} onChange={(e) => updateVoiceTuningField("stt_eager_eot_threshold", parseFloat(e.target.value))} disabled={eager === null} className={`${rangeCls} disabled:opacity-40`} />
                                        <div className="mt-1 flex flex-wrap items-center gap-3">
                                            <label className="flex cursor-pointer items-center gap-1 px-1 py-1 -mx-1 -my-1 text-[11px] text-muted-foreground"><input type="checkbox" checked={eager === null} onChange={(e) => updateVoiceTuningField("stt_eager_eot_threshold", e.target.checked ? null : 0.7)} className="accent-emerald-500" />Disable eager mode</label>
                                            {eagerExplicit && <button type="button" onClick={() => resetVoiceTuningField("stt_eager_eot_threshold")} className={resetLink}>Reset to default</button>}
                                        </div>
                                    </div>
                                    </fieldset>
                                    <div>
                                        <div className="flex items-center justify-between text-xs"><span id="turn-0-min-confidence-label" className="font-medium text-foreground">Turn-0 minimum confidence <span className="ml-1 text-muted-foreground">default 0.4</span></span><span className="font-mono text-emerald-500">{minConf !== undefined ? minConf.toFixed(2) : "—"}</span></div>
                                        <input type="range" aria-labelledby="turn-0-min-confidence-label" min={0} max={1} step={0.05} value={minConf ?? 0.4} onChange={(e) => updateVoiceTuningField("turn_0_min_confidence", parseFloat(e.target.value))} className={rangeCls} />
                                        {minConf !== undefined && <button type="button" onClick={() => resetVoiceTuningField("turn_0_min_confidence")} className={resetLink}>Reset to default</button>}
                                    </div>
                                    <div>
                                        <div className="flex items-center justify-between text-xs"><span id="turn-0-min-alpha-chars-label" className="font-medium text-foreground">Turn-0 minimum alpha chars <span className="ml-1 text-muted-foreground">default 2</span></span><span className="font-mono text-emerald-500">{minChars !== undefined ? minChars : "—"}</span></div>
                                        <input type="number" aria-labelledby="turn-0-min-alpha-chars-label" min={1} max={10} step={1} value={minChars ?? 2} onChange={(e) => { const v = parseInt(e.target.value, 10); if (!Number.isNaN(v)) updateVoiceTuningField("turn_0_min_alpha_chars", v); }} className={numCls} />
                                        {minChars !== undefined && <button type="button" onClick={() => resetVoiceTuningField("turn_0_min_alpha_chars")} className={resetLink}>Reset to default</button>}
                                    </div>
                                </div>
                            );
                        })()}
                    </Card>

                    {/* Test LLM */}
                    <Card delay={0.25} className="xl:col-span-12">
                        <SectionHeader icon={<MessageSquare className="h-5 w-5" />} title="Test LLM" subtitle="Send a message to the selected model" right={saveConfigButton("ml-auto hidden md:flex px-4 py-2")} />
                        <div className="space-y-4">
                            <div className="flex flex-col gap-3 sm:flex-row">
                                <input type="text" aria-label="Send a message to the selected model" value={testMessage} onChange={(e) => setTestMessage(e.target.value)} onKeyDown={(e) => e.key === "Enter" && handleTestLLM()} placeholder="Type a message to test the LLM…" className="flex-1 rounded-lg border border-border bg-background px-4 py-2.5 text-sm text-foreground placeholder:text-muted-foreground outline-none transition focus:border-emerald-500 focus:ring-1 focus:ring-emerald-500/40" />
                                <button onClick={handleTestLLM} disabled={testing || !canEdit || !testMessage.trim()} className="flex items-center justify-center gap-2 rounded-lg bg-emerald-700 px-6 py-2.5 font-medium text-white transition hover:bg-emerald-800 disabled:opacity-50">{testing ? <RefreshCw className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}<span>Send</span></button>
                                {saveConfigButton("flex md:hidden w-full sm:w-auto justify-center px-6 py-2.5")}
                            </div>
                            {testResponse && <div className="rounded-lg border border-border bg-muted/40 p-4"><p className="whitespace-pre-wrap text-sm text-foreground">{testResponse}</p></div>}
                        </div>
                    </Card>
                    </div>
                        </motion.div>
                    )}
                    </AnimatePresence>

                </fieldset>
            )}
            <ApplyToCampaignsModal open={!!applyModal} provider={applyModal?.provider ?? ""} voiceId={applyModal?.voiceId ?? ""} voiceLabel={applyModal?.voiceLabel} onClose={() => setApplyModal(null)} />
            <VoiceCloneModal
                open={cloneOpen}
                onClose={() => setCloneOpen(false)}
                onCloned={({ voiceId, name }) => {
                    void queryClient.invalidateQueries({ queryKey: aiOptionsKeys.voices(scope) });
                    // Offer the new clone to campaigns right away (existing Apply pop-up).
                    setCloneOpen(false);
                    setApplyModal({ provider: "elevenlabs", voiceId, voiceLabel: name });
                }}
            />
        </DashboardLayout>
    );
}
