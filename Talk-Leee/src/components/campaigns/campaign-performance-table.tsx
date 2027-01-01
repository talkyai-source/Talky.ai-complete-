"use client";

import Link from "next/link";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Modal } from "@/components/ui/modal";
import { EmptyState, ErrorState, LoadingState } from "@/components/states/page-states";
import { Select } from "@/components/ui/select";
import type { Campaign } from "@/lib/dashboard-api";
import {
    applyCampaignFilters,
    applyCampaignSort,
    CampaignFilters,
    CampaignSortKey,
    CampaignSortSpec,
    SortDir,
    campaignProgressPct,
    campaignSuccessRatePct,
    formatPct,
    paginate,
    progressColorClass,
    RowsPerPage,
    statusBadgeClass,
} from "@/lib/campaign-performance";
import { cn } from "@/lib/utils";
import { ChevronDown, ChevronRight, Download, Loader2, Pause, Play, Trash2 } from "lucide-react";
import { useRouter } from "next/navigation";
import { createPortal } from "react-dom";
import { CampaignReadinessNotice, CampaignStartControl, useCampaignReadiness } from "@/components/campaigns/campaign-readiness";
import type { CampaignActions } from "@/lib/permissions";
import { CampaignDuplicateStatus, useCampaignDuplicate } from "@/components/campaigns/campaign-duplicate";
import type { CampaignDuplicateResult } from "@/lib/campaign-duplicate";
import { CampaignControlNoticeBox } from "@/components/campaigns/campaign-control-notice";
import { CampaignHoldNote } from "@/components/campaigns/campaign-hold-note";
import { CampaignEndCallsDialog, useEndCallsQuestion } from "@/components/campaigns/campaign-end-calls-dialog";
import { campaignStartLabel, canStartCampaign, useCampaignsInFlight, type CampaignControlNotice } from "@/lib/campaign-control";
import { campaignDisplayStatus, campaignStatusFilterOptions, campaignStatusLabel, migrateStatusFilterLabels } from "@/lib/campaign-status";

type ColumnDef = { key: CampaignSortKey; label: string; numeric?: boolean };

// No server job executes the browser-only report schedule (QA F1-13).
const REPORT_SCHEDULING_AVAILABLE = false;

const COLUMNS: ColumnDef[] = [
    { key: "name", label: "Campaign" },
    { key: "status", label: "Status" },
    { key: "progress", label: "Completion", numeric: true },
    { key: "successRate", label: "Success Rate", numeric: true },
    { key: "leads", label: "Leads", numeric: true },
    { key: "completed", label: "Completed", numeric: true },
    { key: "failed", label: "Failed", numeric: true },
];

// One grid at every size: the full 8-column layout; everything but the name
// track is fixed-width. Below 1280px the table scrolls sideways inside the
// card anyway, so the name track is floored at 15rem to keep a long name
// readable. From 1280px up the table must fit the card: the name track takes
// the room left after the other columns (floor 9.5rem).
const TABLE_GRID_COLS =
    "grid-cols-[36px_minmax(15rem,1.6fr)_110px_170px_120px_90px_90px_90px] xl:grid-cols-[36px_minmax(9.5rem,1.6fr)_110px_170px_120px_90px_90px_90px]";
// Floor for the grid so narrow viewports scroll it inside the card instead
// of clipping columns (same pattern as DESKTOP_CALL_MIN_WIDTH on the calls
// page). Column tracks (36px = 2.25rem) + name floor (15rem) + 110px
// (6.875rem) + 170px (10.625rem) + 120px (7.5rem) + 3 × 90px (16.875rem)
// = 59.125rem, + 7 gap-2 gutters (3.5rem) + the row's px-3 inset (1.5rem)
// = 64.125rem (1026px) exactly below 1280px, where the grid scrolls
// horizontally inside the card. From 1280px up the name floor is 9.5rem, so
// the floor is 58.625rem (938px): at 1280px with the sidebar expanded the
// card's inner scroll area is 945px, so the full grid renders with zero
// internal scroll from there up. Applied to
// the sticky header row and to each row's bordered wrapper so the border and
// grid span the full scroll width.
const TABLE_MIN_WIDTH = "min-w-[64.125rem] xl:min-w-[58.625rem]";

type ExportPreset = "All Time" | "Last 7 Days" | "Last 30 Days" | "This Month" | "Custom";
type ExportColumnKey =
    | "id"
    | "name"
    | "status"
    | "total_leads"
    | "calls_completed"
    | "calls_failed"
    | "progress_pct"
    | "success_rate_pct"
    | "created_at";

const EXPORT_PRESETS: ExportPreset[] = ["All Time", "Last 7 Days", "Last 30 Days", "This Month", "Custom"];

/** 3.4 E4: shown when a download or the print view could not be started. */
export const EXPORT_FAILED_TEXT = "The export failed. Try again.";

function isExportPreset(value: unknown): value is ExportPreset {
    return typeof value === "string" && (EXPORT_PRESETS as string[]).includes(value);
}

type ExportPrefs = {
    preset?: ExportPreset;
    from?: string;
    to?: string;
    cols?: ExportColumnKey[];
};

const EXPORT_COLUMNS: Array<{ key: ExportColumnKey; label: string }> = [
    { key: "id", label: "ID" },
    { key: "name", label: "Campaign" },
    { key: "status", label: "Status" },
    { key: "total_leads", label: "Leads" },
    { key: "calls_completed", label: "Completed" },
    { key: "calls_failed", label: "Failed" },
    { key: "progress_pct", label: "Completion %" },
    { key: "success_rate_pct", label: "Success Rate %" },
    { key: "created_at", label: "Created At" },
];

function computeExportRange(preset: ExportPreset, fromISO: string, toISO: string) {
    const now = new Date();
    const startOfToday = new Date(now);
    startOfToday.setHours(0, 0, 0, 0);

    if (preset === "All Time") return { from: null as number | null, to: null as number | null, label: "All time" };
    if (preset === "Last 7 Days") {
        const from = new Date(startOfToday);
        from.setDate(from.getDate() - 7);
        return { from: from.getTime(), to: now.getTime(), label: "Last 7 days" };
    }
    if (preset === "Last 30 Days") {
        const from = new Date(startOfToday);
        from.setDate(from.getDate() - 30);
        return { from: from.getTime(), to: now.getTime(), label: "Last 30 days" };
    }
    if (preset === "This Month") {
        const from = new Date(now.getFullYear(), now.getMonth(), 1);
        return { from: from.getTime(), to: now.getTime(), label: "This month" };
    }
    const from = fromISO ? new Date(`${fromISO}T00:00:00`).getTime() : NaN;
    const to = toISO ? new Date(`${toISO}T23:59:59`).getTime() : NaN;
    const safeFrom = Number.isFinite(from) ? from : null;
    const safeTo = Number.isFinite(to) ? to : null;
    const label =
        safeFrom && safeTo
            ? `${fromISO} → ${toISO}`
            : safeFrom
                ? `Since ${fromISO}`
                : safeTo
                    ? `Until ${toISO}`
                    : "Custom";
    return { from: safeFrom, to: safeTo, label };
}

function applyDateRangeByCreatedAt(items: Campaign[], range: { from: number | null; to: number | null }) {
    if (!range.from && !range.to) return items;
    const from = range.from ?? Number.NEGATIVE_INFINITY;
    const to = range.to ?? Number.POSITIVE_INFINITY;
    return items.filter((c) => {
        const t = new Date(c.created_at).getTime();
        if (!Number.isFinite(t)) return false;
        return t >= from && t <= to;
    });
}

export function campaignsToCsvWithColumns(campaigns: Campaign[], columns: ExportColumnKey[]) {
    const headers = columns.join(",");
    const lines = [headers];
    for (const c of campaigns) {
        const row = columns.map((col) => {
            if (col === "id") return c.id;
            if (col === "name") return c.name;
            if (col === "status") return campaignStatusLabel(c.status);
            if (col === "total_leads") return String(c.total_leads ?? 0);
            if (col === "calls_completed") return String(c.calls_completed ?? 0);
            if (col === "calls_failed") return String(c.calls_failed ?? 0);
            if (col === "progress_pct") return campaignProgressPct(c).toFixed(1);
            if (col === "success_rate_pct") return campaignSuccessRatePct(c).toFixed(1);
            if (col === "created_at") return c.created_at;
            return "";
        });
        lines.push(row.map((value) => csvEscape(csvFormulaGuard(value))).join(","));
    }
    return lines.join("\n");
}

/**
 * 3.4 E3: a value beginning with =, +, - or @ gets a leading ' so a
 * spreadsheet shows it as text instead of running it as a formula.
 */
export function csvFormulaGuard(value: string) {
    const v = String(value ?? "");
    return /^[=+\-@]/.test(v) ? `'${v}` : v;
}

function campaignsToJsonWithColumns(campaigns: Campaign[], columns: ExportColumnKey[], meta: { rangeLabel: string }) {
    const items = campaigns.map((c) => {
        const out: Partial<Record<ExportColumnKey, string | number>> = {};
        for (const col of columns) {
            if (col === "id") out[col] = c.id;
            else if (col === "name") out[col] = c.name;
            else if (col === "status") out[col] = campaignStatusLabel(c.status);
            else if (col === "total_leads") out[col] = Number(c.total_leads ?? 0);
            else if (col === "calls_completed") out[col] = Number(c.calls_completed ?? 0);
            else if (col === "calls_failed") out[col] = Number(c.calls_failed ?? 0);
            else if (col === "progress_pct") out[col] = Number(campaignProgressPct(c).toFixed(1));
            else if (col === "success_rate_pct") out[col] = Number(campaignSuccessRatePct(c).toFixed(1));
            else if (col === "created_at") out[col] = c.created_at;
        }
        return out;
    });
    return JSON.stringify({ generatedAt: new Date().toISOString(), range: meta.rangeLabel, items }, null, 2);
}

