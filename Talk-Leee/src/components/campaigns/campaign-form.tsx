"use client";

/*
 * Shared campaign-form component used by both:
 *   - /campaigns/new        (mode="create")
 *   - /campaigns/[id]/edit  (mode="edit", with initialData prefill)
 *
 * The two routes render the EXACT same UI — voice cards, persona radios,
 * persona-specific slot fields, additional-instructions textarea — so a
 * user editing a campaign sees the same screen they used to create it,
 * with every field pre-populated from the saved record.
 *
 * Field ↔ backend mapping is one-to-one with `CampaignCreateRequest` /
 * `CampaignUpdateRequest` on the backend; the submit handler dispatches
 * to `dashboardApi.createCampaign` or `dashboardApi.updateCampaign` based
 * on `mode`.
 */

import { useState, useEffect, useLayoutEffect, useRef } from "react";
import { useRouter } from "next/navigation";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select } from "@/components/ui/select";
import { dashboardApi, isCampaignVersionConflict, PersonaType, type CampaignCallingSchedule } from "@/lib/dashboard-api";
import { CampaignVersionConflictNotice } from "@/components/campaigns/campaign-version-conflict";
import { confirmLeave, useUnsavedChangesGuard } from "@/lib/unsaved-changes";
import { DraftRestoredNotice } from "@/components/campaigns/draft-restored-notice";
import { guidanceBudgetStatus } from "@/lib/campaign-guidance";
import {
    buildCampaignBrief,
    campaignBriefDraft,
    campaignBriefGuidanceText,
    campaignBriefValidation,
    type CampaignBrief,
    type CampaignBriefDraft,
} from "@/lib/campaign-brief";
import {
    AGENT_NAMES_OVERFLOW_TEXT,
    MAX_BRIEF_NAME_LENGTH,
    PERSONAS,
    PersonaSpec,
    SlotDef,
    agentNamesOverflow,
    isRecommendedVoiceForPersona,
    parseAgentNames,
    parseKvList,
    parseList,
    representativeNameTooLong,
} from "@/lib/campaign-personas";
import { conflictingNames, pruneGenders } from "@/components/campaigns/agent-name-gender";
import { CampaignBriefFields } from "@/components/campaigns/campaign-brief-fields";
import { CallingScheduleEditor } from "@/components/campaigns/calling-schedule-editor";
import { callingSchedulePayload, defaultCallingSchedule } from "@/lib/calling-schedule-text";
import { callingHoursInverted, HOURS_ORDER_ERROR } from "@/lib/calling-window";
import { PromptLayerPreview } from "@/components/campaigns/prompt-layer-preview";
import { OpeningBoxText, OpeningNotes } from "@/components/campaigns/opening-first-words";
import {
    CampaignLeadFieldsPicker,
    useCampaignLeadFieldDraft,
} from "@/components/campaigns/campaign-lead-fields";
import { aiOptionsApi, AIProviderConfig, VoiceInfo } from "@/lib/ai-options-api";
import { leadDetailsApi, type CampaignLeadField } from "@/lib/lead-details-api";
import { captureException } from "@/lib/monitoring";
import { ChevronDown, Loader2, Play, RefreshCw, Square, Volume2, Check } from "lucide-react";
import { motion } from "framer-motion";

/**
 * Browser-only draft retention for `draftStorageKey` callers:
 * `/inbound-campaigns/new` step 1 (see that page for the key scheme) and,
 * since QA F1-22, outbound `/campaigns/new` (one key per account). The edit
 * routes pass no key: every read/write below is a no-op without one.
 */
import { CampaignVoiceSettings, type CampaignVoiceSettingsValue } from "@/components/realtime/campaign-settings";

type CampaignFormDraft = {
    voiceSelection?: CampaignVoiceSettingsValue;
    name: string;
    description: string;
    system_prompt: string;
    voice_id: string;
    goal: string;
    personaType: PersonaType;
    companyName: string;
    agentNamesRaw: string;
    slotValues: Record<string, string>;
    briefDraft: CampaignBriefDraft;
    leadFields: CampaignLeadField[] | null;
    /** The outbound calling schedule as shown (absent in older drafts). */
    schedule?: CampaignCallingSchedule;
    /**
     * Set once `dashboardApi.createCampaign` succeeds, so a later failure (in
     * lead-field save) can retry against the same row instead of creating a
     * duplicate. Persisting it here means that retry still works after a
     * real navigation away and back, not just in-place.
     */
    createdCampaignId: string | null;
};

function readFormDraft(key: string | undefined): Partial<CampaignFormDraft> | null {
    if (!key || typeof window === "undefined") return null;
    try {
        const raw = window.sessionStorage.getItem(key);
        if (!raw) return null;
        const parsed: unknown = JSON.parse(raw);
        return parsed && typeof parsed === "object" ? (parsed as Partial<CampaignFormDraft>) : null;
    } catch {
        return null;
    }
}

function clearFormDraft(key: string | undefined): void {
    if (!key || typeof window === "undefined") return;
    try {
        window.sessionStorage.removeItem(key);
    } catch {
        // Storage unavailable: nothing was kept.
    }
}

/** A kept draft worth announcing: something the user typed. */
function formDraftHasContent(draft: Partial<CampaignFormDraft> | null): boolean {
    return Boolean(draft && (
        draft.name?.trim() || draft.description?.trim() || draft.system_prompt?.trim() || draft.goal?.trim()
        || draft.companyName?.trim() || draft.agentNamesRaw?.trim() || draft.createdCampaignId
    ));
}

function writeFormDraft(key: string | undefined, draft: CampaignFormDraft): void {
    if (!key || typeof window === "undefined") return;
    try {
        window.sessionStorage.setItem(key, JSON.stringify(draft));
    } catch {
        // Storage unavailable or over quota — degrade to the pre-existing,
        // non-persisted behaviour instead of failing the form.
    }
}

export type CampaignFormMode = "create" | "edit";

export interface CampaignFormInitial {
    voiceSelection?: CampaignVoiceSettingsValue;
    name: string;
    description: string;
    system_prompt: string;
    voice_id: string;
    goal: string;
    persona_type: PersonaType;
    company_name: string;
    agent_names: string[];
    /** Optional per-name gender ("male"|"female") to match the voice. */
    agent_name_genders?: Record<string, string>;
    /** Persona-specific slot values — keyed by slot.key. */
    slots: Record<string, string>;
    campaign_brief?: CampaignBrief;
    /** Saved outbound calling schedule (`calling_config`); null when none is saved. */
    calling_schedule?: CampaignCallingSchedule | null;
    /** The version (`updated_at`) the edit page read; a stale save is refused (QA H7). */
    updated_at?: string | null;
}

interface Props {
    mode: CampaignFormMode;
    /** Required when `mode === "edit"`; ignored otherwise. */
    campaignId?: string;
    /** Pre-fill values; defaults to an empty form when omitted. */
    initialData?: CampaignFormInitial;
    /** Where to go after a successful CREATE; defaults to the campaign page. */
    afterCreateHref?: (campaignId: string) => string;
    /** 2026-09-09: create the campaign born inbound (same options, same form).
     *  In edit mode it is the saved direction: only an outbound campaign
     *  carries the calling schedule editor (inbound hours live elsewhere). */
    direction?: "outbound" | "inbound";
    /**
     * When set, the fields below are mirrored to sessionStorage under this
     * key so a real navigation away and back (not just an in-place retry)
     * does not lose them. Owned and generated by the caller — see
     * `app/inbound-campaigns/new/page.tsx`. Omitted for outbound creation and
     * for edit mode, which keep today's non-persisted behaviour.
     */
    draftStorageKey?: string;
    /** Offered when a kept draft came back; the caller discards it and remounts. */
    onStartOver?: () => void;
}

