import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { dashboardApi as dashboard, type Campaign } from "@/lib/dashboard-api";
import { extendedApi as extended } from "@/lib/extended-api";

// DASH-04, preset ranges: the figures for 1h, 4h, 8h and 24h come from the
// server's exact window (GET /analytics/calls?window_hours=N), never from
// whole hours or days the browser already holds.
const motionTags = new Map<string, React.ComponentType<Record<string, unknown>>>();
const motion = new Proxy({}, { get: (_target, tag: string) => {
    if (!motionTags.has(tag)) motionTags.set(tag, function Motion({ children, ...props }) {
        const allowed = Object.fromEntries(Object.entries(props).filter(([key]) =>
            !["initial", "animate", "exit", "transition", "whileHover", "whileTap", "layout"].includes(key)));
        return React.createElement(tag, allowed, children as React.ReactNode);
    });
    return motionTags.get(tag);
} });
const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
const nothing = () => null;
loader._load = function (id, ...args) {
    // The counter shows its final value at once, so a KPI's text is its figure.
    if (id === "framer-motion") return {
        motion,
        animate: (_from: number, to: number, options: { onUpdate?: (value: number) => void }) => { options.onUpdate?.(to); return { stop() {} }; },
        useInView: () => true,
        useReducedMotion: () => true,
    };
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <>{children}</> };
    if (id.includes("components/calls/call-issues-banner")) return { CallIssuesBanner: nothing };
    if (id.includes("components/dashboard/dialer-insights")) return { DialerInsights: nothing };
    if (id.includes("components/dashboard/first-call-setup")) return { FirstCallSetup: nothing };
    if (id.includes("components/ui/dashboard-charts")) return {
        ActivityFeed: nothing, AlertTimeline: nothing, StackedAreaChart: nothing, DonutChart: nothing, Heatmap: nothing,
        LiveCallsTimeSeriesChart: ({ buckets }: { buckets: unknown[] }) => <output data-testid="live-chart">{buckets.length}</output>,
    };
    return originalLoad.call(this, id, ...args);
};
let Page: React.ComponentType;
try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- synchronous scoped boundary stubs above
    Page = require("./page").default;
} finally {
    loader._load = originalLoad;
}

const SLOW = 15_000;
const RealWebSocket = globalThis.WebSocket;
const realSetInterval = window.setInterval;
const realClearInterval = window.clearInterval;
const router = { push() {}, replace() {}, refresh() {}, back() {}, forward() {}, async prefetch() {} } as unknown as React.ContextType<typeof AppRouterContext>;
let refreshes = new Map<number, () => unknown>();
afterEach(() => {
    cleanup();
    mock.restoreAll();
    globalThis.WebSocket = RealWebSocket;
    window.setInterval = realSetInterval;
    window.clearInterval = realClearInterval;
    refreshes = new Map();
});

const ZONE = "America/New_York";
const HOUR = 60 * 60 * 1000;
// The page's clock (the daily read's time) and the server's window end differ, so a range
// computed from the clock cannot pass for the window's own.
const NOW = Date.parse("2026-12-09T19:25:30Z");
const WINDOW_END = Date.parse("2026-12-09T19:20:00Z");
const BUCKET_MINUTES = { 1: 15, 4: 15, 8: 30, 24: 60 } as const;
type Hours = keyof typeof BUCKET_MINUTES;
// As the server writes them: microseconds and the reporting zone's offset.
const iso = (ms: number) => new Date(ms - 5 * HOUR).toISOString().replace("Z", "000-05:00");

/** A server window answer: every bucket present, counts at the given bucket indexes ([answered, failed]). */
function windowAnswer(hours: number, counts: Record<number, [number, number]>, overrides: Record<string, unknown> = {}) {
    const minutes = BUCKET_MINUTES[hours as Hours];
    const step = minutes * 60_000;
    const start = WINDOW_END - hours * HOUR;
    const buckets = Array.from({ length: (hours * 60) / minutes }, (_, i) => {
        const [answered, failed] = counts[i] ?? [0, 0];
        return { start: iso(start + i * step), end: iso(start + (i + 1) * step), total_calls: answered + failed, answered, failed, other: 0 };
    });
    return { series: [], timezone: ZONE, direction: "outbound", include_tests: false, window_hours: hours, bucket_minutes: minutes, buckets, ...overrides };
}
const FOUR_HOURS = windowAnswer(4, { 3: [3, 1], 10: [2, 1] }); // 7 calls: 5 answered, 2 failed
const DAY_ROW = { date: "2026-12-09", total_calls: 500, answered: 400, failed: 100 };