function toggleSort(prev: CampaignSortSpec[], key: CampaignSortKey, multi: boolean): CampaignSortSpec[] {
    const idx = prev.findIndex((s) => s.key === key);
    const next: CampaignSortSpec[] = multi ? [...prev] : [];
    if (idx === -1) {
        next.push({ key, dir: "asc" });
        return next;
    }
    const current = prev[idx];
    const dir: SortDir = current.dir === "asc" ? "desc" : "asc";
    if (!multi) return [{ key, dir }];
    next[idx] = { ...current, dir };
    return next;
}

function sortIndicator(spec: CampaignSortSpec[] | undefined, key: CampaignSortKey) {
    const s = (spec || []).find((x) => x.key === key);
    if (!s) return "↕";
    return s.dir === "asc" ? "↑" : "↓";
}

/** 3.4 E4: true when the browser accepted the download, false when any step threw. */
function downloadBlob(blob: Blob, filename: string): boolean {
    try {
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        return true;
    } catch {
        return false;
    }
}

/**
 * 3.4 E1: opens the print view in a new window and asks for the browser's
 * print dialog. Returns false when the window could not be opened (pop-ups
 * blocked) or writing to it threw, so the caller can show the failure state.
 * The window is opened without "noopener": with it Chromium returns null and
 * the rows can never be written.
 */
export function printCampaignsWithColumns(campaigns: Campaign[], columns: ExportColumnKey[], rangeLabel: string): boolean {
    let w: Window | null = null;
    try {
        w = window.open("", "_blank");
    } catch {
        w = null;
    }
    if (!w) return false;
    // QA F1-18: cut the opener link before writing anything.
    w.opener = null;
    const headCells = columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("");
    const rows = campaigns
        .map((c) => {
            const cells = columns
                .map((col) => {
                    if (col === "id") return `<td>${escapeHtml(c.id)}</td>`;
                    if (col === "name") return `<td>${escapeHtml(c.name)}</td>`;
                    if (col === "status") return `<td>${escapeHtml(campaignStatusLabel(c.status))}</td>`;
                    if (col === "total_leads") return `<td style="text-align:right">${Number(c.total_leads || 0).toLocaleString()}</td>`;
                    if (col === "calls_completed") return `<td style="text-align:right">${Number(c.calls_completed || 0).toLocaleString()}</td>`;
                    if (col === "calls_failed") return `<td style="text-align:right">${Number(c.calls_failed || 0).toLocaleString()}</td>`;
                    if (col === "progress_pct") return `<td style="text-align:right">${campaignProgressPct(c).toFixed(1)}%</td>`;
                    if (col === "success_rate_pct") return `<td style="text-align:right">${campaignSuccessRatePct(c).toFixed(1)}%</td>`;
                    if (col === "created_at") return `<td>${escapeHtml(new Date(c.created_at).toLocaleString())}</td>`;
                    return `<td></td>`;
                })
                .join("");
            return `<tr>${cells}</tr>`;
        })
        .join("");
    try {
        w.document.write(`<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>Campaign Export</title>
  <style>
    body{font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial;margin:20px;}
    h1{font-size:16px;margin:0 0 12px;}
    table{width:100%;border-collapse:collapse;}
    th,td{border:1px solid #ddd;padding:8px;font-size:12px;}
    th{text-align:left;background:#f5f5f5;}
  </style>
</head>
<body>
  <h1>Campaign Export (${escapeHtml(rangeLabel)})</h1>
  <table>
    <thead>
      <tr>${headCells}</tr>
    </thead>
    <tbody>${rows}</tbody>
  </table>
</body>
</html>`);
        w.document.close();
        w.focus();
        w.print();
        return true;
    } catch {
        return false;
    }
}

