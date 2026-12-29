"use client";

import { minutesSummaryPresentation } from "@/lib/minutes-allowance";
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useState, useRef } from "react";
import { DashboardLayout } from "@/components/layout/dashboard-layout";
import { CallIssuesBanner } from "@/components/calls/call-issues-banner";
import { LoadingSkeleton } from "@/components/states/page-states";
import { dashboardApi, DashboardSummary, Campaign } from "@/lib/dashboard-api";
import { outboundCampaignsOnly } from "@/lib/campaign-direction";
import { extendedApi, CallSeriesItem, type CallWindowResponse } from "@/lib/extended-api";
import { Clock, ArrowUpRight, Activity, PhoneCall, TrendingUp, Bot } from "lucide-react";
import Link from "next/link";
import { motion, animate, useInView, useReducedMotion } from "framer-motion";
import {
    ActivityFeed,
    AlertTimeline,
    DonutChart,
    Heatmap,
    LiveCallsTimeSeriesChart,
    StackedAreaChart,
    type LiveAnomaly,
    type LiveChartMarker,
    type LiveTimeBucket,
    type LiveWindow,
    type DualSeriesPoint,
    type FeedItem,
    type TimelineItem,
} from "@/components/ui/dashboard-charts";
import { HoverTooltip, useHoverTooltip } from "@/components/ui/hover-tooltip";
import { DialerInsights } from "@/components/dashboard/dialer-insights";
import { EmptyState, ErrorState, failedReadMessage, failedReadRequestId } from "@/components/states/page-states";
import { FirstCallSetup } from "@/components/dashboard/first-call-setup";
import { computeMinutesUsageFontPx, MINUTES_USAGE_LAYOUT_SPEC } from "@/lib/minutes-usage-layout.mjs";
import { calendarBucketBounds, calendarHourBounds, reportingDate, reportingDateRange, zoneWallTimeMs, zoneWallTimeValue } from "@/lib/reporting-time";
import { campaignStatusLabel } from "@/lib/campaign-status";
import { browserTimeZoneName, formatUtcDateLabel, formatZoneDateLabel, formatZoneRangeLabel, formatZoneTimeLabel, timezoneLabel } from "@/lib/utc-date-label";

function Counter({ value }: { value: number }) {
    const nodeRef = useRef<HTMLSpanElement>(null);
    const isInView = useInView(nodeRef, { once: true, margin: "-10px" });
    
    useEffect(() => {
        const node = nodeRef.current;
        if (!node || !isInView) return;

        const reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
        if (reducedMotion) {
            node.textContent = Math.floor(value).toLocaleString();
            return;
        }

        const current = Number((node.textContent || "0").replace(/,/g, "")) || 0;
        
        const controls = animate(current, value, {
            duration: 1.5,
            ease: "easeOut",
            onUpdate: (v) => {
                node.textContent = Math.floor(v).toLocaleString();
            }
        });
        
        return () => controls.stop();
    }, [value, isInView]);

    return <span ref={nodeRef} className="tabular-nums" data-testid="kpi-counter">0</span>;
}

function delta(current: number, previous: number) {
    const abs = current - previous;
    const pct = previous === 0 ? (current === 0 ? 0 : 100) : (abs / previous) * 100;
    return { abs, pct };
}

function statusVariant(value: number, thresholds: { green: number; yellow: number }) {
    if (value >= thresholds.green) return "green" as const;
    if (value >= thresholds.yellow) return "yellow" as const;
    return "red" as const;
}

function statusVariantLowerBetter(value: number, thresholds: { green: number; yellow: number }) {
    if (value <= thresholds.green) return "green" as const;
    if (value <= thresholds.yellow) return "yellow" as const;
    return "red" as const;
}

/** What a card says when its source's latest refresh failed and it keeps the figures it has. */
function staleSentence(arrivedMs: number, timeZone: string): string {
    return `Couldn't refresh. Showing figures from ${formatZoneTimeLabel(arrivedMs, timeZone, true)}.`;
}

function KpiCard({
    title,
    scope,
    value,
    valueSuffix,
    deltaAbs,
    deltaPct,
    hasPrevious,
    lastUpdatedMs,
    timeZone,
    status,
    icon: Icon,
    unavailable,
    stale,
}: {
    title: string;
    /** Which period the figure covers: "Selected range", "Right now" or "This month". */
    scope: string;
    value: number;
    valueSuffix?: string;
    deltaAbs: number;
    deltaPct: number;
    /** The server sent a previous-period value for this figure; without one no comparison is shown. */
    hasPrevious: boolean;
    /** When this card's own source last arrived; null when it never has (no time is printed). */
    lastUpdatedMs: number | null;
    /** The latest refresh of this card's source failed: the figure is from `lastUpdatedMs`. */
    stale: boolean;
    /** The reporting zone the "Last updated" clock is printed in. */
    timeZone: string;
    status: "green" | "yellow" | "red";
    icon?: React.ComponentType<{ className?: string }>;
    /** The figure has no value to show: its read is still running, or it failed. */
    unavailable?: "loading" | "failed";
}) {
    const reduceMotion = useReducedMotion();
    const up = deltaAbs >= 0;
    const statusClass =
        status === "green"
            ? "bg-emerald-500"
            : status === "yellow"
                ? "bg-yellow-500"
                : "bg-red-500";
    const motionProps = reduceMotion
        ? {}
        : {
              initial: { opacity: 0, y: 14 },
              animate: { opacity: 1, y: 0 },
              transition: { duration: 0.35 },
              whileHover: { scale: 1.02 },
              whileTap: { scale: 0.99 },
          };

    return (
        <motion.div
            {...motionProps}
            className="h-full"
        >
            <div className="h-full rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md">
                {/* One thing per line. Side by side, the figure and "Last updated" ran into each
                    other on screens between about 1024 and 1440 px wide, where the card is narrow. */}
                <div className="flex items-center justify-between gap-3">
                    <div className="min-w-0 flex items-center gap-2">
                        <span className={`w-2.5 h-2.5 shrink-0 rounded-full ${statusClass}`} aria-hidden />
                        <p className="min-w-0 text-sm font-bold tracking-wide uppercase text-muted-foreground leading-none break-words">{title}</p>
                    </div>
                    {Icon && (
                        <div className="shrink-0 p-2 rounded-lg bg-foreground/5">
                            <Icon className="w-4 h-4 text-muted-foreground" />
                        </div>
                    )}
                </div>
                <p data-testid="kpi-scope" className="mt-1 text-[11px] font-semibold text-muted-foreground leading-none">{scope}</p>
                <p className="mt-3 text-3xl sm:text-4xl font-black tabular-nums text-card-foreground leading-none whitespace-nowrap">
                    {unavailable ? (
                        <span className="text-xl sm:text-2xl font-black text-muted-foreground">{unavailable === "loading" ? "Loading" : "Unavailable"}</span>
                    ) : (
                        <>
                            <Counter value={value} />
                            {valueSuffix ? <span className="ml-1 text-xl sm:text-2xl font-black text-card-foreground">{valueSuffix}</span> : null}
                        </>
                    )}
                </p>
                <div role={stale ? "status" : undefined} className="mt-3 flex flex-wrap items-baseline gap-x-1.5 gap-y-1 text-xs leading-none">
                    {stale && lastUpdatedMs !== null ? (
                        <div className="font-bold text-muted-foreground">{staleSentence(lastUpdatedMs, timeZone)}</div>
                    ) : (
                        <>
                            <div className="font-bold text-muted-foreground">Last updated</div>
                            {lastUpdatedMs !== null ? <div className="font-black tabular-nums text-card-foreground">{formatZoneTimeLabel(lastUpdatedMs, timeZone, true)}</div> : null}
                        </>
                    )}
                </div>

                {hasPrevious ? <div className="mt-4 flex items-baseline justify-between gap-4">
                    <div className="flex items-baseline gap-2 text-sm font-semibold leading-none">
                        {up ? (
                            <span className="text-emerald-700 dark:text-emerald-400 font-black">▲</span>
                        ) : (
                            <span className="text-red-700 dark:text-red-400 font-black">▼</span>
                        )}
                        <span className={up ? "text-emerald-700 dark:text-emerald-400 font-bold tabular-nums" : "text-red-700 dark:text-red-400 font-bold tabular-nums"}>
                            {Math.abs(deltaPct).toFixed(1)}%
                        </span>
                    </div>
                    <div className="min-w-0 text-xs font-semibold text-muted-foreground tabular-nums leading-none text-right truncate">
                        {deltaAbs >= 0 ? "+" : "−"}
                        {Math.abs(deltaAbs).toLocaleString()} vs previous
                    </div>
                </div> : null}
            </div>
        </motion.div>
    );
}

/** The server's day label ("2026-03-01") a bucket instant falls on in the reporting zone. */
function bucketDayKey(ms: number, timeZone: string): string {
    try {
        return reportingDate(timeZone, new Date(ms));
    } catch {
        return "";
    }
}

// Both charts use the same daily response. Convert it before replacing the
// snapshot so a failed fetch/transform preserves both last-good consumers.
function dailySnapshot(series: CallSeriesItem[], timeZone: string) {
    const buckets: LiveTimeBucket[] = [];
    for (const s of series) {
        // Daily rows retain account-local day boundaries; they are not
        // per-minute observations (API_CONNECTIVITY_GAP_ANALYSIS.md §2.1).
        const { startMs, endMs } = calendarBucketBounds(s.date, timeZone);
        if (!Number.isFinite(startMs)) continue;
        buckets.push({
            startMs,
            endMs,
            total: s.total_calls ?? 0,
            answered: s.answered ?? 0,
            failed: s.failed ?? 0,
            avgDurationSec: null,
        });
    }
    buckets.sort((a, b) => a.startMs - b.startMs);
    return { series, buckets, lastUpdatedMs: Date.now() };
}

/** The server's exact window for a preset range, in the chart's bucket shape. */
type WindowSnapshot = { hours: 1 | 4 | 8 | 24; buckets: LiveTimeBucket[]; startMs: number; endMs: number };

// An answer for another range, without buckets or with an unreadable time is a
// failed read, never an empty chart.
function windowSnapshot(response: CallWindowResponse, hours: 1 | 4 | 8 | 24): WindowSnapshot {
    if (response.window_hours !== hours) throw new Error("The call window answer was for a different range than the one asked for.");
    const rows = response.buckets;
    if (!Array.isArray(rows) || rows.length === 0) throw new Error("The call window answer had no buckets.");
    // The server writes microseconds ("…:30.123456+00:00"); not every browser reads more
    // than three digits there, so the rest is cut before parsing.
    const instant = (value: unknown) => (typeof value === "string" ? Date.parse(value.replace(/(\.\d{3})\d+/, "$1")) : Number.NaN);
    const buckets: LiveTimeBucket[] = rows.map((row) => {
        const startMs = instant(row.start);
        const endMs = instant(row.end);
        if (!Number.isFinite(startMs) || !Number.isFinite(endMs)) throw new Error("The call window answer had a time that could not be read.");
        const count = (value: unknown) => {
            if (typeof value !== "number" || !Number.isFinite(value)) throw new Error("The call window answer had a count that could not be read.");
            return value;
        };
        return { startMs, endMs, total: count(row.total_calls), answered: count(row.answered), failed: count(row.failed), avgDurationSec: null };
    });
    return { hours, buckets, startMs: buckets[0]!.startMs, endMs: buckets[buckets.length - 1]!.endMs };
}

const HOUR_MS = 60 * 60 * 1000;
const CUSTOM_RANGE_MAX_MS = 31 * 24 * HOUR_MS;
const RANGE_NOT_AFTER = "End must be after start.";
const RANGE_TOO_LONG = "Choose a range of 31 days or less.";

// A typed wall-clock time ("YYYY-MM-DDTHH:MM", seconds allowed) rounded DOWN to its hour on the text, then
// read in the reporting zone; null when it cannot be read.
function wholeHourMs(wallTime: string, timeZone: string): number | null {
    return zoneWallTimeMs(wallTime.replace(/^(\d{4}-\d{2}-\d{2}T\d{2}):\d{2}(?::\d{2}(?:\.\d{1,3})?)?$/, "$1:00"), timeZone);
}

function hourlyBuckets(series: CallSeriesItem[], timeZone: string) {
    const buckets: LiveTimeBucket[] = [];
    for (const s of series) {
        let bounds: { startMs: number; endMs: number };
        try {
            bounds = calendarHourBounds(s.date, timeZone);
        } catch {
            continue;
        }
        buckets.push({
            startMs: bounds.startMs,
            endMs: bounds.endMs,
            total: s.total_calls ?? 0,
            answered: s.answered ?? 0,
            failed: s.failed ?? 0,
            avgDurationSec: null,
        });
    }
    return buckets.sort((a, b) => a.startMs - b.startMs);
}