function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (error: unknown) => void;
    const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
    return { promise, resolve, reject };
}

type Reader = (hours: number, callNumber: number) => Promise<unknown>;
function mountPage(read: Reader, opts: { series?: Array<typeof DAY_ROW> } = {}) {
    mock.method(Date, "now", () => NOW);
    globalThis.WebSocket = class { constructor() { throw new Error("no socket in tests"); } } as unknown as typeof WebSocket;
    const campaigns = [{
        id: "c0", name: "Running one", status: "running", direction: "outbound", system_prompt: "", voice_id: "v", max_concurrent_calls: 1,
        total_leads: 10, calls_completed: 3, calls_failed: 1, created_at: "2026-01-01T00:00:00Z",
    }] as unknown as Campaign[];
    mock.method(dashboard, "getDashboardSummary", async () => ({
        total_calls: 0, answered_calls: 0, failed_calls: 0, minutes_used: 0, minutes_remaining: 100, active_campaigns: 1,
        queued_jobs: 0, active_calls: 3, timezone: ZONE,
    }));
    mock.method(dashboard, "listCampaigns", async () => ({ campaigns }));
    mock.method(extended, "getCallAnalytics", async (_from: string, _to: string, group?: string) => ({
        series: group === "hour" ? [] : (opts.series ?? [DAY_ROW]),
    }));
    mock.method(extended, "getCallAnalyticsByCampaign", async () => ({ campaigns: [] }));
    const requests: number[] = [];
    const windowRead = mock.method(extended, "getCallWindow", async (hours: number) => {
        requests.push(hours);
        return read(hours, requests.length);
    });
    // The page's 30-second reads are captured so a test can run them on demand.
    window.setInterval = ((handler: TimerHandler, delay?: number, ...rest: unknown[]) => {
        if (delay === 30_000 && typeof handler === "function") {
            const id = refreshes.size + 1000 + Math.floor(Math.random() * 1e6);
            refreshes.set(id, handler as () => unknown);
            return id;
        }
        return realSetInterval(handler, delay, ...rest);
    }) as typeof window.setInterval;
    window.clearInterval = ((id?: number) => { if (id !== undefined && refreshes.delete(id)) return; realClearInterval(id); }) as typeof window.clearInterval;
    render(<AppRouterContext.Provider value={router}><Page /></AppRouterContext.Provider>);
    return { requests, windowRead };
}
const loaded = () => waitFor(() => assert.equal(screen.queryByTestId("dashboard-kpi-row") !== null, true), { timeout: SLOW });
const runRefreshes = () => act(async () => { await Promise.all([...refreshes.values()].map((refresh) => refresh())); });
const kpiCard = (title: string) => {
    const row = screen.getByTestId("dashboard-kpi-row");
    const card = Array.from(row.children).find((child) => within(child as HTMLElement).queryByText(title) !== null);
    assert.equal(card !== undefined, true, `the ${title} card is shown`);
    return within(card as HTMLElement);
};
const counter = (title: string) => kpiCard(title).queryByTestId("kpi-counter")?.textContent ?? null;
const statsCard = () => within(screen.getByRole("heading", { name: "Real-Time Call Statistics" }).closest("div.rounded-2xl") as HTMLElement);
const text = (testId: string) => screen.queryByTestId(testId)?.textContent ?? "";
const at = (ms: number) => new Date(ms).toLocaleTimeString([], { timeZone: ZONE, hour: "2-digit", minute: "2-digit" });

