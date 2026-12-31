import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";

// Source-text guard for a layout measured in the browser (the row cannot be laid out in the test DOM).
// Each notification type on Settings has three controls of 220 px (Enabled, priority, routing) in one row from
// 640 px. That row needs 684 px. At 768 px the card leaves 620 px, so the row spilled out of the card and the
// description beside it was squeezed to one word per line. The controls may now wrap onto a second line.
// Run from the frontend package folder (as npm test does).
const source = readFileSync(path.join(process.cwd(), "src/app/settings/page.tsx"), "utf8");
const start = source.indexOf("{notificationTypes.map((type) => (");
const block = source.slice(start, source.indexOf("ariaLabel={`Enable ${type} notifications`}", start));
const controls = /<div className="(flex flex-col gap-3 sm:flex-row[^"]*)">\s*<div className="flex items-center justify-between gap-3/.exec(block)?.[1] ?? "";

test("the three controls of a notification type may wrap instead of leaving the card", () => {
    assert.notEqual(start, -1, "the notification rows were found");
    assert.notEqual(controls, "", "the controls row was found");
    assert.match(controls, /(^|\s)sm:flex-wrap(\s|$)/);
});

test("each control keeps its 220 px width from 640 px", () => {
    const widths = source.slice(start).match(/sm:w-\[220px\]/g) ?? [];
    assert.equal(widths.length, 3);
});
