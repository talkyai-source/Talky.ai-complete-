import assert from "node:assert/strict";
import test from "node:test";

import { extendedApi } from "@/lib/extended-api";

test("call analytics names the real outbound population by default", async () => {
    const originalFetch = globalThis.fetch;
    const urls: string[] = [];
    globalThis.fetch = (async (url: RequestInfo | URL) => {
        urls.push(String(url));
        return new Response(JSON.stringify({
            series: [],
            direction: "outbound",
            include_tests: false,
        }), { status: 200, headers: { "content-type": "application/json" } });
    }) as typeof fetch;

    try {
        const result = await extendedApi.getCallAnalytics();
        const url = new URL(urls[0]!);
        assert.equal(url.searchParams.get("direction"), "outbound");
        assert.equal(url.searchParams.get("include_tests"), "false");
        assert.equal(result.direction, "outbound");
        assert.equal(result.include_tests, false);
    } finally {
        globalThis.fetch = originalFetch;
    }
});

test("call analytics can request an explicit inbound population", async () => {
    const originalFetch = globalThis.fetch;
    const urls: string[] = [];
    globalThis.fetch = (async (url: RequestInfo | URL) => {
        urls.push(String(url));
        return new Response(JSON.stringify({
            series: [],
            direction: "inbound",
            include_tests: false,
        }), { status: 200, headers: { "content-type": "application/json" } });
    }) as typeof fetch;

    try {
        await extendedApi.getCallAnalytics(undefined, undefined, "day", "inbound", false);
        const url = new URL(urls[0]!);
        assert.equal(url.searchParams.get("direction"), "inbound");
        assert.equal(url.searchParams.get("include_tests"), "false");
    } finally {
        globalThis.fetch = originalFetch;
    }
});

test("the call window asks for window_hours with the zone and never sends from or to", async () => {
    const originalFetch = globalThis.fetch;
    const urls: string[] = [];
    globalThis.fetch = (async (url: RequestInfo | URL) => {
        urls.push(String(url));
        return new Response(JSON.stringify({
            series: [],
            timezone: "America/New_York",
            direction: "outbound",
            include_tests: false,
            window_hours: 4,
            bucket_minutes: 15,
            buckets: [],
        }), { status: 200, headers: { "content-type": "application/json" } });
    }) as typeof fetch;

    try {
        const result = await extendedApi.getCallWindow(4, "America/New_York");
        const url = new URL(urls[0]!);
        assert.equal(url.pathname.endsWith("/analytics/calls"), true);
        assert.equal(url.searchParams.get("window_hours"), "4");
        assert.equal(url.searchParams.get("tz"), "America/New_York");
        assert.equal(url.searchParams.get("direction"), "outbound");
        assert.equal(url.searchParams.get("include_tests"), "false");
        assert.equal(["hour", "day", "week", "month"].includes(url.searchParams.get("group_by") ?? ""), true);
        assert.equal(url.searchParams.has("from"), false);
        assert.equal(url.searchParams.has("to"), false);
        assert.equal(result.window_hours, 4);
    } finally {
        globalThis.fetch = originalFetch;
    }
});