test("the selected range's figures come from the server window, not from the daily series", async () => {
    mountPage(async (hours) => (hours === 4 ? FOUR_HOURS : windowAnswer(hours, {})));
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    // The daily series for today says 500 calls; none of it reaches the selected-range figures.
    assert.equal(screen.queryAllByText("500").length, 0);
    assert.equal(counter("Success Rate"), "71", "5 of 7, the counter prints the whole number");
    assert.equal(statsCard().queryAllByText("71.4%").length, 1, "the tile prints 5 of 7 to one decimal");
    // The range line is the window's own first start to last end in the reporting zone.
    assert.equal(text("dashboard-stats-range"), `${at(WINDOW_END - 4 * HOUR)}–${at(WINDOW_END)}`);
    assert.equal(screen.getByTestId("live-chart").textContent, "16", "the chart gets the window's 16 buckets, not rows it filtered by overlap");
});

test("switching range asks for that window and shows no figures of the old one meanwhile", async () => {
    const day = deferred<unknown>();
    const { requests } = mountPage(async (hours) => (hours === 24 ? day.promise : FOUR_HOURS));
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    fireEvent.click(screen.getByRole("button", { name: "24h" }));
    await waitFor(() => assert.equal(requests.includes(24), true), { timeout: SLOW });
    assert.equal(counter("Total Calls"), null, "no 4-hour number under the 24-hour label");
    assert.equal(counter("Success Rate"), null);
    assert.equal(kpiCard("Total Calls").queryByText("Loading") !== null, true);
    assert.equal(kpiCard("Success Rate").queryByText("Loading") !== null, true);
    assert.equal(statsCard().queryAllByText("71.4%").length, 0, "no tile of the old range");
    assert.equal(statsCard().queryAllByText("0").length, 0, "no zero stands in for a figure");
    assert.equal(statsCard().queryAllByText("0.0%").length, 0);
    assert.equal(text("dashboard-stats-range").includes("1970"), false);
    assert.equal(screen.queryAllByText(/1970/).length, 0);
    day.resolve(windowAnswer(24, { 5: [10, 4], 20: [8, 8] })); // 30 calls
    await waitFor(() => assert.equal(counter("Total Calls"), "30"), { timeout: SLOW });
    assert.equal(statsCard().queryAllByText("60.0%").length, 1, "18 of 30");
    assert.equal(screen.getByTestId("live-chart").textContent, "24");
});

test("an answer for a range that is no longer selected changes nothing", async () => {
    const day = deferred<unknown>();
    const hour = deferred<unknown>();
    const { requests } = mountPage(async (hours) => (hours === 24 ? day.promise : hours === 1 ? hour.promise : FOUR_HOURS));
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    fireEvent.click(screen.getByRole("button", { name: "24h" }));
    await waitFor(() => assert.equal(requests.includes(24), true), { timeout: SLOW });
    fireEvent.click(screen.getByRole("button", { name: "1h" }));
    await waitFor(() => assert.equal(requests.includes(1), true), { timeout: SLOW });
    await act(async () => { day.resolve(windowAnswer(24, { 5: [10, 4] })); });
    assert.equal(counter("Total Calls"), null, "the 24-hour answer is not shown under 1h");
    assert.equal(kpiCard("Total Calls").queryByText("Loading") !== null, true);
    await act(async () => { hour.resolve(windowAnswer(1, { 0: [1, 1] })); });
    await waitFor(() => assert.equal(counter("Total Calls"), "2"), { timeout: SLOW });
    assert.equal(screen.getByTestId("live-chart").textContent, "4");
});

test("a failed first read keeps the heading and range buttons, shows the error with Retry, and Retry recovers", async () => {
    let failing = true;
    const { requests } = mountPage(async (hours) => {
        if (failing) throw new Error("Call window is unavailable.");
        return windowAnswer(hours, { 3: [3, 1], 10: [2, 1] });
    });
    await loaded();
    const card = statsCard();
    await waitFor(() => assert.equal(card.queryAllByText("Call window is unavailable.").length >= 1, true), { timeout: SLOW });
    assert.equal(screen.queryByRole("heading", { name: "Real-Time Call Statistics" }) !== null, true);
    for (const name of ["1h", "4h", "8h", "24h", "Custom"]) assert.equal(screen.queryByRole("button", { name }) !== null, true, name);
    assert.equal(card.queryAllByRole("button", { name: "Retry" }).length, 1, "the error with Retry is inside the card");
    assert.equal(counter("Total Calls"), null, "Total Calls does not show 0");
    assert.equal(counter("Success Rate"), null);
    assert.equal(kpiCard("Total Calls").queryByText("Unavailable") !== null, true);
    assert.equal(kpiCard("Success Rate").queryByText("Unavailable") !== null, true);
    assert.equal(counter("Active Calls"), "3", "the summary's figure stays");
    assert.equal(text("dashboard-stats-range").includes("1970"), false);
    const before = requests.length;
    failing = false;
    fireEvent.click(card.getByRole("button", { name: "Retry" }));
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    assert.equal(requests.length, before + 1, "Retry reads once");
    assert.equal(statsCard().queryAllByRole("button", { name: "Retry" }).length, 0);
    assert.equal(counter("Active Calls"), "3");
});