function OutcomePieChart({
    segments,
}: {
    segments: Array<{ label: string; value: number; color: string }>;
}) {
    const tooltip = useHoverTooltip();
    const total = Math.max(1, segments.reduce((a, s) => a + s.value, 0));
    const size = 220;
    const r = 84;
    const cx = size / 2;
    const cy = size / 2;

    const polar = (angleRad: number, radius: number) => ({
        x: cx + Math.cos(angleRad) * radius,
        y: cy + Math.sin(angleRad) * radius,
    });

    const arc = (start: number, end: number) => {
        const startPt = polar(start, r);
        const endPt = polar(end, r);
        const large = end - start > Math.PI ? 1 : 0;
        return `M ${cx} ${cy} L ${startPt.x} ${startPt.y} A ${r} ${r} 0 ${large} 1 ${endPt.x} ${endPt.y} Z`;
    };

    const paths = segments.map((s, idx) => {
        const prefix = segments.slice(0, idx).reduce((a, item) => a + item.value, 0);
        const start = -Math.PI / 2 + (prefix / total) * 2 * Math.PI;
        const end = start + (s.value / total) * 2 * Math.PI;
        const d = arc(start, end);
        return { ...s, d, startAngle: start, endAngle: end };
    });

    return (
        <div className="relative">
            <HoverTooltip tooltip={tooltip} />
            <svg viewBox={`0 0 ${size} ${size}`} className="w-full max-w-[260px] h-auto mx-auto">
                {paths.map((p) => (
                    <path
                        key={p.label}
                        d={p.d}
                        fill={p.color}
                        onMouseEnter={(e) => tooltip.show(e.clientX, e.clientY, (
                            <div className="space-y-1">
                                <div className="text-sm font-black text-gray-900">{p.label}</div>
                                <div className="text-sm font-black tabular-nums text-gray-900">{p.value.toLocaleString()}</div>
                                <div className="text-xs font-semibold text-gray-600">{((p.value / total) * 100).toFixed(1)}%</div>
                            </div>
                        ))}
                        onMouseMove={(e) => tooltip.show(e.clientX, e.clientY, (
                            <div className="space-y-1">
                                <div className="text-sm font-black text-gray-900">{p.label}</div>
                                <div className="text-sm font-black tabular-nums text-gray-900">{p.value.toLocaleString()}</div>
                                <div className="text-xs font-semibold text-gray-600">{((p.value / total) * 100).toFixed(1)}%</div>
                            </div>
                        ))}
                        onMouseLeave={() => tooltip.hide()}
                    />
                ))}
                <circle cx={cx} cy={cy} r={48} fill="rgba(255,255,255,0.7)" />
                <text x={cx} y={cy - 6} textAnchor="middle" style={{ fontWeight: 900, fontSize: 14, fill: "#111827" }}>
                    Outcomes
                </text>
                <text x={cx} y={cy + 14} textAnchor="middle" style={{ fontWeight: 900, fontSize: 14, fill: "#111827" }}>
                    {segments.reduce((a, s) => a + s.value, 0).toLocaleString()}
                </text>
            </svg>
        </div>
    );
}

function StatusStackedBarsChart({
    buckets,
    height = 240,
    onHoverBucket,
    peakBands = [],
    events = [],
    timeZone,
}: {
    buckets: LiveTimeBucket[];
    height?: number;
    timeZone: string;
    onHoverBucket?: (b: LiveTimeBucket | null) => void;
    peakBands?: Array<{ startMs: number; endMs: number; label: string }>;
    events?: Array<{ ms: number; label: string }>;
}) {
    const tooltip = useHoverTooltip();
    const svgRef = useRef<SVGSVGElement | null>(null);
    const w = 980;
    const left = 64;
    const right = 20;
    const top = 20;
    const bottom = 44;
    const plotW = w - left - right;
    const plotH = height - top - bottom;

    const data = useMemo(() => {
        const maxBars = 120;
        const step = Math.max(1, Math.ceil(buckets.length / maxBars));
        return step === 1 ? buckets : buckets.filter((_, i) => i % step === 0 || i === buckets.length - 1);
    }, [buckets]);

    const maxVal = useMemo(() => {
        return Math.max(
            1,
            ...data.map((b) => (typeof b.total === "number" ? b.total : 0))
        );
    }, [data]);

    const xFor = (i: number) => {
        if (data.length <= 1) return left + plotW / 2;
        return left + (i * plotW) / (data.length - 1);
    };

    const barW = data.length > 0 ? Math.max(3, Math.min(14, plotW / data.length)) : 6;

    const domain = useMemo(() => {
        if (data.length === 0) return { startMs: 0, endMs: 0 };
        const startMs = data[0]?.startMs ?? 0;
        const endMs = data[data.length - 1]?.endMs ?? 0;
        return { startMs, endMs };
    }, [data]);

    const xForMs = (ms: number) => {
        if (domain.endMs <= domain.startMs) return left;
        const t = Math.max(0, Math.min(1, (ms - domain.startMs) / (domain.endMs - domain.startMs)));
        return left + t * plotW;
    };

    return (
        <div className="relative">
            <HoverTooltip tooltip={tooltip} />
            <svg
                ref={svgRef}
                viewBox={`0 0 ${w} ${height}`}
                className="w-full"
                style={{ height }}
                onMouseLeave={() => {
                    tooltip.hide();
                    onHoverBucket?.(null);
                }}
                onMouseMove={(e) => {
                    const svg = svgRef.current;
                    if (!svg || data.length === 0) return;
                    const rect = svg.getBoundingClientRect();
                    const x = e.clientX - rect.left;
                    const t = Math.max(0, Math.min(1, (x - left) / Math.max(1, plotW)));
                    const idx = Math.max(0, Math.min(data.length - 1, Math.round(t * (data.length - 1))));
                    const b = data[idx];
                    if (!b) return;
                    onHoverBucket?.(b);
                    const total = typeof b.total === "number" ? b.total : 0;
                    const answered = typeof b.answered === "number" ? b.answered : 0;
                    const failed = typeof b.failed === "number" ? b.failed : 0;
                    const inProgress = Math.max(0, total - answered - failed);
                    const successRate = total > 0 ? (answered / total) * 100 : 0;
                    // Per-bucket hover card. The previous version had two
                    // additional rows ("Active call count" and "Queue size")
                    // computed via `total * 0.18 + 6` / `total * 0.12 + 4` —
                    // synthetic formulas that produced fake current-state
                    // numbers per historical bucket. Active calls and queue
                    // depth are now-only metrics; they live in the KPI strip
                    // and the live-status hover card, not on a historical
                    // chart bucket. Rows removed.
                    tooltip.show(e.clientX, e.clientY, (
                        <div className="space-y-2">
                            <div className="text-sm font-black text-gray-900">
                                {formatZoneRangeLabel(b.startMs, b.endMs, timeZone)}
                            </div>
                            <div className="space-y-1.5">
                                <div className="flex items-center justify-between gap-8 text-sm">
                                    <span className="font-semibold text-gray-700">Total / answered / failed</span>
                                    <span className="font-black tabular-nums text-gray-900">{total.toLocaleString()} / {answered.toLocaleString()} / {failed.toLocaleString()}</span>
                                </div>
                                <div className="flex items-center justify-between gap-8 text-sm">
                                    <span className="font-semibold text-gray-700">Success rate (bucket)</span>
                                    <span className="font-black tabular-nums text-gray-900">{successRate.toFixed(1)}%</span>
                                </div>
                            </div>
                            <div className="text-[11px] font-semibold text-gray-600">
                                Other or no result yet: {inProgress.toLocaleString()}
                            </div>
                        </div>
                    ));
                }}
            >
                <rect x={left} y={top} width={plotW} height={plotH} fill="rgba(0,0,0,0.02)" rx={14} />

                {peakBands.map((b, i) => {
                    const x1 = xForMs(b.startMs);
                    const x2 = xForMs(b.endMs);
                    return <rect key={`peak-${i}`} x={x1} y={top} width={Math.max(0, x2 - x1)} height={plotH} fill="rgba(234,179,8,0.18)" />;
                })}

                {data.map((b, i) => {
                    const total = typeof b.total === "number" ? b.total : 0;
                    const answered = typeof b.answered === "number" ? b.answered : 0;
                    const failed = typeof b.failed === "number" ? b.failed : 0;
                    const inProgress = Math.max(0, total - answered - failed);
                    const x = xFor(i) - barW / 2;
                    const toH = (v: number) => (v / maxVal) * plotH;
                    const hAnswered = toH(answered);
                    const hFailed = toH(failed);
                    const hInProgress = toH(inProgress);
                    const yAnswered = top + plotH - hAnswered;
                    const yFailed = yAnswered - hFailed;
                    const yInProgress = yFailed - hInProgress;
                    return (
                        <g key={b.startMs}>
                            <rect x={x} y={yInProgress} width={barW} height={hInProgress} fill="rgba(59,130,246,0.7)" />
                            <rect x={x} y={yFailed} width={barW} height={hFailed} fill="rgba(239,68,68,0.75)" />
                            <rect x={x} y={yAnswered} width={barW} height={hAnswered} fill="rgba(16,185,129,0.75)" />
                        </g>
                    );
                })}

                {events.map((ev, i) => {
                    const x = xForMs(ev.ms);
                    const y = top + 14;
                    return (
                        <g
                            key={`ev-${i}`}
                            onMouseEnter={(e) => {
                                const clientX = (e as unknown as MouseEvent).clientX;
                                const clientY = (e as unknown as MouseEvent).clientY;
                                tooltip.show(clientX, clientY, (
                                    <div className="space-y-1">
                                        <div className="text-sm font-black text-gray-900">System event</div>
                                        <div className="text-xs font-semibold text-gray-600">{ev.label}</div>
                                    </div>
                                ));
                            }}
                            onMouseLeave={() => tooltip.hide()}
                        >
                            <circle cx={x} cy={y} r={8} fill="rgba(17,24,39,0.12)" stroke="rgba(17,24,39,0.25)" />
                            <text x={x} y={y + 4} textAnchor="middle" style={{ fontWeight: 900, fontSize: 12, fill: "#111827" }}>
                                !
                            </text>
                        </g>
                    );
                })}

                <text x={left + plotW / 2} y={height - 12} textAnchor="middle" style={{ fontWeight: 700, fontSize: 12, fill: "#6B7280" }}>
                    Time
                </text>
            </svg>
        </div>
    );
}

function CampaignLinesChart({
    buckets,
    campaigns,
    enabled,
    timeZone,
    height = 240,
    peakBands = [],
    events = [],
}: {
    buckets: LiveTimeBucket[];
    campaigns: Array<{ id: string; label: string; color: string; byDate: Record<string, number> }>;
    enabled: Record<string, boolean>;
    /** The reporting zone the buckets and the per-campaign days were read in. */
    timeZone: string;
    height?: number;
    peakBands?: Array<{ startMs: number; endMs: number; label: string }>;
    events?: Array<{ ms: number; label: string }>;
}) {
    const tooltip = useHoverTooltip();
    const svgRef = useRef<SVGSVGElement | null>(null);
    const w = 980;
    const left = 64;
    const right = 20;
    const top = 20;
    const bottom = 44;
    const plotW = w - left - right;
    const plotH = height - top - bottom;

    const data = useMemo(() => {
        const maxPoints = 240;
        const step = Math.max(1, Math.ceil(buckets.length / maxPoints));
        return step === 1 ? buckets : buckets.filter((_, i) => i % step === 0 || i === buckets.length - 1);
    }, [buckets]);

    const series = useMemo(() => {
        const active = campaigns.filter((c) => enabled[c.id] !== false);
        const points = active.map((c) => ({
            ...c,
            // Real per-day count for each bucket, not an estimate. A bucket
            // starts at a midnight (or an hour) of the reporting zone, so its
            // day is read in that zone: the UTC date of that instant is the
            // previous day in a zone ahead of UTC.
            values: data.map((b) => {
                const key = bucketDayKey(b.startMs, timeZone);
                return Math.max(0, c.byDate[key] ?? 0);
            }),
        }));
        const maxVal = Math.max(1, ...points.flatMap((p) => p.values));
        return { active, points, maxVal };
    }, [campaigns, data, enabled, timeZone]);

    const forecast = useMemo(() => {
        const totals = data.map((b) => (typeof b.total === "number" ? b.total : 0));
        const avg6 = (idx: number) => {
            const window = totals.slice(Math.max(0, idx - 5), idx + 1);
            if (window.length === 0) return 0;
            return window.reduce((a, v) => a + v, 0) / window.length;
        };
        return totals.map((_, i) => {
            const prev = avg6(Math.max(0, i - 1));
            const cur = avg6(i);
            const slope = cur - prev;
            return Math.max(0, cur + slope * 0.9);
        });
    }, [data]);

    const xFor = (i: number) => {
        if (data.length <= 1) return left + plotW / 2;
        return left + (i * plotW) / (data.length - 1);
    };
    const yFor = (v: number) => top + plotH - (Math.max(0, v) / series.maxVal) * plotH;

    const domain = useMemo(() => {
        if (data.length === 0) return { startMs: 0, endMs: 0 };
        const startMs = data[0]?.startMs ?? 0;
        const endMs = data[data.length - 1]?.endMs ?? 0;
        return { startMs, endMs };
    }, [data]);

    const xForMs = (ms: number) => {
        if (domain.endMs <= domain.startMs) return left;
        const t = Math.max(0, Math.min(1, (ms - domain.startMs) / (domain.endMs - domain.startMs)));
        return left + t * plotW;
    };

    return (
        <div className="relative">
            <HoverTooltip tooltip={tooltip} />
            <svg
                ref={svgRef}
                viewBox={`0 0 ${w} ${height}`}
                className="w-full"
                style={{ height }}
                onMouseMove={(e) => {
                    const svg = svgRef.current;
                    if (!svg || data.length === 0 || series.points.length === 0) return;
                    const rect = svg.getBoundingClientRect();
                    const x = e.clientX - rect.left;
                    const t = Math.max(0, Math.min(1, (x - left) / Math.max(1, plotW)));
                    const idx = Math.max(0, Math.min(data.length - 1, Math.round(t * (data.length - 1))));
                    const b = data[idx];
                    if (!b) return;
                    const rows = series.points.map((p) => {
                        const v = p.values[idx] ?? 0;
                        return (
                            <div key={p.id} className="flex items-center justify-between gap-8 text-sm">
                                <span className="font-semibold" style={{ color: p.color }}>{p.label}</span>
                                <span className="font-black tabular-nums text-gray-900">{Math.round(v).toLocaleString()}</span>
                            </div>
                        );
                    });
                    tooltip.show(e.clientX, e.clientY, (
                        <div className="space-y-2">
                            <div className="text-sm font-black text-gray-900">
                                {formatZoneDateLabel(b.startMs, timeZone)}
                            </div>
                            <div className="space-y-1">{rows}</div>
                        </div>
                    ));
                }}
                onMouseLeave={() => tooltip.hide()}
            >
                <rect x={left} y={top} width={plotW} height={plotH} fill="rgba(0,0,0,0.02)" rx={14} />

                {peakBands.map((b, i) => {
                    const x1 = xForMs(b.startMs);
                    const x2 = xForMs(b.endMs);
                    return <rect key={`peak-${i}`} x={x1} y={top} width={Math.max(0, x2 - x1)} height={plotH} fill="rgba(234,179,8,0.18)" />;
                })}

                {series.points.map((p) => {
                    const pts = p.values.map((v, i) => ({ x: xFor(i), y: yFor(v) }));
                    const d = `M ${pts[0]?.x ?? left} ${pts[0]?.y ?? top + plotH}` + pts.slice(1).map((pt) => ` L ${pt.x} ${pt.y}`).join("");
                    return (
                        <path key={p.id} d={d} fill="none" stroke={p.color} strokeWidth={2.25} strokeLinejoin="round" strokeLinecap="round" />
                    );
                })}

                {data.length > 1 ? (
                    <path
                        d={
                            `M ${xFor(0)} ${yFor(forecast[0] ?? 0)}` +
                            forecast.slice(1).map((v, i) => ` L ${xFor(i + 1)} ${yFor(v)}`).join("")
                        }
                        fill="none"
                        stroke="rgba(17,24,39,0.6)"
                        strokeWidth={2}
                        strokeDasharray="6 6"
                        strokeLinejoin="round"
                        strokeLinecap="round"
                    />
                ) : null}

                {events.map((ev, i) => {
                    const x = xForMs(ev.ms);
                    const y = top + 14;
                    return (
                        <g
                            key={`ev-${i}`}
                            onMouseEnter={(e) => {
                                const clientX = (e as unknown as MouseEvent).clientX;
                                const clientY = (e as unknown as MouseEvent).clientY;
                                tooltip.show(clientX, clientY, (
                                    <div className="space-y-1">
                                        <div className="text-sm font-black text-gray-900">System event</div>
                                        <div className="text-xs font-semibold text-gray-600">{ev.label}</div>
                                    </div>
                                ));
                            }}
                            onMouseLeave={() => tooltip.hide()}
                        >
                            <circle cx={x} cy={y} r={8} fill="rgba(17,24,39,0.12)" stroke="rgba(17,24,39,0.25)" />
                            <text x={x} y={y + 4} textAnchor="middle" style={{ fontWeight: 900, fontSize: 12, fill: "#111827" }}>
                                !
                            </text>
                        </g>
                    );
                })}

                <text x={left + plotW / 2} y={height - 12} textAnchor="middle" style={{ fontWeight: 700, fontSize: 12, fill: "#6B7280" }}>
                    Time
                </text>
            </svg>
        </div>
    );
}

