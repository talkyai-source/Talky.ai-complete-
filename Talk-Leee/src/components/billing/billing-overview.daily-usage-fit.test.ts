import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";

// Source-text guard for a layout measured in the browser (the chart cannot be laid out in the test DOM).
// The Daily Usage chart shows 30 day bars in one row inside a box that hides what does not fit.
// On a 360 px phone the box leaves 276 px for the row; on 390 px, 306 px. Each bar is at least 4 px wide.
// With an 8 px space between bars the row needed 30 * 4 + 29 * 8 = 352 px, so the latest days were cut off.
// Run from the frontend package folder (as npm test does).
const source = readFileSync(path.join(process.cwd(), "src/components/billing/billing-overview.tsx"), "utf8");
const row = /<div className="([^"]*)">\s*\{daily\.map\(/.exec(source)?.[1] ?? "";
const SPACE_PX: Record<string, number> = { "gap-0.5": 2, "gap-1": 4, "gap-1.5": 6, "gap-2": 8 };

test("the 30 day bars fit the chart box on a 360 px phone", () => {
    assert.notEqual(row, "", "the row of day bars was found");
    const classes = row.split(/\s+/);
    // The class without a breakpoint prefix is the one a phone gets.
    const phoneGap = classes.find((name) => name in SPACE_PX);
    assert.ok(phoneGap, `a known space class is set on the row: ${row}`);
    const needed = 30 * 4 + 29 * SPACE_PX[phoneGap!];
    assert.ok(needed <= 276, `30 bars need ${needed} px with ${phoneGap}; the box has 276 px at 360 px wide`);
});

test("from 640 px the bars keep the wider space they had", () => {
    assert.match(row, /(^|\s)sm:gap-2(\s|$)/);
});
