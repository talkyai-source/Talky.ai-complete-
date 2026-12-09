import assert from "node:assert/strict";
import { test } from "node:test";
import { browserTimeZoneName, formatUtcDateLabel, formatZoneDateLabel, formatZoneRangeLabel, formatZoneTimeLabel, timezoneLabel, UTC_TIMEZONE_LABEL } from "./utc-date-label";

// Plan 3.7 Z3: a UTC day bucket prints its UTC date whatever the browser zone.

function withTimeZone(zone: string, run: () => void) {
    const before = process.env.TZ;
    process.env.TZ = zone;
    try {
        run();
    } finally {
        if (before === undefined) delete process.env.TZ;
        else process.env.TZ = before;
    }
}

test("a UTC day bucket prints its UTC date with the browser behind UTC", () => {
    withTimeZone("America/Los_Angeles", () => {
        // The local date of UTC midnight is the previous day here.
        assert.equal(new Date("2026-03-01").getDate(), 28);
        assert.equal(new Date("2026-03-01").toLocaleDateString("en-US", { month: "short", day: "numeric" }), "Feb 28");
        assert.equal(formatUtcDateLabel("2026-03-01"), "3/1/2026");
        assert.equal(formatUtcDateLabel(Date.parse("2026-03-01")), "3/1/2026");
        assert.equal(formatUtcDateLabel(new Date("2026-03-01T00:00:00Z")), "3/1/2026");
        assert.equal(browserTimeZoneName(), "America/Los_Angeles");
    });
});

test("a UTC day bucket prints its UTC date with the browser ahead of UTC", () => {
    withTimeZone("Asia/Tokyo", () => {
        // The local date of this UTC instant is the next day here.
        assert.equal(new Date("2026-03-01T23:30:00Z").getDate(), 2);
        assert.equal(formatUtcDateLabel("2026-03-01T23:30:00Z"), "3/1/2026");
        assert.equal(formatUtcDateLabel("2026-03-01"), "3/1/2026");
        assert.equal(formatUtcDateLabel("2026-03-01T10:00"), "3/1/2026");
        assert.equal(browserTimeZoneName(), "Asia/Tokyo");
    });
});

test("labels use the exact wording and an unreadable date prints nothing", () => {
    assert.equal(UTC_TIMEZONE_LABEL, "Timezone: UTC");
    assert.equal(timezoneLabel("Europe/London"), "Timezone: Europe/London");
    assert.equal(formatUtcDateLabel("not a date"), "");
});

test("a bucket instant prints its date in the zone it was cut in, whatever the browser zone", () => {
    // Midnight of 1 March in Asia/Karachi (UTC+5) is 19:00 UTC on 28 February.
    const karachiMidnight = Date.parse("2026-02-28T19:00:00Z");
    for (const browserZone of ["America/Los_Angeles", "Asia/Tokyo", "UTC"]) {
        withTimeZone(browserZone, () => {
            assert.equal(formatUtcDateLabel(karachiMidnight), "2/28/2026");
            assert.equal(formatZoneDateLabel(karachiMidnight, "Asia/Karachi"), "3/1/2026");
            assert.equal(formatZoneDateLabel(new Date(karachiMidnight), "UTC"), "2/28/2026");
        });
    }
    assert.equal(formatZoneDateLabel(Number.NaN, "Asia/Karachi"), "");
    assert.equal(formatZoneDateLabel(karachiMidnight, "Not/A_Zone"), "");
});

// DASH-01: a clock time and a range print in the named zone, never the browser's.
test("a clock time prints in the named zone, whatever the browser zone", () => {
    // 18:25:30 UTC on 9 Dec 2026 is 13:25:30 in New York and 23:25:30 in Karachi.
    const instant = Date.parse("2026-12-09T18:25:30Z");
    const expected = (zone: string, withSeconds: boolean) =>
        new Date(instant).toLocaleTimeString([], { timeZone: zone, hour: "2-digit", minute: "2-digit", ...(withSeconds ? { second: "2-digit" } : {}) });
    for (const browserZone of ["Asia/Karachi", "UTC"]) {
        withTimeZone(browserZone, () => {
            assert.equal(formatZoneTimeLabel(instant, "America/New_York"), expected("America/New_York", false));
            assert.equal(formatZoneTimeLabel(new Date(instant), "America/New_York", true), expected("America/New_York", true));
            assert.notEqual(formatZoneTimeLabel(instant, "America/New_York"), formatZoneTimeLabel(instant, "Asia/Karachi"));
            assert.notEqual(formatZoneTimeLabel(instant, "America/New_York"), formatZoneTimeLabel(instant, "UTC"));
            assert.equal(formatZoneTimeLabel(instant, "America/New_York", true).split(":").length, 3);
        });
    }
    assert.equal(formatZoneTimeLabel(Number.NaN, "UTC"), "");
    assert.equal(formatZoneTimeLabel(instant, "Not/A_Zone"), "");
});

test("a range carries no date on one calendar day and both dates when it crosses midnight in the zone", () => {
    const zone = "America/New_York";
    const time = (ms: number) => formatZoneTimeLabel(ms, zone);
    const date = (ms: number) => formatZoneDateLabel(ms, zone);
    // 14:00 to 16:00 New York on 9 Dec 2026 (19:00 to 21:00 UTC): one day.
    const sameStart = Date.parse("2026-12-09T19:00:00Z");
    const sameEnd = Date.parse("2026-12-09T21:00:00Z");
    // 20:00 NY on 9 Dec to 20:00 NY on 10 Dec: a 24-hour range, two dates.
    const crossStart = Date.parse("2026-12-10T01:00:00Z");
    const crossEnd = Date.parse("2026-12-11T01:00:00Z");
    for (const browserZone of ["Asia/Karachi", "UTC"]) {
        withTimeZone(browserZone, () => {
            assert.equal(formatZoneRangeLabel(sameStart, sameEnd, zone), `${time(sameStart)}–${time(sameEnd)}`);
            assert.equal(formatZoneRangeLabel(sameStart, sameEnd, zone).includes(date(sameStart)), false);
            assert.equal(formatZoneRangeLabel(crossStart, crossEnd, zone), `${date(crossStart)}, ${time(crossStart)} – ${date(crossEnd)}, ${time(crossEnd)}`);
            assert.notEqual(date(crossStart), date(crossEnd));
        });
    }
    // The same two instants are on one UTC day, so the zone decides, not the machine.
    assert.equal(formatZoneRangeLabel(crossStart, crossEnd, "UTC").includes(" – "), true);
    assert.equal(formatZoneRangeLabel(sameStart, sameEnd, "Not/A_Zone"), "");
});