const DASHBOARD_SOURCES = ["summary", "campaigns", "daily", "hourly", "byCampaign", "window", "custom"] as const;
type DashboardSource = (typeof DASHBOARD_SOURCES)[number];

export default function DashboardPage() {
    const [summary, setSummary] = useState<DashboardSummary | null>(null);
    const [liveSummary, setLiveSummary] = useState<DashboardSummary | null>(null);
    const [campaigns, setCampaigns] = useState<Campaign[]>([]);
    // How many campaigns the account has (any direction); null until the list has been read.
    const [campaignCount, setCampaignCount] = useState<number | null>(null);
    const [daily, setDaily] = useState<ReturnType<typeof dailySnapshot>>({ series: [], buckets: [], lastUpdatedMs: 0 });
    const series = daily.series;
    // Real hourly buckets (heatmap) + real per-campaign series (campaign lines).
    const [hourSeries, setHourSeries] = useState<CallSeriesItem[]>([]);
    // The server's exact window for the selected preset range (DASH-04).
    const [windowSnap, setWindowSnap] = useState<WindowSnapshot | null>(null);
    // The hourly rows read for the selected Custom range (and the span before it), with the range they were read for.
    const [customSnap, setCustomSnap] = useState<{ rangeId: string; buckets: LiveTimeBucket[] } | null>(null);
    const [campaignSeries, setCampaignSeries] = useState<Array<{ campaign_id: string; name: string; series: CallSeriesItem[] }>>([]);
    const [liveBars, setLiveBars] = useState<DualSeriesPoint[]>([]);
    const [streamStatus, setStreamStatus] = useState<"connecting" | "connected" | "retrying" | "offline">("connecting");
    const [, setStreamFailures] = useState(0);
    const [, setStreamLatencyMs] = useState<number | null>(null);
    const [, setStreamError] = useState("");
    const [loading, setLoading] = useState(true);
    // One entry per first request that failed. Each card reads only its own
    // sources, so one failure never replaces the whole page.
    const [sourceErrors, setSourceErrors] = useState<Partial<Record<DashboardSource, string>>>({});
    const [sourceRequestIds, setSourceRequestIds] = useState<Partial<Record<DashboardSource, string>>>({});
    // One clock and one stale flag per source: when it last arrived, and whether its latest
    // refresh failed since. A source that never arrived has no entry (never a time, never stale).
    const [freshness, setFreshness] = useState<Partial<Record<DashboardSource, { at: number; stale: boolean }>>>({});
    const markArrived = useCallback((source: DashboardSource) => {
        const now = Date.now();
        // An answer that lands late never moves the clock backwards.
        setFreshness((previous) => ({ ...previous, [source]: { at: Math.max(previous[source]?.at ?? 0, now), stale: false } }));
    }, []);
    const markFailed = useCallback((source: DashboardSource) => {
        setFreshness((previous) => {
            const entry = previous[source];
            return !entry || entry.stale ? previous : { ...previous, [source]: { ...entry, stale: true } };
        });
    }, []);
    // Stale because nothing has arrived for `ms`, with no failure to point at.
    const markQuiet = useCallback((source: DashboardSource, ms: number) => {
        const now = Date.now();
        setFreshness((previous) => {
            const entry = previous[source];
            return !entry || entry.stale || now - entry.at < ms ? previous : { ...previous, [source]: { ...entry, stale: true } };
        });
    }, []);
    // The newest window shown for a preset: an older answer for the same range is dropped.
    const windowNewestRef = useRef<{ hours: number; endMs: number } | null>(null);
    // Sources that failed only because the summary, which reports the zone
    // they are cut in, failed. They are read again once a summary arrives.
    const [zoneBlockedSources, setZoneBlockedSources] = useState<readonly DashboardSource[]>([]);
    // The window read in flight (one at a time per range), the preset range now
    // selected (null in Custom), the range a read was last started for, and mount state.
    const windowInFlightRef = useRef<{ hours: number; promise: Promise<void> } | null>(null);
    const selectedPresetRef = useRef<number | null>(4);
    const windowStartedForRef = useRef<number | null>(null);
    const mountedRef = useRef(true);
    // The same for Custom: the read in flight, the range now selected (null outside Custom), the range a read was last started for.
    const customInFlightRef = useRef<{ rangeId: string; promise: Promise<void> } | null>(null);
    const selectedCustomRef = useRef<string | null>(null);
    const customStartedForRef = useRef<string | null>(null);
    const lastValidBarsRef = useRef<DualSeriesPoint[]>([]);
    const lastValidSummaryRef = useRef<DashboardSummary | null>(null);
    const lastAppliedTsRef = useRef<number>(0);
    const pendingBarsRef = useRef<{ ts: number; points: DualSeriesPoint[] } | null>(null);
    const pendingSummaryRef = useRef<{ ts: number; summary: DashboardSummary } | null>(null);

    const [liveRangeHours, setLiveRangeHours] = useState<1 | 4 | 8 | 24>(4);
    const [callRangeMode, setCallRangeMode] = useState<"preset" | "custom">("preset");
    const [customStartMs, setCustomStartMs] = useState<number | null>(null);
    const [customEndMs, setCustomEndMs] = useState<number | null>(null);
    const [notes] = useState<Array<{ ms: number; label: string }>>([]);
    const [activeBucket, setActiveBucket] = useState<LiveTimeBucket | null>(null);
    const [callStatsView, setCallStatsView] = useState<"status" | "campaigns" | "outcomes">("status");

    // 3.7 Z3 with QA F1-30/F1-32: label the charts with the zone their
    // buckets are really cut in, the account's reporting zone (the browser's
    // until the summary has said which).
    const chartZone = useMemo(() => summary?.timezone || browserTimeZoneName(), [summary?.timezone]);

    const windowZone = summary?.timezone;
    // Preset ranges show only the server's window for that range, once it has arrived.
    const windowReady = callRangeMode === "preset" && windowSnap?.hours === liveRangeHours ? windowSnap : null;

    // Custom: whole hours of the reporting zone, read from the server's hourly rows for that range.
    const customProblem: string | null =
        callRangeMode !== "custom" || customStartMs === null || customEndMs === null ? null
            : customEndMs <= customStartMs ? RANGE_NOT_AFTER
                : customEndMs - customStartMs > CUSTOM_RANGE_MAX_MS ? RANGE_TOO_LONG
                    : null;
    const customQuery = useMemo(() => callRangeMode === "custom" && customStartMs !== null && customEndMs !== null && !customProblem
        ? { startMs: customStartMs, endMs: customEndMs, rangeId: `${customStartMs}|${customEndMs}|${chartZone}` }
        : null, [callRangeMode, chartZone, customEndMs, customProblem, customStartMs]);
    const customReady = customQuery && customSnap?.rangeId === customQuery.rangeId ? customSnap : null;

    // Why the selected range has no figures: its read is running or failed, or the range is not valid.
    const rangeSource: "window" | "custom" = callRangeMode === "custom" ? "custom" : "window";
    const rangeGap: "loading" | "failed" | "invalid" | null = callRangeMode === "preset"
        ? (windowReady ? null : sourceErrors.window ? "failed" : "loading")
        : customProblem ? "invalid"
            : !customQuery ? "loading"
                : customReady ? null : sourceErrors.custom ? "failed" : "loading";

    // A source's own clock and stale flag. The range sources count only while the selected
    // range has figures of its own; a range with none shows Loading/Unavailable, not a time.
    const clockOf = (source: DashboardSource): { at: number; stale: boolean } | null => {
        if ((source === "window" || source === "custom") && (source !== rangeSource || rangeGap)) return null;
        return freshness[source] ?? null;
    };
    // The sentence once at the top of a card, with the oldest clock among the sources the card reads.
    const staleNote = (sources: readonly DashboardSource[]) => {
        const clocks = sources.map(clockOf).filter((entry): entry is { at: number; stale: boolean } => entry !== null);
        if (!clocks.some((entry) => entry.stale)) return null;
        return <p role="status" className="mb-3 text-xs font-bold text-muted-foreground">{staleSentence(Math.min(...clocks.map((entry) => entry.at)), chartZone)}</p>;
    };

    const activeRange = useMemo(() => {
        if (callRangeMode === "preset") return windowReady ? { startMs: windowReady.startMs, endMs: windowReady.endMs } : { startMs: 0, endMs: 0 };
        return { startMs: customStartMs ?? 0, endMs: customEndMs ?? 0 };
    }, [callRangeMode, customEndMs, customStartMs, windowReady]);

    // Opened with no range yet: End is the top of the current hour in the reporting zone (the ready
    // preset window's end if there is one, else the clock), Start is the preset's hours before it.
    useEffect(() => {
        if (callRangeMode !== "custom") return;
        if (customStartMs !== null && customEndMs !== null) return;
        if (!windowZone) return;
        const from = windowSnap?.hours === liveRangeHours ? windowSnap.endMs : Date.now();
        const end = wholeHourMs(zoneWallTimeValue(from, windowZone), windowZone);
        if (end === null) return;
        setCustomEndMs(end);
        setCustomStartMs(end - liveRangeHours * HOUR_MS);
    }, [callRangeMode, customEndMs, customStartMs, liveRangeHours, windowSnap, windowZone]);

    const liveBucketsBase = useMemo(() => {
        if (callRangeMode === "preset") return windowReady?.buckets ?? [];
        if (!customQuery || !customReady) return [];
        // Only hours that lie fully inside the range; an hour with no row is a zero, so the axis is continuous.
        const inside = customReady.buckets.filter((b) => b.startMs >= customQuery.startMs && b.endMs <= customQuery.endMs);
        const present = new Set(inside.map((b) => b.startMs));
        const filled = [...inside];
        for (let t = customQuery.startMs; t < customQuery.endMs; t += HOUR_MS) {
            if (!present.has(t)) filled.push({ startMs: t, endMs: t + HOUR_MS, total: 0, answered: 0, failed: 0, avgDurationSec: null });
        }
        return filled.sort((a, b) => a.startMs - b.startMs);
    }, [callRangeMode, customQuery, customReady, windowReady]);

    const previousBucketsBase = useMemo(() => {
        // The server gives no figure for the window before a preset range, so it has no comparison.
        if (callRangeMode === "preset" || !customQuery || !customReady) return [];
        // Only the rows the server sent that lie fully inside the span before the range; none are made up.
        const length = customQuery.endMs - customQuery.startMs;
        return customReady.buckets.filter((b) => b.startMs >= customQuery.startMs - length && b.endMs <= customQuery.startMs);
    }, [callRangeMode, customQuery, customReady]);

    const liveBuckets = useMemo(() => {
        const totals = liveBucketsBase.map((b) => b.total).filter((v): v is number => typeof v === "number");
        const avg6 = (idx: number) => {
            const window = totals.slice(Math.max(0, idx - 5), idx + 1);
            if (window.length === 0) return 0;
            return window.reduce((a, v) => a + v, 0) / window.length;
        };
        return liveBucketsBase.map((b, i) => {
            if (typeof b.total !== "number") return { ...b, forecastTotal: null };
            const prev = avg6(Math.max(0, i - 1));
            const cur = avg6(i);
            const slope = cur - prev;
            return { ...b, forecastTotal: Math.max(0, Math.round(cur + slope * 0.9)) };
        });
    }, [liveBucketsBase]);

    const { kpis, markers, maintenanceWindows, peakBands, anomalies, outcomes, hoverStats } = useMemo(() => {
        const sum = (items: LiveTimeBucket[], key: "total" | "answered" | "failed") =>
            items.reduce((a, b) => a + (typeof b[key] === "number" ? (b[key] as number) : 0), 0);

        const currentTotal = sum(liveBuckets, "total");
        const currentAnswered = sum(liveBuckets, "answered");
        const currentFailed = sum(liveBuckets, "failed");
        const currentSuccessRate = currentTotal > 0 ? (currentAnswered / currentTotal) * 100 : 0;

        const prevTotal = sum(previousBucketsBase, "total");
        const prevAnswered = sum(previousBucketsBase, "answered");
        const prevSuccessRate = prevTotal > 0 ? (prevAnswered / prevTotal) * 100 : 0;
        // FX5: a comparison is shown only for a figure the server sent a previous-period
        // value for: an analytics row (series[].total_calls / answered) inside the
        // previous window. The summary's active_calls has none, and the rows carry no
        // duration (avgDurationSec stays null).
        const hasPreviousCalls = previousBucketsBase.some((b) => typeof b.total === "number");
        const hasPreviousDuration = previousBucketsBase.some((b) => typeof b.total === "number" && typeof b.avgDurationSec === "number");

        const currentAvgDurationSec = (() => {
            let totalWeight = 0;
            let acc = 0;
            for (const b of liveBuckets) {
                if (typeof b.total !== "number" || typeof b.avgDurationSec !== "number") continue;
                totalWeight += b.total;
                acc += b.avgDurationSec * b.total;
            }
            return totalWeight > 0 ? acc / totalWeight : 0;
        })();

        const prevAvgDurationSec = (() => {
            let totalWeight = 0;
            let acc = 0;
            for (const b of previousBucketsBase) {
                if (typeof b.total !== "number" || typeof b.avgDurationSec !== "number") continue;
                totalWeight += b.total;
                acc += b.avgDurationSec * b.total;
            }
            return totalWeight > 0 ? acc / totalWeight : 0;
        })();

        const totalDelta = delta(currentTotal, prevTotal);
        const successDelta = delta(currentSuccessRate, prevSuccessRate);
        const failedPct = currentTotal > 0 ? (currentFailed / currentTotal) * 100 : 0;

        // Real "active calls" comes from the dashboard summary endpoint
        // (count of tenant calls with status IN ('initiated','ringing',
        // 'in_progress')). Until the summary loads we render 0; the
        // previous version synthesised this as `total*0.18 + 6` which
        // had no basis in real data.
        const currentActiveCalls = liveSummary?.active_calls ?? summary?.active_calls ?? 0;
        const prevActiveCalls = currentActiveCalls; // delta against itself = 0 — we have no historical snapshot yet
        const activeDelta = delta(currentActiveCalls, prevActiveCalls);

        // Real average call duration from the same endpoint. The
        // bucket-derived `currentAvgDurationSec` stays 0 when the per-
        // bucket avgDurationSec is null (which it is — the daily
        // analytics endpoint doesn't carry it). We prefer the live
        // summary value; the bucket-weighted calc is a fallback only.
        const liveAvgDuration =
            liveSummary?.avg_call_duration_seconds ??
            summary?.avg_call_duration_seconds ??
            null;
        const effectiveAvgDurationSec = liveAvgDuration ?? currentAvgDurationSec;
        const avgDurDelta = delta(effectiveAvgDurationSec, prevAvgDurationSec);

        const kpis = [
            {
                title: "Total Calls",
                scope: "Selected range",
                value: currentTotal,
                valueSuffix: "",
                deltaAbs: totalDelta.abs,
                deltaPct: totalDelta.pct,
                hasPrevious: hasPreviousCalls,
                status: statusVariant(currentTotal, { green: 500, yellow: 250 }),
                icon: PhoneCall,
            },
            {
                title: "Success Rate",
                scope: "Selected range",
                value: Math.round(currentSuccessRate * 10) / 10,
                valueSuffix: "%",
                deltaAbs: successDelta.abs,
                deltaPct: successDelta.pct,
                hasPrevious: hasPreviousCalls && prevTotal > 0,
                status: statusVariant(currentSuccessRate, { green: 92, yellow: 85 }),
                icon: TrendingUp,
            },
            {
                title: "Active Calls",
                scope: "Right now",
                value: currentActiveCalls,
                valueSuffix: "",
                deltaAbs: activeDelta.abs,
                deltaPct: activeDelta.pct,
                hasPrevious: false,
                status: statusVariant(currentActiveCalls, { green: 30, yellow: 18 }),
                icon: Bot,
            },
            {
                title: "Avg Duration",
                scope: "This month",
                value: Math.round(effectiveAvgDurationSec),
                valueSuffix: "s",
                deltaAbs: avgDurDelta.abs,
                deltaPct: avgDurDelta.pct,
                hasPrevious: hasPreviousDuration,
                status: statusVariantLowerBetter(effectiveAvgDurationSec, { green: 70, yellow: 95 }),
                icon: Clock,
            },
        ];

        const now = activeRange.endMs;
        const windowStart = activeRange.startMs;

        // Only real user-placed notes mark the chart now. The old hardcoded
        // "Campaign A/B start/end", "Deploy", and "Maintenance" markers were
        // fixed percentages of the visible window — decoration, not real
        // events — so they're removed.
        const markers: LiveChartMarker[] = notes
            .map((n) => ({ ms: n.ms, label: n.label, kind: "note" as const }))
            .filter((m) => m.ms >= windowStart && m.ms <= now);

        const maintenanceWindows: LiveWindow[] = [];

        const peaks = liveBuckets
            .map((b) => ({ b, v: typeof b.total === "number" ? b.total : -1 }))
            .filter((x) => x.v >= 0)
            .sort((a, b) => b.v - a.v)
            .slice(0, 2)
            .map((x) => ({ startMs: x.b.startMs, endMs: x.b.endMs, label: "Peak" }));

        const anomalies: LiveAnomaly[] = [];
        const recent: number[] = [];
        for (const b of liveBuckets) {
            if (typeof b.total === "number") {
                recent.push(b.total);
                const window = recent.slice(-10);
                const avg = window.reduce((a, v) => a + v, 0) / Math.max(1, window.length);
                if (avg > 0 && b.total > avg * 1.7) anomalies.push({ ms: b.startMs, kind: "spike" });
                if (avg > 0 && b.total < avg * 0.5) anomalies.push({ ms: b.startMs, kind: "drop" });
            }
        }

        const peakBands = peaks.map((p) => ({ startMs: p.startMs, endMs: p.endMs, label: p.label })) satisfies LiveWindow[];

        // Real outcome breakdown — counts of `calls.outcome` for the
        // current billing month, computed by /dashboard/summary. The
        // previous version invented ratios (`answered * 0.72`,
        // `failed * 0.30`); those have been removed entirely.
        const outcomeCounts =
            liveSummary?.outcome_breakdown ?? summary?.outcome_breakdown ?? {};
        const _outcomeColors: Record<string, string> = {
            goal_achieved: "#10B981",
            answered: "#22C55E",
            voicemail: "#3B82F6",
            no_answer: "#A855F7",
            busy: "#F59E0B",
            failed: "#EF4444",
            timeout: "#F97316",
            spam: "#EF4444",
            invalid: "#EF4444",
            unavailable: "#EF4444",
            disconnected: "#EF4444",
            rejected: "#EF4444",
            goal_not_achieved: "#94A3B8",
            unknown: "#6B7280",
        };
        const _humanLabel: Record<string, string> = {
            goal_achieved: "Qualified",
            answered: "Answered",
            voicemail: "Voicemail",
            no_answer: "No Answer",
            busy: "Busy",
            failed: "Failed",
            timeout: "Timed Out",
            spam: "Spam",
            invalid: "Invalid",
            unavailable: "Unavailable",
            disconnected: "Disconnected",
            rejected: "Rejected",
            goal_not_achieved: "Disqualified",
            unknown: "Unknown",
        };
        const outcomes = Object.entries(outcomeCounts)
            .filter(([, v]) => (v ?? 0) > 0)
            .sort(([, a], [, b]) => (b ?? 0) - (a ?? 0))
            .map(([key, value]) => ({
                label: _humanLabel[key] ?? key,
                value: value ?? 0,
                color: _outcomeColors[key] ?? "#6B7280",
            }));

        const bucket = activeBucket ?? liveBuckets[liveBuckets.length - 1] ?? null;
        const bucketTotal = bucket && typeof bucket.total === "number" ? bucket.total : 0;
        const bucketAnswered = bucket && typeof bucket.answered === "number" ? bucket.answered : 0;
        const bucketFailed = bucket && typeof bucket.failed === "number" ? bucket.failed : 0;
        const bucketInProgress = Math.max(0, bucketTotal - bucketAnswered - bucketFailed);

        const hoverStats = {
            // Active calls + queue size now read from /dashboard/summary
            // instead of being synthesised from per-bucket totals.
            activeCalls: currentActiveCalls,
            queueSize: liveSummary?.queued_jobs ?? summary?.queued_jobs ?? 0,
            completedTotal: currentAnswered,
            failedTotal: currentFailed,
            successRate: currentTotal > 0 ? (currentAnswered / currentTotal) * 100 : 0,
            // bucketInProgress is the in-bucket "neither answered nor failed
            // yet" count — keep it as-is for the hover card; the KPI uses
            // the cluster-wide currentActiveCalls value above.
            inProgress: bucketInProgress,
            failedPct,
        };

        return { kpis, markers, maintenanceWindows, peakBands, anomalies: anomalies.slice(-40), outcomes, hoverStats };
    }, [
        activeBucket,
        activeRange.endMs,
        activeRange.startMs,
        liveBuckets,
        notes,
        previousBucketsBase,
        // Re-derive when live summary fields change so Active Calls /
        // Avg Duration / Outcomes pie / hover card update on each poll.
        liveSummary,
        summary,
    ]);

    // One read of the exact window for a preset range. The same range is never read
    // twice at once; an answer (or failure) for a range that is no longer selected, or
    // after unmount, is ignored.
    function readWindow(hours: 1 | 4 | 8 | 24, timeZone: string): Promise<void> {
        const running = windowInFlightRef.current;
        if (running && running.hours === hours) return running.promise;
        const entry: { hours: number; promise: Promise<void> } = { hours, promise: Promise.resolve() };
        const stale = () => !mountedRef.current || selectedPresetRef.current !== hours;
        entry.promise = (async () => {
            try {
                const snapshot = windowSnapshot(await extendedApi.getCallWindow(hours, timeZone), hours);
                if (stale()) return;
                const newest = windowNewestRef.current;
                if (newest && newest.hours === hours && snapshot.endMs < newest.endMs) return;
                windowNewestRef.current = { hours, endMs: snapshot.endMs };
                setWindowSnap(snapshot);
                markArrived("window");
            } catch (err) {
                if (stale()) return;
                throw err;
            } finally {
                if (windowInFlightRef.current === entry) windowInFlightRef.current = null;
            }
        })();
        windowInFlightRef.current = entry;
        return entry.promise;
    }

    // A read started by a range change or the 30-second timer. A failure is only shown
    // while the selected range has no window of its own; a good answer clears it.
    async function refreshWindow(hours: 1 | 4 | 8 | 24, timeZone: string) {
        try {
            await readWindow(hours, timeZone);
            if (!mountedRef.current || selectedPresetRef.current !== hours) return;
            setSourceErrors((previous) => {
                if (!previous.window) return previous;
                const next = { ...previous };
                delete next.window;
                return next;
            });
        } catch (err) {
            if (!mountedRef.current || selectedPresetRef.current !== hours) return;
            markFailed("window");
            setSourceErrors((previous) => ({ ...previous, window: failedReadMessage(err, "Failed to load dashboard") }));
            setSourceRequestIds((previous) => ({ ...previous, window: failedReadRequestId(err) }));
        }
    }

    // One read of the hourly rows for the selected Custom range and the span before it. The same
    // range is never read twice at once; an answer for a range that is no longer selected is ignored.
    function readCustom(range: { startMs: number; endMs: number; rangeId: string }, timeZone: string): Promise<void> {
        const running = customInFlightRef.current;
        if (running && running.rangeId === range.rangeId) return running.promise;
        const entry: { rangeId: string; promise: Promise<void> } = { rangeId: range.rangeId, promise: Promise.resolve() };
        const stale = () => !mountedRef.current || selectedCustomRef.current !== range.rangeId;
        entry.promise = (async () => {
            try {
                const length = range.endMs - range.startMs;
                const fromDay = reportingDate(timeZone, new Date(range.startMs - length));
                const toDay = reportingDate(timeZone, new Date(range.endMs - 1));
                const analytics = await extendedApi.getCallAnalytics(fromDay, toDay, "hour", "outbound", false, timeZone);
                if (stale()) return;
                setCustomSnap({ rangeId: range.rangeId, buckets: hourlyBuckets(analytics.series ?? [], timeZone) });
                markArrived("custom");
            } catch (err) {
                if (stale()) return;
                throw err;
            } finally {
                if (customInFlightRef.current === entry) customInFlightRef.current = null;
            }
        })();
        customInFlightRef.current = entry;
        return entry.promise;
    }

    // A read started by a range change or the 30-second timer; a failure counts only while the range has no rows of its own.
    async function refreshCustom(range: { startMs: number; endMs: number; rangeId: string }, timeZone: string) {
        try {
            await readCustom(range, timeZone);
            if (!mountedRef.current || selectedCustomRef.current !== range.rangeId) return;
            setSourceErrors((previous) => {
                if (!previous.custom) return previous;
                const next = { ...previous };
                delete next.custom;
                return next;
            });
        } catch (err) {
            if (!mountedRef.current || selectedCustomRef.current !== range.rangeId) return;
            markFailed("custom");
            setSourceErrors((previous) => ({ ...previous, custom: failedReadMessage(err, "Failed to load dashboard") }));
            setSourceRequestIds((previous) => ({ ...previous, custom: failedReadRequestId(err) }));
        }
    }

    // Each source is read on its own: a failure is recorded against that
    // source only, and Retry on a failed card re-reads just its sources.
    async function loadSources(sources: readonly DashboardSource[]) {
        // The month and every analytics read are cut in the account's reporting
        // zone, which the summary reports (QA F1-30/F1-32). The summary is read
        // once per call and shared; a card retried on its own reuses the zone
        // already known, or reads the summary first when there is none yet.
        let summaryRead: Promise<{ timezone: string }> | null = null;
        const readSummary = () => (summaryRead ??= (async () => {
            const summaryData = await dashboardApi.getDashboardSummary();
            if (!summaryData.timezone) throw new Error("Reporting timezone unavailable");
            setSummary(summaryData);
            setLiveSummary(summaryData);
            markArrived("summary");
            return { timezone: summaryData.timezone };
        })());
        const waitedForZone = new Set<DashboardSource>();
        // Unchanged lists keep their identity, so nothing re-renders for them.
        const markZoneBlocked = (source: DashboardSource, blocked: boolean) => setZoneBlockedSources((previous) =>
            previous.includes(source) === blocked ? previous : blocked ? [...previous, source] : previous.filter((entry) => entry !== source));
        const reportingZone = async (source: DashboardSource) => {
            if (!sources.includes("summary") && summary?.timezone) return { timezone: summary.timezone };
            try {
                return await readSummary();
            } catch (err) {
                // This source never ran: only the summary it needs the zone from failed.
                waitedForZone.add(source);
                throw err;
            }
        };
        const read: Record<DashboardSource, () => Promise<void>> = {
            summary: async () => {
                await readSummary();
            },
            campaigns: async () => {
                const campaignsData = await dashboardApi.listCampaigns();
                setCampaigns(outboundCampaignsOnly(campaignsData.campaigns ?? []));
                setCampaignCount((campaignsData.campaigns ?? []).length);
                markArrived("campaigns");
            },
            daily: async () => {
                const summaryData = await reportingZone("daily");
                const month = reportingDateRange(summaryData.timezone, "month");
                const analytics = await extendedApi.getCallAnalytics(month.from, month.to, "day", "outbound", false, summaryData.timezone);
                setDaily(dailySnapshot(analytics.series ?? [], summaryData.timezone));
                markArrived("daily");
            },
            hourly: async () => {
                const summaryData = await reportingZone("hourly");
                const month = reportingDateRange(summaryData.timezone, "month");
                const hourly = await extendedApi.getCallAnalytics(month.from, month.to, "hour", "outbound", false, summaryData.timezone);
                setHourSeries(hourly.series ?? []);
                markArrived("hourly");
            },
            window: async () => {
                windowStartedForRef.current = liveRangeHours;
                const summaryData = await reportingZone("window");
                await readWindow(liveRangeHours, summaryData.timezone);
            },
            custom: async () => {
                if (!customQuery) return;
                const summaryData = await reportingZone("custom");
                await readCustom(customQuery, summaryData.timezone);
            },
            byCampaign: async () => {
                const summaryData = await reportingZone("byCampaign");
                const month = reportingDateRange(summaryData.timezone, "month");
                const byCampaign = await extendedApi.getCallAnalyticsByCampaign(month.from, month.to, "day", "outbound", false, summaryData.timezone);
                setCampaignSeries(byCampaign.campaigns ?? []);
                markArrived("byCampaign");
            },
        };
        await Promise.all(sources.map(async (source) => {
            try {
                await read[source]();
                markZoneBlocked(source, false);
                setSourceErrors((previous) => {
                    const next = { ...previous };
                    delete next[source];
                    return next;
                });
            } catch (err) {
                const message = failedReadMessage(err, "Failed to load dashboard");
                markFailed(source);
                markZoneBlocked(source, waitedForZone.has(source));
                setSourceErrors((previous) => ({ ...previous, [source]: message }));
                setSourceRequestIds((previous) => ({ ...previous, [source]: failedReadRequestId(err) }));
            }
        }));
    }

    // What a chart card shows in place of its chart while the selected range has no figures: the skeleton,
    // the error with Retry (re-reading only that range's source), or the reason the range is not valid.
    const rangeGapView = (loadingLabel: string) => rangeGap === "loading" ? (
        <div role="status" aria-live="polite">
            <span className="sr-only">{loadingLabel}</span>
            <LoadingSkeleton variant="card" lines={2} showAction={false} />
        </div>
    ) : rangeGap === "failed" ? (
        <ErrorState message={sourceErrors[rangeSource]} requestId={sourceRequestIds[rangeSource]} onRetry={() => loadSources([rangeSource])} />
    ) : (
        <p className="text-sm font-semibold text-muted-foreground">{customProblem}</p>
    );

    // The shared ErrorState in place of a card whose source failed; null when
    // every source the card reads has answered.
    const failedCard = (sources: readonly DashboardSource[], className?: string) => {
        // A summary that arrived later (the 30-second refresh or the live
        // stream) is data: it replaces the error card without a click.
        const failed = sources.filter((source) => sourceErrors[source] && !(source === "summary" && liveSummary));
        if (failed.length === 0) return null;
        return <ErrorState className={className} message={sourceErrors[failed[0]]} requestId={sourceRequestIds[failed[0]]} onRetry={() => loadSources(failed)} />;
    };

    useEffect(() => {
        // Initial REST fetch on mount. The shell shows its spinner (loading
        // starts true) until every source has answered or failed.
        void loadSources(DASHBOARD_SOURCES).finally(() => setLoading(false));
        // eslint-disable-next-line react-hooks/exhaustive-deps -- first read on mount only; loadSources is a new function on every render
    }, []);

    useEffect(() => {
        mountedRef.current = true;
        return () => { mountedRef.current = false; };
    }, []);

    // The window is read at once when the preset range changes or the page returns
    // from Custom, and every 30 seconds while a preset is selected. The first read is
    // part of the page's first load (loadSources), so it is not repeated here.
    useEffect(() => {
        selectedPresetRef.current = callRangeMode === "preset" ? liveRangeHours : null;
        if (callRangeMode !== "preset") {
            windowStartedForRef.current = null;
            return;
        }
        if (!windowZone) return;
        if (windowStartedForRef.current !== liveRangeHours) {
            windowStartedForRef.current = liveRangeHours;
            // A failure of the range left behind is not this range's failure.
            setSourceErrors((previous) => {
                if (!previous.window) return previous;
                const next = { ...previous };
                delete next.window;
                return next;
            });
            void refreshWindow(liveRangeHours, windowZone);
        }
        const id = window.setInterval(() => { void refreshWindow(liveRangeHours, windowZone); }, 30_000);
        return () => window.clearInterval(id);
        // eslint-disable-next-line react-hooks/exhaustive-deps -- refreshWindow is a new function on every render and reads only refs and setters
    }, [callRangeMode, liveRangeHours, windowZone]);

    // A valid Custom range is read once when it is chosen, and every 30 seconds while its End is
    // later than one hour ago (a range that ended earlier cannot change any more).
    const customRangeId = customQuery?.rangeId ?? null;
    useEffect(() => {
        selectedCustomRef.current = customRangeId;
        if (!customQuery || !windowZone) {
            customStartedForRef.current = null;
            return;
        }
        if (customStartedForRef.current !== customQuery.rangeId) {
            customStartedForRef.current = customQuery.rangeId;
            setSourceErrors((previous) => {
                if (!previous.custom) return previous;
                const next = { ...previous };
                delete next.custom;
                return next;
            });
            void refreshCustom(customQuery, windowZone);
        }
        const id = window.setInterval(() => {
            if (customQuery.endMs > Date.now() - HOUR_MS) void refreshCustom(customQuery, windowZone);
        }, 30_000);
        return () => window.clearInterval(id);
        // eslint-disable-next-line react-hooks/exhaustive-deps -- keyed on the range's own id and the zone; refreshCustom is a new function on every render and reads only refs and setters
    }, [customRangeId, windowZone]);

    // A summary that arrived later (the 30-second refresh or the live stream)
    // also frees the cards that were only waiting for its reporting zone:
    // they are read again without a click, like the summary cards themselves.
    useEffect(() => {
        if (!liveSummary || summary || zoneBlockedSources.length === 0) return;
        void loadSources(zoneBlockedSources);
        // eslint-disable-next-line react-hooks/exhaustive-deps -- runs when a summary arrives; loadSources is a new function on every render
    }, [liveSummary, summary, zoneBlockedSources]);

    // Initial load already fetched this slice. Later polls replace one shared
    // snapshot, keeping the live buckets and stacked series in step.
    useEffect(() => {
        const timeZone = summary?.timezone;
        if (!timeZone) return;
        let cancelled = false;
        let inFlight = false;
        const refreshDaily = async () => {
            if (inFlight) return;
            inFlight = true;
            try {
                const month = reportingDateRange(timeZone, "month");
                const days = await extendedApi.getCallAnalytics(month.from, month.to, "day", "outbound", false, timeZone);
                if (cancelled) return;
                setDaily(dailySnapshot(days.series ?? [], timeZone));
                markArrived("daily");
            } catch {
                // Keep both last-good charts, say so on the cards; the next scheduled poll retries.
                if (!cancelled) markFailed("daily");
            } finally {
                inFlight = false;
            }
        };
        const id = window.setInterval(refreshDaily, 30_000);
        return () => {
            cancelled = true;
            window.clearInterval(id);
        };
    }, [summary?.timezone, markArrived, markFailed]);

    // liveSummary and liveBars are now driven exclusively by the WebSocket
    // stream (when connected) and the initial REST fetch. The previous
    // setInterval blocks that synthetically incremented these every second
    // with Math.random() were removed — they masked real backend latency
    // and produced fake KPIs even when no calls were happening.
    //
    // When the stream is offline and the REST endpoint returns empty,
    // the dashboard now correctly shows zero / no-data rather than fake
    // numbers. A backend /dashboard/live-buckets time-series endpoint
    // is tracked in API_CONNECTIVITY_GAP_ANALYSIS.md §2.1.

    useEffect(() => {
        if (liveBars.length > 0) lastValidBarsRef.current = liveBars;
    }, [liveBars]);

    useEffect(() => {
        if (liveSummary) lastValidSummaryRef.current = liveSummary;
    }, [liveSummary]);

    useEffect(() => {
        const isNum = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
        const isString = (v: unknown): v is string => typeof v === "string";

        const isDualSeriesPoint = (p: unknown): p is DualSeriesPoint => {
            if (!p || typeof p !== "object") return false;
            const obj = p as Record<string, unknown>;
            return isString(obj.label) && isNum(obj.a) && isNum(obj.b);
        };

        const isSummary = (s: unknown): s is DashboardSummary => {
            if (!s || typeof s !== "object") return false;
            const obj = s as Record<string, unknown>;
            return (
                isNum(obj.total_calls) &&
                isNum(obj.answered_calls) &&
                isNum(obj.failed_calls) &&
                (obj.minutes_used === null || isNum(obj.minutes_used)) &&
                (obj.minutes_remaining === null || isNum(obj.minutes_remaining)) &&
                (obj.minutes_included === null || isNum(obj.minutes_included)) &&
                ["known", "unlimited", "unavailable"].includes(String(obj.minutes_state)) &&
                isNum(obj.active_campaigns)
            );
        };

        const getWsUrl = () => {
            const envUrl = process.env.NEXT_PUBLIC_DASHBOARD_WS_URL;
            // The frontend host has no dashboard socket. REST polling remains
            // available when a stream endpoint has not been configured.
            return envUrl?.trim() ?? "";
        };

        let ws: WebSocket | null = null;
        let stopped = false;
        let heartbeatId: number | null = null;
        let commitId: number | null = null;
        let retryTimerId: number | null = null;
        let attempt = 0;
        let lastSeenTs = 0;

        const cleanup = () => {
            if (heartbeatId) window.clearInterval(heartbeatId);
            if (commitId) window.clearInterval(commitId);
            if (retryTimerId) window.clearTimeout(retryTimerId);
            heartbeatId = null;
            commitId = null;
            retryTimerId = null;
            if (ws) ws.close();
            ws = null;
        };

        const commitPending = () => {
            const nextBars = pendingBarsRef.current;
            const nextSummary = pendingSummaryRef.current;
            const next = nextBars?.ts ?? nextSummary?.ts ?? 0;
            if (next <= lastAppliedTsRef.current) return;

            window.requestAnimationFrame(() => {
                let appliedTs = lastAppliedTsRef.current;
                const bars = pendingBarsRef.current;
                if (bars && bars.ts >= appliedTs) {
                    setLiveBars(bars.points);
                    pendingBarsRef.current = null;
                    appliedTs = Math.max(appliedTs, bars.ts);
                }

                const summary = pendingSummaryRef.current;
                if (summary && summary.ts >= appliedTs) {
                    setLiveSummary(summary.summary);
                    markArrived("summary");
                    pendingSummaryRef.current = null;
                    appliedTs = Math.max(appliedTs, summary.ts);
                }

                lastAppliedTsRef.current = appliedTs;
            });
        };

        const scheduleReconnect = () => {
            if (stopped) return;
            attempt += 1;
            if (attempt > 3) {
                setStreamStatus("offline");
                return;
            }
            setStreamStatus("retrying");
            const delayMs = 250 * Math.pow(2, attempt);
            retryTimerId = window.setTimeout(() => {
                connect();
            }, delayMs);
        };

        const handleCorrupt = (message: string) => {
            setStreamFailures((n) => n + 1);
            setStreamError(message);
            const fallbackBars = lastValidBarsRef.current;
            if (fallbackBars.length > 0) setLiveBars(fallbackBars);
            const fallbackSummary = lastValidSummaryRef.current;
            if (fallbackSummary) setLiveSummary(fallbackSummary);
        };

        const connect = () => {
            cleanup();
            if (stopped) return;

            let url = "";
            try {
                url = getWsUrl();
            } catch {
                setStreamStatus("offline");
                return;
            }
            if (!url) {
                setStreamStatus("offline");
                return;
            }

            setStreamStatus(attempt === 0 ? "connecting" : "retrying");
            setStreamError("");

            try {
                ws = new WebSocket(url);
            } catch {
                scheduleReconnect();
                return;
            }

            ws.onopen = () => {
                attempt = 0;
                setStreamStatus("connected");
                heartbeatId = window.setInterval(() => {
                    if (!ws || ws.readyState !== WebSocket.OPEN) return;
                    try {
                        ws.send(JSON.stringify({ type: "ping", ts: Date.now() }));
                    } catch {
                        setStreamFailures((n) => n + 1);
                    }
                }, 1000);
            };

            ws.onmessage = (ev) => {
                let data: unknown;
                try {
                    data = JSON.parse(String(ev.data));
                } catch {
                    handleCorrupt("Data corruption detected");
                    return;
                }
                if (!data || typeof data !== "object") return;
                const obj = data as Record<string, unknown>;
                const ts = isNum(obj.ts) ? obj.ts : Date.now();
                if (ts <= lastSeenTs) return;
                lastSeenTs = ts;

                const latency = Date.now() - ts;
                if (Number.isFinite(latency)) setStreamLatencyMs(latency);
                if (latency > 500) setStreamFailures((n) => n + 1);

                const barsCandidate = (obj.points ?? obj.bars) as unknown;
                if (Array.isArray(barsCandidate)) {
                    const valid = barsCandidate.filter(isDualSeriesPoint) as DualSeriesPoint[];
                    if (valid.length === barsCandidate.length && valid.length > 0) {
                        pendingBarsRef.current = { ts, points: valid };
                    } else {
                        handleCorrupt("Schema validation failed");
                    }
                }

                const summaryCandidate = (obj.summary ?? obj.payload) as unknown;
                if (summaryCandidate && typeof summaryCandidate === "object" && isSummary(summaryCandidate)) {
                    if (ts > lastAppliedTsRef.current) pendingSummaryRef.current = { ts, summary: summaryCandidate };
                }
            };

            ws.onerror = () => {
                setStreamFailures((n) => n + 1);
                setStreamError("Connection error");
            };

            ws.onclose = () => {
                if (stopped) return;
                scheduleReconnect();
            };

            if (!commitId) {
                commitId = window.setInterval(() => {
                    commitPending();
                }, 1000);
            }
        };

        connect();

        return () => {
            stopped = true;
            cleanup();
        };
    }, [markArrived]);

    // Fallback polling for when the live stream is down. The WebSocket above is
    // the primary update path; once it gives up (status "offline") or is between
    // reconnect attempts ("retrying"), the displayed stats — minutes-used in
    // particular — would otherwise freeze on the last snapshot. While the stream
    // is in either state we poll the same summary endpoint the first load uses and
    // feed the SAME setter the stream feeds (setLiveSummary), so the KPIs keep
    // refreshing without a socket. Keyed on streamStatus, so the interval is torn
    // down the moment the stream reconnects — and on unmount.
    useEffect(() => {
        if (streamStatus !== "offline" && streamStatus !== "retrying") return;

        let cancelled = false;
        let inFlight = false;

        const pollSummary = async () => {
            // The stream is not connected (this poll only runs then). A poll still waiting
            // after 90 seconds without any summary leaves the figures stale.
            markQuiet("summary", 90_000);
            if (inFlight) return; // skip if the previous poll hasn't resolved yet
            inFlight = true;
            try {
                const summaryData = await dashboardApi.getDashboardSummary(summary?.timezone);
                if (cancelled) return;
                setLiveSummary(summaryData);
                markArrived("summary");
            } catch {
                // Transient failure — keep the last good snapshot, say so on the cards, retry next tick.
                if (!cancelled) markFailed("summary");
            } finally {
                inFlight = false;
            }
        };

        const id = window.setInterval(pollSummary, 30_000);
        return () => {
            cancelled = true;
            window.clearInterval(id);
        };
    }, [streamStatus, summary?.timezone, markArrived, markFailed, markQuiet]);

    const effectiveSummary = liveSummary ?? summary;

    const successRate = effectiveSummary
        ? effectiveSummary.total_calls > 0
            ? Math.round((effectiveSummary.answered_calls / effectiveSummary.total_calls) * 100)
            : 0
        : 0;

    const successRateFontClass = successRate >= 100 ? "text-base" : "text-lg";

    const minutesTooltip = useHoverTooltip();
    const minutesPresentation = minutesSummaryPresentation(effectiveSummary);
    const minutesUsedText = minutesPresentation.usedText;
    const minutesRemainingText = minutesPresentation.remainingText;
    const minutesTooltipContent = (
        <div className="space-y-2">
            <div className="text-sm font-black text-gray-900">AI minute usage</div>
            <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-6">
                    <span className="text-emerald-700 font-bold">AI minutes used</span>
                    <span className="tabular-nums font-black text-gray-900">
                        {minutesUsedText}{" "}
                        <span className="text-gray-600 font-semibold">{minutesPresentation.percentText}</span>
                    </span>
                </div>
                <div className="flex items-center justify-between gap-6">
                    <span className="text-gray-700 font-bold">AI minutes remaining</span>
                    <span className="tabular-nums font-black text-gray-900">
                        {minutesRemainingText}
                    </span>
                </div>
            </div>
            <div className="text-xs font-semibold text-gray-600">Total: {minutesPresentation.totalText}</div>
        </div>
    );

    const minutesLayoutRef = useRef<HTMLDivElement | null>(null);
    const [minutesFontPx, setMinutesFontPx] = useState<{ used: number; remaining: number }>({
        used: MINUTES_USAGE_LAYOUT_SPEC.maxFontPx,
        remaining: MINUTES_USAGE_LAYOUT_SPEC.maxFontPx,
    });

    useLayoutEffect(() => {
        const el = minutesLayoutRef.current;
        if (!el) return;

        const update = () => {
            const rect = el.getBoundingClientRect();
            const containerPx = Math.max(0, rect.width);
            const { usedPx, remainingPx } = computeMinutesUsageFontPx({
                containerPx,
                usedText: minutesUsedText,
                remainingText: minutesRemainingText,
                spec: MINUTES_USAGE_LAYOUT_SPEC,
            });

            setMinutesFontPx((prev) => {
                if (prev.used === usedPx && prev.remaining === remainingPx) return prev;
                return { used: usedPx, remaining: remainingPx };
            });
        };

        update();
        const ro = new ResizeObserver(() => update());
        ro.observe(el);
        return () => ro.disconnect();
    }, [minutesRemainingText, minutesUsedText]);

    const safeSeries = series ?? [];
    const stackedPoints: DualSeriesPoint[] = safeSeries.map((s) => ({
        // 3.7 Z3: the server's day label in the reporting zone, printed as that date.
        label: formatUtcDateLabel(s.date),
        a: s.answered,
        b: s.failed,
    }));

    const heatRows = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
    const heatCols = ["0–3", "3–6", "6–9", "9–12", "12–15", "15–18", "18–21", "21–24"];
    // Hour labels are already calendar wall time in the API's reporting zone.
    // Parse their fields as UTC only to retain the labeled weekday/hour.
    // Row = weekday (Mon..Sun), col = 3-hour band. No more even-spread estimate.
    const heatValues = heatRows.map(() => heatCols.map(() => 0));
    for (const h of hourSeries) {
        const dt = new Date(h.date.endsWith("Z") ? h.date : `${h.date}Z`);
        if (Number.isNaN(dt.getTime())) continue;
        const row = (dt.getUTCDay() + 6) % 7; // JS Sun=0 -> Mon=0..Sun=6
        const col = Math.min(heatCols.length - 1, Math.floor(dt.getUTCHours() / 3));
        heatValues[row][col] += h.total_calls || 0;
    }
    const heatMax = Math.max(1, ...heatValues.flat());

    const campaignLineSeries = useMemo(() => {
        const palette = ["#2563EB", "#10B981", "#F59E0B", "#A855F7"];
        // Real per-campaign daily counts, keyed by date for bucket alignment.
        // No more max_concurrent weight estimate or "Campaign A/B/C" demo rows.
        const base = campaignSeries.slice(0, 4).map((c, i) => {
            const byDate: Record<string, number> = {};
            for (const s of c.series) byDate[s.date] = s.total_calls;
            return {
                id: c.campaign_id,
                label: c.name,
                color: palette[i % palette.length],
                byDate,
            };
        });
        const enabled: Record<string, boolean> = {};
        for (const c of base) enabled[c.id] = true;
        return { campaigns: base, enabled };
    }, [campaignSeries]);

    const [campaignEnabled, setCampaignEnabled] = useState<Record<string, boolean>>({});

    useEffect(() => {
        setCampaignEnabled((prev) => {
            const next: Record<string, boolean> = { ...prev };
            for (const c of campaignLineSeries.campaigns) {
                if (next[c.id] === undefined) next[c.id] = true;
            }
            for (const id of Object.keys(next)) {
                if (!campaignLineSeries.campaigns.some((c) => c.id === id)) delete next[id];
            }
            return next;
        });
    }, [campaignLineSeries.campaigns]);

    const feedItems: FeedItem[] = (campaigns ?? [])
        .slice(0, 6)
        .map((c) => {
            const tone: FeedItem["tone"] = c.status === "running" ? "good" : c.status === "paused" ? "warn" : "neutral";
            const time = new Date(c.created_at).toLocaleDateString();
            return {
                id: c.id,
                title: c.name,
                detail: `${c.calls_completed} completed • ${c.calls_failed} failed • ${campaignStatusLabel(c.status)}`,
                timeLabel: time,
                tone,
            };
        })
        .concat(
            liveBars.length > 0
                ? [
                    {
                        id: "live-feed",
                        title: "Live traffic update",
                        detail: `${liveBars[liveBars.length - 1].a + liveBars[liveBars.length - 1].b} calls in the last minute`,
                        timeLabel: "Now",
                        tone: "neutral" as const,
                    },
                ]
                : []
        )
        .slice(0, 7);

    const timelineItems: TimelineItem[] = (series ?? [])
        .slice(-5)
        .map((s) => {
            const rate = s.total_calls > 0 ? s.failed / s.total_calls : 0;
            const severity: TimelineItem["severity"] = rate > 0.18 ? "error" : rate > 0.12 ? "warn" : "info";
            const dateLabel = formatUtcDateLabel(s.date);
            const noCalls = s.total_calls === 0;
            return {
                id: `fail-${s.date}`,
                title: noCalls ? "No calls" : severity === "error" ? "High failure rate" : severity === "warn" ? "Elevated failures" : "Stable delivery",
                detail: noCalls ? "No calls on this day" : `${s.failed} failed out of ${s.total_calls} calls (${Math.round(rate * 100)}%)`,
                timeLabel: dateLabel,
                severity,
            };
        })
        .reverse();

    return (
        <DashboardLayout title="Dashboard" description={`Outbound campaign performance and shared voice usage${summary?.timezone ? ` · Reporting: ${summary.timezone}` : ""}`}>
            {campaignCount === 0 ? <FirstCallSetup /> : null}
            <CallIssuesBanner />
            {loading ? (
                // QA F1-34: the shape of the cards and chart being loaded, not a lone spinner.
                <div className="space-y-8" role="status" aria-live="polite">
                    <span className="sr-only">Loading dashboard</span>
                    <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-6" aria-hidden="true">
                        {Array.from({ length: 4 }).map((_, i) => (
                            <div key={i} className="content-card">
                                <LoadingSkeleton variant="text" lines={2} showAction={false} />
                            </div>
                        ))}
                    </div>
                    <div className="content-card" aria-hidden="true">
                        <LoadingSkeleton variant="card" lines={2} showAction={false} />
                    </div>
                </div>
            ) : (
                <div className="space-y-8">
                    {/* Stats Grid */}
                    <div data-testid="dashboard-kpi-timezone" className="text-xs font-bold text-muted-foreground">{timezoneLabel(chartZone)}</div>
                    <div data-testid="dashboard-kpi-row" className="!mt-2 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-6 items-stretch">
                        {failedCard(["summary"], "md:col-span-2 xl:col-span-4") ?? kpis.map((k) => {
                            // Each card prints its own source's clock: the selected range, or the summary.
                            const own = clockOf(k.title === "Total Calls" || k.title === "Success Rate" ? rangeSource : "summary");
                            return (
                            <KpiCard
                                key={k.title}
                                title={k.title}
                                scope={k.scope}
                                value={k.value}
                                valueSuffix={k.valueSuffix}
                                deltaAbs={k.deltaAbs}
                                deltaPct={k.deltaPct}
                                hasPrevious={k.hasPrevious}
                                lastUpdatedMs={own?.at ?? null}
                                stale={own?.stale ?? false}
                                timeZone={chartZone}
                                status={k.status}
                                icon={k.icon}
                                unavailable={rangeGap && (k.title === "Total Calls" || k.title === "Success Rate") ? (rangeGap === "loading" ? "loading" : "failed") : undefined}
                            />
                            );
                        })}
                    </div>

                    {/* Live Analytics */}
                    <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.35 }}
                            whileHover={{ scale: 1.01 }}
                            className="rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md lg:col-span-2"
                        >
                            {staleNote([rangeSource])}
                            <div className="flex items-center justify-between gap-3 mb-4">
                                <div className="min-w-0">
                                    <h3 className="text-xl font-bold text-gray-900 dark:text-foreground uppercase tracking-wide">Call Volume</h3>
                                    <p className="text-sm text-gray-600 dark:text-muted-foreground font-medium">Real outbound call volume over time</p>
                                </div>
                                <div className="flex items-center gap-2 text-xs font-bold text-emerald-700 bg-emerald-100 border border-emerald-200 px-3 py-1.5 rounded-full">
                                    <Activity className="w-4 h-4 animate-pulse" />
                                    Live
                                </div>
                            </div>

                            <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
                                <div className="flex items-center gap-2">
                                    {([1, 4, 8, 24] as const).map((h) => (
                                        <button
                                            key={h}
                                            type="button"
                                            className={`px-3 py-1.5 rounded-full text-xs font-bold border transition-colors ${callRangeMode === "preset" && liveRangeHours === h
                                                ? "bg-muted text-foreground border-border"
                                                : "bg-background/70 text-muted-foreground border-border hover:bg-muted/50 dark:hover:bg-muted/50"
                                                }`}
                                            onClick={() => {
                                                setCallRangeMode("preset");
                                                setLiveRangeHours(h);
                                            }}
                                        >
                                            {h}h
                                        </button>
                                    ))}
                                    <button
                                        type="button"
                                        className={`px-3 py-1.5 rounded-full text-xs font-bold border transition-colors ${callRangeMode === "custom"
                                            ? "bg-muted text-foreground border-border"
                                            : "bg-background/70 text-muted-foreground border-border hover:bg-muted/50 dark:hover:bg-muted/50"
                                            }`}
                                        onClick={() => setCallRangeMode("custom")}
                                    >
                                        Custom
                                    </button>
                                </div>
                                <div data-testid="dashboard-live-timezone" className="text-xs font-bold text-muted-foreground">{timezoneLabel(chartZone)}</div>
                            </div>

                            {callRangeMode === "custom" ? (
                                <div className="mb-4">
                                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                                        {([["Start", customStartMs, setCustomStartMs], ["End", customEndMs, setCustomEndMs]] as const).map(([label, value, setValue]) => (
                                            <label key={label} className="flex items-center justify-between gap-3 rounded-xl border border-border bg-background/70 px-3 py-2">
                                                <span className="text-xs font-bold text-muted-foreground">{label}</span>
                                                <input
                                                    type="datetime-local"
                                                    step={3600}
                                                    className="text-xs font-bold text-foreground bg-transparent outline-none"
                                                    value={value === null ? "" : zoneWallTimeValue(value, chartZone)}
                                                    onChange={(e) => {
                                                        const ms = wholeHourMs(e.target.value, chartZone);
                                                        if (ms === null) return;
                                                        setValue(ms);
                                                    }}
                                                />
                                            </label>
                                        ))}
                                    </div>
                                    {customProblem ? <p role="alert" className="mt-2 text-xs font-bold text-red-600 dark:text-red-400">{customProblem}</p> : null}
                                    <p className="mt-2 text-xs font-medium text-muted-foreground">Counted in whole hours.</p>
                                </div>
                            ) : null}

                            {rangeGap ? rangeGapView("Loading call volume") : liveBuckets.length === 0 ? (
                                <EmptyState title="No series data" />
                            ) : (
                                <LiveCallsTimeSeriesChart
                                    buckets={liveBuckets}
                                    timeZone={summary?.timezone}
                                    markers={markers}
                                    anomalies={anomalies}
                                    maintenanceWindows={maintenanceWindows}
                                    peakBands={peakBands}
                                    onActiveBucketChange={setActiveBucket}
                                />
                            )}
                        </motion.div>

                        {failedCard(["summary"]) ?? (
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.4 }}
                            whileHover={{ scale: 1.01 }}
                            className="flex flex-col rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md"
                        >
                            {staleNote(["summary"])}
                            <h3 className="text-xl font-bold text-gray-900 dark:text-foreground uppercase tracking-wide mb-4">Success Rate</h3>
                            <div className="flex flex-1 flex-col min-h-0">
                                <div className="flex flex-1 items-center justify-center">
                                    <div className="relative w-full max-w-[260px] mx-auto flex items-center justify-center">
                                        <DonutChart
                                            value={effectiveSummary?.answered_calls || 0}
                                            total={effectiveSummary?.total_calls || 0}
                                            size={200}
                                            strokeWidth={16}
                                            showSegmentLabels={false}
                                        />
                                        <div className="absolute inset-0 flex flex-col items-center justify-center pointer-events-none">
                                            <div
                                                className={`${successRateFontClass} font-black text-gray-900 dark:text-foreground tabular-nums leading-none text-center`}
                                                style={{ maxWidth: "70%" }}
                                            >
                                                {successRate}%
                                            </div>
                                            <div className="mt-1 text-[11px] font-semibold text-gray-600 dark:text-muted-foreground">Success rate</div>
                                        </div>
                                    </div>
                                </div>

                                <div className="mt-auto pt-6 w-full grid grid-cols-[1fr_1px_1fr] items-center">
                                    <div className="flex flex-col items-center justify-center text-center px-3">
                                        <span className="text-sm font-semibold text-emerald-700 dark:text-emerald-400">Answered</span>
                                        <span className="mt-1 text-lg font-black text-gray-900 dark:text-foreground tabular-nums">
                                            {effectiveSummary?.answered_calls || 0}
                                        </span>
                                    </div>
                                    <div className="h-9 w-px bg-gray-200/80" aria-hidden />
                                    <div className="flex flex-col items-center justify-center text-center px-3">
                                        <span className="text-sm font-semibold text-red-700 dark:text-red-400">Failed</span>
                                        <span className="mt-1 text-lg font-black text-gray-900 dark:text-foreground tabular-nums">
                                            {effectiveSummary?.failed_calls || 0}
                                        </span>
                                    </div>
                                </div>
                            </div>
                        </motion.div>
                        )}

                        {failedCard(["summary"]) ?? (
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.45 }}
                            whileHover={{ scale: 1.01 }}
                            className="rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md"
                        >
                            {staleNote(["summary"])}
                            <h3 className="text-xl font-bold text-gray-900 dark:text-foreground mb-4 uppercase tracking-wide">AI minute usage</h3>
                            <HoverTooltip tooltip={minutesTooltip} className="w-[280px] text-sm font-semibold" />
                            <motion.div
                                className="group rounded-2xl p-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
                                tabIndex={0}
                                role="img"
                                aria-label={`AI minute usage: used ${minutesUsedText}, total ${minutesPresentation.totalText}, remaining ${minutesRemainingText}`}
                                whileHover={{ scale: 1.01 }}
                                transition={{ duration: 0.25, ease: "easeInOut" }}
                                onMouseEnter={(e) => minutesTooltip.show(e.clientX, e.clientY, minutesTooltipContent)}
                                onMouseMove={(e) => minutesTooltip.show(e.clientX, e.clientY, minutesTooltipContent)}
                                onMouseLeave={() => minutesTooltip.hide()}
                                onPointerDown={(e) => {
                                    if (e.pointerType === "touch") {
                                        minutesTooltip.show(e.clientX, e.clientY, minutesTooltipContent, { pinned: true, autoHideMs: 3000 });
                                    }
                                }}
                                onFocus={(e) => {
                                    const rect = (e.currentTarget as HTMLDivElement).getBoundingClientRect();
                                    minutesTooltip.show(rect.left + rect.width / 2, rect.top, minutesTooltipContent);
                                }}
                                onBlur={() => minutesTooltip.hide()}
                            >
                                <div className="relative flex flex-col min-h-[200px] py-1">
                                    <div className="absolute inset-0 grid grid-cols-2 rounded-2xl overflow-hidden pointer-events-none">
                                        <div className="bg-emerald-500/6" />
                                        <div className="bg-muted/40" />
                                    </div>

                                    <div className="relative flex-1 flex flex-col justify-center gap-5">
                                        <div className="text-center">
                                            <div className="text-[11px] font-bold uppercase tracking-wide text-gray-600 dark:text-muted-foreground">AI minutes used</div>
                                            <div className="mt-2 flex items-center justify-center gap-2 text-sm font-semibold text-gray-700 dark:text-muted-foreground">
                                                <Clock className="w-4 h-4 text-gray-600 dark:text-muted-foreground" aria-hidden />
                                                <span className="tabular-nums font-black text-gray-900 dark:text-foreground">{minutesPresentation.percentText}</span>
                                            </div>
                                        </div>

                                        <div className="px-4">
                                            <div className="relative w-full h-3 rounded-full overflow-hidden bg-gray-200 shadow-inner">
                                                <motion.div
                                                    initial={{ width: 0 }}
                                                    animate={{ width: `${minutesPresentation.barPercent}%` }}
                                                    transition={{ duration: 0.6, ease: "easeInOut" }}
                                                    className="absolute left-0 top-0 h-full rounded-full"
                                                >
                                                    <div className="absolute inset-0 bg-emerald-500/30 blur-sm" aria-hidden />
                                                    <div
                                                        className="relative h-full rounded-full bg-gradient-to-r from-emerald-500 to-emerald-600 shadow-[0_0_0_1px_rgba(16,185,129,0.18),0_10px_18px_rgba(16,185,129,0.18)] transition-shadow duration-300 ease-in-out dark:group-hover:shadow-[0_0_0_1px_rgba(16,185,129,0.20),0_14px_24px_rgba(16,185,129,0.22)]"
                                                        aria-hidden
                                                    />
                                                </motion.div>
                                            </div>
                                        </div>
                                    </div>

                                    <div className="relative mt-auto pt-6 pb-2">
                                        <div ref={minutesLayoutRef} className="grid grid-cols-[1fr_1px_1fr] items-center">
                                            <div className="min-w-0 flex flex-col items-center text-center px-3">
                                                <span className="text-sm font-semibold text-emerald-700 dark:text-emerald-400">Used</span>
                                                <motion.span
                                                    key={minutesUsedText}
                                                    className="mt-1 font-black text-gray-900 dark:text-foreground tabular-nums leading-none transition-[font-size] duration-300 ease-in-out"
                                                    initial={{ opacity: 0, y: 3 }}
                                                    animate={{ opacity: 1, y: 0 }}
                                                    transition={{ duration: 0.28, ease: "easeOut" }}
                                                    style={{ fontSize: minutesFontPx.used }}
                                                >
                                                    {minutesUsedText}
                                                </motion.span>
                                            </div>

                                            <div className="h-9 w-px bg-gray-200/80" aria-hidden />

                                            <div className="min-w-0 flex flex-col items-center text-center px-3">
                                                <span className="text-sm font-semibold text-gray-700 dark:text-muted-foreground">Remaining</span>
                                                <motion.span
                                                    key={minutesRemainingText}
                                                    className="mt-1 font-black text-gray-900 dark:text-foreground tabular-nums leading-none transition-[font-size] duration-300 ease-in-out"
                                                    initial={{ opacity: 0, y: 3 }}
                                                    animate={{ opacity: 1, y: 0 }}
                                                    transition={{ duration: 0.28, ease: "easeOut" }}
                                                    style={{ fontSize: minutesFontPx.remaining }}
                                                >
                                                    {minutesRemainingText}
                                                </motion.span>
                                            </div>
                                        </div>
                                        <div className="mt-4 text-center text-[11px] font-bold uppercase tracking-wide text-gray-700 dark:text-muted-foreground">
                                            Total = <span className="tabular-nums">{minutesPresentation.totalText}</span>
                                        </div>
                                    </div>
                                </div>
                            </motion.div>
                        </motion.div>
                        )}

                        {failedCard(["daily"]) ?? (
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.5 }}
                            whileHover={{ scale: 1.01 }}
                            className="rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md lg:col-span-2"
                        >
                            {staleNote(["daily"])}
                            <div className="flex items-center justify-between gap-3 mb-4">
                                <div className="min-w-0">
                                    <h3 className="text-xl font-bold text-gray-900 dark:text-foreground uppercase tracking-wide">Stacked Area Chart</h3>
                                    <p className="text-sm text-gray-600 dark:text-muted-foreground font-medium">Answered vs failed trend</p>
                                    <p data-testid="dashboard-stacked-timezone" className="text-xs font-bold text-muted-foreground">{timezoneLabel(chartZone)}</p>
                                </div>
                                <div className="text-xs font-bold text-gray-700 dark:text-muted-foreground bg-gray-100 dark:bg-muted/30 border border-gray-200 dark:border-border px-3 py-1.5 rounded-full">
                                    Last {stackedPoints.length} points
                                </div>
                            </div>
                            {stackedPoints.length === 0 ? (
                                <EmptyState title="No series data" />
                            ) : (
                                <StackedAreaChart points={stackedPoints} />
                            )}
                        </motion.div>
                        )}

                        {failedCard(["summary", "byCampaign"]) ?? (
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.55 }}
                            whileHover={{ scale: 1.01 }}
                            className="rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md lg:col-span-3"
                        >
                            {staleNote(["summary", "byCampaign", rangeSource])}
                            <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between mb-4">
                                <div className="min-w-0">
                                    <h3 className="text-xl font-bold text-gray-900 dark:text-foreground uppercase tracking-wide">Real-Time Call Statistics</h3>
                                    <p data-testid="dashboard-stats-range" className="text-sm text-gray-600 dark:text-muted-foreground font-medium">
                                        {callRangeMode === "custom"
                                            ? (customProblem ? "Range not valid" : customQuery ? formatZoneRangeLabel(customQuery.startMs, customQuery.endMs, chartZone) : "Loading range")
                                            : rangeGap === "loading" ? "Loading range" : rangeGap === "failed" ? "Range unavailable" : formatZoneRangeLabel(activeRange.startMs, activeRange.endMs, chartZone)}
                                    </p>
                                    <p data-testid="dashboard-stats-timezone" className="text-xs font-bold text-muted-foreground">{timezoneLabel(chartZone)}</p>
                                </div>

                                <div className="flex flex-wrap items-center gap-2">
                                    <button
                                        type="button"
                                        className={`px-3 py-1.5 rounded-full text-xs font-bold border transition-colors ${callStatsView === "status"
                                            ? "bg-muted text-foreground border-border"
                                            : "bg-background/70 text-muted-foreground border-border hover:bg-muted/50 dark:hover:bg-muted/50"
                                            }`}
                                        onClick={() => setCallStatsView("status")}
                                    >
                                        Status
                                    </button>
                                    <button
                                        type="button"
                                        className={`px-3 py-1.5 rounded-full text-xs font-bold border transition-colors ${callStatsView === "campaigns"
                                            ? "bg-muted text-foreground border-border"
                                            : "bg-background/70 text-muted-foreground border-border hover:bg-muted/50 dark:hover:bg-muted/50"
                                            }`}
                                        onClick={() => setCallStatsView("campaigns")}
                                    >
                                        Campaigns
                                    </button>
                                    <button
                                        type="button"
                                        className={`px-3 py-1.5 rounded-full text-xs font-bold border transition-colors ${callStatsView === "outcomes"
                                            ? "bg-muted text-foreground border-border"
                                            : "bg-background/70 text-muted-foreground border-border hover:bg-muted/50 dark:hover:bg-muted/50"
                                            }`}
                                        onClick={() => setCallStatsView("outcomes")}
                                    >
                                        Outcomes
                                    </button>
                                </div>
                            </div>

                            {rangeGap ? rangeGapView("Loading call statistics") : (
                                <>
                            <div className="mb-4 grid grid-cols-2 sm:grid-cols-4 gap-3">
                                <div className="rounded-xl border border-gray-200 dark:border-border bg-white dark:bg-muted/30 px-3 py-2">
                                    <div className="text-[11px] font-bold uppercase tracking-wide text-gray-600 dark:text-muted-foreground">Active calls</div>
                                    <div className="mt-1 text-lg font-black tabular-nums text-gray-900 dark:text-foreground">{Math.round(hoverStats.activeCalls).toLocaleString()}</div>
                                    <div className="mt-0.5 text-[11px] font-semibold text-gray-600 dark:text-muted-foreground leading-tight">Right now</div>
                                </div>
                                <div className="rounded-xl border border-gray-200 dark:border-border bg-white dark:bg-muted/30 px-3 py-2">
                                    <div className="text-[11px] font-bold uppercase tracking-wide text-gray-600 dark:text-muted-foreground">Queue size</div>
                                    <div className="mt-1 text-lg font-black tabular-nums text-gray-900 dark:text-foreground">{Math.round(hoverStats.queueSize).toLocaleString()}</div>
                                    <div className="mt-0.5 text-[11px] font-semibold text-gray-600 dark:text-muted-foreground leading-tight">Right now</div>
                                </div>
                                <div className="rounded-xl border border-gray-200 dark:border-border bg-white dark:bg-muted/30 px-3 py-2">
                                    <div className="text-[11px] font-bold uppercase tracking-wide text-gray-600 dark:text-muted-foreground">Other or no result</div>
                                    <div className="mt-1 text-lg font-black tabular-nums text-gray-900 dark:text-foreground">{Math.round(hoverStats.inProgress).toLocaleString()}</div>
                                    <div className="mt-0.5 text-[11px] font-semibold text-gray-600 dark:text-muted-foreground leading-tight">Latest bar, or the bar you point at</div>
                                </div>
                                <div className="rounded-xl border border-gray-200 dark:border-border bg-white dark:bg-muted/30 px-3 py-2">
                                    <div className="text-[11px] font-bold uppercase tracking-wide text-gray-600 dark:text-muted-foreground">Success rate</div>
                                    <div className="mt-1 text-lg font-black tabular-nums text-gray-900 dark:text-foreground">{hoverStats.successRate.toFixed(1)}%</div>
                                    <div className="mt-0.5 text-[11px] font-semibold text-gray-600 dark:text-muted-foreground leading-tight">Selected range</div>
                                </div>
                            </div>
                            {hoverStats.queueSize > 0 ? (
                                <p data-testid="dashboard-queue-note" className="-mt-2 mb-4 text-xs font-semibold text-gray-600 dark:text-muted-foreground">
                                    Queue size counts the calls waiting in all your campaigns. A paused campaign&apos;s queued calls are on hold until you resume it.{" "}
                                    <Link href="/campaigns" className="underline underline-offset-2 hover:text-foreground">Open Campaigns</Link>
                                </p>
                            ) : null}

                            {callStatsView === "status" ? (
                                <StatusStackedBarsChart
                                    buckets={liveBuckets}
                                    height={300}
                                    timeZone={chartZone}
                                    onHoverBucket={setActiveBucket}
                                    peakBands={peakBands.map((p) => ({ startMs: p.startMs, endMs: p.endMs, label: p.label ?? "Peak" }))}
                                    events={markers.filter((m) => m.kind === "event").map((m) => ({ ms: m.ms, label: m.label }))}
                                />
                            ) : callStatsView === "campaigns" ? (
                                <div className="space-y-4">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <span data-testid="dashboard-campaign-lines-timezone" className="text-xs font-bold text-muted-foreground">{timezoneLabel(chartZone)}</span>
                                        {campaignLineSeries.campaigns.map((c) => (
                                            <button
                                                key={c.id}
                                                type="button"
                                                className={`px-3 py-1.5 rounded-full text-xs font-bold border transition-colors ${campaignEnabled[c.id] !== false
                                                    ? "bg-background/70 text-foreground border-border hover:bg-muted/50 dark:hover:bg-muted/50"
                                                    : "bg-muted/40 text-muted-foreground border-border hover:bg-muted/50 dark:hover:bg-muted/50"
                                                    }`}
                                                onClick={() => setCampaignEnabled((prev) => ({ ...prev, [c.id]: !(prev[c.id] !== false) }))}
                                            >
                                                <span className="inline-flex items-center gap-2">
                                                    <span className="w-2.5 h-2.5 rounded-full" style={{ background: c.color }} aria-hidden />
                                                    {c.label}
                                                </span>
                                            </button>
                                        ))}
                                    </div>
                                    <CampaignLinesChart
                                        buckets={liveBuckets}
                                        timeZone={chartZone}
                                        campaigns={campaignLineSeries.campaigns}
                                        enabled={campaignEnabled}
                                        height={320}
                                        peakBands={peakBands.map((p) => ({ startMs: p.startMs, endMs: p.endMs, label: p.label ?? "Peak" }))}
                                        events={markers.filter((m) => m.kind === "event").map((m) => ({ ms: m.ms, label: m.label }))}
                                    />
                                </div>
                            ) : (
                                <div className="grid grid-cols-1 lg:grid-cols-[1fr_260px] gap-6 items-start">
                                    <StatusStackedBarsChart
                                        buckets={liveBuckets}
                                        height={300}
                                        timeZone={chartZone}
                                        onHoverBucket={setActiveBucket}
                                        peakBands={peakBands.map((p) => ({ startMs: p.startMs, endMs: p.endMs, label: p.label ?? "Peak" }))}
                                        events={markers.filter((m) => m.kind === "event").map((m) => ({ ms: m.ms, label: m.label }))}
                                    />
                                    <div>
                                        <p data-testid="dashboard-outcomes-scope" className="mb-2 text-xs font-bold text-muted-foreground">Outcomes for this month</p>
                                        <OutcomePieChart segments={outcomes} />
                                    </div>
                                </div>
                            )}
                                </>
                            )}
                        </motion.div>
                        )}

                        {failedCard(["hourly"]) ?? (
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.55 }}
                            whileHover={{ scale: 1.01 }}
                            className="rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md lg:col-span-2"
                        >
                            {staleNote(["hourly"])}
                            <div className="flex items-center justify-between gap-3 mb-4">
                                <div className="min-w-0">
                                    <h3 className="text-xl font-bold text-gray-900 dark:text-foreground uppercase tracking-wide">Heatmap</h3>
                                    <p className="text-sm text-gray-600 dark:text-muted-foreground font-medium">Activity intensity by day and time</p>
                                    <p data-testid="dashboard-heatmap-timezone" className="text-xs font-bold text-muted-foreground">{timezoneLabel(chartZone)}</p>
                                </div>
                                <div className="text-xs font-bold text-gray-700 dark:text-muted-foreground bg-gray-100 dark:bg-muted/30 border border-gray-200 dark:border-border px-3 py-1.5 rounded-full">
                                    7×8
                                </div>
                            </div>
                            <Heatmap rows={heatRows} cols={heatCols} cellValues={heatValues} maxValue={heatMax} />
                        </motion.div>
                        )}

                        {failedCard(["campaigns"]) ?? (
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.6 }}
                            whileHover={{ scale: 1.01 }}
                            className="rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md"
                        >
                            {staleNote(["campaigns"])}
                            <h3 className="text-xl font-bold text-gray-900 dark:text-foreground uppercase tracking-wide mb-4">Event Stream</h3>
                            {feedItems.length === 0 ? <EmptyState title="No campaigns yet" /> : <ActivityFeed items={feedItems} />}
                        </motion.div>
                        )}

                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.62 }}
                            className="lg:col-span-3"
                        >
                            <DialerInsights />
                        </motion.div>

                        {failedCard(["daily"]) ?? (
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.65 }}
                            whileHover={{ scale: 1.01 }}
                            className="rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md lg:col-span-3"
                        >
                            {staleNote(["daily"])}
                            <div className="flex items-center justify-between gap-3 mb-4">
                                <div className="min-w-0">
                                    <h3 className="text-xl font-bold text-gray-900 dark:text-foreground uppercase tracking-wide">Delivery Trend</h3>
                                    <p className="text-sm text-gray-600 dark:text-muted-foreground font-medium">Failed calls per day for the most recent five days. This is a trend, not your list of alerts.</p>
                                    <p data-testid="dashboard-timeline-timezone" className="text-xs font-bold text-muted-foreground">{timezoneLabel(chartZone)}</p>
                                </div>
                            </div>
                            {timelineItems.length === 0 ? (
                                <EmptyState title="No calls yet this month" />
                            ) : (
                                <AlertTimeline items={timelineItems} />
                            )}
                        </motion.div>
                        )}
                    </div>

                    {/* Recent Campaigns */}
                    {failedCard(["campaigns"]) ?? (
                    <motion.div
                        initial={{ opacity: 0, y: 20 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{ delay: 0.5 }}
                        whileHover={{ scale: 1.01 }}
                        className="rounded-2xl border border-border bg-background/70 backdrop-blur-sm p-6 shadow-sm transition-[background-color,box-shadow] duration-150 ease-out dark:hover:bg-background dark:hover:shadow-md"
                    >
                        {staleNote(["campaigns"])}
                        <div className="flex items-center justify-between mb-4">
                            <h3 className="text-xl font-bold text-gray-900 dark:text-foreground uppercase tracking-wide">Recent Outbound Campaigns</h3>
                            <Link
                                href="/campaigns"
                                className="text-sm font-semibold text-gray-700 dark:text-muted-foreground transition-colors duration-300 ease-in-out dark:hover:text-foreground"
                            >
                                View all
                            </Link>
                        </div>
                        {(campaigns ?? []).length === 0 ? (
                            <EmptyState title="No campaigns yet" actionLabel="Create your first campaign" actionHref="/campaigns/new" />
                        ) : (
                            <div className="space-y-3">
                                {(campaigns ?? []).slice(0, 5).map((campaign, index) => (
                                    <motion.div
                                        key={campaign.id}
                                        initial={{ opacity: 0, x: -20 }}
                                        animate={{ opacity: 1, x: 0 }}
                                        transition={{ delay: 0.6 + index * 0.1 }}
                                    >
                                        <Link
                                            href={`/campaigns/${campaign.id}`}
                                            className="flex items-center justify-between rounded-xl border border-border bg-background/70 px-4 py-4 shadow-sm transition-[transform,background-color,box-shadow] duration-150 ease-out hover:scale-[1.02] hover:bg-gray-50/80 hover:shadow-md active:scale-[0.99] dark:hover:scale-[1.02] dark:active:scale-[0.99] dark:hover:bg-gray-800 dark:hover:shadow-md"
                                        >
                                            <div>
                                                <h4 className="font-bold text-gray-900 dark:text-foreground">{campaign.name}</h4>
                                                <p className="text-sm font-medium text-gray-600 dark:text-muted-foreground">
                                                    {campaign.total_leads} leads | {campaign.calls_completed} completed
                                                </p>
                                            </div>
                                            <div className="flex items-center gap-4">
                                                <span
                                                    className={`px-2 py-1 text-xs font-bold rounded-full ${campaign.status === "running"
                                                        ? "bg-emerald-100 text-emerald-800 border border-emerald-300 dark:bg-emerald-500/20 dark:text-emerald-200 dark:border-emerald-500/30"
                                                        : campaign.status === "paused"
                                                            ? "bg-yellow-100 text-yellow-800 border border-yellow-300 dark:bg-yellow-500/20 dark:text-yellow-200 dark:border-yellow-500/30"
                                                            : campaign.status === "completed"
                                                                ? "bg-gray-100 text-gray-800 border border-gray-300 dark:bg-gray-500/20 dark:text-gray-200 dark:border-gray-500/30"
                                                                : "bg-gray-100 text-gray-800 dark:bg-gray-500/20 dark:text-gray-200"
                                                        }`}
                                                >
                                                    {campaignStatusLabel(campaign.status)}
                                                </span>
                                                <ArrowUpRight className="w-4 h-4 text-gray-700 dark:text-muted-foreground" />
                                            </div>
                                        </Link>
                                    </motion.div>
                                ))}
                            </div>
                        )}
                    </motion.div>
                    )}
                </div>
            )}
        </DashboardLayout>
    );
}
