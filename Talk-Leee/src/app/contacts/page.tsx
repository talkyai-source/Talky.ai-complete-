"use client";

import { useState, useEffect, useRef, useMemo, useCallback } from "react";
import { DashboardLayout } from "@/components/layout/dashboard-layout";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/select";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { dashboardApi, Campaign, Contact } from "@/lib/dashboard-api";
import { outboundCampaignsOnly } from "@/lib/campaign-direction";
import { humanizeOutcome } from "@/lib/call-outcome-label";
import { checkCampaignList, checkContactsPage } from "@/lib/contacts-response";
import { EmptyState, ErrorState, LoadingState, failedReadMessage, failedReadRequestId } from "@/components/states/page-states";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { extendedApi, BulkImportResponse } from "@/lib/extended-api";
import { sharedHttpClient } from "@/lib/api";
import { parseContactsCsv, semicolonFileMessage, type ContactRow } from "@/lib/contact-csv";
import { contactOptionalFieldProblem, contactPayload, contactTimezoneError, EMPTY_CONTACT_FORM, supportedTimeZones, type ContactFormState } from "@/lib/contact-form";
import { buildContactsUpload, parseRowNumbers, uploadFileFromCsv, type RowNumbers } from "@/lib/contact-upload-csv";
import { campaignActions, useKnownPermissions } from "@/lib/permissions";
import { isApiClientError } from "@/lib/http-client";
import { PHONE_HELP_TEXT, parsePhoneNumber, type CountrySelection } from "@/lib/phone-number";
import { ContactCapturedDetails } from "@/components/calls/lead-details-panel";
import { ContactLists } from "@/components/campaigns/contact-lists";
import { CsvImportMapper } from "@/components/contacts/csv-import-mapper";
import { ContactPermissionFields } from "@/components/contacts/contact-permission-fields";
import { useContactPermissionForm } from "@/components/contacts/use-contact-permission-form";
import { DefaultCountrySelect } from "@/components/contacts/default-country-select";
import { PhoneStatusLine } from "@/components/contacts/phone-status-line";
import {
    AlertCircle,
    Building2,
    CheckCircle,
    ChevronDown,
    Download,
    FileText,
    ListChecks,
    Loader2,
    Pencil,
    PhoneCall,
    Plus,
    Search,
    Trash2,
    Upload,
    UserRound,
    X,
} from "lucide-react";
import { motion } from "framer-motion";
import Link from "next/link";

const MAX_FILE_BYTES = 10 * 1024 * 1024; // 10 MB
const MAX_ROWS = 50_000;
const PREVIEW_ROWS = 5;

type ParsedRow = {
    /** Row number in the user's ORIGINAL file (header, preamble and blank lines count). */
    rowNum: number;
    phone: string;
    /** E.164 the shared parser produced; "" when the row is invalid. */
    e164: string;
    /** Every number cell as E.164 (null when the row is invalid). */
    numbers: RowNumbers | null;
    firstName: string;
    lastName: string;
    email: string;
    valid: boolean;
    error?: string;
    source: ContactRow;
};

/** A row the browser refused to send, listed in the result card with its
 *  original row number so the user can find it in their own file. */
type RejectedRow = { row: number; phone: string; error: string };
/** The reason given to a row whose number already appeared higher up in the same file. */
const REPEATED_IN_FILE = "duplicate phone number in this file";

type ParseSummary = {
    headers: string[];
    rows: ParsedRow[];
    valid: number;
    invalid: number;
    headerError?: string;
};

function ContactRequirementsGuide() {
    const steps = [
        {
            number: "01",
            title: "Choose a campaign",
            copy: "Contacts stay attached to the selected campaign and its contact lists.",
            icon: ListChecks,
        },
        {
            number: "02",
            title: "Add a phone number",
            copy: "Required. Use international format, for example +44 20 7946 0958.",
            icon: PhoneCall,
        },
        {
            number: "03",
            title: "Identify the person",
            copy: "First name, last name, and email make lists easier to review and personalise.",
            icon: UserRound,
        },
        {
            number: "04",
            title: "Give the agent context",
            copy: "Company, timezone, best call time, and notes help the AI handle the call well.",
            icon: Building2,
        },
    ];

    return (
        <section
            aria-labelledby="contact-setup-heading"
            className="content-card relative overflow-hidden border-primary/20 bg-gradient-to-br from-primary/[0.07] via-background to-background"
        >
            <div className="pointer-events-none absolute -right-24 -top-28 h-64 w-64 rounded-full bg-primary/10 blur-3xl" />
            <div className="relative">
                <div className="mb-2 text-[11px] font-bold uppercase tracking-[0.18em] text-primary">Contact setup</div>
                <div className="flex flex-col gap-2 lg:flex-row lg:items-end lg:justify-between">
                    <div>
                        <h2 id="contact-setup-heading" className="text-xl font-bold tracking-tight text-foreground">
                            What you need before adding contacts
                        </h2>
                        <p className="mt-1 max-w-2xl text-sm text-muted-foreground">
                            Add one person manually or import a CSV. You can preview and map CSV columns before anything is saved.
                        </p>
                    </div>
                    <span className="w-fit rounded-full border border-emerald-500/25 bg-emerald-500/10 px-3 py-1 text-xs font-semibold text-emerald-800 dark:text-emerald-400">
                        Only phone number is required
                    </span>
                </div>

                <ol className="mt-5 grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
                    {steps.map((step) => (
                        <li key={step.number} className="rounded-2xl border border-border/75 bg-background/75 p-4 shadow-sm backdrop-blur-sm">
                            <div className="flex items-center justify-between">
                                <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-primary/10 text-primary">
                                    <step.icon className="h-4 w-4" aria-hidden />
                                </div>
                                <span className="text-xs font-black tabular-nums text-muted-foreground">{step.number}</span>
                            </div>
                            <h3 className="mt-3 text-sm font-bold text-foreground">{step.title}</h3>
                            <p className="mt-1 text-xs leading-5 text-muted-foreground">{step.copy}</p>
                        </li>
                    ))}
                </ol>
            </div>
        </section>
    );
}

function isLikelyValidEmail(raw: string): boolean {
    if (!raw) return true; // optional
    return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(raw);
}

function parseCsvText(text: string, country: CountrySelection): ParseSummary {
    // ONE shared parser (skips preamble, fuzzy-maps columns, splits Full Name,
    // captures company) — see @/lib/contact-csv. Phones go through the ONE
    // shared phone module (@/lib/phone-number); this page keeps the email
    // sanity check and the in-file dedupe (by E.164) on top.
    const { headers, rows: contactRows, phoneFound } = parseContactsCsv(text);
    if (!phoneFound) {
        return {
            headers,
            rows: [],
            valid: 0,
            invalid: 0,
            headerError: semicolonFileMessage(headers) ?? (headers.length
                ? `Couldn't find a phone column. Found: ${headers.join(", ")}. Add a column like 'phone number', 'Phone', 'Mobile', or 'To Number'.`
                : "File is empty."),
        };
    }

    const rows: ParsedRow[] = [];
    const seen = new Set<string>();
    let valid = 0;
    let invalid = 0;

    contactRows.forEach((c) => {
        const phone = c.phone;
        const email = c.email;
        // ONE rule for every number cell (phone, mobile_number, business_number).
        const numbers = parseRowNumbers(c, country);
        const e164 = numbers.ok ? numbers.numbers.e164 : "";

        let error: string | undefined;
        if (!numbers.ok) error = numbers.error;
        else if (!isLikelyValidEmail(email)) error = "email looks invalid";
        else if (seen.has(e164)) error = REPEATED_IN_FILE;

        if (!error) seen.add(e164);
        const ok = !error;
        if (ok) valid++; else invalid++;

        rows.push({
            rowNum: c.source_row,
            phone,
            e164,
            numbers: numbers.ok ? numbers.numbers : null,
            firstName: c.first_name,
            lastName: c.last_name,
            email,
            valid: ok,
            error,
            source: c,
        });
    });

    return { headers, rows, valid, invalid };
}

// The import template is GENERATED BY THE SERVER from the canonical field
// registry (backend contact_fields.CONTACT_FIELDS) and downloaded from
// GET /contacts/import-template. It used to be a string literal right here,
// which drifts the moment a field is added to the registry — and the symptom
// is a customer filling in a column the importer no longer reads. There is
// deliberately no column list in this file any more.
const TEMPLATE_FILENAME = "talklee-contacts-template.csv";

/** A cell we could not use on a row that still imported (goals.md §11): the
 *  backend names the row AND the field, and did not store the value.
 *  `BulkImportResponse` in extended-api predates that, so it is narrowed here
 *  rather than widening a shared type other callers depend on. */
type ImportFieldError = {
    row?: number | null;
    field?: string | null;
    value?: string | null;
    error: string;
};

// The server accepts 1 to 100 per page.
const CONTACTS_PAGE_SIZE = 50;

