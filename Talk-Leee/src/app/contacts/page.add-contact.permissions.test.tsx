import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { dashboardApi } from "@/lib/dashboard-api";

// "Add contact" on the Contacts page needs campaigns:update, like the page's
// other contact changes (QA F1-21). It was still offered above the contact list
// to roles without it. Same harness as page.permissions.test.tsx.
const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
const nothing = () => null;
let permissionsQuery: { isSuccess: boolean; data?: { permissions: string[] } } = { isSuccess: false };
loader._load = function (id, ...args) {
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <>{children}</> };
    if (id.includes("components/campaigns/contact-lists")) return { ContactLists: nothing };
    if (id.includes("components/calls/lead-details-panel")) return { ContactCapturedDetails: nothing };
    if (id.includes("lib/queries/inbound-queries")) return { useEffectivePermissions: () => permissionsQuery };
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
afterEach(() => { cleanup(); mock.restoreAll(); permissionsQuery = { isSuccess: false }; });

const contact = {
    id: "lead-1", phone_number: "+447400123456", first_name: "Ann", last_name: "Lee", email: null,
    status: "pending", call_attempts: 0, last_call_result: null, created_at: "2026-11-01T00:00:00Z",
};
function load(query: typeof permissionsQuery, withContacts: boolean) {
    permissionsQuery = query;
    mock.method(dashboardApi, "listCampaigns", async () => ({ campaigns: [{ id: "camp-1", name: "Spring push", direction: "outbound" }] }));
    mock.method(dashboardApi, "listContacts", async () => withContacts ? { items: [contact], total: 1 } : { items: [], total: 0 });
    render(<Page />);
}
const addContact = () => screen.queryAllByRole("button", { name: /^Add contact$/ });

const WITHOUT_UPDATE: Array<[string, string[]]> = [
    ["read-only", ["campaigns:read", "inbound:read", "calls:read", "recordings:read", "analytics:read", "analytics:export", "tenants:read", "connectors:read"]],
    ["agent", ["campaigns:read", "inbound:read", "calls:create", "calls:read", "recordings:read", "analytics:read", "tenants:read"]],
    ["billing user", ["billing:read", "billing:update", "analytics:read", "analytics:export", "tenants:read"]],
];
const WITH_UPDATE: Array<[string, string[]]> = [
    ["user", ["campaigns:create", "campaigns:read", "campaigns:update", "campaigns:delete"]],
    ["campaign manager", ["campaigns:create", "campaigns:read", "campaigns:update", "campaigns:delete", "campaigns:admin"]],
];

for (const [role, permissions] of WITHOUT_UPDATE) {
    test(`the ${role} role sees the contact list without Add contact`, async () => {
        load({ isSuccess: true, data: { permissions } }, true);
        await screen.findAllByText("+447400123456", undefined, { timeout: SLOW });
        assert.equal(addContact().length, 0);
        assert.equal(screen.queryAllByRole("button", { name: /Add more contacts/ }).length, 0);
    });

    test(`the ${role} role on a campaign without contacts gets no Add contact`, async () => {
        load({ isSuccess: true, data: { permissions } }, false);
        await screen.findByText(/Your role can view contacts but not add them/, undefined, { timeout: SLOW });
        assert.equal(addContact().length, 0);
    });
}

for (const [role, permissions] of WITH_UPDATE) {
    test(`the ${role} role keeps Add contact above the contact list`, async () => {
        load({ isSuccess: true, data: { permissions } }, true);
        await screen.findAllByText("+447400123456", undefined, { timeout: SLOW });
        assert.equal(addContact().length, 1);
        assert.equal(screen.queryAllByRole("button", { name: /Add more contacts/ }).length, 1);
    });

    test(`the ${role} role keeps Add contact on a campaign without contacts`, async () => {
        load({ isSuccess: true, data: { permissions } }, false);
        await screen.findByText("Add a contact manually", undefined, { timeout: SLOW });
        assert.equal(addContact().length, 1);
    });
}

test("while the permissions are unknown, Add contact stays, like the page's other actions", async () => {
    load({ isSuccess: false }, true);
    await screen.findAllByText("+447400123456", undefined, { timeout: SLOW });
    assert.equal(addContact().length, 1);
    assert.equal(screen.queryAllByRole("button", { name: /Add more contacts/ }).length, 1);
});
