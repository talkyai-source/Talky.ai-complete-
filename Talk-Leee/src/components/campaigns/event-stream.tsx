"use client";

import { AnimatePresence, motion } from "framer-motion";
import { useEffect, useMemo, useRef, useState } from "react";
import type { Campaign } from "@/lib/dashboard-api";
import {
    eventCategoryIcon,
    EventQuickFilter,
    filterEvents,
    groupEventTime,
    StreamEvent,
} from "@/lib/campaign-performance";
import { useEventStream } from "@/lib/event-stream-api";
import { Button } from "@/components/ui/button";
import { Modal } from "@/components/ui/modal";

type TimeGroup = "Today" | "Yesterday" | "Last 7 Days" | "Older";

function beep() {
    try {
        const WebkitAudioContext = (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
        const AudioCtx = window.AudioContext ?? WebkitAudioContext;
        if (!AudioCtx) return;
        const ctx = new AudioCtx();
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = "sine";
        o.frequency.value = 880;
        g.gain.value = 0.02;
        o.connect(g);
        g.connect(ctx.destination);
        o.start();
        const t = window.setTimeout(() => {
            o.stop();
            ctx.close();
            window.clearTimeout(t);
        }, 120);
    } catch { }
}

function toLocalStorage<T>(key: string, value: T) {
    try {
        window.localStorage.setItem(key, JSON.stringify(value));
    } catch { }
}

function fromLocalStorage<T>(key: string, fallback: T) {
    try {
        const raw = window.localStorage.getItem(key);
        if (!raw) return fallback;
        return JSON.parse(raw) as T;
    } catch {
        return fallback;
    }
}

function group(events: StreamEvent[]) {
    const out: Record<TimeGroup, StreamEvent[]> = { Today: [], Yesterday: [], "Last 7 Days": [], Older: [] };
    for (const e of events) {
        const g = groupEventTime(e.createdAt) as TimeGroup;
        out[g].push(e);
    }
    (Object.keys(out) as TimeGroup[]).forEach((k) => out[k].sort((a, b) => +new Date(b.createdAt) - +new Date(a.createdAt)));
    return out;
}

export function EventStream({
    campaigns,
}: {
    campaigns: Campaign[];
}) {
    const ROWS_VISIBLE_DESKTOP = 6;
    const ROWS_VISIBLE_MOBILE = 4;
    const MOBILE_BREAKPOINT_PX = 768;
    const firstItemRef = useRef<HTMLButtonElement | null>(null);
    const [quick, setQuick] = useState<EventQuickFilter>("All");
    const [sound, setSound] = useState(false);
    const [desktop, setDesktop] = useState(false);
    const [hidden, setHidden] = useState(false);
    const [detailsId, setDetailsId] = useState<string | null>(null);
    const [listMaxHeightPx, setListMaxHeightPx] = useState<number | null>(null);

    // Real events polled from /api/v1/events every 10s (paused when tab is
    // hidden). Replaces the prior client-side mock generator. The filter
    // is sent to the backend so we don't over-fetch categories the user
    // isn't viewing.
    const eventsQuery = useEventStream(quick);
    const events: StreamEvent[] = useMemo(() => eventsQuery.data ?? [], [eventsQuery.data]);

    // Track previous events so we can play sound / desktop notification
    // only on genuinely new entries (not on every refetch).
    const prevEventIdsRef = useRef<Set<string>>(new Set());

    useEffect(() => {
        const saved = fromLocalStorage<{ sound: boolean; desktop: boolean; quick: EventQuickFilter }>("campaigns.performance.eventPrefs", {
            sound: false,
            desktop: false,
            quick: "All",
        });
        const raf = window.requestAnimationFrame(() => {
            setSound(Boolean(saved.sound));
            setDesktop(Boolean(saved.desktop));
            setQuick(saved.quick || "All");
        });
        return () => window.cancelAnimationFrame(raf);
    }, []);

    useEffect(() => {
        toLocalStorage("campaigns.performance.eventPrefs", { sound, desktop, quick });
    }, [desktop, quick, sound]);

    useEffect(() => {
        const raf = window.requestAnimationFrame(() => {
            setHidden(fromLocalStorage<boolean>("campaigns.performance.eventStreamHidden", false));
        });
        return () => window.cancelAnimationFrame(raf);
    }, []);

    useEffect(() => {
        toLocalStorage("campaigns.performance.eventStreamHidden", hidden);
    }, [hidden]);

    useEffect(() => {
        if (!desktop) return;
        if (!("Notification" in window)) return;
        if (Notification.permission === "granted") return;
        Notification.requestPermission().catch(() => { });
    }, [desktop]);

    // Diff newly-arrived events against the previous render and fire the
    // sound / desktop notification once per new event. The previous
    // implementation fired on a 9s timer regardless of real activity.
    useEffect(() => {
        const prev = prevEventIdsRef.current;
        const fresh = events.filter((e) => !prev.has(e.id));
        if (fresh.length === 0) {
            prevEventIdsRef.current = new Set(events.map((e) => e.id));
            return;
        }
        // On first load, populate the set without firing any notification.
        if (prev.size === 0) {
            prevEventIdsRef.current = new Set(events.map((e) => e.id));
            return;
        }
        if (sound) beep();
        if (desktop && "Notification" in window && Notification.permission === "granted") {
            // Surface only the newest one to avoid notification spam.
            const top = fresh[0];
            if (top) {
                try {
                    new Notification(top.title, { body: (top.description ?? "").slice(0, 140) });
                } catch { }
            }
        }
        prevEventIdsRef.current = new Set(events.map((e) => e.id));
    }, [events, desktop, sound]);

    const filtered = useMemo(() => filterEvents(events, quick), [events, quick]);
    const grouped = useMemo(() => group(filtered), [filtered]);
    const firstNonEmptyGroup = useMemo(
        () => (Object.entries(grouped) as [TimeGroup, StreamEvent[]][]).find(([, items]) => items.length > 0)?.[0] ?? null,
        [grouped],
    );
    // The open event as last seen: new events can push it off the list while it is being read.
    const listed = useMemo(() => events.find((e) => e.id === detailsId) || null, [detailsId, events]);
    const [lastSeen, setLastSeen] = useState<StreamEvent | null>(null);
    if (listed && listed !== lastSeen) setLastSeen(listed);
    const details = listed ?? (lastSeen?.id === detailsId ? lastSeen : null);
    const relatedCampaigns = useMemo(() => {
        if (!details?.relatedCampaignIds || details.relatedCampaignIds.length === 0) return [];
        const set = new Set(details.relatedCampaignIds);
        return campaigns.filter((c) => set.has(c.id));
    }, [campaigns, details]);

    // One scroll area around the whole grouped list (not just "Today"), capped
    // to ~6 rows on md+ and ~4 rows below md. Height is measured from the
    // first rendered row so the cap always lands on a row boundary instead of
    // cutting a row in half.
    useEffect(() => {
        const gapPx = 8;

        const measure = () => {
            if (hidden) return;
            const el = firstItemRef.current;
            if (!el) {
                setListMaxHeightPx(null);
                return;
            }
            const h = el.getBoundingClientRect().height;
            if (!Number.isFinite(h) || h <= 0) return;
            const rows = window.innerWidth >= MOBILE_BREAKPOINT_PX ? ROWS_VISIBLE_DESKTOP : ROWS_VISIBLE_MOBILE;
            const maxHeight = Math.round(h * rows + gapPx * (rows - 1));
            setListMaxHeightPx(maxHeight);
        };

        const raf = window.requestAnimationFrame(measure);
        window.addEventListener("resize", measure, { passive: true });
        return () => {
            window.cancelAnimationFrame(raf);
            window.removeEventListener("resize", measure);
        };
    }, [firstNonEmptyGroup, filtered.length, hidden]);

    return (
        <div className="content-card event-stream-card">
            <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                <div>
                    <div className="text-sm font-semibold text-foreground">Event Stream</div>
                    <div className="mt-1 text-sm text-muted-foreground">Realtime operational activity and system signals.</div>
                </div>
                {/* pr-12: keeps the Hide toggle clear of the fixed chat
                    launcher's lane while scrolling (Group C, 2026-10). */}
                <div className="flex flex-wrap items-center gap-2 pr-12">
                    {(["All", "Campaigns", "System", "Alerts", "User Actions"] as EventQuickFilter[]).map((k) => (
                        <Button
                            key={k}
                            type="button"
                            variant={quick === k ? "secondary" : "outline"}
                            size="sm"
                            onClick={() => setQuick(k)}
                        >
                            {k}
                        </Button>
                    ))}
                    <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => setHidden((prev) => !prev)}
                        aria-expanded={!hidden}
                        aria-controls="event-stream-body"
                        data-testid="event-stream-hide-toggle"
                    >
                        {hidden ? "Show" : "Hide"}
                    </Button>
                </div>
            </div>

            {!hidden ? (
                <div id="event-stream-body">
                    <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-2">
                        <label className="flex items-center justify-between rounded-lg border border-border bg-background py-2 pl-3 pr-16 transition-shadow duration-150 ease-out hover:shadow-sm">
                            <div className="text-sm font-semibold text-foreground">Sound notifications</div>
                            <input
                                type="checkbox"
                                checked={sound}
                                onChange={(e) => setSound(e.target.checked)}
                                className="h-4 w-4 rounded border-input bg-background accent-primary"
                            />
                        </label>
                        <label className="flex items-center justify-between rounded-lg border border-border bg-background py-2 pl-3 pr-16 transition-shadow duration-150 ease-out hover:shadow-sm">
                            <div className="text-sm font-semibold text-foreground">Desktop notifications</div>
                            <input
                                type="checkbox"
                                checked={desktop}
                                onChange={(e) => setDesktop(e.target.checked)}
                                className="h-4 w-4 rounded border-input bg-background accent-primary"
                            />
                        </label>
                    </div>

                    <div
                        className="mt-4 space-y-6 overflow-y-auto overscroll-contain pr-1"
                        style={listMaxHeightPx ? { maxHeight: listMaxHeightPx } : undefined}
                    >
                        <AnimatePresence initial={false}>
                            {Object.entries(grouped).map(([grp, items]) => (
                                <div key={grp} className="space-y-2">
                                    {grp === "Today" || grp === "Yesterday" || grp === "Last 7 Days" ? (
                                        <div className="flex items-center justify-between gap-3">
                                            <div className="text-xs font-semibold text-muted-foreground uppercase tracking-wider">{grp}</div>
                                            <div className="inline-flex items-center rounded-lg border border-border bg-background px-2 py-0.5 text-[11px] font-semibold text-muted-foreground tabular-nums">
                                                {items.length}
                                            </div>
                                        </div>
                                    ) : (
                                        <div className="text-xs font-semibold text-muted-foreground uppercase tracking-wider">{grp}</div>
                                    )}
                                    <div className="space-y-2">
                                        {items.map((e, idx) => {
                                            const icon = eventCategoryIcon(e.category);
                                            return (
                                                <motion.button
                                                    key={e.id}
                                                    layout
                                                    initial={{ opacity: 0, x: -10 }}
                                                    animate={{ opacity: 1, x: 0 }}
                                                    exit={{ opacity: 0, x: 10 }}
                                                    type="button"
                                                    ref={grp === firstNonEmptyGroup && idx === 0 ? firstItemRef : undefined}
                                                    className="group flex w-full items-start gap-3 rounded-xl border border-border bg-background px-3 py-3 text-left transition-shadow duration-150 ease-out hover:shadow-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                                                    onClick={() => setDetailsId(e.id)}
                                                >
                                                    <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-muted text-muted-foreground dark:text-white">
                                                        <span className="text-base leading-none" aria-hidden>
                                                            {icon}
                                                        </span>
                                                    </div>
                                                    <div className="min-w-0 flex-1">
                                                        <div className="flex items-center justify-between gap-2">
                                                            <div className="truncate text-sm font-semibold text-foreground">{e.title}</div>
                                                            <div className="text-xs text-muted-foreground tabular-nums">
                                                                {new Date(e.createdAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
                                                            </div>
                                                        </div>
                                                        <div className="mt-0.5 line-clamp-2 text-xs text-muted-foreground">
                                                            {e.description}
                                                        </div>
                                                    </div>
                                                </motion.button>
                                            );
                                        })}
                                    </div>
                                </div>
                            ))}
                        </AnimatePresence>
                        {filtered.length === 0 ? (
                            <div className="py-8 text-center">
                                <div className="text-sm font-semibold text-muted-foreground">No events</div>
                            </div>
                        ) : null}
                    </div>
                </div>
            ) : null}

            <Modal
                open={detailsId !== null}
                onOpenChange={(next) => setDetailsId(next ? detailsId : null)}
                title={details ? details.title : "Event details"}
                description={details ? `${details.category} • ${new Date(details.createdAt).toLocaleString()}` : undefined}
                size="lg"
                showClose
            >
                {details ? (
                    <div className="space-y-4">
                        <div className="rounded-xl border border-border bg-muted/50 p-4">
                            <div className="text-sm text-foreground">{details.description}</div>
                        </div>
                        {details.metadata ? (
                            <div className="rounded-xl border border-border bg-card p-4">
                                <div className="text-xs font-semibold text-muted-foreground">Metadata</div>
                                <div className="mt-2 space-y-2">
                                    {Object.entries(details.metadata).map(([k, v]) => (
                                        <div key={k} className="flex items-center justify-between gap-3 border-b border-border/50 pb-1 last:border-0 last:pb-0">
                                            <div className="text-sm text-muted-foreground">{k}</div>
                                            <div className="text-sm font-semibold text-foreground font-mono">{String(v)}</div>
                                        </div>
                                    ))}
                                </div>
                            </div>
                        ) : null}
                        {relatedCampaigns.length > 0 ? (
                            <div className="rounded-xl border border-border bg-card p-4">
                                <div className="text-xs font-semibold text-muted-foreground">Related Campaigns</div>
                                <div className="mt-2 space-y-2">
                                    {relatedCampaigns.map((c) => (
                                        <div key={c.id} className="flex items-center justify-between gap-3">
                                            <div className="min-w-0">
                                                <div className="truncate text-sm font-semibold text-foreground">{c.name}</div>
                                                <div className="truncate text-xs text-muted-foreground">{c.id}</div>
                                            </div>
                                            <Button type="button" variant="outline" size="sm" asChild>
                                                <a href={`/campaigns/${c.id}`}>Open</a>
                                            </Button>
                                        </div>
                                    ))}
                                </div>
                            </div>
                        ) : null}
                    </div>
                ) : null}
            </Modal>
        </div>
    );
}

