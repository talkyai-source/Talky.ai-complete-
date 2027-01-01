/**
 * Shared smart CSV parser for contact / lead imports.
 *
 * ONE parser used by BOTH the campaign SmartCsvImport modal and the global
 * /contacts page, so real-world exports (Retell, HubSpot, …) work everywhere:
 *   - skips title/metadata preamble rows above the real header,
 *   - fuzzy-matches columns ("To Number (E.164)", "Raw Mobile No", "Full Name",
 *     "Company Name", …) while excluding look-alikes ("Phone Valid",
 *     "Email Valid", "Extra Emails"),
 *   - splits a "Full Name" column into first/last when explicit columns are absent,
 *   - captures Company.
 */

export type ContactRow = {
    phone: string;
    mobile_number: string;
    business_number: string;
    first_name: string;
    last_name: string;
    full_name: string;
    email: string;
    company: string;
    job_title: string;
    best_time_to_call: string;
    timezone: string;
    calling_notes: string;
    preferred_contact_method: string;
    do_not_call: string;
    /** 1-based line in the user's ORIGINAL file where this row starts (the
     *  header, preamble and blank lines all count), so every row error can
     *  name the row the user sees in their own file, not the cleaned one. */
    source_row: number;
    /** Columns this reader does not recognise, kept under the customer's own
     *  heading so the import can store them as custom fields (the mapper tells
     *  the customer nothing is discarded). Absent when there are none. */
    extras?: Record<string, string>;
};

export type ContactCsvParse = {
    /** Index of the detected header row within the parsed grid. */
    headerRow: number;
    /** The detected header row's cells (for display / diagnostics). */
    headers: string[];
    /** Parsed data rows (everything after the header row). */
    rows: ContactRow[];
    /** False when no phone-like column could be located anywhere. */
    phoneFound: boolean;
};

/** CSV text → grid of cells, respecting double-quoted values. Drops rows that
 *  are entirely empty (e.g. the blank separator line under a preamble). */
export function parseCsvGrid(text: string): string[][] {
    return parseCsvGridWithLines(text).map((r) => r.cells);
}

/** Like {@link parseCsvGrid} but each row also carries the 1-based line of the
 *  original text where it starts (a quoted cell may span several lines). */
export function parseCsvGridWithLines(text: string): Array<{ cells: string[]; line: number }> {
    const rows: Array<{ cells: string[]; line: number }> = [];
    let row: string[] = [];
    let field = "";
    let inQuotes = false;
    let line = 1;
    let rowLine = 1;
    for (let i = 0; i < text.length; i++) {
        const c = text[i];
        if (inQuotes) {
            if (c === '"') {
                if (text[i + 1] === '"') { field += '"'; i++; } else inQuotes = false;
            } else {
                if (c === "\n") line++;
                field += c;
            }
        } else if (c === '"') inQuotes = true;
        else if (c === ",") { row.push(field); field = ""; }
        else if (c === "\r") { /* skip */ }
        else if (c === "\n") {
            row.push(field); rows.push({ cells: row, line: rowLine }); row = []; field = "";
            line++; rowLine = line;
        }
        else field += c;
    }
    if (field.length || row.length) { row.push(field); rows.push({ cells: row, line: rowLine }); }
    return rows.filter((r) => r.cells.some((c) => c.trim() !== ""));
}

/** Map a header row's cells to column indices by fuzzy substring match. */
export function mapHeaders(headers: string[]) {
    const norm = headers.map((h) => h.trim().toLowerCase().replace(/[\s_\-().]/g, ""));
    // Substring match by priority (earlier candidate wins); `exclude` skips
    // look-alike columns like "Phone Valid", "Email Status", "Extra Emails".
    const findBy = (cands: string[], exclude: string[] = []) => {
        for (const cand of cands) {
            const i = norm.findIndex(
                (h) => h.includes(cand) && !exclude.some((x) => h.includes(x)),
            );
            if (i >= 0) return i;
        }
        return -1;
    };
    const fullByWords = findBy(["fullname", "contactname", "customername", "leadname"]);
    return {
        phone: findBy(
            ["primaryphone", "dialnumber", "e164", "tonumber", "phonenumber",
             "phone", "contactno", "telephone", "tel", "number"],
            ["valid", "status", "type", "count", "email", "mobile", "cell",
             "business", "office", "work"],
        ),
        mobile: findBy(
            ["mobilenumber", "mobileno", "mobilephone", "cellphone", "mobile", "cell"],
            ["valid", "status", "type", "count"],
        ),
        businessNumber: findBy(
            ["businessnumber", "businessphone", "workphone", "worknumber",
             "officephone", "officenumber", "landline"],
            ["valid", "status", "type", "count"],
        ),
        first: findBy(["firstname", "givenname", "forename", "fname"]),
        // "fullname" contains the letters "lname": a Full Name column is never the last-name column.
        last: findBy(["lastname", "surname", "familyname", "lname"], ["fullname"]),
        // A bare "Name" / "Customer" column is the most common heading of all.
        // It is matched whole, never as a substring, so "Company Name" and
        // "File name" are not taken for a person.
        full: fullByWords >= 0
            ? fullByWords
            : norm.findIndex((h) => ["name", "customer", "client", "clientname", "person"].includes(h)),
        email: findBy(["emailaddress", "email"], ["valid", "status", "extra", "secondary"]),
        company: findBy(["companyname", "company", "organization", "organisation", "business", "accountname"]),
        jobTitle: findBy(["jobtitle", "jobrole", "position", "role", "title"]),
        bestTimeToCall: findBy(["besttimetocall", "callinghours", "callwindow", "preferredtime", "calltime", "availability"]),
        timezone: findBy(["timezone", "tz"]),
        callingNotes: findBy(["callingnotes", "callnotes", "contactnotes", "notes", "comments", "remarks", "background"]),
        preferredContactMethod: findBy(["preferredcontactmethod", "preferredcontact", "contactmethod", "contactpreference"]),
        doNotCall: findBy(["donotcall", "dnc", "optout", "optedout", "unsubscribe"]),
    };
}

