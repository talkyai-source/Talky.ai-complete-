import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { dashboardApi as dashboard, type Campaign } from "@/lib/dashboard-api";
import { extendedApi as extended } from "@/lib/extended-api";

// DASH-06: every source has its own clock and its own stale flag. A card's "Last updated" is its
// own source's time; a refresh that fails after an earlier success keeps the figures and says so.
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
const T0 = Date.parse("2026-12-09T19:25:30Z");
const WINDOW_END = Date.parse("2026-12-09T19:20:00Z");
const iso = (ms: number) => new Date(ms - 5 * HOUR).toISOString().replace("Z", "000-05:00");

/** A 4-hour server window ending at `end`, 15-minute buckets, counts at the given indexes ([answered, failed]). */
function fourHours(counts: Record<number, [number, number]>, end = WINDOW_END) {
    const start = end - 4 * HOUR;
    const buckets = Array.from({ length: 16 }, (_, i) => {
        const [answered, failed] = counts[i] ?? [0, 0];
        return { start: iso(start + i * 900_000), end: iso(start + (i + 1) * 900_000), total_calls: answered + failed, answered, failed, other: 0 };
    });
    return { series: [], timezone: ZONE, direction: "outbound", include_tests: false, window_hours: 4, bucket_minutes: 15, buckets };
}
const FIRST = fourHours({ 3: [3, 1], 10: [2, 1] }); // 7 calls
const DAY_ROW = { date: "2026-12-09", total_calls: 500, answered: 400, failed: 100 };
const SUMMARY = {
    total_calls: 0, answered_calls: 0, failed_calls: 0, minutes_used: 0, minutes_remaining: 100, active_campaigns: 1,
    queued_jobs: 0, active_calls: 3, avg_call_duration_seconds: 42, timezone: ZONE,
};

function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((done) => { resolve = done; });
    return { promise, resolve };
}

const clock = { now: T0 };
type Hooks = { window: () => unknown; summary: () => unknown; daily: () => unknown };
function mountPage(hooks: Hooks) {
    clock.now = T0;
    mock.method(Date, "now", () => clock.now);
    globalThis.WebSocket = class { constructor() { throw new Error("no socket in tests"); } } as unknown as typeof WebSocket;
    const campaigns = [{
        id: "c0", name: "Running one", status: "running", direction: "outbound", system_prompt: "", voice_id: "v", max_concurrent_calls: 1,
        total_leads: 10, calls_completed: 3, calls_failed: 1, created_at: "2026-01-01T00:00:00Z",
    }] as unknown as Campaign[];
    mock.method(dashboard, "getDashboardSummary", async () => hooks.summary());
    mock.method(dashboard, "listCampaigns", async () => ({ campaigns }));
    mock.method(extended, "getCallAnalytics", async (_from: string, _to: string, group?: string) => (group === "hour" ? { series: [] } : hooks.daily()));
    mock.method(extended, "getCallAnalyticsByCampaign", async () => ({ campaigns: [] }));
    mock.method(extended, "getCallWindow", async () => hooks.window());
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
}
const healthy = (): Hooks => ({ window: () => FIRST, summary: () => SUMMARY, daily: () => ({ series: [DAY_ROW] }) });
const loaded = () => waitFor(() => assert.equal(screen.queryByTestId("dashboard-kpi-row") !== null, true), { timeout: SLOW });
const timersReady = () => waitFor(() => assert.equal(refreshes.size >= 3, true), { timeout: SLOW });
const runRefreshes = () => act(async () => { await Promise.all([...refreshes.values()].map((refresh) => refresh())); });
const kpiCard = (title: string) => {
    const row = screen.getByTestId("dashboard-kpi-row");
    const card = Array.from(row.children).find((child) => within(child as HTMLElement).queryByText(title) !== null);
    assert.equal(card !== undefined, true, `the ${title} card is shown`);
    return within(card as HTMLElement);
};
const counter = (title: string) => kpiCard(title).queryByTestId("kpi-counter")?.textContent ?? null;
const lastUpdated = (title: string) => kpiCard(title).queryByText("Last updated")?.nextElementSibling?.textContent ?? null;
const notice = (title: string) => kpiCard(title).queryByRole("status")?.textContent ?? null;
const cardOf = (heading: string) => within(screen.getByRole("heading", { name: heading }).closest("div.rounded-2xl") as HTMLElement);
const clockText = (ms: number) => new Date(ms).toLocaleTimeString([], { timeZone: ZONE, hour: "2-digit", minute: "2-digit", second: "2-digit" });
const sentence = (ms: number) => `Couldn't refresh. Showing figures from ${clockText(ms)}.`;
const KPI_TITLES = ["Total Calls", "Success Rate", "Active Calls", "Avg Duration"];
const boom = () => { throw new Error("The server is unavailable."); };

