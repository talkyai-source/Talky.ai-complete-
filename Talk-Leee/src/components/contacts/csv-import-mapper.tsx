"use client";

/**
 * Look at the file before it becomes 4,000 live dials.
 *
 * goals.md §11 asks for column mapping, row-level validation failures and a
 * duplicate merge/skip decision. All three are things a person needs to SEE
 * first, so this is a preview step that writes nothing: upload, check what we
 * understood, fix anything wrong, then import.
 *
 * An importer that decides all this silently is how a campaign ends up dialling
 * a column of postcodes.
 *
 * WHAT IT SHOWS, AND WHY
 * -----------------------
 *   mapping      every column with our guess beside it. An UNMAPPED column is
 *                shown prominently and is NOT an error — it is kept verbatim in
 *                custom_fields. Losing a column silently is worse than not
 *                understanding it.
 *   issues       per row, per field, with the reason. A 4,000-row file with
 *                nine bad numbers should import 3,991 and tell you about nine.
 *   duplicates   same person twice in one file, by phone or email. Never by
 *                name — two Michael Smiths at two companies are two people.
 */
import { useCallback, useRef, useState } from "react";
import {
    AlertTriangle,
    CheckCircle2,
    Download,
    FileSpreadsheet,
    Loader2,
    Upload,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { InfoTip } from "@/components/ui/info-tip";
import { DefaultCountrySelect } from "@/components/contacts/default-country-select";
import { leadDetailsApi, type ImportPreview } from "@/lib/lead-details-api";
import { mapHeaders } from "@/lib/contact-csv";
import { SAMPLE_CSV_FILENAME, SAMPLE_CSV_HELP, buildSampleCsv } from "@/lib/contact-sample-csv";
import { PHONE_HELP_TEXT, type CountrySelection } from "@/lib/phone-number";

/** The server cuts its issue list at this many entries. */
const ISSUE_LIST_LIMIT = 200;

/**
 * How many contacts the import will add: rows without a problem, each number
 * counted once (the import keeps the first copy of a repeated number). When the
 * server sent no per-row numbers, or its issue list is cut, its own valid_rows
 * figure is used.
 */
export function importableContacts(preview: ImportPreview): number {
    const rows = preview.normalized_rows;
    if (!Array.isArray(rows) || preview.issues.length >= ISSUE_LIST_LIMIT) return preview.valid_rows;
    const withProblem = new Set(preview.issues.map((issue) => issue.row));
    const numbers = new Set<string>();
    for (const row of rows) if (row.phone_number && !withProblem.has(row.row)) numbers.add(row.phone_number);
    return Math.min(numbers.size, preview.valid_rows);
}

export function CsvImportMapper({
    onConfirm,
    busy: importing = false,
}: {
    /** Called with the file and the chosen default country once the user has
     *  seen the preview and accepted it. The contacts page sends it through
     *  the SAME upload path as the upload card's Upload button. */
    onConfirm?: (file: File, country: CountrySelection) => void;
    /** True while the page is sending a file through that path. */
    busy?: boolean;
}) {
    const inputRef = useRef<HTMLInputElement | null>(null);
    const [file, setFile] = useState<File | null>(null);
    const [preview, setPreview] = useState<ImportPreview | null>(null);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);
    // "Default country" for this entry point: starts empty, applies only to
    // numbers without "+", never stored between visits.
    const [country, setCountry] = useState<CountrySelection>("");

    const analyse = useCallback(async (f: File) => {
        setBusy(true);
        setError(null);
        setPreview(null);
        try {
            setPreview(await leadDetailsApi.previewImport(f));
            setFile(f);
        } catch (e) {
            setError(e instanceof Error ? e.message : "Couldn't read that file.");
        } finally {
            setBusy(false);
        }
    }, []);

    const downloadSample = useCallback(() => {
        const blob = new Blob([buildSampleCsv()], { type: "text/csv" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = SAMPLE_CSV_FILENAME;
        a.click();
        URL.revokeObjectURL(url);
    }, []);

    const mappedPairs = Object.entries(preview?.headers ?? {});
    // The Import button re-reads the file with the browser reader, so the two
    // notes below say what THAT reader will do with these headings.
    const headerNames = mappedPairs.map(([header]) => header);
    const read = mapHeaders(headerNames);
    const readerDial = read.phone >= 0 ? read.phone : read.mobile;
    // The server says which column it will dial (a Mobile-only file is fine).
    // A server from before 22 November 2026 does not send the field at all:
    // then the reader's own answer is used, so Import is never switched off
    // just because the website went live before the server did.
    const dialColumn = preview?.dial_column === undefined
        ? (readerDial >= 0 ? headerNames[readerDial] : null)
        : preview.dial_column;
    const hasPhone = Boolean(dialColumn);
    const nameColumns = (read.first >= 0 || read.last >= 0 ? [read.first, read.last] : [read.full])
        .filter((index) => index >= 0)
        .map((index) => headerNames[index].trim());

    return (
        <div className="space-y-4">
            <div className="max-w-md">
                <DefaultCountrySelect
                    id="contacts-mapper-country"
                    value={country}
                    onChange={setCountry}
                    disabled={busy || importing}
                />
                <p className="mt-2 text-xs text-muted-foreground">{PHONE_HELP_TEXT}</p>
            </div>
            <div className="flex flex-wrap items-center gap-2">
                <input
                    ref={inputRef}
                    type="file"
                    accept=".csv,text/csv"
                    className="sr-only"
                    onChange={(e) => {
                        const f = e.target.files?.[0];
                        if (f) void analyse(f);
                    }}
                />
                <Button onClick={() => inputRef.current?.click()} disabled={busy}>
                    {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Upload className="h-4 w-4" />}
                    Choose a CSV
                </Button>
                <Button variant="outline" onClick={downloadSample}>
                    <Download className="h-4 w-4" />
                    Download a sample file
                </Button>
                <InfoTip label="About the sample file">
                    The sample uses our own column names, so a file built from it maps
                    with no guessing. Your own headings usually work too — we recognise
                    things like &ldquo;Name&rdquo;, &ldquo;Mobile&rdquo;,
                    &ldquo;Organisation&rdquo; and &ldquo;Job Title&rdquo;.
                </InfoTip>
                {file && (
                    <span className="inline-flex items-center gap-1.5 text-sm text-muted-foreground">
                        <FileSpreadsheet className="h-4 w-4" /> {file.name}
                    </span>
                )}
            </div>

            <p className="text-xs text-muted-foreground">{SAMPLE_CSV_HELP}</p>

            {error && (
                <p role="alert" className="text-sm text-red-600 dark:text-red-400">{error}</p>
            )}

            {preview && (
                <>
                    <div className="grid gap-3 sm:grid-cols-3">
                        <Stat label="Rows read" value={preview.total_rows} />
                        <Stat label="Rows with no problems" value={preview.valid_rows} tone="good" />
                        <Stat
                            label="Rows needing attention"
                            value={preview.total_rows - preview.valid_rows}
                            tone={preview.total_rows - preview.valid_rows > 0 ? "warn" : "good"}
                        />
                    </div>

                    {hasPhone && (
                        <p className="text-sm text-foreground">
                            We&apos;ll dial the &ldquo;{dialColumn}&rdquo; column.
                        </p>
                    )}

                    {!hasPhone && (
                        <p className="flex items-start gap-2 rounded-lg border border-red-500/30 bg-red-500/5 px-3 py-2 text-sm text-red-700 dark:text-red-400">
                            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                            No column maps to a phone number. Nothing in this file can be
                            dialled.
                        </p>
                    )}

                    {nameColumns.length > 0 ? (
                        <p className="text-sm text-foreground">
                            We&apos;ll use{" "}
                            {nameColumns.map((h) => `“${h}”`).join(" and ")} as each
                            person&apos;s name, so the agent can greet them by it.
                        </p>
                    ) : (
                        <p className="flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-sm text-amber-700 dark:text-amber-400">
                            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                            No column looks like a name, so calls will start without one.
                            Name a column &ldquo;Name&rdquo; (or &ldquo;First name&rdquo; and
                            &ldquo;Last name&rdquo;) and choose the file again.
                        </p>
                    )}

                    {/* mapping */}
                    <section>
                        <h4 className="mb-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                            How we read your columns
                        </h4>
                        <div className="overflow-x-auto rounded-lg border border-border">
                            <table className="w-full text-sm">
                                <thead className="bg-muted/50 text-left text-xs text-muted-foreground">
                                    <tr>
                                        <th className="px-3 py-2 font-medium">Your column</th>
                                        <th className="px-3 py-2 font-medium">Imported as</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {mappedPairs.map(([header, key]) => (
                                        <tr key={header} className="border-t border-border">
                                            <td className="px-3 py-2 text-foreground">{header}</td>
                                            <td className="px-3 py-2">
                                                {key ? (
                                                    <span className="text-foreground">{key.replace(/_/g, " ")}</span>
                                                ) : (
                                                    <span className="text-muted-foreground">
                                                        kept as a custom field
                                                    </span>
                                                )}
                                            </td>
                                        </tr>
                                    ))}
                                </tbody>
                            </table>
                        </div>
                        {preview.unmapped.length > 0 && (
                            <p className="mt-2 text-xs text-muted-foreground">
                                {preview.unmapped.length} column
                                {preview.unmapped.length === 1 ? "" : "s"} we didn&apos;t
                                recognise are kept exactly as they are — nothing is
                                discarded.
                            </p>
                        )}
                    </section>

                    {/* row issues */}
                    {preview.issues.length > 0 && (
                        <section>
                            <h4 className="mb-2 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-amber-600 dark:text-amber-400">
                                <AlertTriangle className="h-3.5 w-3.5" />
                                {preview.issues.length} thing
                                {preview.issues.length === 1 ? "" : "s"} to look at
                            </h4>
                            <div className="max-h-56 overflow-y-auto rounded-lg border border-border">
                                <table className="w-full text-sm">
                                    <tbody>
                                        {preview.issues.map((iss, i) => (
                                            <tr key={i} className="border-b border-border last:border-0">
                                                <td className="w-16 px-3 py-1.5 text-xs text-muted-foreground">
                                                    {iss.row ? `row ${iss.row}` : "file"}
                                                </td>
                                                <td className="px-3 py-1.5 text-xs font-medium text-foreground">
                                                    {iss.field.replace(/_/g, " ")}
                                                </td>
                                                <td className="px-3 py-1.5 text-xs text-muted-foreground">
                                                    {iss.value && <code className="mr-2">{iss.value}</code>}
                                                    {iss.reason}
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        </section>
                    )}

                    {/* duplicates */}
                    {preview.duplicates_in_file.length > 0 && (
                        <section className="rounded-lg border border-border bg-muted/30 px-3 py-2.5">
                            <p className="text-sm text-foreground">
                                <strong>{preview.duplicates_in_file.length}</strong> row
                                {preview.duplicates_in_file.length === 1 ? " appears" : "s appear"}{" "}
                                more than once in this file.
                            </p>
                            <p className="mt-1 text-xs text-muted-foreground">
                                Matched on phone number, or email where there is no number.
                                Importing keeps the first and skips the rest, so nobody is
                                called twice.
                            </p>
                        </section>
                    )}

                    <div className="flex items-center gap-3 pt-1">
                        <Button
                            disabled={!hasPhone || !file || importableContacts(preview) === 0 || importing}
                            onClick={() => file && onConfirm?.(file, country)}
                        >
                            {importing ? <Loader2 className="h-4 w-4 animate-spin" /> : <CheckCircle2 className="h-4 w-4" />}
                            Import {importableContacts(preview)} contact
                            {importableContacts(preview) === 1 ? "" : "s"}
                        </Button>
                        <span className="text-xs text-muted-foreground">
                            Nothing has been saved yet.
                        </span>
                    </div>
                </>
            )}
        </div>
    );
}

function Stat({
    label,
    value,
    tone = "plain",
}: {
    label: string;
    value: number;
    tone?: "plain" | "good" | "warn";
}) {
    const toneClass =
        tone === "good"
            ? "text-emerald-600 dark:text-emerald-400"
            : tone === "warn"
                ? "text-amber-600 dark:text-amber-400"
                : "text-foreground";
    return (
        <div className="rounded-lg border border-border bg-background px-3 py-2">
            <div className={`text-xl font-semibold tabular-nums ${toneClass}`}>{value}</div>
            <div className="text-xs text-muted-foreground">{label}</div>
        </div>
    );
}
