"use client";

/*
 * Floating text-chat assistant.
 *
 * Bottom-left chat bubble that expands into a panel and talks to the
 * backend's `/api/v1/assistant/chat` WebSocket. The backend agent has
 * tools wired for: get_dashboard_stats, get_campaigns, get_recent_calls,
 * start_campaign, initiate_call, send_email, send_sms, book_meeting,
 * schedule_reminder, execute_action_plan, etc. — see
 * `backend/app/infrastructure/assistant/tools.py`.
 *
 * Wire-protocol summary (from assistant_ws.py):
 *
 *   Open:   wss://…/api/v1/assistant/chat?token=<JWT>&conversation_id=<optional>
 *   Send:   { type: "user_message", content: "..." }
 *   Recv:
 *     { type: "connected", message, conversation_id }
 *     { type: "assistant_typing", content: true }
 *     { type: "assistant_message", content: "..." }
 *     { type: "error", content: "..." }
 *
 * Mounted globally by `DashboardLayout` so every authenticated route
 * gets the floater. SSR-disabled because it touches `WebSocket` and
 * `localStorage`.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Bot, History, Loader2, MessageCircle, Mic, Plus, Send, X } from "lucide-react";
import { apiBaseUrl } from "@/lib/env";
import { useAccessToken } from "@/lib/auth-hooks";
import { useAuth } from "@/lib/auth-context";
import { getAssistantWsToken } from "@/lib/assistant-model-api";
import { AssistantModelPicker } from "./assistant-model-picker";
import { AssistantVoiceMode } from "./voice-mode";
import { ConversationHistory, type StoredMessage } from "./conversation-history";
import { MarkdownMessage } from "./markdown-message";
import {
    EditProposalCard,
    withProposalResult,
    type ProposalData,
    type ProposalCampaign,
} from "./edit-proposal-card";
import type { DiffChange } from "./diff-view";

/*
 * NOTE on the sidebar offset: this component used to import
 * `useSidebarState` directly to read the sidebar's collapsed/expanded
 * width and offset itself accordingly. Under Next.js 15's Webpack
 * + dynamic({ ssr: false }) loader, that produced a chunk-graph
 * issue: the subscribed store could resolve to `undefined` inside the
 * dynamically-loaded chunk, throwing
 *   "Cannot read properties of undefined (reading 'call')"
 * on every dashboard render.
 *
 * The fix is to push the subscription up into `DashboardLayout` (which
 * already uses the store) and pass the computed offset as a prop. The
 * dynamic chunk now imports nothing from the sidebar module at all.
 */

interface ChatMessage {
    id: string;
    role: "user" | "assistant" | "system";
    content: string;
    ts: number;
    /** Present when this message is an edit-proposal diff card (not text). */
    proposal?: ProposalData;
}

type WsStatus = "idle" | "connecting" | "open" | "closed" | "error";

function resolveWsBase(): string {
    try {
        const base = new URL(apiBaseUrl());
        base.protocol = base.protocol === "https:" ? "wss:" : "ws:";
        base.search = "";
        base.hash = "";
        return base.toString().replace(/\/+$/, "");
    } catch {
        if (typeof window !== "undefined") {
            const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
            return `${proto}//${window.location.hostname}:8000/api/v1`;
        }
        return "ws://127.0.0.1:8000/api/v1";
    }
}