export default function ContactsPage() {
    const [campaigns, setCampaigns] = useState<Campaign[]>([]);
    const [selectedCampaign, setSelectedCampaign] = useState<string>("");
    const [file, setFile] = useState<File | null>(null);
    // The raw file text is kept so the preview re-parses when the default
    // country changes; `parsed` is derived from it below.
    const [fileText, setFileText] = useState<string | null>(null);
    // "Default country" for the upload card (EP1). Starts empty, applies only
    // to numbers without "+", and is never stored between visits.
    const [importCountry, setImportCountry] = useState<CountrySelection>("");
    const [dragActive, setDragActive] = useState(false);
    const [uploading, setUploading] = useState(false);
    const [result, setResult] = useState<BulkImportResponse | null>(null);
    // Rows the browser refused to send on the last import, and the map from
    // the backend's row numbers (in the clean CSV it received) back to the
    // user's original file rows.
    const [rejectedRows, setRejectedRows] = useState<RejectedRow[]>([]);
    const [sentRowMap, setSentRowMap] = useState<Map<number, number>>(() => new Map());
    const [error, setError] = useState("");
    const [loading, setLoading] = useState(true);
    // QA F1-27: a failed campaigns read is not "no campaigns". Kept apart from
    // the upload card's error so it is never shown as "Create a campaign first".
    const [campaignsLoadFailure, setCampaignsLoadFailure] = useState<{ requestId?: string } | null>(null);
    const fileInputRef = useRef<HTMLInputElement>(null);

    // Contacts-home state. `campaignHasContacts` (recomputed only on UNFILTERED
    // loads) decides whether we show the upload-only view or the full home; the
    // search/list filters never flip it, so an empty search result doesn't kick
    // the user back to the upload screen.
    const [campaignHasContacts, setCampaignHasContacts] = useState(false);
    const [firstLoadDone, setFirstLoadDone] = useState(false);
    const [contacts, setContacts] = useState<Contact[]>([]);
    const [contactsLoading, setContactsLoading] = useState(false);
    const [contactsError, setContactsError] = useState("");
    const [contactsErrorRequestId, setContactsErrorRequestId] = useState<string | undefined>(undefined);
    const [search, setSearch] = useState("");
    const [debouncedSearch, setDebouncedSearch] = useState("");
    const [selectedListId, setSelectedListId] = useState<string | null>(null);
    const [showUploadPanel, setShowUploadPanel] = useState(false);
    // QA F1-21: adding, importing, editing and deleting contacts need
    // campaigns:update; unknown permissions keep them offered.
    const allowed = campaignActions(useKnownPermissions());
    const canChange = allowed.update;
    const [listsRefreshToken, setListsRefreshToken] = useState(0);
    // Bumped after a save or an import: the loading effect then reloads with the CURRENT
    // page, search, list and campaign, not the ones captured when the save began.
    const [contactsReloadToken, setContactsReloadToken] = useState(0);

    // Per-contact add/edit/delete (mirrors the campaign detail page).
    const [showAddContact, setShowAddContact] = useState(false);
    const [showContactDetails, setShowContactDetails] = useState(false);
    const [contactForm, setContactForm] = useState<ContactFormState>(EMPTY_CONTACT_FORM);
    // "Default country" for the Add/Edit contact form (EP5); same rules as above.
    const [formCountry, setFormCountry] = useState<CountrySelection>("");
    const [editingContact, setEditingContact] = useState<Contact | null>(null);
    const [savingContact, setSavingContact] = useState(false);
    const [deletingContactId, setDeletingContactId] = useState<string | null>(null);
    // A failed add / edit, shown in the form it came from.
    const [contactFormError, setContactFormError] = useState("");
    // Permission to call: one confirmation for the upload panel, one for adding
    // a single contact. Each import or add asks again.
    const uploadPermission = useContactPermissionForm();
    const addPermission = useContactPermissionForm();
    const resetUploadPermission = uploadPermission.reset;
    const resetAddPermission = addPermission.reset;
    // The contact the Remove contact dialog is asking about.
    const [removeTarget, setRemoveTarget] = useState<{ id: string; phone: string } | null>(null);
    // A failed delete, shown in the row it came from.
    const [contactDeleteError, setContactDeleteError] = useState<{ id: string; message: string } | null>(null);

    const parsed = useMemo(
        () => (fileText === null ? null : parseCsvText(fileText, importCountry)),
        [fileText, importCountry],
    );

    // What the form's numbers will be saved as (or why they cannot be), from
    // the ONE shared phone module. Save stays blocked while any is invalid.
    const phoneStatus = useMemo(() => parsePhoneNumber(contactForm.phone_number, formCountry), [contactForm.phone_number, formCountry]);
    const mobileStatus = useMemo(
        () => (contactForm.mobile_number.trim() ? parsePhoneNumber(contactForm.mobile_number, formCountry) : null),
        [contactForm.mobile_number, formCountry],
    );
    const businessStatus = useMemo(
        () => (contactForm.business_number.trim() ? parsePhoneNumber(contactForm.business_number, formCountry) : null),
        [contactForm.business_number, formCountry],
    );
    const timeZones = useMemo(() => supportedTimeZones(), []);
    const timezoneError = useMemo(() => contactTimezoneError(contactForm.timezone, timeZones), [contactForm.timezone, timeZones]);
    // Optional fields sit in a collapsible section, so the reason Add/Save is
    // grey is also shown beside the button.
    const optionalFieldProblem = useMemo(
        () => contactOptionalFieldProblem(contactForm, formCountry, timeZones),
        [contactForm, formCountry, timeZones],
    );
    const contactFormValid = phoneStatus.ok && optionalFieldProblem === null;

    async function loadCampaigns() {
        try {
            setLoading(true);
            const data = checkCampaignList(await dashboardApi.listCampaigns());
            const outbound = outboundCampaignsOnly(data.campaigns);
            setCampaigns(outbound);
            setCampaignsLoadFailure(null);
            if (outbound.length > 0) {
                setSelectedCampaign(outbound[0].id);
            }
        } catch (err) {
            setCampaignsLoadFailure({ requestId: isApiClientError(err) ? err.requestId : undefined });
        } finally {
            setLoading(false);
        }
    }

    useEffect(() => {
        // Mount data fetch; loadCampaigns() flips the loading flag
        // synchronously so the page shows a spinner before the response
        // lands — not state that render could derive.
        // eslint-disable-next-line react-hooks/set-state-in-effect -- mount data fetch; loadCampaigns sets loading/campaigns/error as it resolves
        loadCampaigns();
    }, []);

    // Debounce the search box before hitting the backend.
    useEffect(() => {
        const t = setTimeout(() => setDebouncedSearch(search), 300);
        return () => clearTimeout(t);
    }, [search]);

    // Reset filters + the home/upload split whenever the campaign changes.
    useEffect(() => {
        // eslint-disable-next-line react-hooks/set-state-in-effect -- clears user-entered filters and panel state on campaign switch; these are user-owned values, not derived state
        setSearch("");
        setDebouncedSearch("");
        setSelectedListId(null);
        setShowUploadPanel(false);
        setShowAddContact(false);
        setShowContactDetails(false);
        setEditingContact(null);
        resetUploadPermission();
        resetAddPermission();
        setCampaignHasContacts(false);
        setFirstLoadDone(false);
        setContactsError("");
    }, [selectedCampaign, resetUploadPermission, resetAddPermission]);

    // Latest-request-wins: a slow response for a previous campaign/list/search
    // must not overwrite the table (or the has-contacts flag) of the current one.
    const contactsRequestSeq = useRef(0);

    // Paging: the page number belongs to the campaign/list/search it was chosen
    // for, so changing any of them is page 1 again without an effect.
    const filterKey = `${selectedCampaign}|${selectedListId ?? ""}|${debouncedSearch}`;
    const [pageChoice, setPageChoice] = useState({ key: filterKey, page: 1 });
    const page = pageChoice.key === filterKey ? pageChoice.page : 1;
    const setPage = (next: number) => setPageChoice({ key: filterKey, page: next });
    const [contactsTotal, setContactsTotal] = useState(0);
    // The page/search/list/campaign the stored rows and total answer; a different current key
    // means the rows on screen belong to an earlier view.
    const [answerKey, setAnswerKey] = useState("");
    const answerIsCurrent = answerKey === `${filterKey}|${page}`;

    const loadContacts = useCallback(async () => {
        if (!selectedCampaign) return;
        const unfiltered = !selectedListId && !debouncedSearch.trim();
        const seq = ++contactsRequestSeq.current;
        const superseded = () => seq !== contactsRequestSeq.current;
        try {
            setContactsLoading(true);
            // A previous failure stays on screen until a read succeeds, so a
            // retry never flashes the empty-campaign layout.
            const res = checkContactsPage(await dashboardApi.listContacts(selectedCampaign, page, CONTACTS_PAGE_SIZE, {
                listId: selectedListId,
                search: debouncedSearch,
            }), selectedCampaign);
            if (superseded()) return;
            // The page emptied (its last rows were removed): go back one page.
            if (res.items.length === 0 && page > 1 && res.total > 0) {
                setPageChoice({ key: filterKey, page: page - 1 });
                return;
            }
            setContactsError("");
            setContacts(res.items);
            setContactsTotal(res.total);
            setAnswerKey(`${filterKey}|${page}`);
            // Only an UNFILTERED load is authoritative for "does this campaign
            // have any contacts at all".
            if (unfiltered) setCampaignHasContacts(res.total > 0);
        } catch (err) {
            if (superseded()) return;
            setContactsError(failedReadMessage(err, "Failed to load contacts"));
            setContactsErrorRequestId(failedReadRequestId(err));
        } finally {
            if (!superseded()) {
                setContactsLoading(false);
                setFirstLoadDone(true);
            }
        }
    }, [selectedCampaign, selectedListId, debouncedSearch, page, filterKey]);

    useEffect(() => {
        // Async contact fetch whenever campaign/list/search changes;
        // loadContacts() owns the loading + error + results state.
        // eslint-disable-next-line react-hooks/set-state-in-effect -- async data fetch on filter change, not derivable during render
        void loadContacts();
    }, [loadContacts, contactsReloadToken]);

    async function handleSaveContact(e: React.FormEvent) {
        e.preventDefault();
        // An invalid number never becomes a contact: the button is disabled
        // and the submit is refused here as well (contactPayload would throw).
        if (!contactFormValid) return;
        // Adding (not editing) needs the permission-to-call confirmation.
        const confirmation = editingContact ? null : addPermission.require();
        if (!editingContact && !confirmation) return;
        try {
            setSavingContact(true);
            setContactFormError("");
            const payload = contactPayload(contactForm, formCountry);
            if (editingContact) {
                await dashboardApi.updateContact(selectedCampaign, editingContact.id, payload);
            } else {
                await dashboardApi.addContact(selectedCampaign, payload, confirmation!);
            }
            addPermission.reset();
            setContactForm(EMPTY_CONTACT_FORM);
            setShowAddContact(false);
            setShowContactDetails(false);
            setEditingContact(null);
            setCampaignHasContacts(true);
            setListsRefreshToken((t) => t + 1);
            setContactsReloadToken((t) => t + 1);
        } catch (err) {
            if (addPermission.showServerError(err)) return;
            setContactFormError(err instanceof Error ? err.message : `Failed to ${editingContact ? "update" : "add"} contact`);
        } finally {
            setSavingContact(false);
        }
    }

    function startAddContact() {
        addPermission.reset();
        setContactFormError("");
        setEditingContact(null);
        setContactForm(EMPTY_CONTACT_FORM);
        setShowContactDetails(false);
        setShowAddContact(true);
    }

    function closeContactForm() {
        addPermission.reset();
        setContactFormError("");
        setShowAddContact(false);
        setShowContactDetails(false);
        setEditingContact(null);
        setContactForm(EMPTY_CONTACT_FORM);
    }

    function startEditContact(contact: Contact) {
        const fallbackName = (contact.full_name || "").trim().split(/\s+/).filter(Boolean);
        const mobileNumber = contact.mobile_number && contact.mobile_number !== contact.phone_number
            ? contact.mobile_number
            : "";
        setContactFormError("");
        setEditingContact(contact);
        setContactForm({
            phone_number: contact.phone_number || "",
            first_name: contact.first_name || fallbackName[0] || "",
            last_name: contact.last_name || fallbackName.slice(1).join(" ") || "",
            mobile_number: mobileNumber,
            business_number: contact.business_number || "",
            email: contact.email || "",
            company_name: contact.company_name || "",
            job_title: contact.job_title || "",
            best_time_to_call: contact.best_time_to_call || "",
            timezone: contact.timezone || "",
            calling_notes: contact.calling_notes || "",
            preferred_contact_method: contact.preferred_contact_method || "",
            do_not_call: Boolean(contact.do_not_call),
        });
        setShowContactDetails(Boolean(
            mobileNumber
            || contact.business_number
            || contact.company_name
            || contact.job_title
            || contact.best_time_to_call
            || contact.timezone
            || contact.calling_notes
            || contact.preferred_contact_method
            || contact.do_not_call
        ));
        setShowAddContact(true);
    }

    // Runs from the Remove contact dialog's confirm button. A failure is shown
    // in the contact's own row, so the dialog always closes.
    async function removeContact(contactId: string) {
        try {
            setContactDeleteError(null);
            setDeletingContactId(contactId);
            await dashboardApi.deleteContact(selectedCampaign, contactId);
            setContacts((prev) => prev.filter((c) => c.id !== contactId));
            setListsRefreshToken((t) => t + 1);
            loadContacts().catch(() => {});
        } catch (err) {
            setContactDeleteError({ id: contactId, message: err instanceof Error ? err.message : "Failed to delete contact" });
        } finally {
            setDeletingContactId(null);
        }
    }

    function clearFile() {
        setFile(null);
        setFileText(null);
        if (fileInputRef.current) fileInputRef.current.value = "";
    }

    function clearResult() {
        setResult(null);
        setRejectedRows([]);
        setSentRowMap(new Map());
    }

    async function acceptFile(f: File) {
        setError("");
        clearResult();
        if (!f.name.toLowerCase().endsWith(".csv")) {
            setError("File must be a .csv");
            clearFile();
            return;
        }
        if (f.size === 0) {
            setError("File is empty.");
            clearFile();
            return;
        }
        if (f.size > MAX_FILE_BYTES) {
            setError(`File exceeds the ${(MAX_FILE_BYTES / (1024 * 1024)).toFixed(0)} MB limit.`);
            clearFile();
            return;
        }
        const text = await f.text();
        // Structural checks only (none depends on the country); the preview
        // itself is derived from `fileText` + `importCountry`.
        const summary = parseCsvText(text, importCountry);
        setFile(f);
        setFileText(text);
        if (summary.headerError) {
            setError(summary.headerError);
            return;
        }
        if (summary.rows.length === 0) {
            setError("CSV has a header but no data rows.");
            return;
        }
        if (summary.rows.length > MAX_ROWS) {
            setError(`File has ${summary.rows.length.toLocaleString()} rows. Maximum is ${MAX_ROWS.toLocaleString()}.`);
        }
    }

    function handleFileChange(e: React.ChangeEvent<HTMLInputElement>) {
        const selectedFile = e.target.files?.[0];
        if (selectedFile) void acceptFile(selectedFile);
    }

    function handleDragOver(e: React.DragEvent<HTMLDivElement>) {
        e.preventDefault();
        e.stopPropagation();
        if (uploading) return;
        setDragActive(true);
    }

    function handleDragLeave(e: React.DragEvent<HTMLDivElement>) {
        e.preventDefault();
        e.stopPropagation();
        setDragActive(false);
    }

    function handleDrop(e: React.DragEvent<HTMLDivElement>) {
        e.preventDefault();
        e.stopPropagation();
        if (uploading) return;
        setDragActive(false);
        const dropped = e.dataTransfer.files?.[0];
        if (dropped) void acceptFile(dropped);
    }

    async function downloadTemplate() {
        try {
            const res = await sharedHttpClient().requestRaw({
                path: "/contacts/import-template",
                method: "GET",
            });
            const url = URL.createObjectURL(await res.blob());
            const a = document.createElement("a");
            a.href = url;
            a.download = TEMPLATE_FILENAME;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
        } catch {
            setError("Could not download the sample CSV just now. Please try again.");
        }
    }

    const canUpload = useMemo(() => {
        if (!file || !selectedCampaign) return false;
        if (uploading) return false;
        if (!parsed || parsed.headerError) return false;
        if (parsed.rows.length === 0 || parsed.rows.length > MAX_ROWS) return false;
        return parsed.valid > 0;
    }, [file, selectedCampaign, uploading, parsed]);

    /** THE upload path. Both the upload card's Upload button (EP1) and the
     *  "Check the file first" mapper's Import button (EP2) end here: only
     *  rows the shared phone module accepted are written to the clean CSV
     *  (one shared builder, same columns as the campaign Import CSV modal);
     *  the rest are listed in the result card with their original row
     *  number and their error. */
    async function importParsedRows(summary: ParseSummary) {
        const accepted = summary.rows
            .filter((r): r is ParsedRow & { numbers: RowNumbers } => r.valid && r.numbers !== null)
            .map((r) => ({ numbers: r.numbers, row: r.source }));
        const rejected: RejectedRow[] = summary.rows
            .filter((r) => !r.valid)
            .map((r) => ({ row: r.rowNum, phone: r.phone, error: r.error ?? "" }));
        if (accepted.length === 0) {
            // Nothing valid to send: no request, nothing looks successful.
            setResult(null);
            setRejectedRows(rejected);
            setSentRowMap(new Map());
            return;
        }
        const confirmation = uploadPermission.require();
        if (!confirmation) return;
        const { csv, rowMap } = buildContactsUpload(accepted);
        const response = await extendedApi.uploadCSV(selectedCampaign, uploadFileFromCsv(csv), confirmation, true);
        uploadPermission.reset();
        setResult(response);
        setRejectedRows(rejected);
        setSentRowMap(rowMap);
        clearFile();
        // A successful import means the campaign now has contacts — flip into
        // the home view and refresh the lists row + contacts table.
        if (response.imported > 0) setCampaignHasContacts(true);
        setShowUploadPanel(false);
        setListsRefreshToken((t) => t + 1);
        setContactsReloadToken((t) => t + 1);
    }

    async function handleUpload() {
        if (!canUpload || !parsed) return;
        // Ask for the permission first, so a missing one never flashes "Uploading...".
        if (!uploadPermission.require()) return;
        try {
            setUploading(true);
            setError("");
            await importParsedRows(parsed);
        } catch (err) {
            if (uploadPermission.showServerError(err)) return;
            setError(err instanceof Error ? err.message : "Upload failed");
        } finally {
            setUploading(false);
        }
    }

    /** EP2: the mapper's "Import N contacts" button sends its file through
     *  the SAME path as the Upload button above. */
    async function handleMapperImport(mapperFile: File, country: CountrySelection) {
        if (!selectedCampaign || uploading) return;
        try {
            setUploading(true);
            setError("");
            clearResult();
            const summary = parseCsvText(await mapperFile.text(), country);
            if (summary.headerError) {
                setError(summary.headerError);
                return;
            }
            await importParsedRows(summary);
        } catch (err) {
            if (uploadPermission.showServerError(err)) return;
            setError(err instanceof Error ? err.message : "Upload failed");
        } finally {
            setUploading(false);
        }
    }

    const previewRows = parsed?.rows.slice(0, PREVIEW_ROWS) ?? [];

    // Shown before both upload paths (the mapper's Import and the Upload button).
    const uploadPermissionBlock = (
        <ContactPermissionFields idPrefix="contacts-upload" disabled={uploading} {...uploadPermission.fieldProps} />
    );

    // The full upload card (drop zone + preview + upload button). Rendered on
    // its own for an empty campaign, or inside a collapsible "Add more" panel.
    const uploadCard = (
                    <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} className="content-card">
                        <div className="mb-4 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                            <h3 className="text-sm font-semibold text-foreground">{campaignHasContacts ? "Add more contacts" : "Upload CSV"}</h3>
                            <div className="flex flex-wrap items-center gap-2">
                                <Button variant="outline" size="sm" onClick={() => void downloadTemplate()}>
                                    <Download className="w-4 h-4" />
                                    Download sample CSV
                                </Button>
                                {campaignHasContacts && (
                                    <Button variant="ghost" size="sm" onClick={() => { setShowUploadPanel(false); clearFile(); setError(""); }}>
                                        <X className="w-4 h-4" />
                                        Close
                                    </Button>
                                )}
                            </div>
                        </div>
                        <div className="space-y-4">
                            {!campaignHasContacts && (
                            <div className="group rounded-2xl border border-border bg-muted/60 p-4 shadow-sm">
                                <label className="text-[11px] font-bold uppercase tracking-wide text-muted-foreground">Target Campaign</label>
                                <Select
                                    value={selectedCampaign}
                                    onChange={(next) => setSelectedCampaign(next)}
                                    ariaLabel="Select target campaign"
                                    lightThemeGreen
                                    className="mt-2 w-full"
                                    selectClassName="rounded-xl border border-border bg-background/70 px-3 py-2 text-sm font-semibold text-foreground shadow-sm outline-none focus:border-border focus:outline-none focus-visible:ring-0 focus-visible:ring-offset-0 disabled:opacity-60 h-auto hover:bg-background/80"
                                    disabled={uploading}
                                >
                                    {campaigns.map((campaign) => (
                                        <option key={campaign.id} value={campaign.id}>{campaign.name}</option>
                                    ))}
                                </Select>
                            </div>
                            )}

                            <div className="group rounded-2xl border border-border bg-muted/60 p-4 shadow-sm">
                                <DefaultCountrySelect
                                    id="contacts-import-country"
                                    value={importCountry}
                                    onChange={setImportCountry}
                                    disabled={uploading}
                                />
                                <p className="mt-2 text-xs text-muted-foreground">{PHONE_HELP_TEXT}</p>
                            </div>

                            <div className="group rounded-2xl border border-border bg-muted/60 p-4 shadow-sm">
                                <label htmlFor="contacts-csv-file" className="text-[11px] font-bold uppercase tracking-wide text-muted-foreground">CSV File</label>
                                <div
                                    className={`mt-2 rounded-2xl border-2 border-dashed p-4 text-center shadow-sm transition-[background-color,border-color,box-shadow] duration-150 ease-out sm:p-8 ${file || dragActive ? "border-ring/60 bg-background/60" : "border-border bg-background/50"} ${uploading ? "opacity-70" : "hover:border-ring/50 hover:shadow-md"}`}
                                    onDragEnter={handleDragOver}
                                    onDragOver={handleDragOver}
                                    onDragLeave={handleDragLeave}
                                    onDrop={handleDrop}
                                >
                                    <input
                                        id="contacts-csv-file"
                                        ref={fileInputRef}
                                        type="file"
                                        tabIndex={-1}
                                        accept=".csv,text/csv"
                                        onChange={handleFileChange}
                                        className="sr-only"
                                        disabled={uploading}
                                    />
                                    {file ? (
                                        <div className="flex flex-wrap items-center justify-center gap-2">
                                            <FileText className="h-5 w-5 text-foreground" />
                                            <span className="text-sm font-semibold text-foreground">{file.name}</span>
                                            <span className="text-sm text-muted-foreground tabular-nums">({(file.size / 1024).toFixed(1)} KB)</span>
                                            <Button
                                                type="button"
                                                variant="outline"
                                                size="sm"
                                                disabled={uploading}
                                                onClick={() => fileInputRef.current?.click()}
                                            >
                                                Choose another
                                            </Button>
                                            <button
                                                type="button"
                                                onClick={(e) => { e.stopPropagation(); clearFile(); }}
                                                className="ml-2 inline-flex items-center gap-1 rounded-md border border-border bg-background/60 px-2 py-0.5 text-xs text-muted-foreground hover:text-foreground"
                                                aria-label="Remove file"
                                            >
                                                <X className="h-3 w-3" /> Remove
                                            </button>
                                        </div>
                                    ) : (
                                        <button
                                            type="button"
                                            disabled={uploading}
                                            onClick={() => fileInputRef.current?.click()}
                                            aria-describedby="contacts-csv-help"
                                            className="w-full rounded-xl p-2 text-center focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                                        >
                                            <Upload className="mx-auto mb-2 h-8 w-8 text-muted-foreground" />
                                            <p className="text-sm font-medium text-foreground">Click to upload or drag and drop</p>
                                            <p id="contacts-csv-help" className="mt-1 text-xs text-muted-foreground">CSV only · max 10 MB · max {MAX_ROWS.toLocaleString()} rows</p>
                                        </button>
                                    )}
                                </div>
                            </div>

                            <div className="group rounded-2xl border border-border bg-muted/60 p-4 shadow-sm">
                                <h4 className="text-sm font-semibold text-foreground mb-2">CSV Format</h4>
                                <p className="text-xs text-muted-foreground mb-2">Required column: <span className="font-semibold text-foreground">phone number</span>. Use either <span className="font-semibold text-foreground">full name</span> or <span className="font-semibold text-foreground">first name, last name</span>; email and company name are optional. Extra columns are stored as custom fields.</p>
                                <code className="inline-flex rounded-lg border border-border bg-background/70 px-2 py-1 text-xs font-semibold text-foreground">
                                    phone_number,full_name,email,company_name
                                </code>
                                <p className="text-xs text-muted-foreground mt-2">{PHONE_HELP_TEXT}</p>
                            </div>

                            {parsed && !parsed.headerError && (
                                <div className="rounded-2xl border border-border bg-background/50 p-4 shadow-sm">
                                    <div className="mb-3 flex flex-wrap items-center gap-3">
                                        <span className="text-sm font-semibold text-foreground">Preview</span>
                                        <span className="rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 text-xs font-semibold text-emerald-700 dark:text-emerald-300">
                                            {parsed.valid.toLocaleString()} valid
                                        </span>
                                        {parsed.invalid > 0 && (
                                            <span className="rounded-full border border-red-500/30 bg-red-500/10 px-2 py-0.5 text-xs font-semibold text-red-700 dark:text-red-300">
                                                {parsed.invalid.toLocaleString()} invalid
                                            </span>
                                        )}
                                        <span className="text-xs text-muted-foreground tabular-nums">{parsed.rows.length.toLocaleString()} total rows</span>
                                    </div>
                                    <div className="overflow-x-auto rounded-xl border border-border">
                                        <table className="w-full text-xs">
                                            <thead className="bg-muted/60">
                                                <tr>
                                                    <th className="px-2 py-1.5 text-left font-bold uppercase tracking-wide text-muted-foreground">#</th>
                                                    <th className="px-2 py-1.5 text-left font-bold uppercase tracking-wide text-muted-foreground">Phone</th>
                                                    <th className="px-2 py-1.5 text-left font-bold uppercase tracking-wide text-muted-foreground">First</th>
                                                    <th className="px-2 py-1.5 text-left font-bold uppercase tracking-wide text-muted-foreground">Last</th>
                                                    <th className="px-2 py-1.5 text-left font-bold uppercase tracking-wide text-muted-foreground">Email</th>
                                                    <th className="px-2 py-1.5 text-left font-bold uppercase tracking-wide text-muted-foreground">Saves as</th>
                                                </tr>
                                            </thead>
                                            <tbody className="divide-y divide-border">
                                                {previewRows.map((r) => (
                                                    <tr key={r.rowNum} className={r.valid ? undefined : "bg-red-500/5"} data-testid="contacts-preview-row">
                                                        <td className="px-2 py-1.5 tabular-nums text-muted-foreground">{r.rowNum}</td>
                                                        <td className="px-2 py-1.5 text-foreground">{r.phone || <span className="text-muted-foreground">—</span>}</td>
                                                        <td className="px-2 py-1.5 text-foreground">{r.firstName || <span className="text-muted-foreground">—</span>}</td>
                                                        <td className="px-2 py-1.5 text-foreground">{r.lastName || <span className="text-muted-foreground">—</span>}</td>
                                                        <td className="px-2 py-1.5 text-foreground">{r.email || <span className="text-muted-foreground">—</span>}</td>
                                                        <td className="px-2 py-1.5">
                                                            {r.valid ? (
                                                                <span className="font-semibold tabular-nums text-emerald-700 dark:text-emerald-300">{r.e164}</span>
                                                            ) : (
                                                                <span className="text-red-700 dark:text-red-300 font-semibold" title={r.error}>{r.error}</span>
                                                            )}
                                                        </td>
                                                    </tr>
                                                ))}
                                            </tbody>
                                        </table>
                                    </div>
                                    {parsed.invalid > 0 && (
                                        <p className="mt-2 text-xs text-muted-foreground">Invalid rows are skipped during upload. Only the {parsed.valid.toLocaleString()} valid rows will be sent.</p>
                                    )}
                                </div>
                            )}

                            {error && (
                                <div role="alert" className="flex items-center gap-2 rounded-2xl border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">
                                    <AlertCircle className="h-4 w-4" />
                                    {error}
                                </div>
                            )}

                            <Button
                                onClick={() => {
                                    // No file yet: open the same picker as the drop area
                                    // instead of sitting inert with no feedback.
                                    if (!file) {
                                        fileInputRef.current?.click();
                                        return;
                                    }
                                    void handleUpload();
                                }}
                                disabled={file ? !canUpload : uploading}
                                className="w-full hover:scale-[1.02] hover:shadow-md active:scale-[0.99]"
                            >
                                {uploading ? (
                                    <><Loader2 className="w-4 h-4 animate-spin" />Uploading...</>
                                ) : (
                                    <><Upload className="w-4 h-4" />{parsed?.valid ? `Upload ${parsed.valid.toLocaleString()} ${parsed.valid === 1 ? "contact" : "contacts"}` : "Upload Contacts"}</>
                                )}
                            </Button>
                        </div>
                    </motion.div>
    );

    const fieldErrors: ImportFieldError[] =
        (result as (BulkImportResponse & { field_errors?: ImportFieldError[] }) | null)
            ?.field_errors ?? [];

    // Every row error names the row in the user's ORIGINAL file: rows the
    // browser refused come with it already; the backend's rows (numbered in
    // the clean CSV it received) are mapped back through `sentRowMap`.
    const originalRow = (row: number | null | undefined): number | string =>
        row == null ? "--" : (sentRowMap.get(row) ?? row);
    const rowErrors: Array<{ row: number | string; phone: string; error: string }> = [
        ...rejectedRows.map((r) => ({ row: r.row, phone: r.phone, error: r.error })),
        ...(result?.errors ?? []).map((err) => ({ row: originalRow(err.row), phone: err.phone || "", error: err.error })),
    ];

    // A number repeated inside the file is a duplicate, not a failure: the first copy is imported.
    const repeatedInFile = rejectedRows.filter((r) => r.error === REPEATED_IN_FILE).length;
    const resultCard = result || rejectedRows.length > 0 ? (
                        <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} className="content-card" data-testid="contacts-import-results">
                            <h3 className="mb-4 text-sm font-semibold text-foreground">Import Results</h3>
                            {result && (
                            <div className="grid grid-cols-2 md:grid-cols-4 gap-4 mb-4">
                                <div className="rounded-2xl border border-border bg-muted/60 p-3 text-center shadow-sm">
                                    <p className="text-2xl font-black tabular-nums text-foreground">{result.total_rows + rejectedRows.length}</p>
                                    <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Total Rows</p>
                                </div>
                                <div className="rounded-2xl border border-emerald-500/30 bg-emerald-500/10 p-3 text-center shadow-sm">
                                    <p className="text-2xl font-black tabular-nums text-emerald-700 dark:text-emerald-300">{result.imported}</p>
                                    <p className="text-xs font-semibold uppercase tracking-wide text-emerald-700/80 dark:text-emerald-300/80">Imported</p>
                                </div>
                                <div className="rounded-2xl border border-yellow-500/30 bg-yellow-500/10 p-3 text-center shadow-sm">
                                    <p className="text-2xl font-black tabular-nums text-yellow-700 dark:text-yellow-300">{result.duplicates_skipped + repeatedInFile}</p>
                                    <p className="text-xs font-semibold uppercase tracking-wide text-yellow-700/80 dark:text-yellow-300/80">Duplicates</p>
                                </div>
                                <div className="rounded-2xl border border-red-500/30 bg-red-500/10 p-3 text-center shadow-sm">
                                    <p className="text-2xl font-black tabular-nums text-red-700 dark:text-red-300">{result.failed + rejectedRows.length - repeatedInFile}</p>
                                    <p className="text-xs font-semibold uppercase tracking-wide text-red-700/80 dark:text-red-300/80">Failed</p>
                                </div>
                            </div>
                            )}

                            {result && (result.names_added ?? 0) > 0 && (
                                <p className="mb-4 text-sm text-foreground" data-testid="contacts-import-names-added">
                                    Names added to {result.names_added} {result.names_added === 1 ? "contact" : "contacts"} that were already in this campaign.
                                </p>
                            )}

                            {result && result.imported > 0 && (
                                <div className="mb-4 flex items-center gap-2 text-sm font-semibold text-emerald-700 dark:text-emerald-300">
                                    <CheckCircle className="h-4 w-4" />
                                    Successfully imported {result.imported} {result.imported === 1 ? "contact" : "contacts"}
                                </div>
                            )}

                            {rowErrors.length > 0 && (
                                <div>
                                    <h4 className="mb-2 text-sm font-semibold text-foreground">Errors ({rowErrors.length})</h4>
                                    <div className="max-h-48 overflow-y-auto rounded-2xl border border-border bg-background/50">
                                        <table className="w-full text-sm">
                                            <thead className="sticky top-0 bg-muted/60">
                                                <tr>
                                                    <th className="px-3 py-2 text-left text-xs font-bold uppercase tracking-wide text-muted-foreground">Row</th>
                                                    <th className="px-3 py-2 text-left text-xs font-bold uppercase tracking-wide text-muted-foreground">Phone</th>
                                                    <th className="px-3 py-2 text-left text-xs font-bold uppercase tracking-wide text-muted-foreground">Error</th>
                                                </tr>
                                            </thead>
                                            <tbody className="divide-y divide-border">
                                                {rowErrors.map((err, i) => (
                                                    <tr key={i} data-testid="contacts-import-error-row">
                                                        <td className="px-3 py-2 font-semibold tabular-nums text-foreground">{err.row}</td>
                                                        <td className="px-3 py-2 text-muted-foreground">{err.phone || "--"}</td>
                                                        <td className="px-3 py-2 text-destructive">{err.error}</td>
                                                    </tr>
                                                ))}
                                            </tbody>
                                        </table>
                                    </div>
                                </div>
                            )}

                            {/* §11 "Show row-level validation failures": cells we
                                could not use on rows that DID import. The contact
                                is not lost over one bad cell, but the cell is not
                                stored either — and you are told which row and
                                which column, or the value is gone silently. */}
                            {fieldErrors.length > 0 && (
                                <div className="mt-4">
                                    <h4 className="mb-1 text-sm font-semibold text-foreground">
                                        Values we could not use ({fieldErrors.length})
                                    </h4>
                                    <p className="mb-2 text-xs text-muted-foreground">
                                        These contacts were imported; only the cell below was
                                        left blank. Fix them in your file and re-upload, or
                                        edit the contact here.
                                    </p>
                                    <div className="max-h-48 overflow-y-auto rounded-2xl border border-border bg-background/50">
                                        <table className="w-full text-sm">
                                            <thead className="sticky top-0 bg-muted/60">
                                                <tr>
                                                    <th className="px-3 py-2 text-left text-xs font-bold uppercase tracking-wide text-muted-foreground">Row</th>
                                                    <th className="px-3 py-2 text-left text-xs font-bold uppercase tracking-wide text-muted-foreground">Column</th>
                                                    <th className="px-3 py-2 text-left text-xs font-bold uppercase tracking-wide text-muted-foreground">Value</th>
                                                    <th className="px-3 py-2 text-left text-xs font-bold uppercase tracking-wide text-muted-foreground">Problem</th>
                                                </tr>
                                            </thead>
                                            <tbody className="divide-y divide-border">
                                                {fieldErrors.map((err, i) => (
                                                    <tr key={i}>
                                                        <td className="px-3 py-2 font-semibold text-foreground">{originalRow(err.row)}</td>
                                                        <td className="px-3 py-2 text-muted-foreground">{err.field ?? "--"}</td>
                                                        <td className="px-3 py-2 text-muted-foreground">{err.value || "--"}</td>
                                                        <td className="px-3 py-2 text-yellow-700 dark:text-yellow-300">{err.error}</td>
                                                    </tr>
                                                ))}
                                            </tbody>
                                        </table>
                                    </div>
                                </div>
                            )}
                        </motion.div>
    ) : null;

    const contactEditor = showAddContact ? (
        <form
            id="contact-inline-form"
            onSubmit={handleSaveContact}
            className="mb-6 rounded-2xl border border-primary/20 bg-primary/[0.035] p-4 sm:p-5"
        >
            <div className="mb-4 flex flex-col gap-1 border-b border-border/60 pb-4">
                <h4 className="text-sm font-bold text-foreground">{editingContact ? "Edit contact details" : "New contact details"}</h4>
                <p className="text-xs text-muted-foreground">Fields marked required must be completed. Extra context is optional but improves call quality.</p>
            </div>
            <div className="mb-4 grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
                <DefaultCountrySelect
                    id="contact-country"
                    value={formCountry}
                    onChange={setFormCountry}
                    disabled={savingContact}
                />
                <div>
                    <Label htmlFor="contact-phone">Phone Number <span className="text-destructive">*</span></Label>
                    <Input
                        id="contact-phone"
                        type="tel"
                        inputMode="tel"
                        autoComplete="tel"
                        value={contactForm.phone_number}
                        onChange={(event) => setContactForm((previous) => ({ ...previous, phone_number: event.target.value }))}
                        placeholder="+1234567890"
                        required
                        aria-invalid={contactForm.phone_number.trim() ? !phoneStatus.ok : undefined}
                        aria-describedby="contact-phone-help contact-phone-status"
                    />
                    <p id="contact-phone-help" className="mt-1.5 text-xs text-muted-foreground">{PHONE_HELP_TEXT}</p>
                    <PhoneStatusLine id="contact-phone-status" raw={contactForm.phone_number} status={phoneStatus} />
                </div>
                <div>
                    <Label htmlFor="contact-first-name">First Name <span className="font-normal text-muted-foreground">(recommended)</span></Label>
                    <Input
                        id="contact-first-name"
                        autoComplete="given-name"
                        value={contactForm.first_name}
                        onChange={(event) => setContactForm((previous) => ({ ...previous, first_name: event.target.value }))}
                        placeholder="John"
                    />
                </div>
                <div>
                    <Label htmlFor="contact-last-name">Last Name</Label>
                    <Input
                        id="contact-last-name"
                        autoComplete="family-name"
                        value={contactForm.last_name}
                        onChange={(event) => setContactForm((previous) => ({ ...previous, last_name: event.target.value }))}
                        placeholder="Doe"
                    />
                </div>
                <div>
                    <Label htmlFor="contact-email">Email</Label>
                    <Input
                        id="contact-email"
                        type="email"
                        autoComplete="email"
                        value={contactForm.email}
                        onChange={(event) => setContactForm((previous) => ({ ...previous, email: event.target.value }))}
                        placeholder="john@example.com"
                    />
                </div>
            </div>

            <div className="mb-4">
                <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    aria-expanded={showContactDetails}
                    aria-controls="contact-more-details"
                    onClick={() => setShowContactDetails((visible) => !visible)}
                    className="-ml-2"
                >
                    <ChevronDown
                        aria-hidden
                        className={"h-4 w-4 transition-transform " + (showContactDetails ? "rotate-180" : "")}
                    />
                    More details
                </Button>
                {showContactDetails && (
                    <div
                        id="contact-more-details"
                        className="mt-3 grid grid-cols-1 gap-4 rounded-lg border border-border/70 bg-background/50 p-4 sm:grid-cols-2 lg:grid-cols-3"
                    >
                        <div>
                            <Label htmlFor="contact-mobile-number">Mobile Number</Label>
                            <Input
                                id="contact-mobile-number"
                                type="tel"
                                inputMode="tel"
                                autoComplete="tel"
                                value={contactForm.mobile_number}
                                onChange={(event) => setContactForm((previous) => ({ ...previous, mobile_number: event.target.value }))}
                                placeholder="Optional alternate mobile"
                                aria-invalid={mobileStatus ? !mobileStatus.ok : undefined}
                                aria-describedby="contact-mobile-number-status"
                            />
                            <PhoneStatusLine id="contact-mobile-number-status" raw={contactForm.mobile_number} status={mobileStatus} />
                        </div>
                        <div>
                            <Label htmlFor="contact-business-number">Business Number</Label>
                            <Input
                                id="contact-business-number"
                                type="tel"
                                inputMode="tel"
                                value={contactForm.business_number}
                                onChange={(event) => setContactForm((previous) => ({ ...previous, business_number: event.target.value }))}
                                placeholder="Optional office number"
                                aria-invalid={businessStatus ? !businessStatus.ok : undefined}
                                aria-describedby="contact-business-number-status"
                            />
                            <PhoneStatusLine id="contact-business-number-status" raw={contactForm.business_number} status={businessStatus} />
                        </div>
                        <div>
                            <Label htmlFor="contact-company">Company</Label>
                            <Input
                                id="contact-company"
                                autoComplete="organization"
                                value={contactForm.company_name}
                                onChange={(event) => setContactForm((previous) => ({ ...previous, company_name: event.target.value }))}
                                placeholder="Acme Roofing"
                            />
                        </div>
                        <div>
                            <Label htmlFor="contact-job-title">Job Title or Role</Label>
                            <Input
                                id="contact-job-title"
                                autoComplete="organization-title"
                                value={contactForm.job_title}
                                onChange={(event) => setContactForm((previous) => ({ ...previous, job_title: event.target.value }))}
                                placeholder="Operations Manager"
                            />
                        </div>
                        <div>
                            <Label htmlFor="contact-best-time">Best Time to Call</Label>
                            <Input
                                id="contact-best-time"
                                value={contactForm.best_time_to_call}
                                onChange={(event) => setContactForm((previous) => ({ ...previous, best_time_to_call: event.target.value }))}
                                placeholder="Mon–Fri, 9–11 AM"
                            />
                        </div>
                        <div>
                            <Label htmlFor="contact-timezone">Timezone</Label>
                            <Input
                                id="contact-timezone"
                                value={contactForm.timezone}
                                onChange={(event) => setContactForm((previous) => ({ ...previous, timezone: event.target.value }))}
                                placeholder="America/New_York"
                                list="contact-timezone-options"
                                autoComplete="off"
                                aria-invalid={timezoneError ? true : undefined}
                                aria-describedby={timezoneError ? "contact-timezone-error" : undefined}
                            />
                            <datalist id="contact-timezone-options">
                                {timeZones.map((zone) => (
                                    <option key={zone} value={zone} />
                                ))}
                            </datalist>
                            {timezoneError ? (
                                <p id="contact-timezone-error" role="alert" className="mt-1 text-xs text-destructive">{timezoneError}</p>
                            ) : null}
                        </div>
                        <div>
                            <Label htmlFor="contact-preferred-method">Preferred Contact Method</Label>
                            <Select
                                id="contact-preferred-method"
                                ariaLabel="Preferred Contact Method"
                                value={contactForm.preferred_contact_method}
                                onChange={(next) => setContactForm((previous) => ({ ...previous, preferred_contact_method: next }))}
                            >
                                <option value="">No preference</option>
                                <option value="phone">Phone</option>
                                <option value="email">Email</option>
                                <option value="sms">SMS</option>
                                <option value="whatsapp">WhatsApp</option>
                            </Select>
                        </div>
                        <div className="sm:col-span-2 lg:col-span-3">
                            <Label htmlFor="contact-calling-notes">Calling Notes</Label>
                            <textarea
                                id="contact-calling-notes"
                                value={contactForm.calling_notes}
                                onChange={(event) => setContactForm((previous) => ({ ...previous, calling_notes: event.target.value }))}
                                placeholder="Context the agent should know before calling"
                                className="flex min-h-20 w-full rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground ring-offset-background transition-[background-color,border-color,box-shadow] placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                            />
                        </div>
                        <label className="flex items-start gap-3 rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 sm:col-span-2 lg:col-span-3">
                            <input
                                type="checkbox"
                                checked={contactForm.do_not_call}
                                onChange={(event) => setContactForm((previous) => ({ ...previous, do_not_call: event.target.checked }))}
                                className="mt-0.5 h-4 w-4 rounded border-input accent-amber-600"
                            />
                            <span>
                                <span className="block text-sm font-medium text-foreground">Do not call this contact</span>
                                <span className="block text-xs text-muted-foreground">This is an operational suppression flag. The dialer will exclude the contact; the agent will never be asked to discuss it.</span>
                            </span>
                        </label>
                    </div>
                )}
            </div>

            {!editingContact ? (
                <div className="mb-4">
                    <ContactPermissionFields idPrefix="contact-add" disabled={savingContact} {...addPermission.fieldProps} />
                </div>
            ) : null}
            {contactFormError ? (
                <p role="alert" className="mb-3 text-sm text-destructive">{contactFormError}</p>
            ) : null}
            {optionalFieldProblem ? (
                <p id="contact-optional-problem" role="alert" className="mb-3 text-sm text-destructive">{optionalFieldProblem}</p>
            ) : null}
            <div className="flex flex-wrap gap-2">
                <Button type="submit" size="sm" disabled={savingContact || !contactFormValid}>
                    {savingContact ? <Loader2 className="h-4 w-4 animate-spin" /> : (editingContact ? "Save changes" : "Add")}
                </Button>
                <Button type="button" variant="outline" size="sm" onClick={closeContactForm}>
                    Cancel
                </Button>
            </div>
        </form>
    ) : null;

    const activeListName = selectedListId ? "the selected list" : null;

    return (
        <DashboardLayout title="Contacts" description="Import and manage the contacts for your campaigns">
            {/* QA F1-15: the Do-Not-Call list had no screen. */}
            <div className="mb-4 flex justify-end">
                <Link href="/contacts/do-not-call" className="text-sm font-semibold text-foreground underline-offset-4 hover:underline">
                    Do-Not-Call list
                </Link>
            </div>
            {loading ? (
                <div className="max-w-5xl">
                    <LoadingState title="Loading campaigns…" />
                </div>
            ) : campaignsLoadFailure ? (
                <div className="max-w-5xl">
                    <ErrorState message="Could not load your campaigns." requestId={campaignsLoadFailure.requestId} onRetry={loadCampaigns} />
                </div>
            ) : campaigns.length === 0 ? (
                <div className="max-w-5xl space-y-6">
                    <ContactRequirementsGuide />
                    <EmptyState
                        title={allowed.create ? "Create a campaign first" : "No campaigns yet"}
                        message={`Every contact belongs to a campaign so calls, recordings, and results stay organised in the right workspace.${allowed.create ? "" : " Ask an account admin to create one."}`}
                        primaryActionLabel={allowed.create ? "Create a campaign" : undefined}
                        primaryActionHref={allowed.create ? "/campaigns" : undefined}
                    />
                </div>
            ) : !firstLoadDone ? (
                <div className="max-w-5xl">
                    <LoadingState title="Loading contacts…" />
                </div>
            ) : contactsError && !campaignHasContacts ? (
                <div className="max-w-5xl">
                    <ErrorState message={contactsError} requestId={contactsErrorRequestId} onRetry={loadContacts} />
                </div>
            ) : campaignHasContacts ? (
                // ─────────────── Contacts HOME ───────────────
                <div className="space-y-6">
                    <ContactRequirementsGuide />
                    {/* Toolbar: campaign selector + search + add-more */}
                    <motion.div
                        initial={{ opacity: 0, y: 10 }}
                        animate={{ opacity: 1, y: 0 }}
                        className="flex flex-col gap-3 xl:flex-row xl:items-center xl:justify-between"
                    >
                        <div className="flex flex-1 flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-center">
                            <Select
                                value={selectedCampaign}
                                onChange={(next) => setSelectedCampaign(next)}
                                ariaLabel="Select campaign"
                                lightThemeGreen
                                className="w-full sm:w-64"
                                selectClassName="rounded-xl border border-border bg-background/70 px-3 py-2 text-sm font-semibold text-foreground shadow-sm outline-none focus:border-border focus:outline-none focus-visible:ring-0 focus-visible:ring-offset-0 h-auto hover:bg-background/80"
                            >
                                {campaigns.map((campaign) => (
                                    <option key={campaign.id} value={campaign.id}>{campaign.name}</option>
                                ))}
                            </Select>
                            <div className="relative w-full sm:max-w-xs">
                                <label htmlFor="contacts-search" className="sr-only">Search contacts by phone number</label>
                                <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                                <input
                                    id="contacts-search"
                                    type="text"
                                    value={search}
                                    onChange={(e) => setSearch(e.target.value)}
                                    placeholder="Search by phone number…"
                                    className="w-full rounded-lg border border-border bg-background py-2 pl-9 pr-3 text-sm text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-ring/40"
                                />
                            </div>
                        </div>
                        {canChange && (
                            <Button
                                className="w-full sm:w-auto xl:shrink-0"
                                aria-expanded={showUploadPanel}
                                aria-controls="contacts-upload-panel"
                                onClick={() => { setShowUploadPanel((v) => !v); clearResult(); }}
                            >
                                <Plus className="w-4 h-4" />
                                Add more contacts
                            </Button>
                        )}
                    </motion.div>

                    {/* Collapsible upload panel + last import result */}
                    {showUploadPanel && (
                        <div id="contacts-upload-panel" className="space-y-4">
                            {uploadPermissionBlock}
                            {/* Look at the file BEFORE it becomes live dials
                                (goals.md §11): how we read each column, which
                                rows have problems, and who appears twice.
                                Writes nothing — the existing upload below is
                                still what commits. */}
                            <div className="content-card">
                                <h3 className="mb-1 text-sm font-semibold text-foreground">
                                    Check the file first
                                </h3>
                                <p className="mb-3 text-xs text-muted-foreground">
                                    See how your columns will be read and what needs
                                    attention. Nothing is saved at this step.
                                </p>
                                <CsvImportMapper onConfirm={(mapperFile, country) => void handleMapperImport(mapperFile, country)} busy={uploading} />
                            </div>
                            {uploadCard}
                        </div>
                    )}
                    {resultCard}

                    {/* Contact lists — one card per uploaded list */}
                    <ContactLists
                        campaignId={selectedCampaign}
                        refreshToken={listsRefreshToken}
                        selectedListId={selectedListId}
                        onSelectList={setSelectedListId}
                        readOnly={!canChange}
                    />

                    {/* Contacts table */}
                    <motion.div
                        initial={{ opacity: 0, y: 10 }}
                        animate={{ opacity: 1, y: 0 }}
                        className="content-card"
                    >
                        <div className="mb-4 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                            <h3 className="min-w-0 text-lg font-semibold text-foreground">
                                Contacts
                                {activeListName && (
                                    <span className="block text-sm font-normal text-muted-foreground sm:ml-2 sm:inline">· filtered to {activeListName}</span>
                                )}
                            </h3>
                            {canChange && <Button
                                size="sm"
                                className="w-full sm:w-auto"
                                aria-expanded={showAddContact}
                                aria-controls="contact-inline-form"
                                onClick={startAddContact}
                            >
                                <Plus className="w-4 h-4" />
                                Add contact
                            </Button>}
                        </div>

                        {contactEditor}

                        {contactsError ? (
                            <ErrorState message={contactsError} requestId={contactsErrorRequestId} onRetry={loadContacts} />
                        ) : contactsLoading || !answerIsCurrent ? (
                            <LoadingState title="Loading contacts…" />
                        ) : contacts.length === 0 ? (
                            <EmptyState kind="search" title="No contacts match your search or filter." />
                        ) : (
                            <>
                            <div className="space-y-3 md:hidden">
                                {contacts.map((contact) => {
                                    const displayName = contact.first_name || contact.last_name
                                        ? `${contact.first_name || ""} ${contact.last_name || ""}`.trim()
                                        : contact.full_name?.trim() || "Name unavailable";
                                    return (
                                        <article key={contact.id} className={`rounded-xl border border-border p-4 ${contact.is_lead ? "bg-emerald-500/5" : "bg-background/40"}`}>
                                            <div className="flex items-start justify-between gap-3">
                                                <div className="min-w-0">
                                                    <p className="break-words text-sm font-semibold tabular-nums text-foreground">{contact.phone_number}</p>
                                                     <p className="mt-1 truncate text-sm text-muted-foreground">{displayName}</p>
                                                     <ContactCapturedDetails leadId={contact.id} latestNote={contact.latest_analysis_note} />
                                                     <p className="truncate text-xs text-muted-foreground">
                                                         {[contact.job_title, contact.company_name].filter(Boolean).join(" · ") || contact.email || "No company or email"}
                                                     </p>
                                                     {(contact.best_time_to_call || contact.timezone || contact.preferred_contact_method) && (
                                                         <p className="mt-1 text-xs text-muted-foreground">
                                                             {[contact.best_time_to_call, contact.timezone, contact.preferred_contact_method].filter(Boolean).join(" · ")}
                                                         </p>
                                                     )}
                                                 </div>
                                                 {contact.do_not_call ? (
                                                     <span className="shrink-0 rounded-full border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-xs font-medium text-amber-700 dark:text-amber-300">
                                                         Do not call
                                                     </span>
                                                 ) : contact.is_lead ? (
                                                    <span className="shrink-0 rounded-full border border-emerald-500/20 bg-emerald-500/10 px-2 py-0.5 text-xs font-medium text-emerald-700 dark:text-emerald-400">
                                                        Lead — follow up
                                                    </span>
                                                ) : (
                                                    <span className="shrink-0 rounded-full border border-border bg-muted px-2 py-0.5 text-xs font-medium text-muted-foreground">
                                                        {humanizeOutcome(contact.last_call_result || contact.status)}
                                                    </span>
                                                )}
                                            </div>
                                            {/* pr-12: keeps Edit/Delete clear of the fixed chat
                                                launcher's lane while scrolling (Group C, 2026-10). */}
                                            {canChange && <div className="mt-3 flex justify-end gap-2 border-t border-border/60 pt-3 pr-12">
                                                <button
                                                    type="button"
                                                    onClick={() => startEditContact(contact)}
                                                    aria-label={`Edit ${contact.phone_number}`}
                                                    className="inline-flex h-11 items-center gap-2 rounded-lg border border-border px-3 text-sm font-medium text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                                                >
                                                    <Pencil className="h-4 w-4" aria-hidden /> Edit
                                                </button>
                                                <button
                                                    type="button"
                                                    onClick={() => setRemoveTarget({ id: contact.id, phone: contact.phone_number })}
                                                    disabled={deletingContactId === contact.id}
                                                    aria-label={`Delete ${contact.phone_number}`}
                                                    className="inline-flex h-11 w-11 items-center justify-center rounded-lg border border-border text-muted-foreground transition-colors hover:border-destructive/30 hover:bg-destructive/10 hover:text-destructive disabled:opacity-50"
                                                >
                                                    {deletingContactId === contact.id ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : <Trash2 className="h-4 w-4" aria-hidden />}
                                                </button>
                                            </div>}
                                            {contactDeleteError?.id === contact.id ? (
                                                <p role="alert" className="mt-2 text-sm text-destructive">{contactDeleteError.message}</p>
                                            ) : null}
                                        </article>
                                    );
                                })}
                            </div>
                            <div className="hidden overflow-x-auto md:block">
                                <table className="w-full">
                                    <thead className="border-b border-border">
                                        <tr>
                                             <th className="whitespace-nowrap px-4 py-2 text-left text-xs font-medium uppercase text-muted-foreground">Contact</th>
                                             <th className="whitespace-nowrap px-4 py-2 text-left text-xs font-medium uppercase text-muted-foreground">Company / role</th>
                                             <th className="whitespace-nowrap px-4 py-2 text-left text-xs font-medium uppercase text-muted-foreground">Call window</th>
                                            <th className="whitespace-nowrap px-4 py-2 text-left text-xs font-medium uppercase text-muted-foreground">Status</th>
                                            <th className="whitespace-nowrap px-4 py-2 text-right text-xs font-medium uppercase text-muted-foreground">Actions</th>
                                        </tr>
                                    </thead>
                                    <tbody className="divide-y divide-border/60">
                                        {contacts.map((contact) => (
                                            <tr key={contact.id} className={`transition-colors hover:bg-muted/30 ${contact.is_lead ? "bg-green-500/5" : ""}`}>
                                                 <td className="px-4 py-3 text-sm">
                                                     <p className="font-medium text-foreground">{contact.first_name || contact.last_name
                                                         ? `${contact.first_name || ""} ${contact.last_name || ""}`.trim()
                                                         : contact.full_name?.trim() || "Name unavailable"}</p>
                                                     <p className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">{contact.phone_number}</p>
                                                     {contact.email ? <p className="max-w-56 truncate text-xs text-muted-foreground">{contact.email}</p> : null}
                                                     <ContactCapturedDetails leadId={contact.id} latestNote={contact.latest_analysis_note} />
                                                 </td>
                                                 <td className="px-4 py-3 text-sm text-muted-foreground">
                                                     <p>{contact.company_name || "--"}</p>
                                                     {contact.job_title ? <p className="text-xs">{contact.job_title}</p> : null}
                                                 </td>
                                                 <td className="px-4 py-3 text-sm text-muted-foreground">
                                                     <p>{contact.best_time_to_call || "Any time"}</p>
                                                     <p className="text-xs">{[contact.timezone, contact.preferred_contact_method].filter(Boolean).join(" · ") || "No preference"}</p>
                                                 </td>
                                                 <td className="whitespace-nowrap px-4 py-3 text-sm">
                                                     {contact.do_not_call ? (
                                                         <span className="w-fit rounded-full border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-xs font-medium text-amber-700 dark:text-amber-300">
                                                             Do not call
                                                         </span>
                                                     ) : contact.is_lead ? (
                                                        <span className="w-fit rounded-full border border-emerald-500/20 bg-emerald-500/10 px-2 py-0.5 text-xs font-medium text-emerald-700 dark:text-emerald-400">
                                                            Lead — follow up
                                                        </span>
                                                    ) : (
                                                        <span className="rounded-full border border-border bg-muted px-2 py-0.5 text-xs font-medium text-muted-foreground">
                                                            {humanizeOutcome(contact.last_call_result || contact.status)}
                                                        </span>
                                                    )}
                                                </td>
                                                <td className="whitespace-nowrap px-4 py-3 text-right">
                                                    {canChange && <div className="flex items-center justify-end gap-1">
                                                        <button
                                                            type="button"
                                                            onClick={() => startEditContact(contact)}
                                                            aria-label={`Edit ${contact.phone_number}`}
                                                            title="Edit contact"
                                                            className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                                                        >
                                                            <Pencil className="h-3.5 w-3.5" />
                                                        </button>
                                                        <button
                                                            type="button"
                                                            onClick={() => setRemoveTarget({ id: contact.id, phone: contact.phone_number })}
                                                            disabled={deletingContactId === contact.id}
                                                            aria-label={`Delete ${contact.phone_number}`}
                                                            title="Remove contact"
                                                            className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-destructive/10 hover:text-destructive disabled:opacity-50"
                                                        >
                                                            {deletingContactId === contact.id ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Trash2 className="h-3.5 w-3.5" />}
                                                        </button>
                                                    </div>}
                                                    {contactDeleteError?.id === contact.id ? (
                                                        <p role="alert" className="mt-1 whitespace-normal text-xs text-destructive">{contactDeleteError.message}</p>
                                                    ) : null}
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                            <div className="mt-4 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between" data-testid="contacts-paging">
                                <p className="text-sm text-muted-foreground">
                                    Showing {(page - 1) * CONTACTS_PAGE_SIZE + 1} to {(page - 1) * CONTACTS_PAGE_SIZE + contacts.length} of {contactsTotal} contacts
                                </p>
                                <div className="flex gap-2 sm:ml-auto">
                                    <button
                                        type="button"
                                        onClick={() => setPage(Math.max(1, page - 1))}
                                        disabled={page <= 1}
                                        className="rounded-lg border border-border bg-background px-3 py-1.5 text-sm font-semibold text-foreground transition-colors duration-150 ease-out hover:bg-accent hover:text-accent-foreground disabled:cursor-not-allowed disabled:opacity-50"
                                    >
                                        Previous
                                    </button>
                                    <button
                                        type="button"
                                        onClick={() => setPage(page + 1)}
                                        disabled={page * CONTACTS_PAGE_SIZE >= contactsTotal}
                                        className="rounded-lg border border-border bg-background px-3 py-1.5 text-sm font-semibold text-foreground transition-colors duration-150 ease-out hover:bg-accent hover:text-accent-foreground disabled:cursor-not-allowed disabled:opacity-50"
                                    >
                                        Next
                                    </button>
                                </div>
                            </div>
                            </>
                        )}
                    </motion.div>
                </div>
            ) : (
                // ─────────────── Empty campaign: add one or import many ───────────────
                <div className="max-w-5xl space-y-6">
                    <ContactRequirementsGuide />
                    {!canChange ? (
                        <div className="content-card space-y-3">
                            <div>
                                <h3 className="text-lg font-semibold text-foreground">No contacts in this campaign yet</h3>
                                <p className="mt-1 text-sm text-muted-foreground">
                                    Your role can view contacts but not add them. Ask an account admin to add contacts.
                                </p>
                            </div>
                            <Select
                                value={selectedCampaign}
                                onChange={(next) => setSelectedCampaign(next)}
                                ariaLabel="Select campaign"
                                lightThemeGreen
                                className="w-full sm:w-64"
                                selectClassName="rounded-xl border border-border bg-background/70 px-3 py-2 text-sm font-semibold text-foreground shadow-sm outline-none focus:border-border focus:outline-none focus-visible:ring-0 focus-visible:ring-offset-0 h-auto hover:bg-background/80"
                            >
                                {campaigns.map((campaign) => (
                                    <option key={campaign.id} value={campaign.id}>{campaign.name}</option>
                                ))}
                            </Select>
                        </div>
                    ) : (<>
                    <motion.div
                        initial={{ opacity: 0, y: 10 }}
                        animate={{ opacity: 1, y: 0 }}
                        className="content-card"
                    >
                        <div className="mb-4 flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                            <div>
                                <h3 className="text-lg font-semibold text-foreground">Add a contact manually</h3>
                                <p className="mt-1 text-sm text-muted-foreground">
                                    Enter one person now, or use the CSV importer below for a list.
                                </p>
                            </div>
                            <Button
                                size="sm"
                                className="w-full sm:w-auto"
                                aria-expanded={showAddContact}
                                aria-controls="contact-inline-form"
                                onClick={startAddContact}
                            >
                                <Plus className="h-4 w-4" />
                                Add contact
                            </Button>
                        </div>
                        {contactEditor}
                    </motion.div>
                    {uploadPermissionBlock}
                    {uploadCard}
                    </>)}
                    {resultCard}
                </div>
            )}
            <ConfirmDialog
                open={removeTarget !== null}
                onOpenChange={(open) => { if (!open) setRemoveTarget(null); }}
                intent="delete"
                title="Remove contact"
                description=""
                warningText={removeTarget ? `Remove ${removeTarget.phone} from this campaign? It will no longer be dialed.` : ""}
                confirmLabel="Remove contact"
                onConfirm={() => (removeTarget ? removeContact(removeTarget.id) : undefined)}
            />
        </DashboardLayout>
    );
}