const EMPTY_INITIAL: CampaignFormInitial = {
    name: "",
    description: "",
    system_prompt: "",
    voice_id: "",
    goal: "",
    persona_type: "lead_gen",
    company_name: "",
    agent_names: [],
    slots: {},
};

export function CampaignForm({ mode, campaignId, initialData, afterCreateHref, direction = "outbound", draftStorageKey, onStartOver }: Props) {
    const router = useRouter();
    const isEdit = mode === "edit";
    const seed = initialData ?? EMPTY_INITIAL;

    // Read once on mount; re-renders never re-read this, only re-write it.
    // Never applies in edit mode — edit always seeds from `initialData`.
    const [restoredDraft] = useState<Partial<CampaignFormDraft> | null>(() => (isEdit ? null : readFormDraft(draftStorageKey)));

    const [submitting, setSubmitting] = useState(false);
    const [error, setError] = useState("");
    // The fields the banner's message is about (set with that message at save
    // time), so the banner is tied to them for as long as it still shows it.
    const [errorFields, setErrorFields] = useState<{ message: string; fields: string[] } | null>(null);
    const fieldError = (message: string, fields: string[]) => {
        setError(message);
        setErrorFields({ message, fields });
    };
    const bannerTie = (field: string) => (
        error && errorFields?.message === error && errorFields.fields.includes(field)
            ? { "aria-invalid": true, "aria-describedby": "campaign-form-error" }
            : {}
    );
    // Edit: the version this form last read or wrote, and whether a save was
    // refused because someone else saved in between (QA H7 / F3-03).
    const [version, setVersion] = useState<string | null>(initialData?.updated_at ?? null);
    const [conflict, setConflict] = useState(false);
    // If campaign creation succeeds but saving lead-field policy fails, retry
    // against the created id instead of creating a duplicate campaign.
    const [createdCampaignId, setCreatedCampaignId] = useState<string | null>(() => (
        typeof restoredDraft?.createdCampaignId === "string" ? restoredDraft.createdCampaignId : null
    ));
    const leadFields = useCampaignLeadFieldDraft(isEdit ? campaignId : undefined);

    // Applies the restored lead-field selection once; `restoredDraft` itself
    // never changes after mount, so this never fires again.
    useEffect(() => {
        if (restoredDraft?.leadFields) {
            leadFields.setFields(restoredDraft.leadFields);
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps -- one-time restore, deliberately not re-run when leadFields/restoredDraft identity changes
    }, []);

    const [voiceSelection, setVoiceSelection] = useState<CampaignVoiceSettingsValue>(restoredDraft?.voiceSelection ?? initialData?.voiceSelection ?? {});
    // Outbound calling schedule. Create starts from the browser-local defaults
    // (every shown value is sent); edit shows ONLY what is saved, nothing implied.
    const [schedule, setSchedule] = useState<CampaignCallingSchedule>(() => (
        isEdit ? (initialData?.calling_schedule ?? {}) : restoredDraft?.schedule ?? defaultCallingSchedule()
    ));
    const isRealtime = voiceSelection.pipeline_mode === "realtime";
    const [voices, setVoices] = useState<VoiceInfo[]>([]);
    const [loadingVoices, setLoadingVoices] = useState(true);
    const [previewingVoiceId, setPreviewingVoiceId] = useState<string | null>(null);
    const [globalAiConfig, setGlobalAiConfig] = useState<AIProviderConfig | null>(null);
    // TTS model id -> the name AI Options shows for it. Empty until (or unless) the providers list is read.
    const [ttsModelNames, setTtsModelNames] = useState<Record<string, string>>({});
    const previewAudioRef = useRef<HTMLAudioElement | null>(null);
    // Track the Web Audio context too, so the Stop button can interrupt
    // a base64-PCM preview mid-playback (HTMLAudio path uses .pause(),
    // Web Audio path needs context.close()).
    const previewCtxRef = useRef<AudioContext | null>(null);

    // Player-style dropdown state.
    const [voicePickerOpen, setVoicePickerOpen] = useState(false);
    const voicePickerRef = useRef<HTMLDivElement | null>(null);
    const [voicePickerPlacement, setVoicePickerPlacement] = useState<{ openUp: boolean; maxHeight: number } | null>(null);

    // Open the panel upward when the space under the picker is too short,
    // and cap its height to what actually fits on the chosen side.
    useLayoutEffect(() => {
        if (!voicePickerOpen) {
            // eslint-disable-next-line react-hooks/set-state-in-effect -- clearing stale DOM-measured placement on close, not derivable during render
            setVoicePickerPlacement(null);
            return;
        }
        const update = () => {
            const el = voicePickerRef.current;
            if (!el) return;
            const rect = el.getBoundingClientRect();
            const MARGIN = 8;
            const GAP = 8; // the panel's mt-2 / mb-2
            const below = window.innerHeight - rect.bottom - GAP - MARGIN;
            const above = rect.top - GAP - MARGIN;
            const openUp = below < 108 && above > below;
            const maxHeight = Math.max(36, Math.min(320, openUp ? above : below));
            setVoicePickerPlacement({ openUp, maxHeight });
        };
        update();
        window.addEventListener("resize", update);
        window.addEventListener("scroll", update, true);
        return () => {
            window.removeEventListener("resize", update);
            window.removeEventListener("scroll", update, true);
        };
    }, [voicePickerOpen]);

    // Close the dropdown when the user clicks outside of it.
    useEffect(() => {
        if (!voicePickerOpen) return;
        function onDocClick(e: MouseEvent) {
            const el = voicePickerRef.current;
            if (el && !el.contains(e.target as Node)) {
                setVoicePickerOpen(false);
            }
        }
        document.addEventListener("mousedown", onDocClick);
        return () => document.removeEventListener("mousedown", onDocClick);
    }, [voicePickerOpen]);

    const [formData, setFormData] = useState({
        name: typeof restoredDraft?.name === "string" ? restoredDraft.name : seed.name,
        description: typeof restoredDraft?.description === "string" ? restoredDraft.description : seed.description,
        system_prompt: typeof restoredDraft?.system_prompt === "string" ? restoredDraft.system_prompt : seed.system_prompt,
        voice_id: typeof restoredDraft?.voice_id === "string" ? restoredDraft.voice_id : seed.voice_id,
        goal: typeof restoredDraft?.goal === "string" ? restoredDraft.goal : seed.goal,
    });

    // A new inbound campaign starts on an inbound persona: "Lead Generation"
    // is the outbound one, and was pre-selected on the inbound page too.
    const [personaType, setPersonaType] = useState<PersonaType>(restoredDraft?.personaType ?? (!initialData && direction === "inbound" ? "receptionist" : seed.persona_type));
    const [companyName, setCompanyName] = useState<string>(typeof restoredDraft?.companyName === "string" ? restoredDraft.companyName : seed.company_name);
    const [agentNamesRaw, setAgentNamesRaw] = useState<string>(typeof restoredDraft?.agentNamesRaw === "string" ? restoredDraft.agentNamesRaw : seed.agent_names.join(", "));
    // This form has no gender-toggle UI (that lives in the wizard / basics
    // editor), but PUT /campaigns/{id} replaces the whole script_config — so
    // without carrying the saved tags through, editing a campaign here silently
    // WIPED its agent_name_genders and calls fell back to gender inference.
    const [agentGenders] = useState<Record<string, string>>(seed.agent_name_genders ?? {});
    const [slotValues, setSlotValues] = useState<Record<string, string>>(
        restoredDraft?.slotValues && typeof restoredDraft.slotValues === "object" ? restoredDraft.slotValues : { ...seed.slots },
    );
    const [briefDraft, setBriefDraft] = useState<CampaignBriefDraft>(() => ({
        ...campaignBriefDraft(seed.campaign_brief),
        ...(restoredDraft?.briefDraft && typeof restoredDraft.briefDraft === "object" ? restoredDraft.briefDraft : {}),
    }));

    // Set once an outbound campaign is created, so no later render writes
    // the finished draft back.
    const draftFinished = useRef(false);

    // Mirrors the current draft to sessionStorage on every change. No-op
    // without `draftStorageKey` (edit mode).
    useEffect(() => {
        if (draftFinished.current) return;
        writeFormDraft(draftStorageKey, {
            voiceSelection,
            name: formData.name,
            description: formData.description,
            system_prompt: formData.system_prompt,
            voice_id: formData.voice_id,
            goal: formData.goal,
            personaType,
            companyName,
            agentNamesRaw,
            slotValues,
            briefDraft,
            leadFields: leadFields.fields,
            schedule,
            createdCampaignId,
        });
    }, [voiceSelection, draftStorageKey, formData, personaType, companyName, agentNamesRaw, slotValues, briefDraft, leadFields.fields, schedule, createdCampaignId]);

    // Prompt preview (T4-B4) — backend renders the assembled system
    // prompt + spoken greeting from the current draft. Open the panel
    // to see exactly what the AI will be told before starting a call.
    const [previewOpen, setPreviewOpen] = useState(false);
    // Campaigns created here are outbound. The preview used to offer a
    // "direction" select that really chose who speaks first; the two are
    // separate facts and only the opening is the operator's choice.
    const [previewOpening, setPreviewOpening] = useState<"agent_first" | "callee_first">("agent_first");
    const [previewLoading, setPreviewLoading] = useState(false);
    const [previewError, setPreviewError] = useState<string | null>(null);
    const [previewData, setPreviewData] = useState<{
        system_prompt: string;
        greeting: string;
        direction: "outbound" | "inbound";
        opening_mode: "agent_first" | "callee_first";
        has_inbound_directive: boolean;
        prompt_chars: number;
        campaign_guidance_chars: number;
        campaign_guidance_budget_chars: number;
        over_budget: boolean;
        layers: Array<{ key: string; label: string; content: string }>;
        outbound_first_words?: unknown;
    } | null>(null);
    // Live counter for the guidance field. The server's budget wins once a
    // preview has reported it; the local default matches the backend default.
    const parsedAgentNames = parseAgentNames(agentNamesRaw);
    const requiredLeadFields = leadFields.fields
        .filter((field) => field.is_required && field.agent_visible)
        .map((field) => ({ field_key: field.field_key, label: field.label }));
    const campaignBrief = buildCampaignBrief({
        draft: briefDraft,
        brand: companyName,
        representativeNames: parsedAgentNames,
        requiredLeadFields,
    });
    const briefError = campaignBriefValidation(briefDraft);
    const guidance = guidanceBudgetStatus(
        campaignBriefGuidanceText(formData.system_prompt, campaignBrief),
        previewData?.campaign_guidance_budget_chars,
    );

    const persona: PersonaSpec = PERSONAS.find((p) => p.value === personaType) ?? PERSONAS[0];

    function setSlot(key: string, value: string) {
        setSlotValues((prev) => ({ ...prev, [key]: value }));
    }

    // Reset slots only when the persona changes IN edit/create *after* initial mount.
    // We must not wipe prefilled slots on first render of the edit page.
    function changePersona(next: PersonaType) {
        if (next === personaType) return;
        setPersonaType(next);
        setSlotValues({});
    }

    function buildCampaignSlots(): Record<string, unknown> {
        const out: Record<string, unknown> = {};
        for (const slot of persona.slots) {
            const raw = (slotValues[slot.key] ?? "").trim();
            if (!raw) continue;
            if (slot.kind === "list") {
                out[slot.key] = parseList(raw);
            } else if (slot.kind === "kv-list") {
                out[slot.key] = parseKvList(raw);
            } else {
                out[slot.key] = raw;
            }
        }
        return out;
    }

    function missingRequiredSlots(): SlotDef[] {
        return persona.slots.filter((slot) => {
            if (!slot.required) return false;
            const raw = (slotValues[slot.key] ?? "").trim();
            return !raw;
        });
    }

    async function runPreview() {
        // Render-time preview — uses the current draft, never writes.
        // First agent name from the pool is used for the rendered preview;
        // real campaigns rotate, but a preview just needs a concrete name.
        const firstAgent = parseAgentNames(agentNamesRaw)[0] ?? "Alex";
        if (!companyName.trim()) {
            setPreviewError("Add a company name before previewing.");
            return;
        }
        if (!isRealtime && briefError) {
            setPreviewError(briefError);
            return;
        }
        if (!isRealtime && guidance.overBudget) {
            setPreviewError(guidance.message ?? "Campaign guidance is over budget.");
            return;
        }
        setPreviewLoading(true);
        setPreviewError(null);
        try {
            const result = await dashboardApi.previewCampaignPrompt({
                ...voiceSelection,
                persona_type: personaType,
                company_name: companyName.trim(),
                agent_name: firstAgent,
                campaign_slots: buildCampaignSlots(),
                additional_instructions: formData.system_prompt || undefined,
                campaign_brief: campaignBrief,
                direction: "outbound",
                opening_mode: previewOpening,
            });
            setPreviewData(result);
        } catch (err) {
            const msg = err instanceof Error ? err.message : "Preview failed";
            setPreviewError(msg);
            setPreviewData(null);
        } finally {
            setPreviewLoading(false);
        }
    }

    // Fetch voices + global AI config once.
    useEffect(() => {
        async function fetchVoices() {
            try {
                setLoadingVoices(true);
                const [voicesResult, config] = await Promise.all([
                    aiOptionsApi.getVoices(),
                    aiOptionsApi.getConfig(),
                ]);
                const voiceList = voicesResult.voices;
                const providerVoices = voiceList.filter(
                    (voice) => voice.provider === config.tts_provider,
                );
                setVoices(voiceList);
                setGlobalAiConfig(config);
                if (providerVoices.length > 0) {
                    setFormData((prev) =>
                        prev.voice_id && providerVoices.some((v) => v.id === prev.voice_id)
                            ? prev
                            : { ...prev, voice_id: providerVoices[0].id },
                    );
                }
            } catch (err) {
                captureException(err, { area: "campaign-form", kind: "voices" });
                setError("Failed to load voices.");
            } finally {
                setLoadingVoices(false);
            }
        }
        void fetchVoices();
        // The model's display name comes from the same list AI Options shows; a failed read keeps the id.
        void aiOptionsApi.getProviders()
            .then((list) => {
                setTtsModelNames(Object.fromEntries((list?.tts?.models ?? []).map((model) => [model.id, model.name])));
            })
            .catch(() => {});
    }, []);

    function handleChange(
        e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>,
    ) {
        setFormData((prev) => ({ ...prev, [e.target.name]: e.target.value }));
    }

    function stopPreview() {
        if (previewAudioRef.current) {
            try {
                previewAudioRef.current.pause();
                previewAudioRef.current.currentTime = 0;
            } catch { /* ignore */ }
            previewAudioRef.current = null;
        }
        if (previewCtxRef.current) {
            try {
                void previewCtxRef.current.close();
            } catch { /* ignore */ }
            previewCtxRef.current = null;
        }
        setPreviewingVoiceId(null);
    }

    async function handlePreviewVoice(voiceId: string) {
        const voice = voices.find((item) => item.id === voiceId);
        try {
            // Stop anything currently playing before kicking off the new preview
            // so two voices never overlap.
            stopPreview();
            setPreviewingVoiceId(voiceId);

            if (voice?.preview_url) {
                const audio = new Audio(voice.preview_url);
                previewAudioRef.current = audio;
                audio.onended = () => {
                    if (previewAudioRef.current === audio) previewAudioRef.current = null;
                    setPreviewingVoiceId(null);
                };
                audio.onerror = () => {
                    if (previewAudioRef.current === audio) previewAudioRef.current = null;
                    setPreviewingVoiceId(null);
                };
                await audio.play();
                return;
            }

            const response = await aiOptionsApi.previewVoice({
                voice_id: voiceId,
                text: "Hello, this is your phone representative. How can I help you today?",
            });

            const audioData = atob(response.audio_base64);
            const audioArray = new Float32Array(audioData.length / 4);
            const dataView = new DataView(new ArrayBuffer(audioData.length));
            for (let i = 0; i < audioData.length; i++) {
                dataView.setUint8(i, audioData.charCodeAt(i));
            }
            for (let i = 0; i < audioArray.length; i++) {
                audioArray[i] = dataView.getFloat32(i * 4, true);
            }

            const sampleRate =
                voice?.provider === "cartesia" ||
                voice?.provider === "google" ||
                voice?.provider === "deepgram" ||
                voice?.provider === "elevenlabs"
                    ? 24000
                    : 16000;

            const audioContext = new AudioContext({ sampleRate });
            previewCtxRef.current = audioContext;
            const audioBuffer = audioContext.createBuffer(1, audioArray.length, sampleRate);
            audioBuffer.getChannelData(0).set(audioArray);

            const source = audioContext.createBufferSource();
            source.buffer = audioBuffer;
            source.connect(audioContext.destination);
            source.start();

            source.onended = () => {
                if (previewCtxRef.current === audioContext) {
                    void audioContext.close();
                    previewCtxRef.current = null;
                }
                setPreviewingVoiceId(null);
            };
        } catch (err) {
            captureException(err, { area: "campaign-form", kind: "voice-preview" });
            setPreviewingVoiceId(null);
        }
    }

    useEffect(() => {
        return () => {
            stopPreview();
        };
    }, []);

    const campaignVoices = globalAiConfig
        ? voices.filter((voice) => voice.provider === globalAiConfig.tts_provider)
        : voices;

    // QA F1-22: an edit asks before unsaved changes are discarded. The clean
    // snapshot is taken at the first interaction, after loaded defaults settle.
    const editSnapshot = isEdit
        ? JSON.stringify([voiceSelection, schedule, formData, personaType, companyName, agentNamesRaw, slotValues, briefDraft, leadFields.fields])
        : "";
    const [cleanSnapshot, setCleanSnapshot] = useState<string | null>(null);
    const unsaved = isEdit && cleanSnapshot !== null && editSnapshot !== cleanSnapshot;
    useUnsavedChangesGuard(unsaved && !submitting);
    const noteInteraction = () => {
        if (isEdit && cleanSnapshot === null) setCleanSnapshot(editSnapshot);
    };

    async function handleSubmit(e: React.FormEvent) {
        e.preventDefault();
        if (leadFields.isLoading || leadFields.isError) {
            setError("Contact-field settings must load successfully before this campaign can be saved.");
            return;
        }
        if (!isRealtime && !formData.voice_id) {
            setError("Select a voice from the active global TTS provider before saving the campaign.");
            return;
        }
        if (!formData.name.trim()) {
            fieldError("Add a campaign name.", ["name"]);
            return;
        }
        const agentNames = parseAgentNames(agentNamesRaw);
        if (agentNames.length === 0) {
            fieldError("Add at least one agent name (up to three — we rotate per call).", ["agent_names"]);
            return;
        }
        if (!companyName.trim()) {
            fieldError("Add the company or business name your agent represents.", ["company_name"]);
            return;
        }
        if (representativeNameTooLong(agentNames)) {
            fieldError("The first representative name must be 120 characters or fewer.", ["agent_names"]);
            return;
        }
        if (!isRealtime && !guidance.valid) {
            // Over budget: the backend refuses this too; say it here so nothing
            // is ever saved and then silently shortened on the call. Too short /
            // empty: a frontend-only rule — a campaign needs a goal.
            setError(guidance.message ?? "Campaign guidance is required.");
            return;
        }
        if (!isRealtime && briefError) {
            setError(briefError);
            return;
        }
        if (direction === "outbound" && callingHoursInverted(schedule)) {
            setError(HOURS_ORDER_ERROR);
            return;
        }
        const missing = missingRequiredSlots();
        if (!isRealtime && missing.length > 0) {
            fieldError(`Missing required fields: ${missing.map((s) => s.label).join(", ")}`, missing.map((s) => `slot-${s.key}`));
            return;
        }

        setSubmitting(true);
        setError("");
        setConflict(false);

        const payload = {
            ...voiceSelection,
            name: formData.name.trim(),
            description: formData.description || undefined,
            system_prompt: formData.system_prompt,
            voice_id: formData.voice_id,
            goal: formData.goal || undefined,
            persona_type: personaType,
            company_name: companyName.trim(),
            agent_names: agentNames,
            agent_name_genders: (() => {
                // Preserve only tags for names that still exist; omit entirely
                // when empty so we never send `{}` over a saved map.
                const kept = pruneGenders(agentGenders, agentNames);
                return Object.keys(kept).length > 0 ? kept : undefined;
            })(),
            campaign_slots: buildCampaignSlots(),
            campaign_brief: campaignBrief,
            ...(!isEdit && direction === "inbound" ? { direction: "inbound" as const } : {}),
            ...(direction === "outbound" ? { calling_schedule: callingSchedulePayload(schedule) } : {}),
        };

        let targetCampaignId = isEdit ? campaignId : createdCampaignId ?? undefined;
        // Only a campaign write that succeeded may be reported as saved.
        let detailsSaved = !isEdit && Boolean(targetCampaignId);
        try {
            if (isEdit) {
                if (!campaignId) {
                    throw new Error("Internal error: edit mode without a campaignId.");
                }
                const result = await dashboardApi.updateCampaign(campaignId, version ? { ...payload, expected_updated_at: version } : payload);
                targetCampaignId = result.campaign.id;
                detailsSaved = true;
                // A retry after a failed field-policy save is not a conflict with this write.
                if (result.campaign.updated_at) setVersion(result.campaign.updated_at);
            } else if (!targetCampaignId) {
                const result = await dashboardApi.createCampaign(payload);
                targetCampaignId = result.campaign.id;
                setCreatedCampaignId(targetCampaignId);
                detailsSaved = true;
            }

            await leadDetailsApi.setCampaignFields(targetCampaignId!, leadFields.fields);
            if (isEdit) setCleanSnapshot(editSnapshot);
            // The outbound campaign exists: its draft must not come back.
            if (!isEdit && direction !== "inbound") {
                draftFinished.current = true;
                clearFormDraft(draftStorageKey);
            }
            router.push(!isEdit && afterCreateHref ? afterCreateHref(targetCampaignId!) : `/campaigns/${targetCampaignId}`);
        } catch (err) {
            if (isCampaignVersionConflict(err)) {
                setConflict(true);
                return;
            }
            const detail = err instanceof Error ? err.message : "Failed to save campaign";
            setError(
                detailsSaved
                    ? `Campaign details were saved, but its contact-field policy was not. Retry to finish without creating a duplicate. ${detail}`
                    : detail,
            );
        } finally {
            setSubmitting(false);
        }
    }

    const submitLabel = isEdit ? "Save campaign" : "Create campaign";
    const submittingLabel = isEdit ? "Saving..." : "Creating...";

    return (
        <div className="max-w-2xl" onPointerDownCapture={noteInteraction} onKeyDownCapture={noteInteraction}>
            {!isEdit && onStartOver && formDraftHasContent(restoredDraft) && <DraftRestoredNotice onStartOver={onStartOver} />}
            <motion.div
                initial={{ opacity: 0, y: 20 }}
                animate={{ opacity: 1, y: 0 }}
                className="content-card"
            >
                <h3 className="text-lg font-semibold text-foreground mb-6">Campaign Details</h3>
                <form onSubmit={handleSubmit} className="space-y-6">
                    <CampaignVoiceSettings value={voiceSelection} onChange={setVoiceSelection} />
                    {/* Name */}
                    <div className="space-y-2">
                        <Label htmlFor="name">Campaign name</Label>
                        <Input
                            id="name"
                            name="name"
                            {...bannerTie("name")}
                            placeholder="e.g., Q1 Sales Outreach"
                            value={formData.name}
                            onChange={handleChange}
                            required
                            disabled={submitting}
                        />
                    </div>

                    {/* Description */}
                    <div className="space-y-2">
                        <Label htmlFor="description">Description (optional)</Label>
                        <textarea
                            id="description"
                            name="description"
                            placeholder="Brief description of this campaign..."
                            value={formData.description}
                            onChange={handleChange}
                            disabled={submitting}
                            rows={2}
                            className="flex w-full rounded-lg border border-input bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50"
                        />
                    </div>

                    {/* Goal */}
                    <div hidden={isRealtime} className="space-y-2">
                        <Label htmlFor="goal">Campaign Goal (optional)</Label>
                        <textarea
                            id="goal"
                            name="goal"
                            placeholder="e.g., Schedule a demo, collect feedback, qualify the lead and capture their timeline…"
                            value={formData.goal}
                            onChange={handleChange}
                            disabled={submitting}
                            rows={21}
                            className="flex w-full min-h-[600px] resize-y rounded-lg border border-input bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50"
                        />
                        <p className="text-xs text-muted-foreground">
                            Define what success looks like for each call
                        </p>
                    </div>

                    {/* Voice picker */}
                    <div hidden={isRealtime} className="space-y-2">
                        <Label>AI Voice ({campaignVoices.length} available)</Label>
                        {globalAiConfig && (
                            <p className="text-xs text-muted-foreground">
                                This campaign&apos;s calls use the voice chosen here. AI Options only sets the default for new campaigns:{" "}
                                <span className="font-medium capitalize text-foreground">{globalAiConfig.tts_provider}</span>{" "}
                                on model{" "}
                                <span className="font-medium text-foreground">{ttsModelNames[globalAiConfig.tts_model] ?? globalAiConfig.tts_model}</span>.
                            </p>
                        )}
                        {/*
                         * Voice player widget — replaces the plain native <select>.
                         * Closed state: shows the currently-selected voice as a
                         *   single-row "now-playing" card with a Play / Stop
                         *   button (so the user can audition the chosen voice
                         *   without scrolling the card grid).
                         * Open state: drops a panel listing every voice across
                         *   every provider, grouped by provider. Picking a
                         *   voice closes the panel, sets `voice_id`, AND
                         *   immediately plays its preview.
                         */}
                        {!loadingVoices && voices.length > 0 && (() => {
                            const selectedVoice =
                                voices.find((v) => v.id === formData.voice_id) ?? null;
                            const isPlayingSelected =
                                !!selectedVoice && previewingVoiceId === selectedVoice.id;
                            const grouped = Object.entries(
                                voices.reduce<Record<string, VoiceInfo[]>>((acc, v) => {
                                    const key = v.provider || "other";
                                    (acc[key] ||= []).push(v);
                                    return acc;
                                }, {}),
                            ).sort(([a], [b]) => a.localeCompare(b));

                            return (
                                <div className="relative space-y-2" ref={voicePickerRef}>
                                    {/* Trigger row — player UI for the selected voice */}
                                    <div
                                        className={`flex w-full items-center gap-3 rounded-lg border bg-background px-3 py-2 transition-colors ${
                                            voicePickerOpen
                                                ? "border-emerald-500"
                                                : "border-input hover:border-input"
                                        }`}
                                    >
                                        {/* Stop / Play for the selected voice */}
                                        <button
                                            type="button"
                                            disabled={submitting || !selectedVoice}
                                            // `stopPreview` / `handlePreviewVoice` touch the
                                            // audio refs, and both are called here from a
                                            // click handler — never during render. The
                                            // compiler only flags them because this JSX is
                                            // produced by the inline IIFE above, which hides
                                            // the event-handler shape from its analysis.
                                            onClick={(e) => {
                                                e.stopPropagation();
                                                if (!selectedVoice) return;
                                                if (isPlayingSelected) {
                                                    // eslint-disable-next-line react-hooks/refs -- called from onClick, not render; IIFE-wrapped JSX defeats the compiler's handler detection
                                                    stopPreview();
                                                } else {
                                                    // eslint-disable-next-line react-hooks/refs -- called from onClick, not render; IIFE-wrapped JSX defeats the compiler's handler detection
                                                    void handlePreviewVoice(selectedVoice.id);
                                                }
                                            }}
                                            aria-label={isPlayingSelected ? "Stop preview" : "Play voice preview"}
                                            className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full transition-all hover:scale-105 disabled:cursor-not-allowed disabled:opacity-50"
                                            style={{
                                                backgroundColor:
                                                    (selectedVoice?.accent_color || "#10B981") + "30",
                                            }}
                                        >
                                            {isPlayingSelected ? (
                                                <Square
                                                    className="h-4 w-4"
                                                    style={{ color: selectedVoice?.accent_color || "#10B981" }}
                                                />
                                            ) : (
                                                <Play
                                                    className="h-4 w-4"
                                                    style={{ color: selectedVoice?.accent_color || "#10B981" }}
                                                />
                                            )}
                                        </button>

                                        {/* Selected-voice info / "Choose a voice" empty state */}
                                        <button
                                            type="button"
                                            disabled={submitting}
                                            onClick={() => setVoicePickerOpen((o) => !o)}
                                            className="flex flex-1 items-center justify-between gap-2 text-left disabled:cursor-not-allowed disabled:opacity-50"
                                        >
                                            <div className="min-w-0">
                                                {selectedVoice ? (
                                                    <>
                                                        <div className="flex items-center gap-2">
                                                            <Volume2
                                                                className="h-4 w-4 shrink-0"
                                                                style={{
                                                                    color: selectedVoice.accent_color || "#10B981",
                                                                }}
                                                            />
                                                            <span className="truncate text-sm font-medium text-foreground">
                                                                {selectedVoice.name}
                                                            </span>
                                                        </div>
                                                        <div className="mt-1 flex flex-wrap items-center gap-1">
                                                            <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                                                                {selectedVoice.provider}
                                                            </span>
                                                            {selectedVoice.gender && (
                                                                <span
                                                                    className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                                                                        selectedVoice.gender === "female"
                                                                            ? "bg-pink-500/20 text-pink-400"
                                                                            : "bg-blue-500/20 text-blue-400"
                                                                    }`}
                                                                >
                                                                    {selectedVoice.gender}
                                                                </span>
                                                            )}
                                                            {selectedVoice.language && (
                                                                <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                                                                    {selectedVoice.language.toUpperCase()}
                                                                </span>
                                                            )}
                                                        </div>
                                                    </>
                                                ) : (
                                                    <span className="text-sm text-muted-foreground">
                                                        Choose a voice…
                                                    </span>
                                                )}
                                            </div>
                                            <ChevronDown
                                                className={`h-4 w-4 shrink-0 text-muted-foreground transition-transform ${
                                                    voicePickerOpen ? "rotate-180" : ""
                                                }`}
                                            />
                                        </button>
                                    </div>

                                    {/* Cross-provider safety warning (still shown when collapsed) */}
                                    {selectedVoice &&
                                        globalAiConfig &&
                                        selectedVoice.provider !== globalAiConfig.tts_provider && (
                                            <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-2 text-xs text-amber-800 dark:text-amber-200">
                                                Heads up: this voice belongs to{" "}
                                                <span className="font-semibold">{selectedVoice.provider}</span>, but
                                                your AI Options default is{" "}
                                                <span className="font-semibold">
                                                    {globalAiConfig.tts_provider}
                                                </span>
                                                . This campaign&apos;s calls use its own voice; AI Options only sets
                                                the default for new campaigns.
                                            </div>
                                        )}

                                    {/* Expanded picker panel */}
                                    {voicePickerOpen && (
                                        <div
                                            className={`absolute left-0 right-0 z-20 overflow-auto rounded-lg border border-border bg-background p-2 shadow-lg ${
                                                voicePickerPlacement?.openUp ? "bottom-full mb-2" : "top-full mt-2"
                                            }`}
                                            style={{ maxHeight: voicePickerPlacement?.maxHeight ?? 320 }}
                                        >
                                            {grouped.map(([provider, list]) => (
                                                <div key={provider} className="mb-2 last:mb-0">
                                                    <div className="px-2 py-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                                                        {provider}
                                                        {globalAiConfig?.tts_provider === provider
                                                            ? " · active"
                                                            : ""}
                                                    </div>
                                                    {list
                                                        .slice()
                                                        .sort((a, b) => {
                                                            // Recommended-for-persona voices float to the top of
                                                            // their provider group; ties break alphabetically.
                                                            // Operators can still pick anything — the sort just
                                                            // surfaces the on-tone choices first.
                                                            const ra = isRecommendedVoiceForPersona(a, personaType) ? 1 : 0;
                                                            const rb = isRecommendedVoiceForPersona(b, personaType) ? 1 : 0;
                                                            if (ra !== rb) return rb - ra;
                                                            return (a.name || "").localeCompare(b.name || "");
                                                        })
                                                        .map((voice) => {
                                                            const isSelected = formData.voice_id === voice.id;
                                                            const isRecommended = isRecommendedVoiceForPersona(voice, personaType);
                                                            return (
                                                                <button
                                                                    type="button"
                                                                    key={voice.id}
                                                                    onClick={() => {
                                                                        setFormData((prev) => ({
                                                                            ...prev,
                                                                            voice_id: voice.id,
                                                                        }));
                                                                        setVoicePickerOpen(false);
                                                                        // Auto-play the chosen voice so the
                                                                        // user immediately hears their pick.
                                                                        void handlePreviewVoice(voice.id);
                                                                    }}
                                                                    className={`flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-sm transition-colors ${
                                                                        isSelected
                                                                            ? "bg-emerald-500/15 text-foreground"
                                                                            : "text-foreground hover:bg-muted"
                                                                    }`}
                                                                >
                                                                    <Volume2
                                                                        className="h-3.5 w-3.5 shrink-0"
                                                                        style={{
                                                                            color: voice.accent_color || "#10B981",
                                                                        }}
                                                                    />
                                                                    <span className="flex-1 truncate">
                                                                        {voice.name}
                                                                    </span>
                                                                    {isRecommended && (
                                                                        <span
                                                                            className="rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-medium text-emerald-800 dark:text-emerald-300"
                                                                            title={`Recommended for ${personaType.replace("_", " ")}`}
                                                                        >
                                                                            recommended
                                                                        </span>
                                                                    )}
                                                                    {voice.gender && (
                                                                        <span
                                                                            className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                                                                                voice.gender === "female"
                                                                                    ? "bg-pink-500/20 text-pink-400"
                                                                                    : "bg-blue-500/20 text-blue-400"
                                                                            }`}
                                                                        >
                                                                            {voice.gender}
                                                                        </span>
                                                                    )}
                                                                    {voice.language && (
                                                                        <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                                                                            {voice.language.toUpperCase()}
                                                                        </span>
                                                                    )}
                                                                    {isSelected && (
                                                                        <Check className="h-4 w-4 text-emerald-400" />
                                                                    )}
                                                                </button>
                                                            );
                                                        })}
                                                </div>
                                            ))}
                                        </div>
                                    )}
                                </div>
                            );
                        })()}

                        {loadingVoices ? (
                            <div className="flex items-center justify-center py-8">
                                <RefreshCw className="w-5 h-5 animate-spin text-muted-foreground" />
                                <span className="ml-2 text-muted-foreground">Loading voices...</span>
                            </div>
                        ) : campaignVoices.length === 0 ? (
                            <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm text-amber-800 dark:text-amber-200">
                                No voices are available for the current global TTS provider yet. Save a valid provider in AI Options first.
                            </div>
                        ) : (
                            <div className="grid grid-cols-2 md:grid-cols-3 gap-3">
                                {campaignVoices.map((voice) => (
                                    <div
                                        key={voice.id}
                                        onClick={() => setFormData((prev) => ({ ...prev, voice_id: voice.id }))}
                                        className={`relative p-3 rounded-lg border cursor-pointer transition-colors ${
                                            formData.voice_id === voice.id
                                                ? "border-emerald-500 bg-emerald-500/20"
                                                : "border-border bg-muted/30 hover:bg-muted/40"
                                        }`}
                                    >
                                        <button
                                            type="button"
                                            onClick={(e) => {
                                                e.stopPropagation();
                                                handlePreviewVoice(voice.id);
                                            }}
                                            disabled={previewingVoiceId === voice.id}
                                            className="absolute top-2 right-2 w-8 h-8 rounded-full flex items-center justify-center transition-all hover:scale-110"
                                            style={{ backgroundColor: (voice.accent_color || "#10B981") + "30" }}
                                        >
                                            {previewingVoiceId === voice.id ? (
                                                <RefreshCw
                                                    className="w-4 h-4 animate-spin"
                                                    style={{ color: voice.accent_color || "#10B981" }}
                                                />
                                            ) : (
                                                <Play
                                                    className="w-4 h-4"
                                                    style={{ color: voice.accent_color || "#10B981" }}
                                                />
                                            )}
                                        </button>

                                        <div className="pr-10">
                                            <div className="flex items-center gap-2">
                                                <div
                                                    className="w-6 h-6 rounded-full flex items-center justify-center"
                                                    style={{ backgroundColor: (voice.accent_color || "#10B981") + "30" }}
                                                >
                                                    <Volume2 className="w-3 h-3" style={{ color: voice.accent_color || "#10B981" }} />
                                                </div>
                                                <p className="font-medium text-sm text-foreground">{voice.name}</p>
                                            </div>
                                            <p className="text-xs text-muted-foreground mt-1 line-clamp-2">
                                                {voice.description}
                                            </p>

                                            <div className="mt-2 flex gap-1">
                                                {voice.gender && (
                                                    <span
                                                        className={`text-xs px-1.5 py-0.5 rounded ${
                                                            voice.gender === "female"
                                                                ? "bg-pink-500/20 text-pink-400"
                                                                : "bg-blue-500/20 text-blue-400"
                                                        }`}
                                                    >
                                                        {voice.gender}
                                                    </span>
                                                )}
                                                <span className="text-xs px-1.5 py-0.5 rounded bg-muted text-muted-foreground">
                                                    {(voice.language || "unknown").toUpperCase()}
                                                </span>
                                            </div>
                                        </div>

                                        {formData.voice_id === voice.id && (
                                            <div className="absolute bottom-2 right-2">
                                                <Check className="w-4 h-4 text-emerald-400" />
                                            </div>
                                        )}
                                    </div>
                                ))}
                            </div>
                        )}
                    </div>

                    {/* Persona picker */}
                    <div className="space-y-2">
                        <Label>Persona</Label>
                        <p className="text-xs text-muted-foreground">
                            Each role shares our generic voice guardrails (pacing, phrasing, interruption handling). You only fill in the business-specific details.
                        </p>
                        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                            {PERSONAS.map((p) => (
                                <label
                                    key={p.value}
                                    className={`flex cursor-pointer flex-col gap-1 rounded-lg border p-3 transition-colors ${
                                        personaType === p.value
                                            ? "border-emerald-500 bg-emerald-500/10"
                                            : "border-border bg-muted/30 hover:bg-muted/40"
                                    }`}
                                >
                                    <div className="flex items-center gap-2">
                                        <input
                                            type="radio"
                                            name="persona_type"
                                            value={p.value}
                                            checked={personaType === p.value}
                                            onChange={() => changePersona(p.value)}
                                            disabled={submitting}
                                            className="mt-0"
                                        />
                                        <span className="text-sm font-medium text-foreground">{p.title}</span>
                                    </div>
                                    <span className="text-xs text-muted-foreground">{p.summary}</span>
                                </label>
                            ))}
                        </div>
                    </div>

                    {/*
                     * Prompt preview (T4-B4). Renders the exact system prompt
                     * the LLM will receive plus the spoken greeting. Read-only —
                     * never writes. Lets the operator catch slot typos and
                     * direction mismatches before burning a real call.
                     */}
                    <div className="rounded-lg border border-border bg-muted/20 p-3 space-y-2">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                            <div>
                                <Label>Prompt preview</Label>
                                <p className="text-xs text-muted-foreground">
                                    See the exact system prompt the AI will be told and the first line it will speak.
                                </p>
                            </div>
                            <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                onClick={() => setPreviewOpen((o) => !o)}
                                disabled={submitting}
                            >
                                {previewOpen ? "Hide preview" : "Show preview"}
                            </Button>
                        </div>
                        {previewOpen && (
                            <div className="space-y-3 pt-1">
                                <div className="flex flex-wrap items-center gap-3">
                                    <span className="rounded bg-primary/15 px-2 py-0.5 text-xs font-semibold tracking-wide text-primary">
                                        Campaign type: Outbound
                                    </span>
                                    <Label className="text-xs">Opening:</Label>
                                    <Select
                                        ariaLabel="Preview opening mode"
                                        fitLongestOption
                                        value={previewOpening}
                                        onChange={(next) =>
                                            setPreviewOpening(next as "agent_first" | "callee_first")
                                        }
                                        selectClassName="h-auto rounded border-border px-2 py-1 pr-8 text-xs"
                                        disabled={previewLoading}
                                    >
                                        <option value="agent_first">Agent opens</option>
                                        <option value="callee_first">Callee says hello first</option>
                                    </Select>
                                    <Button
                                        type="button"
                                        size="sm"
                                        onClick={runPreview}
                                        disabled={previewLoading || !companyName.trim()}
                                    >
                                        {previewLoading ? (
                                            <>
                                                <Loader2 className="h-3 w-3 animate-spin" />
                                                Rendering…
                                            </>
                                        ) : (
                                            "Render preview"
                                        )}
                                    </Button>
                                </div>
                                {previewError && (
                                    <div className="rounded border border-destructive/40 bg-destructive/5 p-2 text-xs text-destructive">
                                        {previewError}
                                    </div>
                                )}
                                {previewData && (
                                    <div className="space-y-3">
                                        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
                                            <span>Direction: <span className="text-foreground">{previewData.direction}</span></span>
                                            <span>Opening: <span className="text-foreground">{previewData.opening_mode === "callee_first" ? "callee says hello first" : "agent opens"}</span></span>
                                            <span>
                                                Campaign guidance total:{" "}
                                                <span className={previewData.over_budget ? "text-destructive" : "text-foreground"}>
                                                    {previewData.campaign_guidance_chars.toLocaleString()} / {previewData.campaign_guidance_budget_chars.toLocaleString()} chars
                                                </span>
                                            </span>
                                        </div>
                                        <div className="space-y-1">
                                            <Label className="text-xs">
                                                First spoken line ({previewData.direction})
                                            </Label>
                                            <pre className="whitespace-pre-wrap rounded border border-border bg-background p-2 text-xs">
                                                <OpeningBoxText greeting={previewData.greeting} firstWords={previewData.outbound_first_words} outbound={previewData.direction === "outbound"} />
                                            </pre>
                                            <OpeningNotes firstWords={previewData.outbound_first_words} outbound={previewData.direction === "outbound"} />
                                        </div>
                                        <PromptLayerPreview
                                            layers={previewData.layers}
                                            promptChars={previewData.prompt_chars}
                                            hasInboundDirective={previewData.has_inbound_directive}
                                            headingId="campaign-form-prompt-layers"
                                        />
                                    </div>
                                )}
                            </div>
                        )}
                    </div>

                    {/* Company name + agent-name pool */}
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                        <div className="space-y-2">
                            <Label htmlFor="company_name">Brand / company name</Label>
                            <Input
                                id="company_name"
                                name="company_name"
                                {...bannerTie("company_name")}
                                placeholder="The name your agent says on the call"
                                value={companyName}
                                maxLength={MAX_BRIEF_NAME_LENGTH}
                                onChange={(e) => setCompanyName(e.target.value)}
                                required
                                disabled={submitting}
                            />
                        </div>
                        <div className="space-y-2">
                            <Label htmlFor="agent_names">Representative names (up to 3)</Label>
                            <Input
                                id="agent_names"
                                name="agent_names"
                                {...bannerTie("agent_names")}
                                placeholder="Alex, Sam, Jordan"
                                value={agentNamesRaw}
                                onChange={(e) => setAgentNamesRaw(e.target.value)}
                                required
                                disabled={submitting}
                            />
                            <p className="text-xs text-muted-foreground">
                                Comma-separated. One is picked per call — supply 2–3 to rotate.
                                {agentNamesOverflow(agentNamesRaw) && <span className="ml-1 text-amber-600 dark:text-amber-400">{AGENT_NAMES_OVERFLOW_TEXT}</span>}
                            </p>
                            {/*
                             * Voice-gender attention notice — surfaces ONLY when the
                             * currently-selected voice's catalog entry carries an
                             * unambiguous male/female gender. The system does not
                             * filter or rewrite the names you type; it just nudges
                             * you to keep the names consistent with the voice you
                             * picked, otherwise the agent might say "I'm Bob" in a
                             * woman's voice.
                             */}
                            {(() => {
                                const selected = voices.find((v) => v.id === formData.voice_id);
                                const gender = (selected?.gender || "").trim().toLowerCase();
                                if (gender !== "male" && gender !== "female") return null;
                                // Name the actual offenders when we can recognise
                                // them; unisex/unknown names are never flagged.
                                const bad = conflictingNames(
                                    parseAgentNames(agentNamesRaw), agentGenders, gender,
                                );
                                return (
                                    <div
                                        role="note"
                                        className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300"
                                    >
                                        <span className="font-semibold">Attention: </span>
                                        You picked a <span className="font-semibold">{gender}</span> voice,
                                        so use <span className="font-semibold">{gender}</span> names.
                                        {bad.length > 0 && (
                                            <>
                                                {" "}
                                                <span className="font-semibold">{bad.join(", ")}</span>{" "}
                                                {bad.length > 1 ? "look" : "looks"} like a mismatch — the
                                                agent would introduce itself with a name that doesn&apos;t
                                                match the voice. You can still save if that&apos;s intended.
                                            </>
                                        )}
                                    </div>
                                );
                            })()}
                        </div>
                    </div>

                    <fieldset hidden={isRealtime} disabled={isRealtime}>
                    <CampaignBriefFields
                        idPrefix="campaign-brief"
                        value={briefDraft}
                        onChange={setBriefDraft}
                        requiredLeadFields={requiredLeadFields}
                        disabled={submitting}
                        direction={direction}
                    />

                    {/* Persona-specific slot fields */}
                    <div className="space-y-4">
                        <div className="text-sm font-medium text-foreground">
                            {persona.title} — details
                        </div>
                        {persona.slots.map((slot) => (
                            <div key={slot.key} className="space-y-2">
                                <Label htmlFor={`slot-${slot.key}`}>
                                    {slot.label}
                                    {slot.required ? <span className="text-red-400"> *</span> : null}
                                </Label>
                                {slot.kind === "textarea" || slot.kind === "list" || slot.kind === "kv-list" ? (
                                    <textarea
                                        id={`slot-${slot.key}`}
                                        {...bannerTie(`slot-${slot.key}`)}
                                        placeholder={slot.placeholder}
                                        value={slotValues[slot.key] ?? ""}
                                        onChange={(e) => setSlot(slot.key, e.target.value)}
                                        disabled={submitting}
                                        rows={slot.kind === "textarea" ? 3 : 4}
                                        className="flex w-full rounded-lg border border-input bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50"
                                    />
                                ) : (
                                    <Input
                                        id={`slot-${slot.key}`}
                                        {...bannerTie(`slot-${slot.key}`)}
                                        placeholder={slot.placeholder}
                                        value={slotValues[slot.key] ?? ""}
                                        onChange={(e) => setSlot(slot.key, e.target.value)}
                                        disabled={submitting}
                                    />
                                )}
                                {slot.help ? <p className="text-xs text-muted-foreground">{slot.help}</p> : null}
                            </div>
                        ))}
                    </div>

                    {/* Campaign guidance (sent as system_prompt / additional_instructions) */}
                    <div className="space-y-2">
                        <div className="flex items-baseline justify-between gap-3">
                            <Label htmlFor="system_prompt">Campaign guidance <span className="text-destructive">*</span></Label>
                            <span
                                className={`text-xs tabular-nums ${guidance.overBudget ? "font-semibold text-destructive" : "text-muted-foreground"}`}
                                data-testid="guidance-counter"
                                aria-live="polite"
                            >
                                {guidance.chars.toLocaleString()} / {guidance.budget.toLocaleString()} characters
                            </span>
                        </div>
                        <textarea
                            id="system_prompt"
                            name="system_prompt"
                            placeholder="Behaviour specific to this campaign that the persona doesn't cover. Put facts (prices, hours, products) in Company knowledge instead."
                            value={formData.system_prompt}
                            onChange={handleChange}
                            disabled={submitting}
                            rows={4}
                            required
                            aria-invalid={!guidance.valid || undefined}
                            aria-describedby={!guidance.valid && guidance.message ? "system_prompt-error" : undefined}
                            className={`flex w-full rounded-lg border bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50 ${guidance.overBudget ? "border-destructive" : "border-input"}`}
                        />
                        {guidance.message ? (
                            <p id={guidance.valid ? undefined : "system_prompt-error"} className={`text-xs ${guidance.overBudget ? "text-destructive" : "text-muted-foreground"}`}>{guidance.message}</p>
                        ) : (
                            <p className="text-xs text-muted-foreground">
                                Layered on top of the core persona and guardrails; it is not the whole prompt. Keep behaviour here and
                                facts in Company knowledge. Nothing over the limit is trimmed — the save is refused instead.
                            </p>
                        )}
                    </div>

                    </fieldset>
                    {direction === "outbound" && (
                        <div className="rounded-lg border border-border bg-background/50 p-4">
                            <CallingScheduleEditor value={schedule} onChange={setSchedule} />
                        </div>
                    )}
                    <div className="border-t border-border pt-6">
                        <CampaignLeadFieldsPicker
                            specs={leadFields.specs}
                            value={leadFields.fields}
                            onChange={leadFields.setFields}
                            isLoading={leadFields.isLoading}
                            error={leadFields.isError ? leadFields.error : undefined}
                            onRetry={leadFields.retry}
                            disabled={submitting}
                        />
                    </div>

                    {conflict && <CampaignVersionConflictNotice />}
                    {error && (
                        <div id="campaign-form-error" role="alert" className="text-sm text-red-400 bg-red-500/10 border border-red-500/30 rounded-lg p-3">
                            {error}
                        </div>
                    )}

                    <div className="flex gap-4">
                        <Button type="submit" disabled={submitting || leadFields.isLoading || leadFields.isError || !(isRealtime ? voiceSelection.realtime_voice : formData.voice_id) || (!isRealtime && (!guidance.valid || Boolean(briefError)))}>
                            {submitting ? (
                                <>
                                    <Loader2 className="w-4 h-4 animate-spin" />
                                    {submittingLabel}
                                </>
                            ) : (
                                submitLabel
                            )}
                        </Button>
                        <Button type="button" variant="outline" onClick={() => { if (confirmLeave(unsaved)) router.back(); }} disabled={submitting}>
                            Cancel
                        </Button>
                    </div>
                </form>
            </motion.div>
        </div>
    );
}