test("1: the daily read fails on first load: no KPI card shows a 1970 time, each shows its own source's arrival", async () => {
    mountPage({ ...healthy(), daily: boom });
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    for (const title of KPI_TITLES) assert.equal(lastUpdated(title), clockText(T0), `${title} prints the arrival of its own source, not the failed daily read`);
    assert.equal(screen.queryAllByText(/1970/).length, 0);
});

test("2: the clocks are independent: the summary arrives at T0, the window later", async () => {
    const gate = deferred<unknown>();
    mountPage({ ...healthy(), window: () => gate.promise });
    await act(async () => { await new Promise((done) => setTimeout(done, 100)); });
    clock.now = T0 + 7_000;
    await act(async () => { gate.resolve(FIRST); });
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    assert.equal(lastUpdated("Total Calls"), clockText(T0 + 7_000));
    assert.equal(lastUpdated("Success Rate"), clockText(T0 + 7_000));
    assert.equal(lastUpdated("Active Calls"), clockText(T0));
    assert.equal(lastUpdated("Avg Duration"), clockText(T0));
});

test("3: a failed window refresh keeps both range cards' figures and says so; the summary cards do not; the next success clears it", async () => {
    const hooks = healthy();
    mountPage(hooks);
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    await timersReady();
    clock.now = T0 + 30_000;
    hooks.window = boom;
    await runRefreshes();
    for (const title of ["Total Calls", "Success Rate"]) {
        assert.equal(notice(title), sentence(T0), `${title} says it could not refresh`);
        assert.equal(kpiCard(title).queryByText("Last updated"), null, "the sentence stands in place of the time");
    }
    assert.equal(counter("Total Calls"), "7");
    assert.equal(counter("Success Rate"), "71");
    for (const title of ["Active Calls", "Avg Duration"]) assert.equal(notice(title), null, `${title} does not follow the window`);
    assert.equal(lastUpdated("Active Calls"), clockText(T0 + 30_000), "the summary poll succeeded");
    assert.equal(cardOf("Call Volume").queryAllByText(sentence(T0)).length, 1);
    assert.equal(cardOf("Real-Time Call Statistics").queryAllByText(sentence(T0)).length, 1);
    assert.equal(cardOf("Delivery Trend").queryAllByText(/Couldn't refresh/).length, 0);
    clock.now = T0 + 60_000;
    hooks.window = () => FIRST;
    await runRefreshes();
    assert.equal(screen.queryAllByText(/Couldn't refresh/).length, 0);
    assert.equal(lastUpdated("Total Calls"), clockText(T0 + 60_000));
});

test("4: a failed daily refresh puts the sentence on the month cards and on no KPI card", async () => {
    const hooks = healthy();
    mountPage(hooks);
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    await timersReady();
    clock.now = T0 + 30_000;
    hooks.daily = boom;
    await runRefreshes();
    for (const title of KPI_TITLES) assert.equal(notice(title), null, title);
    assert.equal(cardOf("Stacked Area Chart").queryAllByText(sentence(T0)).length, 1);
    assert.equal(cardOf("Delivery Trend").queryAllByText(sentence(T0)).length, 1);
    assert.equal(cardOf("Call Volume").queryAllByText(/Couldn't refresh/).length, 0);
    hooks.daily = () => ({ series: [DAY_ROW] });
    await runRefreshes();
    assert.equal(screen.queryAllByText(/Couldn't refresh/).length, 0);
});

test("5: stream offline and the fallback poll fails: the summary cards say so with the last summary's time; a good poll clears it", async () => {
    const hooks = healthy();
    mountPage(hooks);
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    await timersReady();
    clock.now = T0 + 30_000;
    hooks.summary = boom;
    await runRefreshes();
    for (const title of ["Active Calls", "Avg Duration"]) assert.equal(notice(title), sentence(T0), title);
    for (const title of ["Total Calls", "Success Rate"]) assert.equal(notice(title), null, title);
    assert.equal(counter("Active Calls"), "3", "the last figure stays");
    clock.now = T0 + 60_000;
    hooks.summary = () => SUMMARY;
    await runRefreshes();
    for (const title of KPI_TITLES) assert.equal(notice(title), null, title);
    assert.equal(lastUpdated("Active Calls"), clockText(T0 + 60_000));
});

test("6: stream offline and the poll succeeds: no sentence and the summary's time moves", async () => {
    mountPage(healthy());
    await loaded();
    await waitFor(() => assert.equal(counter("Active Calls"), "3"), { timeout: SLOW });
    await timersReady();
    clock.now = T0 + 30_000;
    await runRefreshes();
    assert.equal(screen.queryAllByText(/Couldn't refresh/).length, 0);
    assert.equal(lastUpdated("Active Calls"), clockText(T0 + 30_000));
    assert.equal(lastUpdated("Avg Duration"), clockText(T0 + 30_000));
});

test("7: a source that never arrived shows Unavailable, not 0, and no time", async () => {
    mountPage({ ...healthy(), window: boom });
    await loaded();
    await waitFor(() => assert.equal(kpiCard("Total Calls").queryByText("Unavailable") !== null, true), { timeout: SLOW });
    for (const title of ["Total Calls", "Success Rate"]) {
        assert.equal(counter(title), null, title);
        assert.equal(lastUpdated(title), null, `${title} has no time`);
        assert.equal(kpiCard(title).queryByText("Unavailable") !== null, true, title);
        assert.equal(notice(title), null, "never arrived is not stale");
    }
    assert.equal(lastUpdated("Active Calls"), clockText(T0));
    assert.equal(screen.queryAllByText(/1970/).length, 0);
});

test("8: an older answer does not replace a newer one, and a clock never moves backwards", async () => {
    const hooks = healthy();
    mountPage(hooks);
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    await timersReady();
    // A window that ends before the one shown: ignored, the figures and the time stay.
    clock.now = T0 + 30_000;
    hooks.window = () => fourHours({ 0: [50, 49] }, WINDOW_END - 5 * 60_000);
    await runRefreshes();
    assert.equal(counter("Total Calls"), "7");
    assert.equal(lastUpdated("Total Calls"), clockText(T0));
    // A newer window read while the clock reads earlier than before: the time stays at the latest arrival.
    clock.now = T0 + 90_000;
    hooks.window = () => fourHours({ 0: [4, 0] }, WINDOW_END + 5 * 60_000);
    await runRefreshes();
    assert.equal(counter("Total Calls"), "4");
    assert.equal(lastUpdated("Total Calls"), clockText(T0 + 90_000));
    clock.now = T0 + 10_000;
    hooks.window = () => fourHours({ 0: [4, 1] }, WINDOW_END + 10 * 60_000);
    await runRefreshes();
    assert.equal(counter("Total Calls"), "5");
    assert.equal(lastUpdated("Total Calls"), clockText(T0 + 90_000), "a clock that stepped back does not move the time back");
});

test("9: a poll still waiting after 90 seconds without a summary leaves the summary cards stale", async () => {
    const hooks = healthy();
    mountPage(hooks);
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls"), "7"), { timeout: SLOW });
    await timersReady();
    const gate = deferred<unknown>();
    hooks.summary = () => gate.promise;
    const tick = () => act(async () => { for (const refresh of refreshes.values()) void refresh(); });
    clock.now = T0 + 30_000;
    await tick();
    assert.equal(notice("Active Calls"), null, "30 seconds without a summary is not stale yet");
    clock.now = T0 + 100_000;
    await tick();
    assert.equal(notice("Active Calls"), sentence(T0));
    assert.equal(notice("Total Calls"), null);
    await act(async () => { gate.resolve(SUMMARY); });
});