function escapeHtml(value: string) {
    return String(value ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
}

function csvEscape(value: string) {
    const v = String(value ?? "");
    const needs = v.includes(",") || v.includes('"') || v.includes("\n") || v.includes("\r");
    if (!needs) return v;
    return `"${v.replaceAll('"', '""')}"`;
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

export function CampaignPerformanceTable({
    campaigns,
    loading,
    error,
    errorRequestId,
    onRetry,
    onPause,
    onStop,
    onPauseSelected,
    onResume,
    onDelete,
    onDuplicate,
    allowed = { create: true, update: true, delete: true },
    notice,
    onNoticeDismiss,
    exportOpen: exportOpenProp,
    onExportOpenChange,
}: {
    campaigns: Campaign[];
    loading: boolean;
    error: string;
    /** Reads the list again after a failed read. */
    onRetry?: () => void | Promise<void>;
    errorRequestId?: string;
    /** Pauses one campaign (details modal). */
    onPause: (id: string) => Promise<void>;
    /** Stops one campaign (details modal). */
    onStop: (id: string) => Promise<void>;
    /** "Pause Selected": only the running campaigns among these are paused. */
    onPauseSelected: (campaigns: Campaign[]) => Promise<void>;
    /** Opens the shared Start / Resume dialog. `detailsId` = asked from that campaign's details modal. */
    onResume: (ids: string[], detailsId?: string) => void;
    /** Result of the last Start / Pause / Stop asked from a campaign's details modal. */
    notice?: { campaignId: string; notice: CampaignControlNotice } | null;
    /** The details modal closed: its result message goes with it. */
    onNoticeDismiss?: () => void;
    onDelete: (id: string) => Promise<void>;
    /** Runs after Duplicate created a real backend copy (the list refetches here). */
    onDuplicate: (result: CampaignDuplicateResult) => Promise<void>;
    /** 3.4 E4: the Export window's open state, when the page owns it (the command bar opens it too). */
    exportOpen?: boolean;
    onExportOpenChange?: (next: boolean) => void;
    /** What the signed-in role may do (QA F1-21); everything by default. */
    allowed?: CampaignActions;
}) {
    const router = useRouter();
    const [sort, setSort] = useState<CampaignSortSpec[]>([]);
    const [filters, setFilters] = useState<CampaignFilters>({ statuses: [], successMin: 0, successMax: 100, query: "" });
    const [rowsPerPage, setRowsPerPage] = useState<RowsPerPage>(25);
    const [page, setPage] = useState(1);
    const [statusOpen, setStatusOpen] = useState(false);
    // The status option that holds the Tab stop while the filter is open.
    const [statusActive, setStatusActive] = useState(0);
    const [statusPanelStyle, setStatusPanelStyle] = useState<CSSProperties | null>(null);
    const [suggestOpen, setSuggestOpen] = useState(false);
    const [suggestPlacement, setSuggestPlacement] = useState<{ openUp: boolean; maxHeight: number } | null>(null);
    const [selected, setSelected] = useState<Set<string>>(new Set());
    const [expanded, setExpanded] = useState<Set<string>>(new Set());
    const [detailsId, setDetailsId] = useState<string | null>(null);
    const duplicate = useCampaignDuplicate(detailsId, onDuplicate);
    // Start / stop / pause requests running from any entry point (shared store).
    const inFlight = useCampaignsInFlight();
    const [bulkPausing, setBulkPausing] = useState(false);
    const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
    // Why the last delete was refused, shown in the delete dialog.
    const [deleteError, setDeleteError] = useState("");
    const [deleting, setDeleting] = useState(false);
    const [exportOpenLocal, setExportOpenLocal] = useState(false);
    const exportOpen = exportOpenProp ?? exportOpenLocal;
    const setExportOpen = onExportOpenChange ?? setExportOpenLocal;
    // 3.4 E4: what the last export did, shown next to the export buttons.
    const [exportStatus, setExportStatus] = useState<string>("");
    const [exportPreset, setExportPreset] = useState<ExportPreset>("All Time");
    const [exportFrom, setExportFrom] = useState<string>("");
    const [exportTo, setExportTo] = useState<string>("");
    const [exportCols, setExportCols] = useState<Set<ExportColumnKey>>(
        new Set(["name", "status", "total_leads", "calls_completed", "calls_failed", "progress_pct", "success_rate_pct", "created_at"])
    );

    const statusButtonRef = useRef<HTMLButtonElement | null>(null);
    const statusPanelRef = useRef<HTMLDivElement | null>(null);
    const suggestRef = useRef<HTMLDivElement | null>(null);
    const tableScrollRef = useRef<HTMLDivElement | null>(null);
    const headerRef = useRef<HTMLDivElement | null>(null);

    useLayoutEffect(() => {
        if (!statusOpen) {
            // Resets the portal's measured position so a later open recomputes
            // fresh from getBoundingClientRect rather than flashing the old spot.
            // eslint-disable-next-line react-hooks/set-state-in-effect -- clearing stale DOM-measured position on close, not derivable during render
            setStatusPanelStyle(null);
            return;
        }

        const margin = 8;

        const update = () => {
            const btn = statusButtonRef.current;
            if (!btn) return;

            const rect = btn.getBoundingClientRect();
            const width = rect.width;

            let left = rect.left;
            left = Math.max(margin, Math.min(left, window.innerWidth - width - margin));

            let top = rect.bottom + margin;
            let maxHeight: number | undefined;

            const panel = statusPanelRef.current;
            if (panel) {
                const h = panel.offsetHeight;
                const spaceBelow = window.innerHeight - rect.bottom - margin * 2;
                const spaceAbove = rect.top - margin * 2;
                if (h > spaceBelow) {
                    // Flip above the trigger instead of sliding down over it;
                    // whichever side is used, cap the height so the panel
                    // never leaves the screen or covers its own button.
                    if (spaceAbove > spaceBelow) {
                        const capped = Math.min(h, Math.max(margin, spaceAbove));
                        top = rect.top - margin - capped;
                        if (capped < h) maxHeight = capped;
                    } else {
                        maxHeight = Math.max(margin, spaceBelow);
                    }
                }
            }

            setStatusPanelStyle({ left, top, width, maxHeight });
        };

        update();
        window.addEventListener("resize", update);
        window.addEventListener("scroll", update, true);
        return () => {
            window.removeEventListener("resize", update);
            window.removeEventListener("scroll", update, true);
        };
    }, [statusOpen]);

    useEffect(() => {
        const savedSort = fromLocalStorage<CampaignSortSpec[]>("campaigns.performance.sort", []);
        const savedFilters = fromLocalStorage<CampaignFilters>("campaigns.performance.filters", {
            statuses: [],
            successMin: 0,
            successMax: 100,
            query: "",
        });
        const savedRows = fromLocalStorage<RowsPerPage>("campaigns.performance.rowsPerPage", 25 as RowsPerPage);
        const savedPage = fromLocalStorage<number>("campaigns.performance.page", 1);
        const savedExport = fromLocalStorage<ExportPrefs | null>("campaigns.performance.exportPrefs", null);

        const raf = window.requestAnimationFrame(() => {
            setSort(Array.isArray(savedSort) ? savedSort : []);
            setFilters({ ...savedFilters, statuses: migrateStatusFilterLabels(savedFilters?.statuses) });
            setRowsPerPage(savedRows);
            setPage(savedPage);
            if (savedExport) {
                if (isExportPreset(savedExport.preset)) setExportPreset(savedExport.preset);
                if (typeof savedExport.from === "string") setExportFrom(savedExport.from);
                if (typeof savedExport.to === "string") setExportTo(savedExport.to);
                if (Array.isArray(savedExport.cols)) {
                    const allowed = new Set(EXPORT_COLUMNS.map((c) => c.key));
                    const nextCols = savedExport.cols.filter((c): c is ExportColumnKey => allowed.has(c));
                    setExportCols(new Set(nextCols));
                }
            }
        });

        return () => window.cancelAnimationFrame(raf);
    }, []);

    useEffect(() => toLocalStorage("campaigns.performance.sort", sort), [sort]);
    useEffect(() => toLocalStorage("campaigns.performance.filters", filters), [filters]);
    useEffect(() => toLocalStorage("campaigns.performance.rowsPerPage", rowsPerPage), [rowsPerPage]);
    useEffect(() => toLocalStorage("campaigns.performance.page", page), [page]);
    useEffect(() => {
        toLocalStorage("campaigns.performance.exportPrefs", {
            preset: exportPreset,
            from: exportFrom,
            to: exportTo,
            cols: Array.from(exportCols),
        });
    }, [exportCols, exportFrom, exportPreset, exportTo]);

    // Opening the status filter moves focus to its first option (its onFocus
    // makes that option the Tab stop).
    useEffect(() => {
        if (!statusOpen) return;
        statusPanelRef.current?.querySelector<HTMLElement>('[role="option"]')?.focus({ preventScroll: true });
    }, [statusOpen]);

    const closeStatusFilter = () => {
        setStatusOpen(false);
        statusButtonRef.current?.focus();
    };

    const onStatusPanelKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
        if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            closeStatusFilter();
            return;
        }
        if (e.key === "Tab") {
            // Tab past either end leaves the filter: it closes and the browser
            // moves on from the button, in the page's own order.
            const stops = Array.from(e.currentTarget.querySelectorAll<HTMLElement>('[role="option"][tabindex="0"], button'));
            const edge = e.shiftKey ? stops[0] : stops[stops.length - 1];
            if (document.activeElement === edge) closeStatusFilter();
            return;
        }
        const options = Array.from(e.currentTarget.querySelectorAll<HTMLElement>('[role="option"]'));
        const at = options.indexOf(document.activeElement as HTMLElement);
        if (at < 0) return;
        let next = -1;
        if (e.key === "ArrowDown") next = Math.min(options.length - 1, at + 1);
        else if (e.key === "ArrowUp") next = Math.max(0, at - 1);
        else if (e.key === "Home") next = 0;
        else if (e.key === "End") next = options.length - 1;
        else if (e.key === " ") {
            e.preventDefault();
            options[at]?.querySelector<HTMLInputElement>('input[type="checkbox"]')?.click();
            return;
        }
        if (next < 0) return;
        e.preventDefault();
        setStatusActive(next);
        options[next]?.focus();
    };

    useEffect(() => {
        const onClick = (e: MouseEvent) => {
            const t = e.target as Node | null;
            if (!t) return;
            if (statusOpen) {
                const btn = statusButtonRef.current;
                const panel = statusPanelRef.current;
                if (btn && btn.contains(t)) return;
                if (panel && panel.contains(t)) return;
                setStatusOpen(false);
            }
            if (suggestOpen) {
                const box = suggestRef.current;
                if (box && box.contains(t)) return;
                setSuggestOpen(false);
            }
        };
        window.addEventListener("click", onClick);
        return () => window.removeEventListener("click", onClick);
    }, [statusOpen, suggestOpen]);

    useEffect(() => {
        const raf = window.requestAnimationFrame(() => {
            setPage(1);
            setSelected(new Set());
            setExpanded(new Set());
            if (tableScrollRef.current) tableScrollRef.current.scrollTop = 0;
        });
        return () => window.cancelAnimationFrame(raf);
    }, [filters, rowsPerPage, sort]);

    const nameSuggestions = useMemo(() => {
        const q = (filters.query || "").trim().toLowerCase();
        if (q.length < 2) return [];
        const names = campaigns
            .map((c) => c.name || "")
            .filter((n) => n.toLowerCase().includes(q))
            .sort((a, b) => a.localeCompare(b, undefined, { sensitivity: "base" }));
        return Array.from(new Set(names)).slice(0, 6);
    }, [campaigns, filters.query]);

    const filtered = useMemo(() => applyCampaignFilters(campaigns, filters), [campaigns, filters]);
    const sorted = useMemo(() => applyCampaignSort(filtered, sort), [filtered, sort]);
    const paged = useMemo(() => paginate(sorted, page, rowsPerPage), [page, rowsPerPage, sorted]);

    const exportCandidates = useMemo(() => {
        if (selected.size === 0) return paged.slice;
        return sorted.filter((c) => selected.has(c.id));
    }, [paged.slice, selected, sorted]);

    const exportRange = useMemo(() => computeExportRange(exportPreset, exportFrom, exportTo), [exportFrom, exportPreset, exportTo]);
    const exportItems = useMemo(() => applyDateRangeByCreatedAt(exportCandidates, exportRange), [exportCandidates, exportRange]);
    const exportColumnList = useMemo<ExportColumnKey[]>(() => {
        const cols = EXPORT_COLUMNS.map((c) => c.key).filter((k): k is ExportColumnKey => exportCols.has(k));
        const fallback: ExportColumnKey[] = ["name", "status", "created_at"];
        return cols.length > 0 ? cols : fallback;
    }, [exportCols]);

    const bulkCount = selected.size;

    const toggleSelected = (id: string, next: boolean) => {
        setSelected((prev) => {
            const copy = new Set(prev);
            if (next) copy.add(id);
            else copy.delete(id);
            return copy;
        });
    };

    const toggleAllVisible = (next: boolean) => {
        setSelected((prev) => {
            const copy = new Set(prev);
            for (const c of paged.slice) {
                if (next) copy.add(c.id);
                else copy.delete(c.id);
            }
            return copy;
        });
    };

    const allVisibleSelected = paged.slice.length > 0 && paged.slice.every((c) => selected.has(c.id));

    const toggleExpanded = (id: string) => {
        setExpanded((prev) => {
            const copy = new Set(prev);
            if (copy.has(id)) copy.delete(id);
            else copy.add(id);
            return copy;
        });
    };

    const detailsCampaign = useMemo(() => campaigns.find((c) => c.id === detailsId) || null, [campaigns, detailsId]);
    // Same rules as the campaign detail page: Pause / Stop while running;
    // Start / Resume for exactly draft, paused, stopped and completed.
    const detailsCanPause = (detailsCampaign?.status || "").toLowerCase() === "running";
    const detailsCanResume = canStartCampaign(detailsCampaign?.status);
    const detailsStarting = detailsId !== null && inFlight.starting.has(detailsId);
    const detailsStopping = detailsId !== null && inFlight.stopping.has(detailsId);
    const detailsPausing = detailsId !== null && inFlight.pausing.has(detailsId);
    const detailsBusy = detailsStarting || detailsStopping || detailsPausing;
    // The quick view shows why Resume is switched off on its own line under the
    // buttons: inside the row it pushed Duplicate and Edit aside and left
    // Resume floating above it (live, 14 Nov 2026). Same query as the Resume
    // button's own, so it is read once.
    const detailsShowsReadiness = Boolean(detailsCampaign) && allowed.update && detailsCanResume;
    const detailsReadiness = useCampaignReadiness(detailsShowsReadiness && detailsCampaign ? [detailsCampaign.id] : [], detailsShowsReadiness);
    const statusOptions = useMemo(() => campaignStatusFilterOptions(campaigns.map((c) => c.status)), [campaigns]);
    // The in-row partial edit modal (name / description / voice_id /
    // max_concurrent_calls only) was removed: it could not satisfy the
    // backend's CampaignUpdateRequest, which requires persona_type,
    // agent_names, company_name and the persona-specific campaign_slots.
    // The "Edit Campaign" menu item now navigates to /campaigns/{id}/edit
    // which has the full form shape.

    const useVirtual = rowsPerPage === "All" && expanded.size === 0 && paged.slice.length > 50;
    const rowHeight = 56;
    const [scrollTop, setScrollTop] = useState(0);
    const [viewportH, setViewportH] = useState(520);
    const [headerH, setHeaderH] = useState(0);

    useEffect(() => {
        if (!useVirtual) return;
        const el = tableScrollRef.current;
        if (!el) return;
        const onScroll = () => setScrollTop(el.scrollTop);
        onScroll();
        el.addEventListener("scroll", onScroll, { passive: true });
        const ro = new ResizeObserver(() => {
            setViewportH(el.clientHeight);
            setHeaderH(headerRef.current?.offsetHeight ?? 0);
        });
        ro.observe(el);
        return () => {
            el.removeEventListener("scroll", onScroll);
            ro.disconnect();
        };
    }, [useVirtual]);

    const virtual = useMemo(() => {
        if (!useVirtual) return null;
        const total = paged.slice.length;
        const effectiveScrollTop = Math.max(0, scrollTop - headerH);
        const effectiveViewportH = Math.max(0, viewportH - headerH);
        const startIndex = Math.max(0, Math.floor(effectiveScrollTop / rowHeight) - 6);
        const endIndex = Math.min(total, startIndex + Math.ceil(effectiveViewportH / rowHeight) + 12);
        return { total, startIndex, endIndex, topPad: startIndex * rowHeight, bottomPad: (total - endIndex) * rowHeight };
    }, [headerH, paged.slice.length, rowHeight, scrollTop, useVirtual, viewportH]);

    const visibleRows = useMemo(() => {
        if (!useVirtual || !virtual) return paged.slice;
        return paged.slice.slice(virtual.startIndex, virtual.endIndex);
    }, [paged.slice, useVirtual, virtual]);

    const onHeaderClick = (key: CampaignSortKey, e: React.MouseEvent) => {
        const multi = e.shiftKey;
        setSort((prev) => toggleSort(prev, key, multi));
    };

    const onExport = (format: "csv" | "json" | "pdf") => {
        const items = exportItems;
        if (format === "csv") {
            const csv = campaignsToCsvWithColumns(items, exportColumnList);
            const ok = downloadBlob(new Blob([csv], { type: "text/csv;charset=utf-8" }), "campaigns-export.csv");
            setExportStatus(ok ? "Downloaded campaigns-export.csv." : EXPORT_FAILED_TEXT);
            return;
        }
        if (format === "json") {
            const json = campaignsToJsonWithColumns(items, exportColumnList, { rangeLabel: exportRange.label });
            const ok = downloadBlob(new Blob([json], { type: "application/json" }), "campaigns-export.json");
            setExportStatus(ok ? "Downloaded campaigns-export.json." : EXPORT_FAILED_TEXT);
            return;
        }
        const ok = printCampaignsWithColumns(items, exportColumnList, exportRange.label);
        setExportStatus(ok ? "Print view opened." : EXPORT_FAILED_TEXT);
    };

    // Pause and Stop end live calls at once: the person is asked first.
    const endCalls = useEndCallsQuestion();

    const bulkPause = async () => {
        if (bulkPausing) return;
        const chosen = campaigns.filter((campaign) => selected.has(campaign.id));
        const running = chosen.filter((campaign) => campaign.status === "running");
        if (running.length > 0 && !(await endCalls.ask("pause", running))) return;
        setBulkPausing(true);
        try {
            await onPauseSelected(chosen);
        } finally {
            setBulkPausing(false);
        }
        setSelected(new Set());
    };

    const resumableSelectedIds = campaigns.filter((campaign) => selected.has(campaign.id) && canStartCampaign(campaign.status)).map((campaign) => campaign.id);
    // One dialog and one first-speaker choice for every selected campaign; the
    // dialog checks each one and lists those it will not start, so every
    // selected campaign is handed over, whatever its status.
    const bulkResume = () => onResume(campaigns.filter((campaign) => selected.has(campaign.id)).map((campaign) => campaign.id));

    const deleteIds = confirmDeleteId === null ? [] : confirmDeleteId === "__bulk__" ? Array.from(selected) : [confirmDeleteId];
    const deleteTargets = campaigns.filter((campaign) => deleteIds.includes(campaign.id));
    const askDelete = (id: string) => {
        setDeleteError("");
        setConfirmDeleteId(id);
    };
    const runDelete = async () => {
        if (deleting) return;
        setDeleting(true);
        setDeleteError("");
        const refused: Array<{ id: string; text: string }> = [];
        for (const id of deleteIds) {
            try {
                await onDelete(id);
            } catch (err) {
                // A refused delete stays in the dialog, in the server's words.
                const reason = err instanceof Error ? err.message : "Could not delete the campaign.";
                const name = campaigns.find((campaign) => campaign.id === id)?.name;
                refused.push({ id, text: deleteIds.length > 1 && name ? `${name}: ${reason}` : reason });
            }
        }
        // Only what was refused stays selected, so a second try does not ask for the deleted ones again.
        if (confirmDeleteId === "__bulk__") setSelected(new Set(refused.map((entry) => entry.id)));
        setDeleteError(refused.map((entry) => entry.text).join("\n"));
        if (refused.length === 0) setConfirmDeleteId(null);
        setDeleting(false);
    };

    const TableHeader = (
        <div
            ref={headerRef}
            role="row"
            className={cn(
                "sticky top-0 z-20 grid gap-2 border-b border-border bg-background px-3 py-2 text-xs font-semibold text-muted-foreground",
                TABLE_GRID_COLS,
                TABLE_MIN_WIDTH
            )}
        >
            <div className="flex items-center justify-center">
                {/* Wrapping label: 24px tap target around the 16px box (WCAG 2.5.8);
                    -m-1 keeps the occupied space identical. */}
                <label className="-m-1 inline-flex cursor-pointer p-1">
                <input
                    aria-label="Select all visible campaigns"
                    type="checkbox"
                    checked={allVisibleSelected}
                    onChange={(e) => toggleAllVisible(e.target.checked)}
                    className="h-4 w-4 rounded border-input bg-background accent-primary"
                />
                </label>
            </div>
            <button
                type="button"
                onClick={(e) => onHeaderClick("name", e)}
                className="flex items-center gap-2 rounded-md px-2 py-1 text-left transition-colors duration-150 ease-out hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                aria-label="Sort by Campaign"
            >
                <span aria-hidden className="w-6 shrink-0" />
                <span className="truncate">Campaign</span>
                <span className="text-muted-foreground">{sortIndicator(sort, "name")}</span>
            </button>
            {COLUMNS.filter((c) => c.key !== "name").map((c) => (
                <button
                    key={c.key}
                    type="button"
                    onClick={(e) => onHeaderClick(c.key, e)}
                    className={cn(
                        "flex items-center gap-2 rounded-md px-2 py-1 text-left transition-colors duration-150 ease-out hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                        c.numeric ? "justify-end" : "justify-start"
                    )}
                    aria-label={`Sort by ${c.label}`}
                >
                    <span className="truncate">{c.label}</span>
                    <span className="text-muted-foreground">{sortIndicator(sort, c.key)}</span>
                </button>
            ))}
        </div>
    );

    // Suggestion list placement: open upward when the space under the filter
    // is too short, and never let the panel run past a screen edge.
    useLayoutEffect(() => {
        if (!suggestOpen || nameSuggestions.length === 0) {
            // eslint-disable-next-line react-hooks/set-state-in-effect -- clearing stale DOM-measured placement on close, not derivable during render
            setSuggestPlacement(null);
            return;
        }
        const update = () => {
            const el = suggestRef.current;
            if (!el) return;
            const rect = el.getBoundingClientRect();
            const margin = 8;
            const gap = 8; // the panel's mt-2 / mb-2
            const below = window.innerHeight - rect.bottom - gap - margin;
            const above = rect.top - gap - margin;
            const openUp = below < 108 && above > below;
            const maxHeight = Math.max(36, Math.min(256, openUp ? above : below));
            setSuggestPlacement({ openUp, maxHeight });
        };
        update();
        window.addEventListener("resize", update);
        window.addEventListener("scroll", update, true);
        return () => {
            window.removeEventListener("resize", update);
            window.removeEventListener("scroll", update, true);
        };
    }, [suggestOpen, nameSuggestions.length]);

    return (
        <div className="space-y-4">
            <div className="content-card relative">
                <div className="grid grid-cols-1 gap-4 md:grid-cols-[1fr_auto] md:items-start">
                    <div className="min-w-0">
                        <div className="text-sm font-semibold text-foreground">Filters</div>
                        <div className="mt-3 grid grid-cols-1 gap-4 md:grid-cols-3 md:items-start">
                            <div className="relative flex min-w-0 flex-col" ref={suggestRef}>
                                <label htmlFor="campaign-name-filter" className="text-xs font-semibold text-muted-foreground">Campaign name</label>
                                <Input
                                    id="campaign-name-filter"
                                    value={filters.query}
                                    placeholder="Search campaigns…"
                                    onChange={(e) => {
                                        const next = e.target.value;
                                        setFilters((p) => ({ ...p, query: next }));
                                        setSuggestOpen(true);
                                    }}
                                    onFocus={() => {
                                        if (nameSuggestions.length > 0) setSuggestOpen(true);
                                    }}
                                    className="mt-1 border-0 bg-background/50 text-foreground placeholder:text-muted-foreground hover:bg-background focus-visible:ring-0 focus-visible:ring-offset-0"
                                />
                                {suggestOpen && nameSuggestions.length > 0 ? (
                                    <div
                                        role="listbox"
                                        className={cn(
                                            "absolute left-0 z-50 w-full overflow-auto rounded-xl border border-border bg-popover shadow-xl animate-in fade-in-0 zoom-in-95",
                                            suggestPlacement?.openUp ? "bottom-full mb-2 origin-bottom" : "top-full mt-2 origin-top"
                                        )}
                                        style={{ maxHeight: suggestPlacement?.maxHeight ?? 256 }}
                                    >
                                        {nameSuggestions.map((n) => (
                                            <button
                                                key={n}
                                                type="button"
                                                role="option"
                                                aria-selected={filters.query === n}
                                                className="flex w-full items-center justify-between px-3 py-2 text-left text-sm text-foreground transition-colors duration-150 ease-out hover:bg-accent hover:text-accent-foreground"
                                                onClick={() => {
                                                    setFilters((p) => ({ ...p, query: n }));
                                                    setSuggestOpen(false);
                                                }}
                                            >
                                                <span className="truncate">{n}</span>
                                            </button>
                                        ))}
                                    </div>
                                ) : null}
                            </div>

                            <div className="relative flex min-w-0 flex-col">
                                <label id="campaign-status-filter-label" className="text-xs font-semibold text-muted-foreground">Status</label>
                                <button
                                    ref={statusButtonRef}
                                    type="button"
                                    onClick={() =>
                                        setStatusOpen((v) => {
                                            const next = !v;
                                            if (!next) {
                                                setStatusPanelStyle(null);
                                                return next;
                                            }
                                            const btn = statusButtonRef.current;
                                            if (!btn) return next;
                                            const rect = btn.getBoundingClientRect();
                                            setStatusPanelStyle({ left: rect.left, top: rect.bottom + 8, width: rect.width });
                                            return next;
                                        })
                                    }
                                    className="mt-1 flex h-10 w-full items-center justify-between rounded-md border border-input bg-background/50 px-3 text-sm text-foreground hover:bg-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                                    aria-haspopup="listbox"
                                    aria-expanded={statusOpen}
                                >
                                    <span className="truncate">
                                        {filters.statuses.length === 0 ? "All statuses" : `${filters.statuses.length} selected`}
                                    </span>
                                    <ChevronDown className="h-4 w-4 text-muted-foreground" />
                                </button>
                                {statusOpen && typeof document !== "undefined"
                                    ? createPortal(
                                          <div className="fixed inset-0 z-50">
                                              <button
                                                  type="button"
                                                  className="absolute inset-0 bg-transparent"
                                                  aria-label="Close status filter"
                                                  onClick={() => setStatusOpen(false)}
                                              />
                                              <div
                                                  ref={statusPanelRef}
                                                  onKeyDown={onStatusPanelKeyDown}
                                                  className="absolute overflow-y-auto rounded-xl border border-border bg-popover p-2 shadow-xl animate-in fade-in-0 zoom-in-95"
                                                  style={statusPanelStyle ?? undefined}
                                              >
                                                  <div role="listbox" aria-multiselectable="true" aria-labelledby="campaign-status-filter-label" className="max-h-[108px] overflow-y-auto overscroll-contain pr-1 scrollbar-gutter-stable">
                                                      {statusOptions.map((s, statusIndex) => {
                                                          const checked = filters.statuses.includes(s);
                                                          return (
                                                              <label
                                                                  key={s}
                                                                  role="option"
                                                                  aria-selected={checked}
                                                                  tabIndex={statusIndex === statusActive ? 0 : -1}
                                                                  onFocus={() => setStatusActive(statusIndex)}
                                                                  className="flex cursor-pointer items-center justify-between rounded-lg px-2 py-2 text-sm text-foreground transition-colors duration-150 ease-out hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                                                              >
                                                                  <span className="flex items-center gap-2">
                                                                      <span
                                                                          className={cn(
                                                                              "inline-flex items-center rounded-full px-2 py-0.5 text-xs font-semibold",
                                                                              statusBadgeClass(s)
                                                                          )}
                                                                      >
                                                                          {s}
                                                                      </span>
                                                                  </span>
                                                                  <input
                                                                      type="checkbox"
                                                                      tabIndex={-1}
                                                                      checked={checked}
                                                                      onChange={(e) => {
                                                                          const next = e.target.checked;
                                                                          setFilters((p) => {
                                                                              const set = new Set(p.statuses);
                                                                              if (next) set.add(s);
                                                                              else set.delete(s);
                                                                              return { ...p, statuses: Array.from(set) };
                                                                          });
                                                                      }}
                                                                      className="h-4 w-4 rounded border-input bg-background accent-primary"
                                                                  />
                                                              </label>
                                                          );
                                                      })}
                                                  </div>
                                                  <div className="mt-2 flex items-center justify-between gap-2">
                                                      <Button
                                                          type="button"
                                                          variant="secondary"
                                                          size="sm"
                                                          onClick={() => setFilters((p) => ({ ...p, statuses: [] }))}
                                                      >
                                                          Clear
                                                      </Button>
                                                      <Button type="button" variant="outline" size="sm" onClick={closeStatusFilter}>
                                                          Done
                                                      </Button>
                                                  </div>
                                              </div>
                                          </div>,
                                          document.body
                                      )
                                    : null}
                            </div>

                            <div className="flex min-w-0 flex-col">
                                <label className="text-xs font-semibold text-muted-foreground">Success rate</label>
                                <div className="mt-1 flex h-10 items-center gap-2 rounded-md border-0 bg-background/50 px-2">
                                    <input
                                        aria-label="Minimum success rate"
                                        type="number"
                                        min={0}
                                        max={100}
                                        value={filters.successMin}
                                        onChange={(e) => {
                                            const v = Number(e.target.value);
                                            setFilters((p) => ({ ...p, successMin: Number.isFinite(v) ? Math.max(0, Math.min(100, v)) : 0 }));
                                        }}
                                        className="h-8 flex-1 min-w-0 rounded-md border-0 bg-background px-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-0"
                                    />
                                    <span className="text-sm text-muted-foreground">to</span>
                                    <input
                                        aria-label="Maximum success rate"
                                        type="number"
                                        min={0}
                                        max={100}
                                        value={filters.successMax}
                                        onChange={(e) => {
                                            const v = Number(e.target.value);
                                            setFilters((p) => ({ ...p, successMax: Number.isFinite(v) ? Math.max(0, Math.min(100, v)) : 100 }));
                                        }}
                                        className="h-8 flex-1 min-w-0 rounded-md border-0 bg-background px-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-0"
                                    />
                                </div>
                            </div>
                        </div>
                    </div>

                    <div className="flex items-center justify-end gap-2 md:flex-col md:items-end md:justify-between md:self-stretch">
                        <Button
                            type="button"
                            variant="outline"
                            onClick={() => setExportOpen(true)}
                            className="h-10 border-teal-500/60 bg-teal-700 text-white shadow-sm hover:bg-teal-800 hover:text-white"
                        >
                            Export
                        </Button>
                        {allowed.create ? (
                                <Button
                                asChild
                                variant="outline"
                                className="h-10 border-teal-500/60 bg-teal-700 text-white shadow-sm hover:bg-teal-800 hover:text-white"
                            >
                                <Link href="/campaigns/new" className="shrink-0">
                                    Create campaign
                                </Link>
                            </Button>
                        ) : null}
                    </div>
                </div>
            </div>

            {bulkCount > 0 && !allowed.update && !allowed.delete ? (
                // A role that may not change campaigns can still export them.
                <div className="content-card flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                    <div className="text-sm font-semibold text-foreground">
                        {bulkCount} selected
                    </div>
                    <Button type="button" variant="secondary" size="sm" className="self-start sm:self-auto" onClick={() => setExportOpen(true)}>
                        <Download className="h-4 w-4" />
                        Export Selected
                    </Button>
                </div>
            ) : bulkCount > 0 ? (
                <div className="content-card flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                    <div className="text-sm font-semibold text-foreground">
                        {bulkCount} selected
                    </div>
                    {/* Two layouts, split at the sm token (640px): phones below it, tablets
                        and desktop from it upward.
                        Phones: one left-aligned column at natural button widths - count,
                        Pause, Resume, readiness notice, then Export and Delete sharing a
                        wrapping row that drops Delete to its own line when the pair no
                        longer fits.
                        sm and up: a 3-column grid - Pause above Resume at the left, Export
                        above Delete at the right, each 160px wide (w-40) with icon and label
                        left-aligned, and the readiness notice centred in the flexible gap.
                        CampaignStartControl renders its button, notice and error inside one
                        div (the first div child here); `[&>div:first-of-type]:contents`
                        lifts those three into this container so the notice can sit in the
                        column/gap without changing that component. The Export/Delete row is
                        the second div child and becomes `contents` from sm as well. The
                        notice's own mt-1 is zeroed at every width so the phone column keeps
                        this container's 8px gap above it instead of 12px. */}
                    <div className="flex flex-col items-start gap-2 [&>div:first-of-type]:contents [&>div:first-of-type>div]:mt-0 [&>div:first-of-type>div]:[overflow-wrap:anywhere] sm:grid sm:min-w-0 sm:flex-1 sm:grid-cols-[max-content_minmax(0,1fr)_max-content] sm:items-center sm:gap-x-4 sm:[&>div:first-of-type>button]:col-start-1 sm:[&>div:first-of-type>button]:row-start-2 sm:[&>div:first-of-type>button]:w-40 sm:[&>div:first-of-type>button]:justify-start sm:[&>div:first-of-type>div]:col-start-2 sm:[&>div:first-of-type>div]:row-start-1 sm:[&>div:first-of-type>div]:row-span-2 sm:[&>div:first-of-type>div]:self-center sm:[&>div:first-of-type>div]:justify-self-center sm:[&>div:first-of-type>div]:text-center sm:[&>div:first-of-type>p]:col-start-2 sm:[&>div:first-of-type>p]:row-start-3 sm:[&>div:first-of-type>p]:justify-self-center">
                        <Button type="button" variant="outline" size="sm" className="sm:col-start-1 sm:row-start-1 sm:w-40 sm:justify-start" onClick={bulkPause} disabled={bulkPausing || !allowed.update}>
                            {bulkPausing ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : <Pause className="h-4 w-4" />}
                            {bulkPausing ? "Pausing…" : "Pause Selected"}
                        </Button>
                        <div>
                            <Button type="button" variant="outline" size="sm" onClick={bulkResume} disabled={resumableSelectedIds.length === 0 || !allowed.update}>
                                <Play className="h-4 w-4" aria-hidden />
                                Resume Selected
                            </Button>
                        </div>
                        <div className="flex flex-wrap items-center gap-2 sm:contents">
                            <Button type="button" variant="secondary" size="sm" className="sm:col-start-3 sm:row-start-1 sm:w-40 sm:justify-start" onClick={() => setExportOpen(true)}>
                                <Download className="h-4 w-4" />
                                Export Selected
                            </Button>
                            <Button type="button" variant="destructive" size="sm" className="sm:col-start-3 sm:row-start-2 sm:w-40 sm:justify-start" onClick={() => askDelete("__bulk__")} disabled={!allowed.delete}>
                                <Trash2 className="h-4 w-4" />
                                Delete Selected
                            </Button>
                        </div>
                    </div>
                </div>
            ) : null}

            <div className="content-card overflow-hidden">
                <div className="flex flex-col gap-3 border-b border-border px-3 py-3 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between">
                    <div className="text-sm text-muted-foreground text-center sm:text-left">
                        {error ? "Campaign data could not be refreshed" : <>{paged.start}-{paged.end} of {sorted.length}</>}
                    </div>
                    <div className="flex flex-wrap items-center justify-center gap-2 sm:justify-end">
                        <div className="text-xs font-semibold text-muted-foreground">Rows</div>
                        <Select
                            ariaLabel="Rows per page"
                            fitLongestOption
                            value={String(rowsPerPage)}
                            onChange={(v) => {
                                const next: RowsPerPage =
                                    v === "All" ? "All" : (Number(v) as RowsPerPage);
                                setRowsPerPage(next);
                            }}
                            selectClassName="h-9 px-2 pr-9"
                        >
                            <option value={10}>10</option>
                            <option value={25}>25</option>
                            <option value={50}>50</option>
                            <option value={100}>100</option>
                            <option value="All">All</option>
                        </Select>
                        <div className="flex flex-wrap items-center justify-center gap-1">
                            <Button type="button" variant="outline" size="sm" onClick={() => setPage(1)} disabled={paged.page <= 1}>
                                First
                            </Button>
                            <Button type="button" variant="outline" size="sm" onClick={() => setPage((p) => Math.max(1, p - 1))} disabled={paged.page <= 1}>
                                Prev
                            </Button>
                            <div className="px-2 text-xs font-semibold text-muted-foreground">
                                {paged.page}/{paged.pageCount}
                            </div>
                            <Button type="button" variant="outline" size="sm" onClick={() => setPage((p) => Math.min(paged.pageCount, p + 1))} disabled={paged.page >= paged.pageCount}>
                                Next
                            </Button>
                            <Button type="button" variant="outline" size="sm" onClick={() => setPage(paged.pageCount)} disabled={paged.page >= paged.pageCount}>
                                Last
                            </Button>
                        </div>
                    </div>
                </div>

                {error ? (
                    <div className="p-4">
                        <ErrorState message={error} requestId={errorRequestId} staleData={campaigns.length > 0} busy={loading} onRetry={onRetry} />
                    </div>
                ) : null}
                {loading ? (
                    <div className="p-4">
                        <LoadingState />
                    </div>
                ) : error && sorted.length === 0 ? null : campaigns.length === 0 ? (
                    <div className="p-4">
                        <EmptyState title="No campaigns yet" />
                    </div>
                ) : sorted.length === 0 ? (
                    <div className="p-4">
                        <EmptyState kind="search" title="No campaigns match your filters" message="Try adjusting status or success rate." />
                    </div>
                ) : (
                    <div
                        ref={tableScrollRef}
                        data-testid="campaigns-performance-table"
                        className={cn("scrollbar-gutter-stable relative max-h-[520px] overflow-y-auto overflow-x-auto overscroll-contain", useVirtual ? "pb-2" : "")}
                        role="rowgroup"
                    >
                        {TableHeader}
                        {useVirtual && virtual ? <div style={{ height: virtual.topPad }} /> : null}

                                {visibleRows.map((campaign) => {
                                    const st = campaignDisplayStatus(campaign.status, {
                                        starting: inFlight.starting.has(campaign.id),
                                        stopping: inFlight.stopping.has(campaign.id),
                                    });
                                    const progress = campaignProgressPct(campaign);
                                    const success = campaignSuccessRatePct(campaign);
                                    const isSelected = selected.has(campaign.id);
                                    const isExpanded = expanded.has(campaign.id);

                                    return (
                                        <div key={campaign.id} className={cn("border-b border-border", TABLE_MIN_WIDTH)}>
                                            <div role="row" className={cn("grid items-center gap-2 px-3 py-2 text-sm text-foreground", TABLE_GRID_COLS)}>
                                                <div className="flex items-center justify-center">
                                                    <label className="-m-1 inline-flex cursor-pointer p-1">
                                                        <input
                                                            aria-label={`Select ${campaign.name}`}
                                                            type="checkbox"
                                                            checked={isSelected}
                                                            onChange={(e) => toggleSelected(campaign.id, e.target.checked)}
                                                            className="h-4 w-4 rounded border-input bg-background accent-primary"
                                                        />
                                                    </label>
                                                </div>
                                                <div className="flex items-center gap-2 px-2">
                                                    <button
                                                        type="button"
                                                        aria-label={isExpanded ? "Collapse row details" : "Expand row details"}
                                                        className="rounded-md p-1 text-muted-foreground transition-colors duration-150 ease-out hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                                                        onClick={() => toggleExpanded(campaign.id)}
                                                    >
                                                        {isExpanded ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
                                                    </button>
                                                    <button
                                                        type="button"
                                                        className="min-w-0 flex-1 rounded-md text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                                                        title={campaign.name}
                                                        onClick={() => setDetailsId(campaign.id)}
                                                    >
                                                        <div className="min-w-0 truncate font-semibold hover:underline">{campaign.name}</div>
                                                        <div className="min-w-0 truncate text-xs text-muted-foreground">{campaign.description || "—"}</div>
                                                    </button>
                                                </div>
                                                <div className="px-2">
                                                    <span className={cn("inline-flex items-center rounded-full px-2 py-0.5 text-xs font-semibold", statusBadgeClass(st))}>
                                                        {st}
                                                    </span>
                                                    <CampaignHoldNote campaignId={campaign.id} status={campaign.status} />
                                                </div>
                                                <div className="px-2">
                                                    <div className="flex items-center justify-end gap-2">
                                                        <div className="h-2 w-20 overflow-hidden rounded-full bg-muted">
                                                            <div className={cn("h-full", progressColorClass(progress))} style={{ width: `${progress.toFixed(1)}%` }} />
                                                        </div>
                                                        <div className="w-12 text-right text-xs font-semibold tabular-nums text-foreground">
                                                            {formatPct(progress)}
                                                        </div>
                                                    </div>
                                                </div>
                                                <div className="px-2 text-right text-sm font-semibold tabular-nums text-foreground">{formatPct(success)}</div>
                                                <div className="px-2 text-right tabular-nums text-foreground">{Number(campaign.total_leads || 0).toLocaleString()}</div>
                                                <div className="px-2 text-right tabular-nums text-foreground">{Number(campaign.calls_completed || 0).toLocaleString()}</div>
                                                <div className="px-2 text-right tabular-nums text-foreground">{Number(campaign.calls_failed || 0).toLocaleString()}</div>
                                            </div>

                                            {isExpanded ? (
                                                <div className="grid grid-cols-1 gap-4 px-6 pb-5 pt-3 text-sm text-muted-foreground md:grid-cols-3">
                                                    <div className="rounded-xl border border-border bg-muted/30 p-4">
                                                        <div className="text-xs font-semibold text-muted-foreground">Performance breakdown</div>
                                                        <div className="mt-3 space-y-2">
                                                            <div className="flex items-center justify-between">
                                                                <div className="text-sm text-muted-foreground">Completion</div>
                                                                <div className="text-sm font-semibold tabular-nums text-foreground">{formatPct(progress)}</div>
                                                            </div>
                                                            <div className="flex items-center justify-between">
                                                                <div className="text-sm text-muted-foreground">Success rate</div>
                                                                <div className="text-sm font-semibold tabular-nums text-foreground">{formatPct(success)}</div>
                                                            </div>
                                                            <div className="flex items-center justify-between">
                                                                <div className="text-sm text-muted-foreground">Leads</div>
                                                                <div className="text-sm font-semibold tabular-nums text-foreground">{Number(campaign.total_leads || 0).toLocaleString()}</div>
                                                            </div>
                                                        </div>
                                                    </div>
                                                    <div className="rounded-xl border border-border bg-muted/30 p-4">
                                                        <div className="text-xs font-semibold text-muted-foreground">Recent activity</div>
                                                        <div className="mt-3 space-y-2">
                                                            <div className="flex items-center justify-between">
                                                                <div className="text-sm text-muted-foreground">Last update</div>
                                                                <div className="text-xs font-semibold text-muted-foreground">{new Date(campaign.created_at).toLocaleString()}</div>
                                                            </div>
                                                            <div className="flex items-center justify-between">
                                                                <div className="text-sm text-muted-foreground">Status change</div>
                                                                <div className="text-xs font-semibold text-muted-foreground">{st}</div>
                                                            </div>
                                                            <div className="flex items-center justify-between">
                                                                <div className="text-sm text-muted-foreground">Agent</div>
                                                                <div className="text-xs font-semibold text-muted-foreground">Talk-Lee AI</div>
                                                            </div>
                                                        </div>
                                                    </div>
                                                    <div className="rounded-xl border border-border bg-muted/30 p-4">
                                                        <div className="text-xs font-semibold text-muted-foreground">Assets & resources</div>
                                                        <div className="mt-3 space-y-2 text-sm text-muted-foreground">
                                                            <div className="flex items-center justify-between">
                                                                <div>Script</div>
                                                                <div className="text-xs font-semibold text-muted-foreground truncate max-w-[160px]">{campaign.voice_id}</div>
                                                            </div>
                                                            <div className="flex items-center justify-between">
                                                                <div>Prompt</div>
                                                                <div className="text-xs font-semibold text-muted-foreground truncate max-w-[160px]">{campaign.system_prompt?.slice(0, 16) || "—"}</div>
                                                            </div>
                                                            <div className="flex items-center justify-between">
                                                                <div>Concurrency</div>
                                                                <div className="text-xs font-semibold text-muted-foreground tabular-nums">{campaign.max_concurrent_calls || 0}</div>
                                                            </div>
                                                        </div>
                                                    </div>
                                                </div>
                                            ) : null}
                                        </div>
                                    );
                                })}

                                {useVirtual && virtual ? <div style={{ height: virtual.bottomPad }} /> : null}
                    </div>
                )}
            </div>

            <Modal
                open={exportOpen}
                onOpenChange={setExportOpen}
                title="Export & Reporting"
                description={selected.size > 0 ? "Exports selected campaigns." : "Exports the current page."}
                size="lg"
                showClose
            >
                <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                    <div className="rounded-xl border border-border bg-muted/30 p-4">
                        <div className="text-sm font-semibold text-foreground">Export format</div>
                        <div className="mt-3 flex flex-wrap gap-2">
                            <Button type="button" variant="secondary" onClick={() => onExport("pdf")}>
                                PDF
                            </Button>
                            <Button type="button" variant="secondary" onClick={() => onExport("csv")}>
                                Excel (.csv)
                            </Button>
                            <Button type="button" variant="secondary" onClick={() => onExport("csv")}>
                                CSV
                            </Button>
                            <Button type="button" variant="secondary" onClick={() => onExport("json")}>
                                JSON
                            </Button>
                            {exportStatus ? (
                                <div role="status" aria-live="polite" data-testid="campaign-export-status" className="flex min-w-0 items-center break-words text-xs font-semibold text-foreground">
                                    {exportStatus}
                                </div>
                            ) : null}
                        </div>
                        <div className="mt-3 text-xs font-semibold text-muted-foreground">
                            PDF opens a print view; save as PDF from your browser.
                        </div>
                    </div>
                    {REPORT_SCHEDULING_AVAILABLE && <div className="rounded-xl border border-border bg-muted/30 p-4">
                        <div className="text-sm font-semibold text-foreground">Scheduling</div>
                        <div className="mt-2 text-sm text-muted-foreground">Save recurring settings locally (prototype mode).</div>
                        <ReportScheduleEditor storageKey="campaigns.performance.reportSchedule" />
                    </div>}
                </div>
                <div className="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2">
                    <div className="rounded-xl border border-border bg-muted/30 p-4">
                        <div className="text-sm font-semibold text-foreground">Date range</div>
                        <div className="mt-3 grid grid-cols-1 gap-3">
                            <Select
                                ariaLabel="Export date range preset"
                                value={exportPreset}
                                onChange={(next) => setExportPreset(next as ExportPreset)}
                                selectClassName="border-border px-2 pr-9"
                            >
                                <option value="All Time">All Time</option>
                                <option value="Last 7 Days">Last 7 Days</option>
                                <option value="Last 30 Days">Last 30 Days</option>
                                <option value="This Month">This Month</option>
                                <option value="Custom">Custom</option>
                            </Select>
                            {exportPreset === "Custom" ? (
                                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                                    <div>
                                        <label className="text-xs font-semibold text-muted-foreground">From</label>
                                        <input
                                            type="date"
                                            value={exportFrom}
                                            onChange={(e) => setExportFrom(e.target.value)}
                                            className="mt-1 h-10 w-full rounded-md border border-border bg-background px-2 text-sm text-foreground"
                                        />
                                    </div>
                                    <div>
                                        <label className="text-xs font-semibold text-muted-foreground">To</label>
                                        <input
                                            type="date"
                                            value={exportTo}
                                            onChange={(e) => setExportTo(e.target.value)}
                                            className="mt-1 h-10 w-full rounded-md border border-border bg-background px-2 text-sm text-foreground"
                                        />
                                    </div>
                                </div>
                            ) : null}
                            <div className="text-xs font-semibold text-muted-foreground">Using campaign created date • {exportRange.label}</div>
                        </div>
                    </div>
                    <div className="rounded-xl border border-border bg-muted/30 p-4">
                        <div className="text-sm font-semibold text-foreground">Columns</div>
                        <div className="mt-3 grid grid-cols-1 gap-2 md:grid-cols-2">
                            {EXPORT_COLUMNS.map((c) => {
                                const checked = exportCols.has(c.key);
                                return (
                                    <label key={c.key} className="flex items-center justify-between gap-3 rounded-lg border border-border bg-background px-3 py-2">
                                        <div className="text-sm font-semibold text-foreground">{c.label}</div>
                                        <input
                                            type="checkbox"
                                            checked={checked}
                                            onChange={(e) => {
                                                const next = e.target.checked;
                                                setExportCols((prev) => {
                                                    const set = new Set(prev);
                                                    if (next) set.add(c.key);
                                                    else set.delete(c.key);
                                                    return set;
                                                });
                                            }}
                                            className="h-4 w-4 rounded border-border bg-background"
                                        />
                                    </label>
                                );
                            })}
                        </div>
                    </div>
                </div>
                <div className="mt-4 rounded-xl border border-border bg-muted/30 p-4">
                    <div className="text-sm font-semibold text-foreground">Included rows</div>
                    <div className="mt-2 text-sm text-muted-foreground">{exportItems.length} campaigns</div>
                </div>
            </Modal>

            <Modal
                open={detailsId !== null}
                onOpenChange={(next) => {
                    if (!next) onNoticeDismiss?.();
                    setDetailsId(next ? detailsId : null);
                }}
                title={detailsCampaign ? detailsCampaign.name : "Campaign Details"}
                description={detailsCampaign ? campaignDisplayStatus(detailsCampaign.status, { starting: detailsStarting, stopping: detailsStopping }) : undefined}
                size="lg"
                showClose
            >
                {detailsCampaign ? (
                    <div className="space-y-4">
                        <CampaignHoldNote campaignId={detailsCampaign.id} status={detailsCampaign.status} full />
                        <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
                            <div className="rounded-xl border border-border bg-muted/30 p-4">
                                <div className="text-xs font-semibold text-muted-foreground">Completion</div>
                                <div className="mt-2 text-2xl font-black tabular-nums text-foreground">{formatPct(campaignProgressPct(detailsCampaign))}</div>
                            </div>
                            <div className="rounded-xl border border-border bg-muted/30 p-4">
                                <div className="text-xs font-semibold text-muted-foreground">Success Rate</div>
                                <div className="mt-2 text-2xl font-black tabular-nums text-foreground">{formatPct(campaignSuccessRatePct(detailsCampaign))}</div>
                            </div>
                            <div className="rounded-xl border border-border bg-muted/30 p-4">
                                <div className="text-xs font-semibold text-muted-foreground">Leads</div>
                                <div className="mt-2 text-2xl font-black tabular-nums text-foreground">{Number(detailsCampaign.total_leads || 0).toLocaleString()}</div>
                            </div>
                        </div>
                        <div className="rounded-xl border border-border bg-muted/30 p-4">
                            <div className="text-sm font-semibold text-foreground">Description</div>
                            <div className="mt-2 text-sm text-muted-foreground">{detailsCampaign.description || "—"}</div>
                        </div>
                        <div className="flex flex-wrap items-center gap-2">
                            <Button asChild variant="secondary">
                                <Link href={`/campaigns/${detailsCampaign.id}`}>
                                    Open page
                                </Link>
                            </Button>
                            {!allowed.update ? null : detailsCanResume ? (
                                <CampaignStartControl
                                    campaignIds={[detailsCampaign.id]}
                                    onStart={async () => onResume([detailsCampaign.id], detailsCampaign.id)}
                                    label={campaignStartLabel(detailsCampaign.status)}
                                    disabled={detailsBusy}
                                    showNotice={false}
                                />
                            ) : detailsCanPause ? (
                                <>
                                    <Button type="button" variant="outline" disabled={detailsBusy} onClick={async () => { if (await endCalls.ask("pause", [detailsCampaign])) void onPause(detailsCampaign.id); }}>
                                        {detailsPausing ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
                                        {detailsPausing ? "Pausing…" : "Pause"}
                                    </Button>
                                    <Button type="button" variant="outline" disabled={detailsBusy} onClick={async () => { if (await endCalls.ask("stop", [detailsCampaign])) void onStop(detailsCampaign.id); }}>
                                        {detailsStopping ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
                                        {detailsStopping ? "Stopping…" : "Stop"}
                                    </Button>
                                </>
                            ) : null}
                            {allowed.create ? (
                                <Button
                                    type="button"
                                    variant="outline"
                                    disabled={duplicate.disabled}
                                    onClick={() => {
                                        void duplicate.run();
                                    }}
                                >
                                    Duplicate
                                </Button>
                            ) : null}
                            {allowed.update ? (
                                <Button
                                    type="button"
                                    variant="outline"
                                    onClick={() => {
                                        setDetailsId(null);
                                        router.push(`/campaigns/${detailsCampaign.id}/edit`);
                                    }}
                                >
                                    Edit
                                </Button>
                            ) : null}
                            <Button
                                type="button"
                                variant="outline"
                                onClick={() => router.push(`/analytics?campaign=${encodeURIComponent(detailsCampaign.id)}`)}
                            >
                                View Analytics
                            </Button>
                            {allowed.delete ? (
                                <Button
                                    type="button"
                                    variant="destructive"
                                    onClick={() => {
                                        setDetailsId(null);
                                        onNoticeDismiss?.();
                                        askDelete(detailsCampaign.id);
                                    }}
                                >
                                    Delete
                                </Button>
                            ) : null}
                        </div>
                        {detailsShowsReadiness ? <CampaignReadinessNotice readiness={detailsReadiness} wide /> : null}
                        <CampaignDuplicateStatus duplicate={duplicate} />
                        {notice && notice.campaignId === detailsCampaign.id ? <CampaignControlNoticeBox notice={notice.notice} /> : null}
                    </div>
                ) : null}
            </Modal>

            <CampaignEndCallsDialog dialog={endCalls} />
            <Modal
                open={confirmDeleteId !== null}
                onOpenChange={(next) => {
                    if (next || deleting) return;
                    setDeleteError("");
                    setConfirmDeleteId(null);
                }}
                title="Confirm delete"
                description={deleteIds.length > 1 ? `Delete ${deleteIds.length} selected campaigns?` : deleteTargets[0] ? `Delete “${deleteTargets[0].name}”?` : "Delete this campaign?"}
                size="sm"
                footer={
                    <div className="flex items-center justify-end gap-2">
                        <Button type="button" variant="outline" disabled={deleting} onClick={() => { setDeleteError(""); setConfirmDeleteId(null); }}>
                            Cancel
                        </Button>
                        <Button type="button" variant="destructive" disabled={deleting} onClick={() => { void runDelete(); }}>
                            {deleting ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
                            {deleting ? "Deleting…" : "Delete"}
                        </Button>
                    </div>
                }
            >
                <div className="text-sm text-muted-foreground">
                    This action cannot be undone.
                    {deleteTargets.some((campaign) => (campaign.status || "").toLowerCase() === "running")
                        ? " A running campaign is stopped first and its live calls end."
                        : null}
                </div>
                {deleteError ? (
                    <div role="alert" className="mt-3 whitespace-pre-line text-sm font-semibold text-destructive">
                        {deleteError}
                    </div>
                ) : null}
            </Modal>
        </div>
    );
}

function ReportScheduleEditor({ storageKey }: { storageKey: string }) {
    const [enabled, setEnabled] = useState(false);
    const [recurrence, setRecurrence] = useState<"Daily" | "Weekly" | "Monthly">("Weekly");
    const [delivery, setDelivery] = useState<"Email" | "Webhook">("Email");
    const [time, setTime] = useState("09:00");
    const [recipients, setRecipients] = useState<string>("ops@company.com");
    const [webhook, setWebhook] = useState<string>("https://example.com/webhook");

    useEffect(() => {
        try {
            const raw = window.localStorage.getItem(storageKey);
            if (!raw) return;
            const parsed = JSON.parse(raw) as unknown;
            if (!parsed || typeof parsed !== "object") return;
            const p = parsed as Record<string, unknown>;
            const nextEnabled = Boolean(p.enabled);
            const nextRecurrence =
                p.recurrence === "Daily" || p.recurrence === "Weekly" || p.recurrence === "Monthly" ? p.recurrence : null;
            const nextDelivery = p.delivery === "Email" || p.delivery === "Webhook" ? p.delivery : null;
            const nextTime = typeof p.time === "string" ? p.time : null;
            const nextRecipients = typeof p.recipients === "string" ? p.recipients : null;
            const nextWebhook = typeof p.webhook === "string" ? p.webhook : null;

            const raf = window.requestAnimationFrame(() => {
                setEnabled(nextEnabled);
                if (nextRecurrence) setRecurrence(nextRecurrence);
                if (nextDelivery) setDelivery(nextDelivery);
                if (nextTime) setTime(nextTime);
                if (nextRecipients) setRecipients(nextRecipients);
                if (nextWebhook) setWebhook(nextWebhook);
            });
            return () => window.cancelAnimationFrame(raf);
        } catch { }
    }, [storageKey]);

    useEffect(() => {
        try {
            window.localStorage.setItem(
                storageKey,
                JSON.stringify({
                    enabled,
                    recurrence,
                    delivery,
                    time,
                    recipients,
                    webhook,
                })
            );
        } catch { }
    }, [delivery, enabled, recurrence, recipients, storageKey, time, webhook]);

    return (
        <div className="mt-3 space-y-3">
            <label className="flex items-center justify-between gap-3 rounded-lg border border-border bg-muted/30 px-3 py-2">
                <div className="text-sm font-semibold text-foreground">Enable recurring report</div>
                <input
                    type="checkbox"
                    checked={enabled}
                    onChange={(e) => setEnabled(e.target.checked)}
                    className="h-4 w-4 rounded border-border bg-background"
                />
            </label>
            <div className={cn("grid grid-cols-1 gap-3 md:grid-cols-2", !enabled ? "opacity-50" : "")} aria-disabled={!enabled}>
                <div>
                    <label className="text-xs font-semibold text-muted-foreground">Recurrence</label>
                    <Select
                        ariaLabel="Report recurrence"
                        value={recurrence}
                        disabled={!enabled}
                        onChange={(v) => {
                            if (v === "Daily" || v === "Weekly" || v === "Monthly") setRecurrence(v);
                        }}
                        className="mt-1"
                        selectClassName="px-2 pr-9"
                    >
                        <option value="Daily">Daily</option>
                        <option value="Weekly">Weekly</option>
                        <option value="Monthly">Monthly</option>
                    </Select>
                </div>
                <div>
                    <label className="text-xs font-semibold text-muted-foreground">Delivery</label>
                    <Select
                        ariaLabel="Report delivery"
                        value={delivery}
                        disabled={!enabled}
                        onChange={(v) => {
                            if (v === "Email" || v === "Webhook") setDelivery(v);
                        }}
                        className="mt-1"
                        selectClassName="px-2 pr-9"
                    >
                        <option value="Email">Email</option>
                        <option value="Webhook">Webhook</option>
                    </Select>
                </div>
                <div>
                    <label className="text-xs font-semibold text-muted-foreground">Time</label>
                    <input
                        type="time"
                        value={time}
                        disabled={!enabled}
                        onChange={(e) => setTime(e.target.value)}
                        className="mt-1 h-10 w-full rounded-md border border-input bg-background px-2 text-sm text-foreground"
                    />
                </div>
                {delivery === "Email" ? (
                    <div className="md:col-span-2">
                        <label className="text-xs font-semibold text-muted-foreground">Recipients</label>
                        <Input
                            value={recipients}
                            disabled={!enabled}
                            onChange={(e) => setRecipients(e.target.value)}
                            className="mt-1"
                        />
                    </div>
                ) : (
                    <div className="md:col-span-2">
                        <label className="text-xs font-semibold text-muted-foreground">Webhook URL</label>
                        <Input
                            value={webhook}
                            disabled={!enabled}
                            onChange={(e) => setWebhook(e.target.value)}
                            className="mt-1"
                        />
                    </div>
                )}
            </div>
        </div>
    );
}
