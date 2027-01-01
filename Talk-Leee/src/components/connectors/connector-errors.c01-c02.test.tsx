/**
 * C-01: a refused disconnect shows its message in the page and raises no
 * second pop-up notification.
 * C-02: an answer the app could not read (schema validation) never prints the
 * validation dump; the existing "Please retry." shows. A real server message
 * is shown unchanged.
 */
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";
import React from "react";
import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";
import { Mail } from "lucide-react";
import { z } from "zod";
import { ConnectorCard } from "@/components/connectors/connector-card";
import { SalesforceSettingsPanel } from "@/components/connectors/salesforce-settings";
import { ApiClientError } from "@/lib/http-client";
import { notificationsStore } from "@/lib/notifications";
import { renderWithQueryClient } from "@/test-utils/render";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const previousFetch = globalThis.fetch;
let answer: (path: string, method: string) => Response;

beforeEach(() => {
    notificationsStore.setIdentity({ tenantId: "connectors", userId: "someone" });
    globalThis.fetch = (async (url: RequestInfo | URL, init?: RequestInit) => answer(String(url), init?.method ?? "GET")) as typeof fetch;
});
afterEach(() => { cleanup(); globalThis.fetch = previousFetch; notificationsStore.setIdentity(null); });

const settle = async (rounds = 8) => { for (let round = 0; round < rounds; round += 1) await act(async () => { await new Promise((resolve) => setTimeout(resolve, 15)); }); };
const validationError = () => { const r = z.object({ connected: z.boolean() }).safeParse({}); if (r.success) throw new Error("expected a validation error"); return r.error; };
const RAW = /invalid_type|"expected"|"code"/;

async function disconnect() {
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Disconnect" })); });
    const dialog = screen.getByRole("dialog");
    await act(async () => { fireEvent.click(within(dialog).getByRole("button", { name: "Disconnect" })); });
    await settle();
}
const card = (extra: Record<string, unknown> = {}) => React.createElement(ConnectorCard, { type: "email", name: "Email", description: "Connect inboxes", icon: Mail, status: "connected", ...extra });

test("C-01: a refused disconnect shows the server's message in the page and raises no pop-up", async () => {
    answer = (path, method) => method === "POST" && path.includes("/connectors/email/disconnect")
        ? json({ error: { code: "server_error", message: "The connection could not be removed.", details: null, request_id: "r" } }, 500)
        : json({ items: [] });
    renderWithQueryClient(card());
    await disconnect();
    const text = document.body.textContent ?? "";
    assert.equal(text.split("The connection could not be removed.").length - 1, 1, text);
    assert.equal(screen.queryByRole("dialog") === null, true, "the confirmation window stays open with a second copy");
    assert.deepEqual(notificationsStore.getSnapshot().notifications.map((n) => n.title), []);
});

test("C-02: an unreadable answer to a connector card action shows no raw text", async () => {
    renderWithQueryClient(card({ disconnectConnector: async () => { throw validationError(); } }));
    await disconnect();
    const inline = document.body.textContent ?? "";
    assert.equal(RAW.test(inline), false, inline);
    assert.equal(inline.includes("Please retry."), true, inline);
});

test("C-02: a real server message on a connector card action is shown unchanged", async () => {
    renderWithQueryClient(card({ disconnectConnector: async () => { throw new ApiClientError({ status: 409, code: "conflict", message: "This connector is in use by a running campaign.", url: "u", method: "POST" }); } }));
    await disconnect();
    assert.equal((document.body.textContent ?? "").includes("This connector is in use by a running campaign."), true);
});

test("C-02: an incomplete Salesforce settings answer shows 'Please retry.' and no raw text", async () => {
    answer = (path) => path.includes("/connectors/salesforce/settings") ? json({ server_configured: true }) : json({ items: [], campaigns: [] });
    renderWithQueryClient(<SalesforceSettingsPanel connected />);
    // The read is tried twice, one second apart, before it is reported.
    await settle(140);
    const text = document.body.textContent ?? "";
    assert.equal(RAW.test(text), false, text);
    assert.equal(text.includes("Please retry."), true, text);
});

test("C-02: a real server message for the Salesforce settings read is shown unchanged", async () => {
    answer = (path) => path.includes("/connectors/salesforce/settings")
        ? json({ error: { code: "salesforce_unavailable", message: "Salesforce did not answer. Try again in a few minutes.", details: null, request_id: "r" } }, 502)
        : json({ items: [], campaigns: [] });
    renderWithQueryClient(<SalesforceSettingsPanel connected />);
    // The read is tried twice, one second apart, before it is reported.
    await settle(140);
    assert.equal((document.body.textContent ?? "").includes("Salesforce did not answer. Try again in a few minutes."), true, document.body.textContent ?? "");
});
