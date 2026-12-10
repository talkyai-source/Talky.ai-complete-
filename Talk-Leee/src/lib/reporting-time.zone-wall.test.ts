import assert from "node:assert/strict";
import { test } from "node:test";
import { zoneWallTimeMs, zoneWallTimeValue } from "./reporting-time";

// DASH-01: the Custom range inputs read and write wall time in the reporting zone.

test("a wall time round-trips through the instant in New York and Karachi", () => {
    for (const zone of ["America/New_York", "Asia/Karachi"]) {
        for (const wall of ["2026-12-09T14:25", "2026-07-01T00:00", "2026-03-01T23:45"]) {
            const ms = zoneWallTimeMs(wall, zone);
            assert.notEqual(ms, null);
            assert.equal(zoneWallTimeValue(ms as number, zone), wall);
        }
    }
    // 14:25 in New York (UTC-5 in December) is 19:25 UTC.
    assert.equal(zoneWallTimeMs("2026-12-09T14:25", "America/New_York"), Date.parse("2026-12-09T19:25:00Z"));
    assert.equal(zoneWallTimeMs("2026-12-09T14:25", "Asia/Karachi"), Date.parse("2026-12-09T09:25:00Z"));
});

test("the same wall time is a different instant each side of a New York daylight-saving change", () => {
    // DST began 8 March 2026 at 02:00: before it UTC-5, after it UTC-4.
    const before = zoneWallTimeMs("2026-03-07T12:00", "America/New_York");
    const after = zoneWallTimeMs("2026-03-09T12:00", "America/New_York");
    assert.equal(before, Date.parse("2026-03-07T17:00:00Z"));
    assert.equal(after, Date.parse("2026-03-09T16:00:00Z"));
    assert.equal(zoneWallTimeValue(before as number, "America/New_York"), "2026-03-07T12:00");
    assert.equal(zoneWallTimeValue(after as number, "America/New_York"), "2026-03-09T12:00");
});

test("a wall time that cannot be read gives null", () => {
    assert.equal(zoneWallTimeMs("", "America/New_York"), null);
    assert.equal(zoneWallTimeMs("not a date", "America/New_York"), null);
    assert.equal(zoneWallTimeMs("2026-12-09T14:25", "Not/A_Zone"), null);
});

test("an instant or a zone that cannot be used gives an empty value instead of throwing", () => {
    assert.equal(zoneWallTimeValue(Number.NaN, "America/New_York"), "");
    assert.equal(zoneWallTimeValue(Date.parse("2026-12-09T19:25:00Z"), "Not/A_Zone"), "");
});