test("an answer for a different number of hours than asked is a failed read", async () => {
    mountPage(async () => windowAnswer(8, { 0: [1, 0] }));
    await loaded();
    await waitFor(() => assert.equal(statsCard().queryAllByRole("button", { name: "Retry" }).length, 1), { timeout: SLOW });
    assert.equal(counter("Total Calls"), null);
    assert.equal(kpiCard("Total Calls").queryByText("Unavailable") !== null, true);
});

test("an answer with no buckets or an unreadable time is a failed read", async () => {
    mountPage(async () => windowAnswer(4, {}, { buckets: [] }));
    await loaded();
    await waitFor(() => assert.equal(statsCard().queryAllByRole("button", { name: "Retry" }).length, 1), { timeout: SLOW });
    cleanup();
    mock.restoreAll();
    refreshes = new Map();
    const bad = windowAnswer(4, {});
    bad.buckets[2] = { ...bad.buckets[2]!, start: "not a time" };
    mountPage(async () => bad);
    await loaded();
    await waitFor(() => assert.equal(statsCard().queryAllByRole("button", { name: "Retry" }).length, 1), { timeout: SLOW });
    assert.equal(counter("Total Calls"), null);
});

test("the window is read again after 30 seconds, and a failed refresh keeps the last good figures", async () => {
    let answer: () => unknown = () => FOUR_HOURS;
    const { requests } = mountPage(async () => answer());
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    await waitFor(() => assert.equal(refreshes.size >= 1, true), { timeout: SLOW });
    const before = requests.length;
    answer = () => windowAnswer(4, { 3: [4, 1], 10: [2, 1], 12: [1, 0] }); // 9 calls
    await runRefreshes();
    await waitFor(() => assert.equal(counter("Total Calls"), "9"), { timeout: SLOW });
    assert.equal(requests.length, before + 1, "one more read of the same range");
    assert.equal(requests.every((hours) => hours === 4), true);
    answer = () => { throw new Error("Call window is unavailable."); };
    await runRefreshes();
    assert.equal(requests.length, before + 2);
    assert.equal(counter("Total Calls"), "9", "the last good figures stay");
    assert.equal(statsCard().queryAllByRole("button", { name: "Retry" }).length, 0);
    assert.equal(screen.queryAllByText("Call window is unavailable.").length, 0);
});

test("preset ranges show no 'vs previous'; Custom shows one only for hourly rows the server sent", async () => {
    mountPage(async (hours) => windowAnswer(hours, { 3: [3, 1], 10: [2, 1] }));
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    assert.equal(screen.queryAllByText(/vs previous/).length, 0);
    for (const title of ["Total Calls", "Success Rate", "Active Calls", "Avg Duration"]) assert.equal(kpiCard(title).queryByText(/vs previous/), null, title);
    fireEvent.click(screen.getByRole("button", { name: "Custom" }));
    // Custom counts whole hours from the server's hourly rows (none here): the day row of 500 is not used
    // and, with no row in the span before, there is nothing to compare with.
    await waitFor(() => assert.equal(counter("Total Calls"), "0"), { timeout: SLOW });
    assert.equal(screen.queryAllByText("500").length, 0);
    assert.equal(screen.queryAllByText(/vs previous/).length, 0);
});

test("on first load the window is requested exactly once", async () => {
    const { requests, windowRead } = mountPage(async (hours) => (hours === 4 ? FOUR_HOURS : windowAnswer(hours, {})));
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    await act(async () => { await new Promise((done) => setTimeout(done, 150)); });
    assert.deepEqual(requests, [4]);
    assert.deepEqual(windowRead.mock.calls[0]!.arguments, [4, ZONE]);
});
