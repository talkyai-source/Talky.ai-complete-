import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { dashboardApi as dashboard, type Campaign } from "@/lib/dashboard-api";
import { extendedApi as extended } from "@/lib/extended-api";

// DASH-04, Custom range: counted in whole hours of the reporting zone, from the
// server's hourly rows read for that range; never from day rows, never swapped.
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

const NEW_YORK = "America/New_York";
const HOUR = 60 * 60 * 1000;
// 14:25 in New York; the ready 4h window ends 14:20, so a default range ends at 14:00 and starts at 10:00.
const NOW = Date.parse("2026-12-09T19:25:30Z");
const WINDOW_END = Date.parse("2026-12-09T19:20:00Z");
const iso = (ms: number) => new Date(ms - 5 * HOUR).toISOString().replace("Z", "000-05:00");
const ny = (wall: string) => Date.parse(`${wall}:00-05:00`);
const FOUR_HOURS = {
    series: [], timezone: NEW_YORK, direction: "outbound", include_tests: false, window_hours: 4, bucket_minutes: 15,
    buckets: Array.from({ length: 16 }, (_, i) => {
        const start = WINDOW_END - 4 * HOUR + i * 15 * 60_000;
        return { start: iso(start), end: iso(start + 15 * 60_000), total_calls: 0, answered: 0, failed: 0, other: 0 };
    }),
};
const DAY_ROW = { date: "2026-12-09", total_calls: 500, answered: 400, failed: 100 };
/** An hourly row as the server writes it: the hour's wall-clock start in the reporting zone. */
const hourRow = (hour: string, answered: number, failed = 0) => ({ date: `${hour}:00:00`, total_calls: answered + failed, answered, failed });
type HourRow = ReturnType<typeof hourRow>;

function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (error: unknown) => void;
    const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
    return { promise, resolve, reject };
}

