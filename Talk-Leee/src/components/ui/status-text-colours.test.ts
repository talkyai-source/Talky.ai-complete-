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