function uid(): string {
    if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
        return crypto.randomUUID();
    }
    return `m_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
}

const GREETING_TEXT =
    "Hi — I can help with your campaigns, contacts, calls, meetings and more. Try “Show me today's calls”, “Start the Q1 campaign”, or “Book a 30-min call with Daisy tomorrow at 3pm”.";

function greetingMessage(): ChatMessage {
    return { id: uid(), role: "system", content: GREETING_TEXT, ts: Date.now() };
}

// Floating assistant is anchored to the bottom-right of the viewport.
// Right-anchoring removes the previous sidebar-overlap problem entirely
// — no offset prop or sidebar-state subscription is needed. The header's
// notification bell sits at top-right, so bottom-right is otherwise
// clear of UI chrome.
export function FloatingAssistant() {
    const router = useRouter();
    const [open, setOpen] = useState(false);
    // Voice mode: tapping the mic swaps the text chat body for the live
    // voice-agent transcript (our STT/TTS + the same tool agent). The text WS
    // is torn down while in voice mode so the two don't run concurrently.
    const [voiceMode, setVoiceMode] = useState(false);
    const [status, setStatus] = useState<WsStatus>("idle");
    const [typing, setTyping] = useState(false);
    // An answer was asked for and has not fully arrived on this socket.
    const answeringRef = useRef(false);
    const [messages, setMessages] = useState<ChatMessage[]>([greetingMessage()]);
    // Conversation-thread management (proper per-conversation history):
    // showHistory swaps the body for the conversation list; conversationEpoch
    // is bumped whenever the active thread changes so wsUrl re-memoizes and
    // the open/close effect re-binds the socket to the new conversation —
    // the same reconnect chain a token rotation uses.
    const [showHistory, setShowHistory] = useState(false);
    const [conversationEpoch, setConversationEpoch] = useState(0);
    const [input, setInput] = useState("");
    const panelRef = useRef<HTMLDivElement>(null);
    // Escape and the X button close the panel from the keyboard: focus then
    // returns to the launcher (it is not on the page while the panel is open).
    const launcherRef = useRef<HTMLButtonElement>(null);
    const returnFocusRef = useRef(false);
    useEffect(() => {
        if (open || !returnFocusRef.current) return;
        returnFocusRef.current = false;
        launcherRef.current?.focus();
    }, [open]);
    // Opening takes the launcher off the page, so focus moves into the panel.
    useEffect(() => {
        if (open) panelRef.current?.focus();
    }, [open]);
    const wsRef = useRef<WebSocket | null>(null);
    // The ref is authoritative for the async paths (connect, socket handlers);
    // `conversationId` mirrors it for the two child components that need the
    // value at RENDER time. Reading the ref during render is not safe under
    // the React Compiler, so every write below updates both.
    const conversationIdRef = useRef<string | null>(null);
    const [conversationId, setConversationId] = useState<string | null>(null);
    const setConversationIdEverywhere = useCallback((id: string | null) => {
        conversationIdRef.current = id;
        setConversationId(id);
    }, []);
    const reconnectAttemptsRef = useRef(0);
    const reconnectTimerRef = useRef<number | null>(null);
    // Set when the server refuses the user until they accept the current
    // terms; stops the reconnect loop. Cleared when the panel is (re)opened.
    const legalRefusedRef = useRef(false);
    const messagesEndRef = useRef<HTMLDivElement | null>(null);
    // Keepalive: ping every ~25s so an idle WS isn't closed by proxies/LBs
    // (the "reconnecting" churn). Cleared on every teardown.
    const keepAliveTimerRef = useRef<number | null>(null);
    // Connect epoch: bumped on every teardown so an async connect() whose
    // ticket fetch is still in flight can detect it was superseded and abort
    // instead of opening an orphan socket.
    const connectEpochRef = useRef(0);

    // Reactive token via Phase 2's AuthContext-backed hook. Subscribing
    // here means wsUrl re-computes on login, on cross-tab logout (storage
    // event), and on access-token rotation (refresh).
    //
    // AH-Phase-A: the JWT is no longer embedded in the WS URL. URL
    // carries only the resumable conversation_id.
    //
    // AH-Phase-F2: gate now keys on `user` (came from /auth/me, which
    // works via HttpOnly cookies) rather than `accessToken` (which is
    // null when the Bearer fallback is disabled). The backend tries
    // the talky_at cookie before falling back to the first-frame
    // {type:"auth",token} message:
    //   - Bearer fallback ON:  accessToken is set → frontend sends
    //     auth frame on open → backend uses it.
    //   - Bearer fallback OFF: accessToken is null but cookie travels
    //     on the WS handshake → backend uses cookie, no auth frame
    //     needed.
    // A token rotation does NOT reconnect: the socket authenticated once
    // with its ticket, and connect() reads the latest bearer through
    // accessTokenRef whenever a (re)connect really happens.
    const accessToken = useAccessToken();
    const { user } = useAuth();
    // Latest-value mirror for the async connect path. The ws-ticket is fetched
    // per connect and the socket authenticates once, so a routine rotation of
    // the access token must NOT re-run the lifecycle effect (that would close a
    // live socket mid-turn and drop the reply). The bearer fallback still reads
    // the freshest token when a connect or reconnect actually happens.
    const accessTokenRef = useRef(accessToken);
    useEffect(() => { accessTokenRef.current = accessToken; }, [accessToken]);
    // Base socket URL only — the `conversation_id` query param is appended in
    // connect() from the ref. Reading a ref here (during render) is unsafe
    // under the React Compiler, which may skip the render entirely; and the
    // reconnect chain never actually depended on this string changing:
    // `connect` lists conversationEpoch itself, so a thread switch changes
    // ITS identity and the lifecycle effect re-connects, picking up whatever
    // the ref holds at that moment.
    const wsUrl = useMemo(() => {
        if (!user) return null;
        return `${resolveWsBase()}/assistant/chat`;
    }, [user]);

    const isAuthed = wsUrl !== null;

    // When the assistant is opened by an unauthenticated user, send them
    // to /auth/login with a from=assistant marker so the post-login
    // redirect returns them to the hero instead of /dashboard. Preserve
    // the current URL as `next` so we land back exactly where the user
    // was chatting (or "/" when called from the homepage).
    // Start a fresh thread: clear the id BEFORE bumping the epoch so the
    // reconnect that the epoch triggers builds a URL without a
    // conversation_id, and the backend opens a new conversation row on
    // first persist.
    const startNewConversation = useCallback(() => {
        answeringRef.current = false;
        setConversationIdEverywhere(null);
        setMessages([greetingMessage()]);
        setShowHistory(false);
        setVoiceMode(false);
        setConversationEpoch((e) => e + 1);
    }, [setConversationIdEverywhere]);

    // Resume a stored thread: rehydrate the transcript locally and re-bind
    // the socket so the backend loads the same history for the model.
    const openConversation = useCallback((id: string, stored: StoredMessage[]) => {
        answeringRef.current = false;
        setConversationIdEverywhere(id);
        const mapped: ChatMessage[] = stored
            .filter(
                (m) =>
                    (m?.role === "user" || m?.role === "assistant") &&
                    typeof m?.content === "string" &&
                    m.content.length > 0,
            )
            .map((m) => ({
                id: uid(),
                role: m.role as "user" | "assistant",
                content: m.content as string,
                ts: m.timestamp ? Date.parse(m.timestamp) || Date.now() : Date.now(),
            }));
        setMessages(mapped.length ? mapped : [greetingMessage()]);
        setShowHistory(false);
        setVoiceMode(false);
        setConversationEpoch((e) => e + 1);
    }, [setConversationIdEverywhere]);

    const goToSignIn = useCallback(() => {
        if (typeof window === "undefined") return;
        const currentPath = `${window.location.pathname}${window.location.search}`;
        const params = new URLSearchParams({ from: "assistant" });
        // Only set `next` when it's a non-auth path — pointing it back at
        // /auth/login itself would loop.
        if (
            currentPath &&
            !currentPath.startsWith("/auth/")
        ) {
            params.set("next", currentPath || "/");
        }
        // Client-side navigation to an internal route: the assistant panel is
        // just a widget, so there is no session state to tear down here — and
        // a hard `location.href` assignment to a relative path is exactly what
        // next/no-location-assign-relative-destination warns about.
        router.push(`/auth/login?${params.toString()}`);
    }, [router]);

    // Phase 6 universal-auth-state: closeSocket is the planned-teardown
    // path (panel collapsed, unmount, token rotation, logout). Strip the
    // event handlers off the outgoing socket BEFORE calling .close() so
    // the asynchronous onclose firing later — which would normally
    // trigger the backoff-reconnect — can't clobber a freshly-opened
    // replacement socket. Without this, a token rotation that opens a
    // new ws while the old one is still draining its close would have
    // the old's onclose null out wsRef.current and schedule a redundant
    // reconnect of the now-valid new connection.
    const closeSocket = useCallback(() => {
        // Supersede any in-flight async connect() (its ticket fetch may still be
        // pending) so it won't open an orphan socket after this teardown.
        connectEpochRef.current += 1;
        const ws = wsRef.current;
        wsRef.current = null;
        if (reconnectTimerRef.current !== null) {
            window.clearTimeout(reconnectTimerRef.current);
            reconnectTimerRef.current = null;
        }
        if (keepAliveTimerRef.current !== null) {
            window.clearInterval(keepAliveTimerRef.current);
            keepAliveTimerRef.current = null;
        }
        if (ws) {
            ws.onopen = null;
            ws.onmessage = null;
            ws.onerror = null;
            ws.onclose = null;
            if (ws.readyState !== WebSocket.CLOSED) {
                try {
                    ws.close();
                } catch {
                    /* noop */
                }
            }
        }
    }, []);

    // Named function expression so the reconnect timer below can schedule
    // *itself* without reading the outer `connect` const before it is
    // initialised (which the compiler rejects, and which would otherwise need
    // a second ref just to point back at this callback).
    const connect = useCallback(async function connectImpl(): Promise<void> {
        // Referenced only to keep it in the dependency list: switching threads
        // (New chat / opening one from History) bumps the epoch, which changes
        // this callback's identity and makes the lifecycle effect below
        // re-connect, re-reading conversationIdRef as it builds the URL.
        void conversationEpoch;
        if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) return;
        if (!wsUrl) {
            // No token — the panel renders an inline "Sign in" CTA, so we
            // just stay idle. Avoid pushing a duplicate system message
            // every time the panel opens.
            setStatus("idle");
            return;
        }
        setStatus("connecting");
        // Fetch a short-lived ticket over authed HTTP (the cookie works there
        // but NOT on the cross-origin WS handshake) and send it as the auth
        // frame in onopen. This HTTP call doubles as the authoritative
        // "am I still logged in?" probe: if it can't mint a ticket (and there's
        // no bearer fallback), the session is genuinely gone.
        const myEpoch = connectEpochRef.current;
        const wsTicket = await getAssistantWsToken();
        // A teardown or newer connect happened while awaiting the ticket — abort
        // so we don't open an orphan socket (async-connect race guard).
        if (myEpoch !== connectEpochRef.current) return;
        if (!wsTicket && !accessTokenRef.current) {
            // Genuinely unauthenticated (HTTP session lost) — NOT a transient WS
            // drop. Show the sign-in CTA via idle status; do not reconnect-spam.
            setStatus("idle");
            return;
        }
        // Bind to the current thread at CONNECT time (the ref is authoritative
        // and always at least as fresh as anything render could have seen).
        const params = new URLSearchParams();
        if (conversationIdRef.current) params.set("conversation_id", conversationIdRef.current);
        const qs = params.toString();
        const socketUrl = `${wsUrl}${qs ? `?${qs}` : ""}`;
        let ws: WebSocket;
        try {
            ws = new WebSocket(socketUrl);
        } catch {
            setStatus("error");
            return;
        }
        wsRef.current = ws;

        ws.onopen = () => {
            reconnectAttemptsRef.current = 0;
            setStatus("open");
            // Auth via the first {type:"auth",token} frame. The backend tries
            // the talky_at cookie first, but that cookie is NOT reliably sent on
            // the cross-origin WS handshake — so we ALWAYS send a token frame,
            // using the short-lived ticket fetched over authed HTTP (wsTicket,
            // which carries the same identity as the login token). Falls back to
            // the in-memory bearer accessToken for admin / native-shell clients.
            const wsAuthToken = wsTicket ?? accessTokenRef.current;
            if (wsAuthToken) {
                try {
                    ws.send(JSON.stringify({ type: "auth", token: wsAuthToken }));
                } catch {
                    // Send failure here just means the socket already
                    // closed; onclose will handle status.
                }
            }
            // Keepalive: a periodic app-level ping keeps the idle socket alive
            // through proxies / load-balancers that close quiet connections
            // (~60-120s) — the root cause of the "reconnecting" churn. The
            // backend ignores any non-user_message frame, so this is a no-op
            // server-side beyond resetting the idle timer.
            if (keepAliveTimerRef.current !== null) {
                window.clearInterval(keepAliveTimerRef.current);
            }
            keepAliveTimerRef.current = window.setInterval(() => {
                if (ws.readyState === WebSocket.OPEN) {
                    try {
                        ws.send(JSON.stringify({ type: "ping" }));
                    } catch {
                        /* socket closing; onclose handles reconnect */
                    }
                }
            }, 25_000);
        };

        ws.onmessage = (event) => {
            let payload: {
                type?: string;
                content?: unknown;
                conversation_id?: string;
                id?: unknown;
                delta?: unknown;
                proposal_id?: string;
                tool?: string;
                warnings?: string[];
                changes?: DiffChange[];
                campaigns?: ProposalCampaign[];
                duplicate?: ProposalData["duplicate"];
                applied?: boolean;
                error?: string;
                code?: string;
            };
            try {
                payload = JSON.parse(event.data);
            } catch {
                return;
            }

            switch (payload.type) {
                case "connected":
                    // A fresh connection has no turn in flight; a reply that was
                    // streaming on a previous socket is never coming here. The
                    // server finishes it and saves it, so say where it will be.
                    setTyping(false);
                    if (answeringRef.current) {
                        answeringRef.current = false;
                        setMessages((prev) => [
                            ...prev,
                            {
                                id: uid(),
                                role: "system",
                                content: "The chat was closed while I was still answering. The finished answer is kept in Conversation history (the clock button above).",
                                ts: Date.now(),
                            },
                        ]);
                    }
                    if (payload.conversation_id && payload.conversation_id !== "new") {
                        setConversationIdEverywhere(payload.conversation_id);
                    }
                    break;
                case "conversation_created":
                    // Backend persisted a new conversation row — capture its id
                    // so a reconnect resumes this same thread.
                    if (typeof payload.conversation_id === "string") {
                        setConversationIdEverywhere(payload.conversation_id);
                    }
                    break;
                case "assistant_typing":
                    answeringRef.current = Boolean(payload.content);
                    setTyping(Boolean(payload.content));
                    break;
                // --- streaming (token-by-token) ---
                case "assistant_message_start": {
                    const startId = typeof payload.id === "string" ? payload.id : uid();
                    answeringRef.current = true;
                    setTyping(false);
                    setMessages((prev) => [
                        ...prev,
                        { id: startId, role: "assistant", content: "", ts: Date.now() },
                    ]);
                    break;
                }
                case "assistant_token": {
                    const tokId = typeof payload.id === "string" ? payload.id : null;
                    const delta = typeof payload.delta === "string" ? payload.delta : "";
                    if (!tokId || !delta) break;
                    setMessages((prev) =>
                        prev.map((m) =>
                            m.id === tokId ? { ...m, content: m.content + delta } : m,
                        ),
                    );
                    break;
                }
                case "assistant_message_end": {
                    const endId = typeof payload.id === "string" ? payload.id : null;
                    answeringRef.current = false;
                    setTyping(false);
                    if (endId && typeof payload.content === "string") {
                        const finalText = payload.content;
                        setMessages((prev) =>
                            prev.map((m) => (m.id === endId ? { ...m, content: finalText } : m)),
                        );
                    }
                    break;
                }
                case "assistant_message":
                    answeringRef.current = false;
                    setTyping(false);
                    setMessages((prev) => [
                        ...prev,
                        {
                            id: uid(),
                            role: "assistant",
                            content: typeof payload.content === "string" ? payload.content : "",
                            ts: Date.now(),
                        },
                    ]);
                    break;
                // --- edit proposal (diff accept/reject) ---
                case "edit_proposal": {
                    const pid = typeof payload.proposal_id === "string" ? payload.proposal_id : uid();
                    answeringRef.current = false;
                    setTyping(false);
                    setMessages((prev) => [
                        ...prev,
                        {
                            id: pid,
                            role: "assistant",
                            content: "",
                            ts: Date.now(),
                            proposal: {
                                proposalId: pid,
                                tool: typeof payload.tool === "string" ? payload.tool : "",
                                warnings: Array.isArray(payload.warnings) ? payload.warnings : undefined,
                                changes: Array.isArray(payload.changes) ? payload.changes : undefined,
                                campaigns: Array.isArray(payload.campaigns) ? payload.campaigns : undefined,
                                duplicate:
                                    payload.duplicate && typeof payload.duplicate === "object"
                                        ? (payload.duplicate as ProposalData["duplicate"])
                                        : undefined,
                                status: "pending",
                            },
                        },
                    ]);
                    break;
                }
                case "proposal_result": {
                    setTyping(false);
                    const pid = typeof payload.proposal_id === "string" ? payload.proposal_id : null;
                    if (!pid) break;
                    setMessages((prev) =>
                        prev.map((m) => {
                            if (m.id !== pid || !m.proposal) return m;
                            return { ...m, proposal: withProposalResult(m.proposal, payload) };
                        }),
                    );
                    break;
                }
                case "error":
                    if (payload.code === "legal_acceptance_required") {
                        legalRefusedRef.current = true;
                    }
                    setTyping(false);
                    setMessages((prev) => [
                        ...prev,
                        {
                            id: uid(),
                            role: "system",
                            content:
                                typeof payload.content === "string"
                                    ? payload.content
                                    : "Assistant error.",
                            ts: Date.now(),
                        },
                    ]);
                    break;
                default:
                    break;
            }
        };

        ws.onerror = () => {
            setStatus("error");
        };

        ws.onclose = (closeEvent) => {
            if (closeEvent?.code === 1008 && closeEvent.reason === "legal_acceptance_required") {
                legalRefusedRef.current = true;
            }
            // Only act if this is still the active socket (a planned teardown or
            // a newer connect supersedes this one).
            if (wsRef.current !== ws) return;
            wsRef.current = null;
            if (keepAliveTimerRef.current !== null) {
                window.clearInterval(keepAliveTimerRef.current);
                keepAliveTimerRef.current = null;
            }
            // Every close while the panel is open is treated as TRANSIENT (idle
            // drop, network blip, stale ticket) → reconnect with backoff, and
            // each reconnect fetches a FRESH ticket. We deliberately do NOT show
            // "session expired" on a close code: a genuine auth loss is detected
            // in connect() when the ticket can't be minted (→ sign-in CTA). This
            // is what stops a momentary WS hiccup from logging the user out.
            // Terms not accepted: reconnecting cannot succeed and only costs the
            // server work; stay closed until the panel is opened again.
            if (legalRefusedRef.current) {
                setStatus("closed");
            } else if (open && reconnectAttemptsRef.current < 8) {
                const attempt = reconnectAttemptsRef.current + 1;
                reconnectAttemptsRef.current = attempt;
                setStatus("connecting");
                const delay = Math.min(15_000, 500 * 2 ** attempt);
                reconnectTimerRef.current = window.setTimeout(() => { void connectImpl(); }, delay);
            } else {
                setStatus("closed");
            }
        };
    }, [open, wsUrl, conversationEpoch, setConversationIdEverywhere]);

    // Lifecycle: connect when expanded, close when collapsed. The cleanup
    // closes the prior socket cleanly (Phase 6 detaches its event handlers
    // first, so the delayed onclose can't misfire). An access-token rotation
    // deliberately does not re-run this effect: it would close a live socket
    // mid-turn and drop the reply.
    //
    // conversationIdRef preserves the assistant_conversations row id
    // across a reconnect, so the backend's resume-on-conversation_id
    // path (assistant_ws.py STEP 3) replays the full message history.
    useEffect(() => {
        // Voice mode owns its OWN socket (/assistant/voice); tear the text WS
        // down while it's active so the two never run concurrently.
        if (open && !voiceMode) {
            // Fresh open → reset the backoff so a prior exhausted reconnect
            // sequence doesn't prevent this open from connecting.
            reconnectAttemptsRef.current = 0;
            legalRefusedRef.current = false;
            connect();
        } else {
            closeSocket();
        }
        return () => {
            // The effect's cleanup also runs on unmount.
            closeSocket();
        };
    }, [open, voiceMode, connect, closeSocket]);

    // Auto-scroll on new messages.
    useEffect(() => {
        messagesEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
    }, [messages, typing]);

    // Close on any tap/click outside the panel (alongside the header's X
    // button and Escape). Capture-phase pointerdown
    // mirrors the shared Select. Taps inside portalled popovers that belong
    // to the panel — the model picker's listbox renders under document.body
    // — count as inside, or picking a model would slam the chat shut.
    useEffect(() => {
        if (!open) return;
        const onPointerDown = (e: PointerEvent) => {
            const panel = panelRef.current;
            if (!panel || !(e.target instanceof Node)) return;
            if (panel.contains(e.target)) return;
            if (e.target instanceof Element && e.target.closest('[role="listbox"]')) return;
            setOpen(false);
        };
        const onKeyDown = (e: KeyboardEvent) => {
            // A popover that consumed its own Escape (the model picker stops
            // propagation / prevents default) must not also close the chat.
            if (e.key === "Escape" && !e.defaultPrevented) { returnFocusRef.current = true; setOpen(false); }
        };
        window.addEventListener("pointerdown", onPointerDown, { capture: true });
        window.addEventListener("keydown", onKeyDown);
        return () => {
            window.removeEventListener("pointerdown", onPointerDown, { capture: true } as AddEventListenerOptions);
            window.removeEventListener("keydown", onKeyDown);
        };
    }, [open]);

    const sendMessage = useCallback(() => {
        const trimmed = input.trim();
        if (!trimmed) return;
        const ws = wsRef.current;
        if (!ws || ws.readyState !== WebSocket.OPEN) {
            setMessages((prev) => [
                ...prev,
                {
                    id: uid(),
                    role: "system",
                    content: "Not connected. Trying to reconnect…",
                    ts: Date.now(),
                },
            ]);
            connect();
            return;
        }
        setMessages((prev) => [
            ...prev,
            { id: uid(), role: "user", content: trimmed, ts: Date.now() },
        ]);
        setInput("");
        setTyping(true);
        try {
            ws.send(JSON.stringify({ type: "user_message", content: trimmed }));
            answeringRef.current = true;
        } catch {
            setTyping(false);
            setMessages((prev) => [
                ...prev,
                {
                    id: uid(),
                    role: "system",
                    content: "Failed to send. Reconnecting…",
                    ts: Date.now(),
                },
            ]);
            connect();
        }
    }, [connect, input]);

    const sendProposalAction = useCallback(
        (proposalId: string, action: "apply" | "reject" | "overwrite" | "status") => {
            const ws = wsRef.current;
            if (!ws || ws.readyState !== WebSocket.OPEN) {
                // Socket dropped — the proposal lives server-side (in-process),
                // so a reconnect lets the user try again. Surface a hint.
                setMessages((prev) => [
                    ...prev,
                    {
                        id: uid(),
                        role: "system",
                        content: "Not connected — reconnecting. Check the saved action record before submitting again.",
                        ts: Date.now(),
                    },
                ]);
                connect();
                return;
            }
            if (action === "apply" || action === "overwrite") setTyping(true);
            try {
                ws.send(
                    JSON.stringify({
                        type: action === "status" ? "proposal_status" : action === "reject" ? "reject_proposal" : "apply_proposal",
                        proposal_id: proposalId,
                        // Overwrite-existing on a duplicate card; the server
                        // resolves the target id from its stored proposal.
                        ...(action === "overwrite" ? { mode: "overwrite" } : {}),
                    }),
                );
                if (action === "apply" || action === "overwrite") setMessages((previous) => previous.map((message) =>
                    message.id === proposalId && message.proposal
                        ? { ...message, proposal: { ...message.proposal, status: "submitting" } }
                        : message));
            } catch {
                setTyping(false);
                if (action === "apply" || action === "overwrite") setMessages((previous) => previous.map((message) =>
                    message.id === proposalId && message.proposal
                        ? { ...message, proposal: { ...message.proposal, status: "unknown", error: "The connection closed before a saved result was received." } }
                        : message));
            }
        },
        [connect],
    );

    const onInputKeyDown = useCallback(
        (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
            if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                sendMessage();
            }
        },
        [sendMessage],
    );

    const statusLabel = useMemo(() => {
        switch (status) {
            case "connecting":
                return "Connecting…";
            case "open":
                return "Online";
            case "closed":
                return "Offline";
            case "error":
                return "Connection error";
            default:
                return "Ready";
        }
    }, [status]);

    return (
        <>
            {/* Collapsed launcher — anchored bottom-right, away from the
                sidebar entirely. Theme tokens (background / foreground /
                border / muted) keep the panel correct in both light and
                dark mode; the cyan brand colour is the same in both. */}
            {!open && (
                <button
                    ref={launcherRef}
                    type="button"
                    onClick={() => setOpen(true)}
                    aria-label="Open AI assistant"
                    className="fixed bottom-5 right-4 sm:bottom-6 sm:right-6 z-50 inline-flex h-12 w-12 items-center justify-center rounded-full bg-cyan-600 text-white shadow-lg ring-1 ring-cyan-900/40 dark:ring-cyan-300/30 transition-[transform,box-shadow] hover:scale-105 hover:bg-cyan-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                    <MessageCircle className="h-5 w-5" />
                </button>
            )}

            {/* Expanded chat panel — same anchor as the launcher. */}
            {open && (
                <div
                    ref={panelRef}
                    role="dialog"
                    aria-label="AI Assistant"
                    tabIndex={-1}
                    className="outline-none fixed bottom-5 right-4 sm:bottom-6 sm:right-6 z-50 flex h-[min(42rem,calc(100vh-5rem))] w-[30rem] max-w-[calc(100vw-1.5rem)] flex-col overflow-hidden rounded-2xl border border-border bg-background text-foreground shadow-2xl"
                >
                    {/* Header. Below sm it wraps to two rows — title + X on the
                        first, model picker + history/new/mic on the second —
                        because one row cannot hold all of it on narrow phones
                        (~363px of content vs 264px at a 320px viewport). At sm+
                        it is the original single row with the X at the end. */}
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-cyan-600/10 px-4 py-3 sm:flex-nowrap">
                        <div className="-order-3 flex items-center gap-2 text-sm sm:order-none">
                            <Bot className="h-5 w-5 text-cyan-600 dark:text-cyan-400" />
                            <div className="flex flex-col leading-tight">
                                <span className="font-semibold text-foreground">Assistant</span>
                                <span className="text-[10px] uppercase tracking-wide text-muted-foreground">
                                    {statusLabel}
                                </span>
                            </div>
                        </div>
                        {!voiceMode && <AssistantModelPicker />}
                        {isAuthed && (
                            <button
                                type="button"
                                onClick={() => setShowHistory((v) => !v)}
                                aria-label="Conversation history"
                                aria-pressed={showHistory}
                                title="Conversation history"
                                className={`rounded-md p-1.5 transition-colors ${
                                    showHistory
                                        ? "bg-cyan-600 text-white hover:bg-cyan-500"
                                        : "text-muted-foreground hover:bg-muted hover:text-foreground"
                                }`}
                            >
                                <History className="h-4 w-4" />
                            </button>
                        )}
                        {isAuthed && (
                            <button
                                type="button"
                                onClick={startNewConversation}
                                aria-label="New conversation"
                                title="New conversation"
                                className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                            >
                                <Plus className="h-4 w-4" />
                            </button>
                        )}
                        {isAuthed && (
                            <button
                                type="button"
                                onClick={() => setVoiceMode((v) => !v)}
                                aria-label={voiceMode ? "Switch to text chat" : "Talk to the assistant"}
                                aria-pressed={voiceMode}
                                title={voiceMode ? "Switch to text chat" : "Talk to the assistant"}
                                className={`rounded-md p-1.5 transition-colors ${
                                    voiceMode
                                        ? "bg-cyan-600 text-white hover:bg-cyan-500"
                                        : "text-muted-foreground hover:bg-muted hover:text-foreground"
                                }`}
                            >
                                <Mic className="h-4 w-4" />
                            </button>
                        )}
                        <button
                            type="button"
                            onClick={() => { returnFocusRef.current = true; setOpen(false); }}
                            aria-label="Close assistant"
                            className="-order-2 rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground sm:order-none"
                        >
                            <X className="h-4 w-4" />
                        </button>
                        {/* Zero-height full-width break: forces the two-row wrap
                            below sm deterministically (title + X above it, the
                            controls after it); hidden at sm+. */}
                        <div aria-hidden className="-order-1 h-0 basis-full sm:hidden" />
                    </div>

                    {voiceMode ? (
                        <AssistantVoiceMode
                            conversationId={conversationId}
                            onClose={() => setVoiceMode(false)}
                            onConversationId={setConversationIdEverywhere}
                        />
                    ) : showHistory ? (
                        <ConversationHistory
                            activeId={conversationId}
                            onOpen={openConversation}
                        />
                    ) : (
                    <>
                    {/* Messages */}
                    <div className="flex-1 overflow-y-auto overflow-x-hidden px-3 py-3 space-y-2">
                        {messages.map((msg) => (
                            <MessageRow key={msg.id} msg={msg} onProposalAction={sendProposalAction} />
                        ))}
                        {!isAuthed && (
                            <div className="rounded-lg border border-cyan-500/30 bg-cyan-500/10 p-3 text-[12px] text-foreground">
                                <p className="mb-2">
                                    Sign in to chat with the assistant. We&apos;ll bring you
                                    straight back here after you log in.
                                </p>
                                <button
                                    type="button"
                                    onClick={goToSignIn}
                                    className="inline-flex items-center justify-center rounded-md bg-cyan-600 px-3 py-1.5 text-xs font-medium text-white transition-colors hover:bg-cyan-500"
                                >
                                    Sign in to continue
                                </button>
                            </div>
                        )}
                        {typing && (
                            <div className="flex items-center gap-2 text-xs text-muted-foreground px-2">
                                <Loader2 className="h-3 w-3 animate-spin" />
                                Assistant is thinking…
                            </div>
                        )}
                        <div ref={messagesEndRef} />
                    </div>

                    {/* Composer */}
                    <div className="border-t border-border bg-background px-3 py-2">
                        <div className="flex items-end gap-2">
                            <textarea
                                value={input}
                                onChange={(e) => setInput(e.target.value)}
                                onKeyDown={onInputKeyDown}
                                placeholder={
                                    !isAuthed
                                        ? "Sign in to start chatting…"
                                        : status === "open"
                                            ? "Ask anything — “show today's calls”, “start campaign X”…"
                                            : "Reconnecting…"
                                }
                                rows={1}
                                className="flex-1 resize-none rounded-lg border border-input bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                                disabled={!isAuthed || status !== "open"}
                            />
                            <button
                                type="button"
                                onClick={isAuthed ? sendMessage : goToSignIn}
                                disabled={isAuthed && (status !== "open" || !input.trim())}
                                aria-label={isAuthed ? "Send message" : "Sign in"}
                                className="inline-flex h-9 w-9 items-center justify-center rounded-lg bg-cyan-600 text-white transition-colors hover:bg-cyan-500 disabled:cursor-not-allowed disabled:opacity-50"
                            >
                                <Send className="h-4 w-4" />
                            </button>
                        </div>
                    </div>
                    </>
                    )}
                </div>
            )}
        </>
    );
}

function MessageRow({
    msg,
    onProposalAction,
}: {
    msg: ChatMessage;
    onProposalAction: (id: string, action: "apply" | "reject" | "overwrite" | "status") => void;
}) {
    if (msg.proposal) {
        return (
            <div className="flex justify-start">
                <div className="max-w-[92%]">
                    <EditProposalCard
                        proposal={msg.proposal}
                        onApply={(id) => onProposalAction(id, "apply")}
                        onCheck={(id) => onProposalAction(id, "status")}
                        onReject={(id) => onProposalAction(id, "reject")}
                        onOverwrite={(id) => onProposalAction(id, "overwrite")}
                    />
                </div>
            </div>
        );
    }
    if (msg.role === "system") {
        return (
            <div className="rounded-lg border border-amber-500/20 bg-amber-500/10 px-3 py-2 text-[12px] text-amber-700 [overflow-wrap:anywhere] dark:text-amber-300">
                {msg.content}
            </div>
        );
    }
    const isUser = msg.role === "user";
    return (
        <div className={`flex ${isUser ? "justify-end" : "justify-start"}`}>
            <div
                className={`max-w-[85%] rounded-2xl px-3 py-2 text-sm [overflow-wrap:anywhere] ${
                    isUser
                        ? "whitespace-pre-wrap bg-cyan-600 text-white"
                        : "bg-muted text-foreground"
                }`}
            >
                {isUser ? msg.content : <MarkdownMessage content={msg.content} />}
            </div>
        </div>
    );
}