type HourCall = { from: string; to: string; group: string | undefined; direction: unknown; includeTests: unknown; zone: unknown };
type Hourly = (callNumber: number, call: HourCall) => Promise<{ series: HourRow[] }> | { series: HourRow[] };
function mountPage(hourly: Hourly = () => ({ series: [] }), zone = NEW_YORK) {
    mock.method(Date, "now", () => NOW);
    globalThis.WebSocket = class { constructor() { throw new Error("no socket in tests"); } } as unknown as typeof WebSocket;
    const campaigns = [{
        id: "c0", name: "Running one", status: "running", direction: "outbound", system_prompt: "", voice_id: "v", max_concurrent_calls: 1,
        total_leads: 10, calls_completed: 3, calls_failed: 1, created_at: "2026-01-01T00:00:00Z",
    }] as unknown as Campaign[];
    mock.method(dashboard, "getDashboardSummary", async () => ({
        total_calls: 0, answered_calls: 0, failed_calls: 0, minutes_used: 0, minutes_remaining: 100, active_campaigns: 1,
        queued_jobs: 0, active_calls: 3, timezone: zone,
    }));
    mock.method(dashboard, "listCampaigns", async () => ({ campaigns }));
    // Hourly reads are only recorded once the test has armed them (the page's first load reads the month too).
    const armed = { on: false };
    const hourCalls: HourCall[] = [];
    mock.method(extended, "getCallAnalytics", async (from: string, to: string, group?: string, direction?: unknown, includeTests?: unknown, tz?: unknown) => {
        if (group !== "hour") return { series: [DAY_ROW] };
        if (!armed.on) return { series: [] };
        const call = { from, to, group, direction, includeTests, zone: tz };
        hourCalls.push(call);
        return hourly(hourCalls.length, call);
    });
    mock.method(extended, "getCallAnalyticsByCampaign", async () => ({ campaigns: [] }));
    mock.method(extended, "getCallWindow", async () => FOUR_HOURS);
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
    return { hourCalls, armed };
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
const cardOf = (heading: string) => within(screen.getByRole("heading", { name: heading }).closest("div.rounded-2xl") as HTMLElement);
const text = (testId: string) => screen.queryByTestId(testId)?.textContent ?? "";
const at = (ms: number) => new Date(ms).toLocaleTimeString([], { timeZone: NEW_YORK, hour: "2-digit", minute: "2-digit" });
const input = (label: "Start" | "End") => screen.getByText(label).closest("label")!.querySelector("input") as HTMLInputElement;
const type = (label: "Start" | "End", value: string) => fireEvent.change(input(label), { target: { value } });
const NOT_AFTER = "End must be after start.";
const TOO_LONG = "Choose a range of 31 days or less.";

/** Mounts, waits for the preset figures (so the zone is known), arms the hourly read and opens Custom. */
async function openCustom(hourly?: Hourly, zone?: string) {
    const page = mountPage(hourly, zone);
    await loaded();
    await waitFor(() => assert.equal(counter("Total Calls") !== null, true), { timeout: SLOW });
    page.armed.on = true;
    fireEvent.click(screen.getByRole("button", { name: "Custom" }));
    return page;
}
const settled = () => waitFor(() => assert.equal(counter("Total Calls") !== null, true), { timeout: SLOW });

test("1. hours just before Start and beginning at End are not counted", async () => {
    await openCustom(() => ({ series: [hourRow("2026-12-09T09", 5), hourRow("2026-12-09T11", 2, 1), hourRow("2026-12-09T14", 7)] }));
    assert.equal(input("Start").value, "2026-12-09T10:00");
    assert.equal(input("End").value, "2026-12-09T14:00");
    await waitFor(() => assert.equal(counter("Total Calls"), "3"), { timeout: SLOW });
});

test("2a. no hourly rows means zero, never the day row's figure", async () => {
    await openCustom(() => ({ series: [] }));
    await waitFor(() => assert.equal(counter("Total Calls"), "0"), { timeout: SLOW });
    assert.equal(screen.queryAllByText("500").length, 0);
    assert.equal(screen.getByTestId("live-chart").textContent, "4", "the four hours of the range are drawn, as zeros");
});

test("2b. a 3-day range is read with group hour, not day", async () => {
    const { hourCalls } = await openCustom(() => ({ series: [hourRow("2026-12-08T12", 4)] }));
    await settled();
    type("Start", "2026-12-06T14:00");
    await waitFor(() => assert.equal(hourCalls.at(-1)!.from < "2026-12-06", true), { timeout: SLOW });
    assert.equal(hourCalls.at(-1)!.group, "hour");
    await waitFor(() => assert.equal(counter("Total Calls"), "4"), { timeout: SLOW });
});

test("3. the request has the zone's calendar days of (Start minus length) and (End minus 1 ms)", async () => {
    const { hourCalls } = await openCustom(() => ({ series: [] }));
    await settled();
    type("End", "2026-12-10T03:00");
    type("Start", "2026-12-10T01:00");
    await waitFor(() => assert.equal(hourCalls.at(-1)!.from, "2026-12-09"), { timeout: SLOW });
    assert.deepEqual(hourCalls.at(-1), { from: "2026-12-09", to: "2026-12-10", group: "hour", direction: "outbound", includeTests: false, zone: NEW_YORK });
    // An End at midnight belongs to the day before: the last instant inside the range is 23:59:59.999.
    type("End", "2026-12-11T00:00");
    type("Start", "2026-12-10T22:00");
    await waitFor(() => assert.equal(hourCalls.at(-1)!.to, "2026-12-10"), { timeout: SLOW });
    assert.deepEqual(hourCalls.at(-1), { from: "2026-12-10", to: "2026-12-10", group: "hour", direction: "outbound", includeTests: false, zone: NEW_YORK });
});

test("4. End before Start is refused: alert, no request, Unavailable, not swapped", async () => {
    const { hourCalls } = await openCustom(() => ({ series: [hourRow("2026-12-09T11", 3)] }));
    await waitFor(() => assert.equal(counter("Total Calls"), "3"), { timeout: SLOW });
    const before = hourCalls.length;
    type("End", "2026-12-09T08:00");
    await waitFor(() => assert.equal(screen.queryAllByRole("alert").length, 1), { timeout: SLOW });
    assert.equal(screen.getByRole("alert").textContent, NOT_AFTER);
    assert.equal(hourCalls.length, before, "no request for a range that is not valid");
    assert.equal(counter("Total Calls"), null);
    assert.equal(kpiCard("Total Calls").queryByText("Unavailable") !== null, true);
    assert.equal(kpiCard("Success Rate").queryByText("Unavailable") !== null, true);
    assert.equal(text("dashboard-stats-range"), "Range not valid");
    assert.equal(input("Start").value, "2026-12-09T10:00", "the times are not swapped");
    assert.equal(input("End").value, "2026-12-09T08:00");
    assert.equal(screen.queryAllByText(NOT_AFTER).length, 3, "the alert and both chart cards say it");
    assert.equal(cardOf("Real-Time Call Statistics").queryAllByText(NOT_AFTER).length, 1);
    assert.equal(screen.queryAllByTestId("live-chart").length, 0);
});

test("5. a range longer than 31 days is refused with its own sentence and no request", async () => {
    const { hourCalls } = await openCustom(() => ({ series: [] }));
    await settled();
    const before = hourCalls.length;
    type("Start", "2026-11-01T10:00");
    await waitFor(() => assert.equal(screen.queryAllByText(TOO_LONG).length, 3), { timeout: SLOW });
    assert.equal(screen.getByRole("alert").textContent, TOO_LONG);
    assert.equal(hourCalls.length, before);
    assert.equal(kpiCard("Total Calls").queryByText("Unavailable") !== null, true);
    assert.equal(text("dashboard-stats-range"), "Range not valid");
});

test("6. typing 10:37 gives 10:00, and in Asia/Kolkata that is a wall-clock hour there", async () => {
    // Rows of the Kolkata hours 09 and 10: only the 10 o'clock hour lies inside a range that starts at 10:00 there.
    await openCustom(() => ({ series: [hourRow("2026-12-09T09", 9), hourRow("2026-12-09T10", 2)] }), "Asia/Kolkata");
    await settled();
    type("Start", "2026-12-09T10:37");
    assert.equal(input("Start").value, "2026-12-09T10:00");
    await waitFor(() => assert.equal(counter("Total Calls"), "2"), { timeout: SLOW });
    assert.equal(input("Start").step, "3600");
    assert.equal(input("End").step, "3600");
    // Some browsers hand over seconds as well: the hour is still taken, the edit is not dropped.
    type("Start", "2026-12-09T09:59:30");
    assert.equal(input("Start").value, "2026-12-09T09:00");
    await waitFor(() => assert.equal(counter("Total Calls"), "11"), { timeout: SLOW });
});

test("7a. while the custom read runs, the figures say Loading and the cards show the skeleton", async () => {
    const pending = deferred<{ series: HourRow[] }>();
    await openCustom(() => pending.promise);
    await waitFor(() => assert.equal(kpiCard("Total Calls").queryByText("Loading") !== null, true), { timeout: SLOW });
    assert.equal(kpiCard("Success Rate").queryByText("Loading") !== null, true);
    assert.equal(screen.queryAllByText("Loading call volume").length, 1);
    assert.equal(screen.queryAllByText("Loading call statistics").length, 1);
    assert.equal(screen.queryAllByTestId("live-chart").length, 0);
    assert.equal(text("dashboard-stats-range"), `${at(ny("2026-12-09T10:00"))}–${at(ny("2026-12-09T14:00"))}`, "the chosen range is known while loading");
    await act(async () => { pending.resolve({ series: [hourRow("2026-12-09T12", 2)] }); });
    await waitFor(() => assert.equal(counter("Total Calls"), "2"), { timeout: SLOW });
});

test("7b. a failed custom read shows Unavailable and Retry, and Retry reads only the custom source once", async () => {
    let failing = true;
    const { hourCalls } = await openCustom(() => {
        if (failing) throw new Error("Hourly calls are unavailable.");
        return { series: [hourRow("2026-12-09T12", 2)] };
    });
    await waitFor(() => assert.equal(kpiCard("Total Calls").queryByText("Unavailable") !== null, true), { timeout: SLOW });
    assert.equal(kpiCard("Success Rate").queryByText("Unavailable") !== null, true);
    assert.equal(cardOf("Call Volume").queryAllByRole("button", { name: "Retry" }).length, 1);
    assert.equal(cardOf("Real-Time Call Statistics").queryAllByRole("button", { name: "Retry" }).length, 1);
    assert.equal(screen.queryAllByText("Hourly calls are unavailable.").length >= 2, true);
    const summaryRead = dashboard.getDashboardSummary as unknown as { mock: { callCount(): number } };
    const summaryReads = summaryRead.mock.callCount();
    const before = hourCalls.length;
    failing = false;
    fireEvent.click(cardOf("Real-Time Call Statistics").getByRole("button", { name: "Retry" }));
    await waitFor(() => assert.equal(counter("Total Calls"), "2"), { timeout: SLOW });
    assert.equal(hourCalls.length, before + 1, "Retry reads once");
    assert.equal(summaryRead.mock.callCount(), summaryReads, "no other source is read again");
    assert.equal(screen.queryAllByRole("button", { name: "Retry" }).length, 0);
});

test("8a. rows fully inside the previous span give a comparison with the right difference", async () => {
    await openCustom(() => ({ series: [hourRow("2026-12-09T07", 2), hourRow("2026-12-09T11", 4)] }));
    await waitFor(() => assert.equal(counter("Total Calls"), "4"), { timeout: SLOW });
    assert.equal(kpiCard("Total Calls").queryByText(/\+2 vs previous/) !== null, true, "4 now, 2 in the four hours before");
});

test("8b. no rows in the previous span means no comparison, and no zeros stand in for it", async () => {
    await openCustom(() => ({ series: [hourRow("2026-12-09T11", 4)] }));
    await waitFor(() => assert.equal(counter("Total Calls"), "4"), { timeout: SLOW });
    assert.equal(screen.queryAllByText(/vs previous/).length, 0);
});

test("9. a late answer for a range that was changed meanwhile is ignored", async () => {
    const first = deferred<{ series: HourRow[] }>();
    await openCustom((callNumber) => (callNumber === 1 ? first.promise : { series: [hourRow("2026-12-09T11", 3)] }));
    await waitFor(() => assert.equal(kpiCard("Total Calls").queryByText("Loading") !== null, true), { timeout: SLOW });
    type("End", "2026-12-09T12:00");
    await waitFor(() => assert.equal(counter("Total Calls"), "3"), { timeout: SLOW });
    await act(async () => { first.resolve({ series: [hourRow("2026-12-09T11", 99)] }); });
    assert.equal(counter("Total Calls"), "3");
});

test("10. a range that ended more than an hour ago is read once; one that ends later is read every 30 seconds", async () => {
    const { hourCalls } = await openCustom(() => ({ series: [] }));
    await settled();
    type("End", "2026-12-09T12:00"); // ended 2 h 25 min before the page's clock
    await waitFor(() => assert.equal(counter("Total Calls"), "0"), { timeout: SLOW });
    await waitFor(() => assert.equal(refreshes.size >= 1, true), { timeout: SLOW });
    const before = hourCalls.length;
    await runRefreshes();
    assert.equal(hourCalls.length, before, "a finished range is not read again");
    type("End", "2026-12-09T16:00"); // ends in the future
    await waitFor(() => assert.equal(hourCalls.length, before + 1), { timeout: SLOW });
    await runRefreshes();
    assert.equal(hourCalls.length, before + 2, "a range that is still running is read again");
});

test("11. 'Counted in whole hours.' is shown in Custom and not in a preset", async () => {
    mountPage();
    await loaded();
    await settled();
    assert.equal(screen.queryAllByText("Counted in whole hours.").length, 0);
    fireEvent.click(screen.getByRole("button", { name: "Custom" }));
    assert.equal(screen.queryAllByText("Counted in whole hours.").length, 1);
    fireEvent.click(screen.getByRole("button", { name: "4h" }));
    assert.equal(screen.queryAllByText("Counted in whole hours.").length, 0);
});
