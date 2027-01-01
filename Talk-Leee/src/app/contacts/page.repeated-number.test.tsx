/**
 * B-08: a number that appears twice inside one import file is a duplicate, not a
 * failure. The first copy is imported; the second is counted under "Duplicates".
 */
import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";

import { dashboardApi } from "@/lib/dashboard-api";
import { extendedApi, type BulkImportResponse } from "@/lib/extended-api";
import { BAD_NUMBER, UK_NATIONAL, chooseUnitedKingdom, csvFile } from "@/test-utils/phone-fixtures";
import { fillContactPermission } from "@/test-utils/contact-permission";

const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
const nothing = () => null;
loader._load = function (id, ...args) {
    if (id.includes("lib/queries/inbound-queries")) return { useEffectivePermissions: () => ({ isSuccess: false, data: undefined }) };
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <>{children}</> };
    if (id.includes("components/campaigns/contact-lists")) return { ContactLists: nothing };
    if (id.includes("components/calls/lead-details-panel")) return { ContactCapturedDetails: nothing };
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
afterEach(() => { cleanup(); mock.restoreAll(); });

async function importFile(lines: string[], response: BulkImportResponse, button: RegExp) {
    mock.method(dashboardApi, "listCampaigns", async () => ({ campaigns: [{ id: "camp-1", name: "Spring push", direction: "outbound" }] }));
    mock.method(dashboardApi, "listContacts", async () => ({ items: [], total: 1 }));
    mock.method(extendedApi, "uploadCSV", async () => response);
    render(<Page />);
    fireEvent.click(await screen.findByRole("button", { name: /Add more contacts/ }, { timeout: SLOW }));
    await screen.findByText("Add more contacts", { selector: "h3" }, { timeout: SLOW });
    fireEvent.change(document.getElementById("contacts-csv-file") as HTMLInputElement, { target: { files: [csvFile(lines.join("\n"))] } });
    await screen.findAllByTestId("contacts-preview-row", undefined, { timeout: SLOW });
    await chooseUnitedKingdom("contacts-import-country");
    const upload = await screen.findByRole("button", { name: button }, { timeout: SLOW });
    fillContactPermission();
    fireEvent.click(upload);
    const results = await screen.findByTestId("contacts-import-results", undefined, { timeout: SLOW });
    return (label: string) => within(results).getByText(label).previousElementSibling?.textContent;
}

test("a number repeated in the file is counted under Duplicates, not Failed", async () => {
    const total = await importFile(
        ["Phone,First Name", `${UK_NATIONAL},Ann`, `${UK_NATIONAL},Ann again`, "07400 123457,Bob"],
        { total_rows: 2, imported: 2, failed: 0, duplicates_skipped: 0, errors: [] },
        /Upload 2 contacts/,
    );
    assert.equal(total("Total Rows"), "3");
    assert.equal(total("Imported"), "2");
    assert.equal(total("Duplicates"), "1");
    assert.equal(total("Failed"), "0");
});

test("a repeat, a bad number and a duplicate found by the server are each counted once, in their own total", async () => {
    const total = await importFile(
        ["Phone,First Name", `${UK_NATIONAL},Ann`, `${UK_NATIONAL},Ann again`, `${BAD_NUMBER},Bad`, "07400 123457,Bob"],
        { total_rows: 2, imported: 1, failed: 0, duplicates_skipped: 1, errors: [] },
        /Upload 2 contacts/,
    );
    assert.equal(total("Total Rows"), "4");
    assert.equal(total("Imported"), "1");
    assert.equal(total("Duplicates"), "2");
    assert.equal(total("Failed"), "1");
});
