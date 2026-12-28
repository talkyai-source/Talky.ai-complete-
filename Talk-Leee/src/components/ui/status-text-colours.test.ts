/**
 * The site opens in the light theme. A pale red, amber or green text needs its
 * own light-theme colour, or a failed action shows an error nobody can read.
 */
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { test } from "node:test";

/** Not shown to customers, or always on a dark panel. */
const EXCEPTIONS = new Set([
    // These pages answer "not found" today. Correct the colours before opening them.
    "src/app/email/page.tsx",
    "src/app/meetings/page.tsx",
    "src/app/reminders/page.tsx",
    "src/components/email/connector-warning.tsx",
    "src/components/email/send-email-modal.tsx",
    "src/components/email/send-history.tsx",
    "src/components/email/templates-panel.tsx",
    // Only the pages above ask for a connector, here and in the /connectors notice.
    "src/components/guards/route-guard.tsx",
    "src/app/connectors/page.tsx",
    // Wraps text that sets its own colour.
    "src/components/admin/suspension-state-provider.tsx",
    // The call panel is dark in both themes.
    "src/components/ui/voice-agent-popup.tsx",
]);
const PALE = /(?<![\w:-])text-(?:red|amber|emerald|green|yellow|orange|rose)-(?:50|100|200|300)\b/;

test("status text has a readable colour in the light theme", () => {
    const pale: string[] = [];
    for (const root of ["src/app", "src/components"]) {
        for (const entry of readdirSync(root, { recursive: true, encoding: "utf8" })) {
            const file = `${root}/${entry.replaceAll("\\", "/")}`;
            if (!file.endsWith(".tsx") || /\.(test|stories)\.tsx$/.test(file) || EXCEPTIONS.has(file)) continue;
            readFileSync(file, "utf8").split("\n").forEach((line, i) => { if (PALE.test(line)) pale.push(`${file}:${i + 1}`); });
        }
    }
    assert.deepEqual(pale, []);
});

/** Text on its own pale tint: the 600 shade falls short of 4.5:1 in the light theme. */
const FAINT_ON_TINT = /bg-(red|amber|emerald)-500\/10[^"'`]*(?<![\w:-])text-\1-600\b/;
/** An icon needs 3:1, which 600 gives. The switched-off pages are listed above. */
const ICONS_ONLY = new Set([
    "src/components/campaigns/rejected-inbound-calls-panel.tsx",
    "src/components/recordings/recording-media-controls.tsx",
    "src/lib/meetings-utils.ts",
    "src/lib/reminders-utils.ts",
]);

test("a status label is readable on its own tint", () => {
    const faint: string[] = [];
    for (const root of ["src/app", "src/components", "src/lib"]) {
        for (const entry of readdirSync(root, { recursive: true, encoding: "utf8" })) {
            const file = `${root}/${entry.replaceAll("\\", "/")}`;
            if (!/\.tsx?$/.test(file) || /\.(test|stories)\.tsx?$/.test(file) || EXCEPTIONS.has(file) || ICONS_ONLY.has(file)) continue;
            readFileSync(file, "utf8").split("\n").forEach((line, i) => { if (FAINT_ON_TINT.test(line)) faint.push(`${file}:${i + 1}`); });
        }
    }
    assert.deepEqual(faint, []);
});

test("the health label has a colour for the dark theme too", () => {
    const labels = readFileSync("src/components/ui/health-indicator.tsx", "utf8").match(/text: "[^"]+"/g) ?? [];
    assert.equal(labels.length, 3);
    for (const label of labels) assert.match(label, /text-\w+-700 dark:text-\w+-400/);
});

test("a wide billing table can be scrolled with the keyboard", () => {
    for (const file of ["src/components/billing/billing-overview.tsx", "src/components/billing/invoice-view.tsx"]) {
        const wide = readFileSync(file, "utf8").match(/<div [^>]*overflow-x-auto[^>]*>/g) ?? [];
        assert.equal(wide.length, 2, file);
        for (const box of wide) assert.match(box, /role="region" aria-label="[^"]+" tabIndex=\{0\}/, file);
    }
});
