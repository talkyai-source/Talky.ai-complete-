import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { PUBLIC_CONNECTORS } from "./public-connector-status";

// Source text of the dashboard page, read at run time (not imported: it is a
// client page that needs the whole app shell).
const page = readFileSync(path.join(process.cwd(), "src/app/connectors/page.tsx"), "utf8");
const block = page.slice(page.indexOf("const PROVIDERS"), page.indexOf("export default function"));
const cardNames = [...block.matchAll(/^\s+name: "([^"]+)"/gm)].map((m) => m[1]);

test("W5-T1 the public connector names equal the dashboard's card names, in the same order", () => {
    assert.ok(cardNames.length >= 5, `read the cards: ${cardNames.join(", ")}`);
    assert.deepEqual(PUBLIC_CONNECTORS.map((c) => c.name), cardNames);
});

test("W5-T1 the public list holds no connector the dashboard lacks", () => {
    for (const c of PUBLIC_CONNECTORS) assert.ok(cardNames.includes(c.name), `${c.name} is not a dashboard card`);
    assert.equal(new Set(PUBLIC_CONNECTORS.map((c) => c.name)).size, PUBLIC_CONNECTORS.length, "no duplicate");
});

test("W5-T2 each status follows owner decision O4", () => {
    const status = Object.fromEntries(PUBLIC_CONNECTORS.map((c) => [c.name, c.status]));
    assert.deepEqual(status, {
        "Google Calendar": "Limited",
        "Gmail": "Limited",
        // Not switched on in production (its card read "Unavailable" on 8 December 2026).
        "HubSpot": "Limited",
        "Google Drive": "Limited",
        "Salesforce": "Limited",
    });
});

test("a connector that is not switched on in production is not offered as ready", () => {
    const hubspot = PUBLIC_CONNECTORS.find((c) => c.name === "HubSpot")!;
    assert.notEqual(hubspot.status, "Available");
    // The dashboard card's own word, and the way to get it switched on.
    assert.match(hubspot.customerMust, /shows Unavailable until HubSpot is switched on for the service/);
    assert.match(hubspot.customerMust, /contact support/i);
    assert.doesNotMatch(hubspot.customerMust, /^Connect HubSpot under Connectors/);
});

test("W5-T2 the sentences promise no more than the dashboard cards", () => {
    for (const c of PUBLIC_CONNECTORS) {
        assert.ok(c.does.trim() && c.customerMust.trim(), `${c.name} has both sentences`);
        assert.doesNotMatch(c.does + c.customerMust, /recordings?|reminders?|sync|automate|workflow|appointment/i, c.name);
    }
    const cal = PUBLIC_CONNECTORS.find((c) => c.name === "Google Calendar")!;
    assert.match(cal.customerMust, /not by calls/i, "the calendar is not used by calls");
});

test("W5-T2 audit: CRM entries identify Business and prepaid eligibility, calendar and Drive say not by calls, and no entry names a Google account", () => {
    const get = (name: string) => PUBLIC_CONNECTORS.find((c) => c.name === name)!;
    for (const name of ["HubSpot", "Salesforce"]) {
        const c = get(name);
        assert.match(c.customerMust, /Business plan/i, `${name}: Business eligibility`);
        assert.match(c.customerMust, /prepaid AI minutes/i, `${name}: prepaid eligibility`);
        assert.match(c.customerMust, /connect/i, `${name}: connection required`);
    }
    for (const name of ["Google Calendar", "Google Drive"]) assert.match(get(name).customerMust, /not by calls/i, `${name}: used by the assistant, not by calls`);
    for (const c of PUBLIC_CONNECTORS) assert.doesNotMatch(c.customerMust, /Google account/i, `${c.name}: each card is its own connection`);
});
