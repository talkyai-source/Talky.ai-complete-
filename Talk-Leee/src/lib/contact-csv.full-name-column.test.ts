import assert from "node:assert/strict";
import { test } from "node:test";

import { mapHeaders, parseContactsCsv } from "@/lib/contact-csv";
import { buildContactsUpload } from "@/lib/contact-upload-csv";

// The Contacts page shows this header as the format to use (src/app/contacts/page.tsx, "CSV Format").
const PAGE_HEADER = "phone_number,full_name,email,company_name";

test("a full_name column is not taken for the last-name column", () => {
    const columns = mapHeaders(PAGE_HEADER.split(","));
    assert.equal(columns.full, 1);
    assert.equal(columns.last, -1);
    assert.equal(columns.first, -1);
});

test("the page's own header gives a first name and a last name for every row", () => {
    const parsed = parseContactsCsv(`${PAGE_HEADER}\n+14155552000,Ada Example,ada@example.com,Example Co\n+14155552001,Mary Ann Sample,,Example Co\n+14155552002,Cher,,\n`);
    assert.deepEqual(
        parsed.rows.map((row) => [row.first_name, row.last_name, row.full_name]),
        [["Ada", "Example", "Ada Example"], ["Mary", "Ann Sample", "Mary Ann Sample"], ["Cher", "", "Cher"]],
    );
});

test("'Full Name' and 'Contact Full Name' headings behave the same way", () => {
    for (const heading of ["Full Name", "Contact Full Name", "FULL_NAME"]) {
        const parsed = parseContactsCsv(`Phone,${heading}\n+14155552000,Ada Example\n`);
        assert.deepEqual([parsed.rows[0]?.first_name, parsed.rows[0]?.last_name], ["Ada", "Example"], heading);
    }
});

test("real last-name headings are still found, also beside a full-name column", () => {
    for (const heading of ["Last Name", "last_name", "Surname", "Family Name", "LName"]) {
        assert.equal(mapHeaders(["Phone", "First Name", heading]).last, 2, heading);
    }
    const parsed = parseContactsCsv("Phone,Full Name,First Name,Last Name\n+14155552000,Ada Example,Ada,Example\n");
    assert.deepEqual([parsed.rows[0]?.first_name, parsed.rows[0]?.last_name, parsed.rows[0]?.full_name], ["Ada", "Example", "Ada Example"]);
});

test("the file sent to the server carries the split name", () => {
    const parsed = parseContactsCsv(`${PAGE_HEADER}\n+14155552000,Ada Example,ada@example.com,Example Co\n`);
    const { csv } = buildContactsUpload(parsed.rows.map((row) => ({ numbers: { e164: row.phone, mobile_e164: "", business_e164: "" }, row })));
    const [head, line] = csv.trim().split(/\r?\n/);
    const cells = Object.fromEntries(head.split(",").map((name, index) => [name, line.split(",")[index]]));
    assert.equal(cells.first_name, "Ada");
    assert.equal(cells.last_name, "Example");
    assert.equal(cells.full_name, "Ada Example");
});
