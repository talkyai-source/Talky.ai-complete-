/**
 * B-15: the mapper's Import button says how many contacts will be added. A number
 * that appears twice in the file is added once, so it is counted once.
 */
import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { CsvImportMapper, importableContacts } from "@/components/contacts/csv-import-mapper";
import { leadDetailsApi, type ImportPreview } from "@/lib/lead-details-api";
import { csvFile } from "@/test-utils/phone-fixtures";

const SLOW = 15_000;
afterEach(() => { cleanup(); mock.restoreAll(); });

const base: ImportPreview = { headers: { Phone: "phone_number" }, dial_column: "Phone", unmapped: [], total_rows: 3, valid_rows: 3, issues: [], duplicates_in_file: [], sample: [] };
const A = "+442079460131", B = "+442079460132";
const repeated: ImportPreview = {
    ...base,
    duplicates_in_file: [{ row: 3, first_seen_row: 2, key: "079460131" }],
    normalized_rows: [{ row: 2, phone_number: A }, { row: 3, phone_number: A }, { row: 4, phone_number: B }],
};

test("three valid rows with one repeated number: the button says 2 contacts", async () => {
    mock.method(leadDetailsApi, "previewImport", async () => repeated);
    const { container } = render(<CsvImportMapper onConfirm={() => {}} />);
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [csvFile(`Phone\n${A}\n${A}\n${B}`)] } });
    await screen.findByRole("button", { name: /Import 2 contacts$/ }, { timeout: SLOW });
    assert.equal(screen.queryByRole("button", { name: /Import 3 contacts$/ }), null);
    assert.ok(screen.getByText(/more than once in this file/));
});

test("every row is the same number: the button says 1 contact", () => {
    assert.equal(importableContacts({ ...base, normalized_rows: [2, 3, 4].map((row) => ({ row, phone_number: A })) }), 1);
});

test("a repeated row that also has a problem is not taken off twice", () => {
    // Row 3 repeats row 2 and has a bad email, so the server already left it out of valid_rows.
    const preview: ImportPreview = { ...repeated, valid_rows: 2, issues: [{ row: 3, field: "email", value: "x", reason: "email looks invalid" }] };
    assert.equal(importableContacts(preview), 2);
});

test("a row with no usable number is not counted", () => {
    const preview: ImportPreview = { ...base, valid_rows: 2, issues: [{ row: 4, field: "phone_number", value: "abc", reason: "Not a valid phone number." }], normalized_rows: [{ row: 2, phone_number: A }, { row: 3, phone_number: B }, { row: 4, phone_number: null }] };
    assert.equal(importableContacts(preview), 2);
});

test("without per-row numbers, or with a cut issue list, the server's own figure is used", () => {
    assert.equal(importableContacts(base), 3);
    const cut: ImportPreview = { ...repeated, valid_rows: 300, issues: Array.from({ length: 200 }, (_, i) => ({ row: i + 10, field: "email", value: "x", reason: "email looks invalid" })) };
    assert.equal(importableContacts(cut), 300);
});