/** Real exports (Retell, HubSpot, …) often put a title/metadata preamble above
 *  the header row. Scan the first rows and pick the first that actually looks
 *  like a header — has a phone column AND a name column. */
export function findHeaderRow(grid: string[][]): number {
    for (let i = 0; i < Math.min(grid.length, 15); i++) {
        const m = mapHeaders(grid[i]);
        if ((m.phone >= 0 || m.mobile >= 0) && (m.first >= 0 || m.last >= 0 || m.full >= 0)) return i;
    }
    return 0;
}

/** Parse contact rows from raw CSV text: skips preamble, fuzzy-maps columns,
 *  splits Full Name, captures company. `phoneFound=false` means no phone column
 *  was located (caller should surface a header error). */
export function parseContactsCsv(text: string): ContactCsvParse {
    const gridWithLines = parseCsvGridWithLines(text);
    const grid = gridWithLines.map((r) => r.cells);
    if (grid.length === 0) {
        return { headerRow: 0, headers: [], rows: [], phoneFound: false };
    }
    const headerRow = findHeaderRow(grid);
    const headers = grid[headerRow] ?? [];
    const m = mapHeaders(headers);
    // "Name;Phone" is one cell to this reader, and the word "phone" inside it
    // would pass for a phone column; it is a semicolon file, not a phone column.
    if (semicolonFileMessage(headers) || (m.phone < 0 && m.mobile < 0)) {
        return { headerRow, headers, rows: [], phoneFound: false };
    }
    const used = new Set<number>(Object.values(m).filter((i) => i >= 0));
    const reserved = new Set(["phone_number", "full_name", "first_name", "last_name", "email",
        "company_name", "mobile_number", "business_number", "job_title", "best_time_to_call",
        "timezone", "calling_notes", "preferred_contact_method", "do_not_call"]);
    const extraCols: Array<{ index: number; header: string }> = [];
    headers.forEach((h, index) => {
        const header = h.trim();
        if (used.has(index) || !header || reserved.has(header.toLowerCase())) return;
        if (extraCols.some((c) => c.header.toLowerCase() === header.toLowerCase())) return;
        extraCols.push({ index, header });
    });
    const rows: ContactRow[] = gridWithLines.slice(headerRow + 1).map(({ cells: r, line }) => {
        let first = m.first >= 0 ? (r[m.first] ?? "").trim() : "";
        let last = m.last >= 0 ? (r[m.last] ?? "").trim() : "";
        // No explicit first/last but a Full Name column → split it.
        if (!first && !last && m.full >= 0) {
            const parts = (r[m.full] ?? "").trim().split(/\s+/).filter(Boolean);
            first = parts[0] ?? "";
            last = parts.slice(1).join(" ");
        }
        const fullName = m.full >= 0
            ? (r[m.full] ?? "").trim()
            : [first, last].filter(Boolean).join(" ");
        const mobile = m.mobile >= 0 ? (r[m.mobile] ?? "").trim() : "";
        const extras: Record<string, string> = {};
        for (const { index, header } of extraCols) {
            const v = (r[index] ?? "").trim();
            if (v) extras[header] = v;
        }
        return {
            ...(Object.keys(extras).length ? { extras } : {}),
            phone: (m.phone >= 0 ? (r[m.phone] ?? "") : mobile).trim(),
            mobile_number: mobile,
            business_number: m.businessNumber >= 0 ? (r[m.businessNumber] ?? "").trim() : "",
            first_name: first,
            last_name: last,
            full_name: fullName,
            email: m.email >= 0 ? (r[m.email] ?? "").trim() : "",
            company: m.company >= 0 ? (r[m.company] ?? "").trim() : "",
            job_title: m.jobTitle >= 0 ? (r[m.jobTitle] ?? "").trim() : "",
            best_time_to_call: m.bestTimeToCall >= 0 ? (r[m.bestTimeToCall] ?? "").trim() : "",
            timezone: m.timezone >= 0 ? (r[m.timezone] ?? "").trim() : "",
            calling_notes: m.callingNotes >= 0 ? (r[m.callingNotes] ?? "").trim() : "",
            preferred_contact_method: m.preferredContactMethod >= 0 ? (r[m.preferredContactMethod] ?? "").trim() : "",
            do_not_call: m.doNotCall >= 0 ? (r[m.doNotCall] ?? "").trim() : "",
            source_row: line,
        };
    }).filter((r) => r.phone || r.first_name || r.last_name);
    return { headerRow, headers, rows, phoneFound: true };
}

/** Said when a file uses ";" between columns (some Excel settings), which this
 *  reader and the server read as one column. Null when that is not the case. */
export const SEMICOLON_FILE_MESSAGE =
    'This file uses semicolons between columns (some Excel settings do this). Please save it again as "CSV (Comma delimited)" and choose it again.';

export function semicolonFileMessage(headers: string[]): string | null {
    return headers.length === 1 && headers[0].includes(";") ? SEMICOLON_FILE_MESSAGE : null;
}
