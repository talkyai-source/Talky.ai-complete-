"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Modal } from "@/components/ui/modal";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import type { Campaign } from "@/lib/dashboard-api";
import type { CampaignActions } from "@/lib/permissions";
import { parseCommandInput, CommandResultCategory } from "@/lib/campaign-performance";
import { campaignStatusLabel } from "@/lib/campaign-status";
import { useRouter } from "next/navigation";
import { cn } from "@/lib/utils";
import { CampaignReadinessNotice, useCampaignReadiness } from "@/components/campaigns/campaign-readiness";

type Result = {
    id: string;
    category: CommandResultCategory;
    title: string;
    subtitle?: string;
    href?: string;
    action?: () => void;
    disabled?: boolean;
    /** Not offered to this role (QA F1-21). */
    hidden?: boolean;
};

function matchScore(text: string, query: string) {
    const t = text.toLowerCase();
    const q = query.toLowerCase();
    if (q.length === 0) return 0;
    if (t === q) return 1000;
    if (t.startsWith(q)) return 700;
    if (t.includes(q)) return 300;
    return 0;
}

export function CommandBar({
    campaigns,
    onPause,
    onResume,
    onExport,
    allowed = { create: true, update: true, delete: true },
}: {
    campaigns: Campaign[];
    /** Pauses the given campaigns (only the running ones are acted on). */
    onPause: (campaigns: Campaign[]) => Promise<void>;
    /** Opens the shared Start / Resume dialog for these campaign ids. */
    onResume: (ids: string[]) => void;
    /** 3.4 E4: "Export campaigns" opens the campaigns Export window. */
    onExport: () => void;
    /** What the signed-in role may do (QA F1-21); everything by default. */
    allowed?: CampaignActions;
}) {
    const router = useRouter();
    const [open, setOpen] = useState(false);
    const [value, setValue] = useState("");
    const [activeIndex, setActiveIndex] = useState(0);
    // The running campaigns "Pause all" asked about; null while nothing is asked.
    const [pausing, setPausing] = useState<Campaign[] | null>(null);
    const inputRef = useRef<HTMLInputElement | null>(null);
    const runningAction = useRef(false);

    const openBar = () => {
        setOpen(true);
        setActiveIndex(0);
    };

    useEffect(() => {
        const onKeyDown = (e: KeyboardEvent) => {
            const key = e.key.toLowerCase();
            const isK = key === "k";
            const meta = e.metaKey || e.ctrlKey;
            if (meta && isK) {
                e.preventDefault();
                openBar();
            }
        };
        window.addEventListener("keydown", onKeyDown);
        return () => window.removeEventListener("keydown", onKeyDown);
    }, []);

    useEffect(() => {
        if (!open) return;
        const t = window.setTimeout(() => inputRef.current?.focus(), 0);
        return () => window.clearTimeout(t);
    }, [open]);

    const parsed = useMemo(() => parseCommandInput(value), [value]);
    const pausedIds = campaigns.filter((campaign) => campaign.status.toLowerCase() === "paused").map((campaign) => campaign.id);
    const resumeVisible = open && parsed.prefix === "/" && "resume all paused campaigns".includes(parsed.query.trim().toLowerCase());
    const resumeReadiness = useCampaignReadiness(pausedIds, resumeVisible);

    const results = useMemo<Result[]>(() => {
        const q = parsed.query.trim();
        const base: Result[] = [
            { id: "nav-analytics", category: "Reports", title: "Analytics Dashboard", href: "/analytics" },
            { id: "nav-settings", category: "Settings", title: "Settings", href: "/settings" },
            { id: "nav-help", category: "Help Docs", title: "Getting Started", href: "/docs/getting-started" },
        ];

        const campaignResults: Result[] = campaigns.map((c) => ({
            id: `camp-${c.id}`,
            category: "Campaigns",
            title: c.name,
            subtitle: campaignStatusLabel(c.status),
            href: `/campaigns/${c.id}`,
        }));

        if (parsed.prefix === ">") {
            const scored = [...base, ...campaignResults]
                .map((r) => ({ r, score: matchScore(r.title, q) + (r.subtitle ? matchScore(r.subtitle, q) * 0.2 : 0) }))
                .filter((x) => x.score > 0 || q.length === 0)
                .sort((a, b) => b.score - a.score)
                .slice(0, 12)
                .map((x) => x.r);
            return scored;
        }

        if (parsed.prefix === "/") {
            const running = campaigns.filter((c) => (c.status || "").toLowerCase() === "running");
            const actions: Result[] = [
                {
                    id: "action-export",
                    category: "Reports",
                    title: "Export campaigns",
                    subtitle: "Opens export modal",
                    action: () => onExport(),
                },
                {
                    id: "action-new-campaign",
                    category: "Campaigns",
                    title: "Create new campaign",
                    subtitle: "Navigate to create flow",
                    action: () => router.push("/campaigns/new"),
                    hidden: !allowed.create,
                },
                {
                    id: "action-pause-active",
                    category: "Campaigns",
                    title: "Pause all active campaigns",
                    subtitle: running.length === 0 ? "No campaign is running" : undefined,
                    disabled: running.length === 0,
                    hidden: !allowed.update,
                    // Pausing hangs up live calls, and Enter alone gets here: ask first.
                    action: () => setPausing(running),
                },
                {
                    id: "action-resume-paused",
                    category: "Campaigns",
                    title: "Resume all paused campaigns",
                    subtitle: resumeReadiness.reason || "Calling routes are ready",
                    disabled: !resumeReadiness.ready,
                    hidden: !allowed.update,
                    // Never starts anything itself: the shared dialog asks who
                    // speaks first and sends the request.
                    action: () => {
                        if (!resumeReadiness.ready) return;
                        onResume(campaigns.filter((c) => (c.status || "").toLowerCase() === "paused").map((c) => c.id));
                    },
                },
            ];
            const scored = actions
                .filter((r) => !r.hidden)
                .map((r) => ({ r, score: matchScore(r.title, q) + (r.subtitle ? matchScore(r.subtitle, q) * 0.2 : 0) }))
                .filter((x) => x.score > 0 || q.length === 0)
                .sort((a, b) => b.score - a.score)
                .slice(0, 12)
                .map((x) => x.r);
            return scored;
        }

        // FX5: campaigns have no tags and the list reads no tag filter, so "#" offers nothing.
        if (parsed.prefix === "#") return [];
        // FX5b: the page has no list of people to search, so "@" offers nothing.
        if (parsed.prefix === "@") return [];

        const scored = [...campaignResults, ...base]
            .map((r) => ({ r, score: matchScore(r.title, q) + (r.subtitle ? matchScore(r.subtitle, q) * 0.2 : 0) }))
            .filter((x) => x.score > 0 || q.length === 0)
            .sort((a, b) => b.score - a.score)
            .slice(0, 12)
            .map((x) => x.r);

        return scored;
    }, [allowed.create, allowed.update, campaigns, onExport, onResume, parsed.prefix, parsed.query, router, resumeReadiness.ready, resumeReadiness.reason]);

    const runResult = async (r: Result) => {
        if (r.disabled || runningAction.current) return;
        setOpen(false);
        setValue("");
        if (r.action) {
            runningAction.current = true;
            try { await r.action(); }
            finally { runningAction.current = false; }
            return;
        }
        if (r.href) router.push(r.href);
    };

    const onKeyDownInput = (e: React.KeyboardEvent<HTMLInputElement>) => {
        if (e.key === "ArrowDown") {
            e.preventDefault();
            setActiveIndex((i) => Math.min(results.length - 1, i + 1));
        } else if (e.key === "ArrowUp") {
            e.preventDefault();
            setActiveIndex((i) => Math.max(0, i - 1));
        } else if (e.key === "Enter") {
            e.preventDefault();
            const r = results[activeIndex];
            if (r) void runResult(r);
        } else if (e.key === "Escape") {
            e.preventDefault();
            setOpen(false);
        }
    };

    return (
        <>
            <div className="content-card flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                <div>
                    <div className="text-sm font-semibold text-foreground">Search & Command Bar</div>
                    <div className="mt-1 text-sm text-muted-foreground">Press Ctrl + K to open.</div>
                </div>
                <div className="flex items-center gap-2">
                    <Button
                        type="button"
                        variant="outline"
                        onClick={openBar}
                        className="border-teal-500/60 bg-teal-600 text-white shadow-sm hover:bg-teal-700 hover:text-white"
                    >
                        Ctrl + K
                    </Button>
                </div>
            </div>

            <Modal
                open={open}
                onOpenChange={(next) => {
                    if (next) {
                        openBar();
                        return;
                    }
                    setOpen(false);
                    setValue("");
                    setActiveIndex(0);
                }}
                showClose
                title="Command Bar"
                description="Search campaigns, navigate, and run actions."
                size="lg"
            >
                <div className="space-y-3">
                    <Input
                        ref={inputRef}
                        value={value}
                        onChange={(e) => {
                            setValue(e.target.value);
                            setActiveIndex(0);
                        }}
                        onKeyDown={onKeyDownInput}
                        placeholder='Try "Holiday", "/pause", or "> analytics"…'
                        className="border-input bg-muted/50 text-foreground placeholder:text-muted-foreground focus-visible:ring-ring"
                    />
                    <div className="rounded-xl border border-border bg-card p-2">
                        {results.length === 0 ? (
                            <div className="px-2 py-6 text-center text-sm text-muted-foreground">No results</div>
                        ) : (
                            <div className="space-y-1">
                                {results.map((r, idx) => (
                                    <button
                                        key={r.id}
                                        type="button"
                                        disabled={r.disabled}
                                        className={cn(
                                            "flex w-full items-start justify-between gap-3 rounded-lg px-3 py-2 text-left transition-colors duration-150 ease-out",
                                            idx === activeIndex ? "bg-accent text-accent-foreground" : "hover:bg-accent hover:text-accent-foreground text-foreground"
                                        )}
                                        onMouseEnter={() => setActiveIndex(idx)}
                                        onClick={() => void runResult(r)}
                                    >
                                        <div className="min-w-0">
                                            <div className="truncate text-sm font-semibold">{r.title}</div>
                                            {r.subtitle ? <div className="truncate text-xs font-semibold text-muted-foreground">{r.subtitle}</div> : null}
                                        </div>
                                        <div className="shrink-0 text-xs font-semibold text-muted-foreground">{r.category}</div>
                                    </button>
                                ))}
                            </div>
                        )}
                    </div>
                    {resumeVisible && <CampaignReadinessNotice readiness={resumeReadiness} />}
                    <div className="text-xs font-semibold text-muted-foreground">
                        Prefixes: <span className="text-foreground">/</span> actions, <span className="text-foreground">&gt;</span> navigation
                    </div>
                </div>
            </Modal>
            <ConfirmDialog
                open={pausing !== null}
                onOpenChange={(next) => { if (!next) setPausing(null); }}
                title="Pause all active campaigns?"
                description=""
                warningText={`This pauses ${pausing?.length ?? 0} running ${pausing?.length === 1 ? "campaign" : "campaigns"} now and ends ${pausing?.length === 1 ? "its" : "their"} live calls.`}
                confirmLabel="Pause campaigns"
                pendingLabel="Pausing…"
                onConfirm={() => onPause(pausing ?? [])}
            />
        </>
    );
}
