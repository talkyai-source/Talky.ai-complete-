import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { dashboardApi as dashboard, type Campaign } from "@/lib/dashboard-api";
import { extendedApi as extended } from "@/lib/extended-api";

// QA DASH-01, 02, 03 and 05: every clock time is the reporting zone's, the
// queue figure says what it counts, the trend card is not called alerts, and
// each figure says which period it covers.
const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
const nothing = () => null;
loader._load = function (id, ...args) {
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <>{children}</> };
    if (id.includes("components/calls/call-issues-banner")) return { CallIssuesBanner: nothing };
    if (id.includes("components/dashboard/dialer-insights")) return { DialerInsights: nothing };
    if (id.includes("components/dashboard/first-call-setup")) return { FirstCallSetup: nothing };
    if (id.includes("components/ui/dashboard-charts")) return {
        ActivityFeed: nothing,
        AlertTimeline: ({ items }: { items: Array<{ id: string; title: string; detail: string; severity: string }> }) => (
            <ul data-testid="timeline-items">{items.map((item) => <li key={item.id}>{`${item.title}|${item.detail}|${item.severity}`}</li>)}</ul>
        ),
        StackedAreaChart: nothing, DonutChart: nothing, Heatmap: nothing, LiveCallsTimeSeriesChart: nothing,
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
const tzBefore = process.env.TZ;
const router = { push() {}, replace() {}, refresh() {}, back() {}, forward() {}, async prefetch() {} } as unknown as React.ContextType<typeof AppRouterContext>;
afterEach(() => {
    cleanup();
    mock.restoreAll();
    globalThis.WebSocket = RealWebSocket;
    if (tzBefore === undefined) delete process.env.TZ;
    else process.env.TZ = tzBefore;
});

const ZONE = "America/New_York";
// 19:25:30 UTC on 9 Dec 2026: 14:25:30 in New York, 00:25:30 on the 10th in Karachi.
const NOW = Date.parse("2026-12-09T19:25:30Z");

/** A server window ending at NOW; the first bucket holds [answered, failed, other] calls, the rest none. */
function windowAnswer(hours: number, first: [number, number, number] = [0, 0, 0]) {
    const minutes = hours <= 4 ? 15 : hours === 8 ? 30 : 60;
    const step = minutes * 60_000;
    const start = NOW - hours * 60 * 60 * 1000;
    const buckets = Array.from({ length: (hours * 60) / minutes }, (_, i) => {
        const [answered, failed, other] = i === 0 ? first : [0, 0, 0];
        return { start: new Date(start + i * step).toISOString(), end: new Date(start + (i + 1) * step).toISOString(), total_calls: answered + failed + other, answered, failed, other };
    });
    return { series: [], timezone: ZONE, direction: "outbound", include_tests: false, window_hours: hours, bucket_minutes: minutes, buckets };
}

async function mountPage(opts: { queued?: number; series?: Array<{ date: string; total_calls: number; answered: number; failed: number }>; tz?: string; fixClock?: boolean; first?: [number, number, number] } = {}) {
    if (opts.tz) process.env.TZ = opts.tz;
    if (opts.fixClock) mock.method(Date, "now", () => NOW);
    globalThis.WebSocket = class { constructor() { throw new Error("no socket in tests"); } } as unknown as typeof WebSocket;
    const campaigns = [{
        id: "c0", name: "Paused one", status: "paused", direction: "outbound", system_prompt: "", voice_id: "v", max_concurrent_calls: 1,
        total_leads: 10, calls_completed: 3, calls_failed: 1, created_at: "2026-01-01T00:00:00Z",
    }] as unknown as Campaign[];
    mock.method(dashboard, "getDashboardSummary", async () => ({
        total_calls: 0, answered_calls: 0, failed_calls: 0, minutes_used: 0, minutes_remaining: 100, active_campaigns: 1,
        queued_jobs: opts.queued ?? 0, timezone: ZONE,
    }));
    mock.method(dashboard, "listCampaigns", async () => ({ campaigns }));
    mock.method(extended, "getCallAnalytics", async (_from: string, _to: string, group?: string) => ({
        series: group === "hour" ? [] : (opts.series ?? []),
    }));
    mock.method(extended, "getCallAnalyticsByCampaign", async () => ({ campaigns: [] }));
    const ext = extended;
    // The exact window for the selected preset range: the last N hours ending at NOW, every bucket present.
    mock.method(ext, "getCallWindow", async (hours: number) => windowAnswer(hours, opts.first));
    render(<AppRouterContext.Provider value={router}><Page /></AppRouterContext.Provider>);
    await waitFor(() => assert.equal(screen.queryByTestId("dashboard-kpi-row") !== null, true), { timeout: SLOW });
}

const text = (testId: string) => screen.queryByTestId(testId)?.textContent ?? "";
const heading = (name: string) => screen.queryByRole("heading", { name }) !== null;

// The expected strings are built straight from Intl, not from the page's helpers.
const clock = (zone: string, withSeconds: boolean) =>
    new Date(NOW).toLocaleTimeString([], { timeZone: zone, hour: "2-digit", minute: "2-digit", ...(withSeconds ? { second: "2-digit" } : {}) });
const date = (ms: number) => new Date(ms).toLocaleDateString(undefined, { timeZone: ZONE });
const lastUpdated = () => {
    const label = Array.from(screen.getByTestId("dashboard-kpi-row").querySelectorAll("div")).find((d) => d.textContent === "Last updated");
    return label?.nextElementSibling?.textContent ?? "";
};

for (const tz of ["Asia/Karachi", "UTC"]) {
    test(`A: the range and Last updated print the reporting zone's clock with the browser in ${tz}`, async () => {
        await mountPage({ tz, fixClock: true });
        assert.equal(lastUpdated(), clock(ZONE, true));
        assert.notEqual(lastUpdated(), clock(tz, true));
        // The default 4-hour range is on one day in New York: no date.
        const fourH = 4 * 60 * 60 * 1000;
        assert.equal(text("dashboard-stats-range"), `${new Date(NOW - fourH).toLocaleTimeString([], { timeZone: ZONE, hour: "2-digit", minute: "2-digit" })}–${clock(ZONE, false)}`);
        // A 24-hour range prints a date on both ends.
        fireEvent.click(screen.getByRole("button", { name: "24h" }));
        const day = 24 * 60 * 60 * 1000;
        const startClock = new Date(NOW - day).toLocaleTimeString([], { timeZone: ZONE, hour: "2-digit", minute: "2-digit" });
        await waitFor(() => assert.equal(text("dashboard-stats-range"), `${date(NOW - day)}, ${startClock} – ${date(NOW)}, ${clock(ZONE, false)}`));
    });
}

test("B: the queue note shows with a queue and holds the sentence, and is absent with none", async () => {
    await mountPage({ queued: 650 });
    const note = screen.getByTestId("dashboard-queue-note");
    assert.equal(note.textContent, "Queue size counts the calls waiting in all your campaigns. A paused campaign's queued calls are on hold until you resume it. Open Campaigns");
    assert.equal(note.querySelector("a")?.getAttribute("href"), "/campaigns");
    cleanup();
    mock.restoreAll();
    await mountPage({ queued: 0 });
    assert.equal(screen.queryByTestId("dashboard-queue-note") === null, true);
});

test("C: the trend card is called Delivery Trend, says no calls yet, and a zero-call day reads No calls", async () => {
    await mountPage();
    assert.equal(heading("Delivery Trend"), true);
    assert.equal(heading("Error & Alert Timeline"), false);
    assert.equal(screen.queryAllByText("No calls yet this month").length, 1);
    assert.equal(screen.queryAllByText("No alerts").length, 0);
    assert.equal(screen.queryAllByText("Monitoring").length, 0);
    assert.equal(screen.queryAllByText("Failed calls per day for the most recent five days. This is a trend, not your list of alerts.").length, 1);
    assert.equal(text("dashboard-timeline-timezone"), `Timezone: ${ZONE}`);
    cleanup();
    mock.restoreAll();
    await mountPage({ series: [{ date: "2026-03-01", total_calls: 0, answered: 0, failed: 0 }] });
    assert.deepEqual(Array.from(screen.getByTestId("timeline-items").querySelectorAll("li")).map((li) => li.textContent), ["No calls|No calls on this day|info"]);
});

test("D: each figure says its period, and the tile and hover wording say what the number is", async () => {
    await mountPage();
    assert.deepEqual(Array.from(screen.getAllByTestId("kpi-scope")).map((p) => p.textContent), ["Selected range", "Selected range", "Right now", "This month"]);
    assert.equal(screen.queryAllByText("Other or no result").length, 1);
    assert.equal(screen.queryAllByText("In progress").length, 0);
    assert.equal(screen.queryAllByText("Latest bar, or the bar you point at").length, 1);
    // One KPI and two tiles are "Right now"; two KPIs and one tile are "Selected range".
    assert.equal(screen.queryAllByText("Right now").length, 3);
    assert.equal(screen.queryAllByText("Selected range").length, 3);
    assert.equal(screen.queryByTestId("dashboard-outcomes-scope") === null, true);
    fireEvent.click(screen.getByRole("button", { name: "Outcomes" }));
    assert.equal(text("dashboard-outcomes-scope"), "Outcomes for this month");
});

test("A and D: the bar's hover card prints its range in the reporting zone and names the remainder", async (t) => {
    // The server's 4-hour window: its first 15-minute bucket holds 10 calls, 6 answered and 3 failed.
    await mountPage({ tz: "Asia/Karachi", fixClock: true, first: [6, 3, 1] });
    const card = screen.getByRole("heading", { name: "Real-Time Call Statistics" }).closest("div.rounded-2xl") as HTMLElement;
    const chart = card.querySelector("svg.w-full") as SVGElement;
    // The hover card places itself on the next animation frame; the test DOM has none.
    const frames = window as unknown as { requestAnimationFrame?: unknown; cancelAnimationFrame?: unknown };
    const framesBefore = { request: frames.requestAnimationFrame, cancel: frames.cancelAnimationFrame };
    frames.requestAnimationFrame = (run: (ms: number) => void) => setTimeout(() => run(0), 0);
    frames.cancelAnimationFrame = (id: ReturnType<typeof setTimeout>) => clearTimeout(id);
    t.after(() => {
        frames.requestAnimationFrame = framesBefore.request;
        frames.cancelAnimationFrame = framesBefore.cancel;
    });
    fireEvent.mouseMove(chart, { clientX: 10, clientY: 10 });
    // The first bucket is the 15 minutes from four hours before NOW, printed with New York clocks on one day.
    const bucketStart = NOW - 4 * 60 * 60 * 1000;
    const bucketEnd = bucketStart + 15 * 60 * 1000;
    const at = (ms: number) => new Date(ms).toLocaleTimeString([], { timeZone: ZONE, hour: "2-digit", minute: "2-digit" });
    await waitFor(() => assert.equal(screen.queryAllByText(`${at(bucketStart)}–${at(bucketEnd)}`).length, 1));
    assert.equal(screen.queryAllByText("Other or no result yet: 1").length, 1);
    assert.equal(screen.queryAllByText(/In progress at bucket close/).length, 0);
});
