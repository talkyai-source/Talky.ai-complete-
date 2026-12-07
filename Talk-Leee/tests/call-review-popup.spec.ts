import { expect as baseExpect, test, type Page, type Route } from "@playwright/test";
import * as fs from "node:fs";
import * as path from "node:path";
import { E2E_AUTH_TOKEN, E2E_PERMISSIONS, E2E_USER, mockApi, mockDashboardApi, mockPageApis, signInAsE2eUser } from "./support/session";

/*
 * Call history: the "Call review" popup that opens when a call ends, in each
 * of its states, measured OPENED at every supported size in light and dark,
 * for an account admin and a member. A read-only member's call ends and no
 * popup opens. The same thumbs on the Recordings page are measured in their
 * read-failed state for each role that sees them; a read-only member sees none.
 *
 * Every /api/v1 request is answered here; nothing reaches a backend. Run it
 * against a build made with NEXT_PUBLIC_API_BASE_URL=http://localhost:3100/api/v1
 * and served on port 3100 (localhost, not 127.0.0.1: the page and its API must
 * share one origin, as the mocks send no CORS headers).
 *
 * Set CALL_REVIEW_MEASUREMENTS_DIR to write every reading to readings.jsonl there.
 */

const ORIGIN = "http://localhost:3100";
test.use({ baseURL: ORIGIN });
// Playwright's own 5 s default stands. A very slow machine may set PW_EXPECT_TIMEOUT, in milliseconds; no assertion changes.
const SLOW_MACHINE_TIMEOUT = Number(process.env.PW_EXPECT_TIMEOUT);
const expect = SLOW_MACHINE_TIMEOUT > 0 ? baseExpect.configure({ timeout: SLOW_MACHINE_TIMEOUT }) : baseExpect;
test.setTimeout(180_000);

const SIZES: Array<[number, number]> = [
    [320, 568], [360, 740], [375, 667], [390, 844], [414, 896], [768, 1024], [820, 1180],
    [1024, 768], [1280, 800], [1366, 768], [1440, 900], [1536, 864], [1920, 1080],
];
const THEMES = ["light", "dark"] as const;
type Theme = (typeof THEMES)[number];

type Role = { label: string; me: string; permissions: string[] };
const ACCOUNT_ADMIN: Role = { label: "account admin", me: "tenant_admin", permissions: [...E2E_PERMISSIONS] };
const MEMBER: Role = { label: "member", me: "user", permissions: [...E2E_PERMISSIONS] };
// Reads only: no calls:create, so the server would refuse a review from this person.
const READ_ONLY_MEMBER: Role = { label: "read-only member", me: "user", permissions: E2E_PERMISSIONS.filter((permission) => permission.endsWith(":read")) };

const SENTENCE = "Your earlier review could not be loaded.";
const SAVE_REFUSAL = "The review could not be saved right now. Please try again in a moment.";
const TOASTS = '[role="status"][aria-label$=" notification"], [role="alert"][aria-label$=" notification"]';

// The four calls in the list. Each has its own answer to "this person's earlier review".
const ENDING = { id: "call-ending", number: "+15550000001" }; // in progress, then ended; no earlier review (404)
const UP = { id: "call-up", number: "+15550000002" }; // earlier review: thumbs up
const DOWN = { id: "call-down", number: "+15550000003" }; // earlier review: thumbs down, with tags and a comment; its save is refused
const FAILED = { id: "call-failed", number: "+15550000004" }; // the read fails (500) until the spec lets it succeed
const EARLIER_TAGS = ["wrong_info", "too_pushy"];
const EARLIER_COMMENT = "Kept pitching after two refusals.";
const T = "2026-11-30T10:00:00Z";

// ConversationReview (src/lib/extended-api.ts:10).
const review = (callId: string, rating: number, tags: string[] = [], comment: string | null = null) => ({
    id: `review-${callId}`, call_id: callId, campaign_id: "camp-e2e", user_id: E2E_USER.id, rating, tags, comment,
    prompt_template: null, prompt_version: null, prompt_hash: null, awarded_points: 0, created_at: T, updated_at: T,
});
// CallListItem (src/lib/dashboard-api.ts fetchCallList).
const listItem = (call: { id: string; number: string }, status: string) => ({
    id: call.id, timestamp: T, to_number: call.number, status, direction: "outbound", campaign_id: "camp-e2e", campaign_name: "E2E Campaign", duration_seconds: 42,
});

// ───────────────────────── the stand-in for the server ─────────────────────────

type Server = {
    /** GETs no mock answered, and writes other than the review PATCH. */
    unanswered: string[];
    /** The ended call's status, as the list reports it. */
    ended: boolean;
    listReadsSinceEnded: number;
    /** Reads of the earlier review, per call. */
    reads: Record<string, number>;
    /** The review PATCHs, per call, with their bodies. */
    saves: Array<{ callId: string; body: { rating: number } }>;
    /** Hold the next read / save of the ending call until release(). */
    holdRead: boolean;
    holdSave: boolean;
    release: () => void;
    /** FAILED's read: 500 until this is true. */
    failedReadWorks: boolean;
};

const json = (route: Route, status: number, body: unknown) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

async function openApp(page: Page, options: { theme: Theme; role: Role; recordings?: boolean }): Promise<Server> {
    let open: () => void = () => {};
    let gate = new Promise<void>((resolve) => { open = resolve; });
    const server: Server = {
        unanswered: [], ended: false, listReadsSinceEnded: 0, reads: {}, saves: [], holdRead: false, holdSave: false, failedReadWorks: false,
        release: () => { open(); gate = new Promise<void>((resolve) => { open = resolve; }); },
    };
    // Registered first, so it runs last: whatever no mock answered.
    await page.route((url) => /\/api\/v1(?:\/|$)/.test(url.pathname), async (route) => {
        const request = route.request();
        if (request.resourceType() === "document") return route.fallback();
        server.unanswered.push(`${request.method()} ${new URL(request.url()).pathname.replace(/^.*?\/api\/v1/, "")}`);
        return json(route, 404, { detail: "Not Found" });
    });
    await signInAsE2eUser(page);
    await page.context().addCookies([{ name: "talklee_auth_token", value: E2E_AUTH_TOKEN, url: ORIGIN }]);
    await mockDashboardApi(page);
    await mockPageApis(page);
    await mockApi(page, [
        { path: "/auth/me", body: { ...E2E_USER, role: options.role.me } },
        { path: "/rbac/users/me/permissions", body: { permissions: options.role.permissions } },
        // Saved notes and labels of each row: nothing saved (use-call-history-workflow.ts).
        { path: /^\/calls\/[^/]+\/workflow$/, body: { workflow: null } },
        // RecordingListResponse (extended-api.ts:100): one recording, of the call whose review read fails.
        { path: "/recordings", body: options.recordings ? { items: [{ id: "rec-1", call_id: FAILED.id, phone_number: FAILED.number, created_at: T, duration_seconds: 42, file_size_bytes: 1000, status: "available", legal_hold: false }], page: 1, page_size: 20, total: 1 } : { items: [], page: 1, page_size: 20, total: 0 } },
    ]);
    // Registered last, so it runs first: the call list and the review of each call.
    await page.route((url) => /\/api\/v1\/calls(?:\/|$)/.test(url.pathname), async (route) => {
        const request = route.request();
        const apiPath = new URL(request.url()).pathname.replace(/^.*?\/api\/v1/, "").replace(/\/+$/, "");
        if (request.method() === "GET" && apiPath === "/calls") {
            if (server.ended) server.listReadsSinceEnded += 1;
            const items = [listItem(ENDING, server.ended ? "completed" : "in_progress"), listItem(UP, "completed"), listItem(DOWN, "completed"), listItem(FAILED, "completed")];
            return json(route, 200, { items, total: items.length, next_cursor: null });
        }
        const match = /^\/calls\/([^/]+)\/review$/.exec(apiPath);
        if (!match) return route.fallback();
        const callId = match[1];
        if (request.method() === "GET") {
            server.reads[callId] = (server.reads[callId] ?? 0) + 1;
            if (callId === ENDING.id) {
                if (server.holdRead) await gate;
                // The real server's "no review yet".
                return json(route, 404, { detail: "Review not found" });
            }
            if (callId === UP.id) return json(route, 200, review(callId, 5));
            if (callId === DOWN.id) return json(route, 200, review(callId, 2, EARLIER_TAGS, EARLIER_COMMENT));
            if (callId === FAILED.id) return server.failedReadWorks ? json(route, 200, review(callId, 2, EARLIER_TAGS, EARLIER_COMMENT)) : json(route, 500, { detail: "Internal Server Error" });
            return route.fallback();
        }
        if (request.method() === "PATCH") {
            const body = request.postDataJSON() as { rating: number };
            server.saves.push({ callId, body });
            if (callId === ENDING.id && server.holdSave) await gate;
            if (callId === DOWN.id) return json(route, 500, { error: { code: "server_error", message: SAVE_REFUSAL, request_id: "r-e2e" } });
            const saved = callId === FAILED.id ? review(callId, body.rating, EARLIER_TAGS, EARLIER_COMMENT) : review(callId, body.rating);
            return json(route, 200, saved);
        }
        return route.fallback();
    });
    await page.addInitScript((theme) => {
        try { window.localStorage.setItem("talklee.theme", theme); } catch { /* storage unavailable */ }
    }, options.theme);
    await page.addInitScript(installProbe);
    return server;
}

// ───────────────────────── measurement, run in the page ─────────────────────────

type ControlReading = {
    name: string; disabled: boolean;
    /** Wholly inside the popup (or the device window, on a page) once scrolled to. */
    reachable: boolean;
    /** elementFromPoint at the centre and at two corners, 4px in: each must land on the control. */
    covered: string[];
    rectangularHits?: HitReading[];
    curvedHits?: HitReading[];
    circular?: boolean;
    bounds?: number[];
    /** scrollWidth <= clientWidth and scrollHeight <= clientHeight. */
    clipped: boolean;
};
type HitReading = {
    point: string; x: number; y: number; hit: string | null; passed: boolean; insideShape: boolean;
};
type ScrollReading = { element: string; x: number; y: number; scrollable: boolean };
type Reading = {
    missing: boolean;
    rect: number[];
    /** The whole popup inside the device window. */
    inside: boolean;
    scrollBefore?: ScrollReading[];
    scrollAfter?: ScrollReading[];
    /** Its content scrolls inside it. */
    scrollsInside: boolean;
    controls: ControlReading[];
    /** The sentence, the error line and the "Review saved" line: text, and whether it is cut. */
    lines: Array<{ text: string; clipped: boolean }>;
    /** documentElement.scrollWidth <= innerWidth. */
    noSpill: boolean;
    scrollWidth: number;
    innerWidth: number;
    toasts: string[];
    /** A toast lies over part of the measured area. */
    toastOverArea: boolean;
    /**
     * The thumbs group and each line under it (the error line, the "could not be loaded" line, Try again):
     * how far, in px, its horizontal centre is from the centre of the popup's body (popup), and how far its
     * left edge is from the left edge of the thumbs column (Recordings). Null when there are no thumbs.
     */
    thumbs: { fromBodyCentre: number[]; fromColumnLeft: number[]; names: string[] } | null;
};
type Probe = { popup(): Reading; area(selector: string): Reading };

function installProbe() {
    const win = window as unknown as { __cr?: Probe };
    if (win.__cr) return;
    const visible = (el: Element) => {
        if (!el.isConnected) return false;
        if (!(el as HTMLElement).checkVisibility({ checkOpacity: false, checkVisibilityCSS: true })) return false;
        const r = el.getBoundingClientRect();
        return r.width > 1.5 && r.height > 1.5;
    };
    const name = (el: Element) => (el.getAttribute("aria-label") || (el as HTMLElement).innerText || "").replace(/\s+/g, " ").trim();
    const toastList = () => Array.from(document.querySelectorAll('[role="status"][aria-label$=" notification"], [role="alert"][aria-label$=" notification"]')).filter(visible);
    const clipped = (el: Element) => el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight;
    const crosses = (a: DOMRect, b: DOMRect) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1 && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1;
    const scrollOffsets = (el: Element) => {
        const offsets: ScrollReading[] = [];
        for (let parent = el.parentElement; parent; parent = parent.parentElement) {
            const style = getComputedStyle(parent);
            const viewport = parent === document.scrollingElement;
            const scrollable = ((viewport || /^(auto|scroll)$/.test(style.overflowX)) && parent.scrollWidth > parent.clientWidth)
                || ((viewport || /^(auto|scroll)$/.test(style.overflowY)) && parent.scrollHeight > parent.clientHeight);
            offsets.push({ element: parent.id || parent.tagName.toLowerCase(), x: parent.scrollLeft, y: parent.scrollTop, scrollable });
        }
        return offsets;
    };

    const measure = (root: Element | null, isPopup: boolean): Reading => {
        const toasts = toastList();
        if (!root) return { missing: true, rect: [], inside: false, scrollsInside: false, controls: [], lines: [], noSpill: false, scrollWidth: 0, innerWidth, toasts: toasts.map(name), toastOverArea: false, thumbs: null };
        const scroller = isPopup ? (Array.from(root.children).find((child) => /(auto|scroll)/.test(getComputedStyle(child).overflowY)) as HTMLElement | undefined) : undefined;
        const controls: ControlReading[] = [];
        const recordingCard = root.hasAttribute("data-e2e-recording-card");
        const scrollBefore = recordingCard ? scrollOffsets(root) : undefined;
        const controlSelector = recordingCard
            ? 'button, a[href], input:not([type="hidden"]), select, textarea, summary, audio[controls], video[controls], [tabindex], [contenteditable="true"], [role="button"], [role="link"], [role="slider"]'
            : "button, a[href]";
        for (const el of Array.from(root.querySelectorAll(controlSelector)).filter(visible)) {
            el.scrollIntoView({ block: "center", inline: "nearest" });
            // On a page, scrollIntoView can also move a Modal-like clipped ancestor; a popup's own box must not move.
            if (isPopup) (root as HTMLElement).scrollTop = 0;
            const box = root.getBoundingClientRect();
            const r = el.getBoundingClientRect();
            const allowance = recordingCard ? 0 : 1;
            const inWindow = r.left >= -allowance && r.top >= -allowance && r.right <= innerWidth + allowance && r.bottom <= innerHeight + allowance;
            const inRoot = r.left >= box.left - allowance && r.right <= box.right + allowance
                && (!isPopup && !recordingCard || (r.top >= box.top - allowance && r.bottom <= box.bottom + allowance));
            const style = getComputedStyle(el);
            const radii = [style.borderTopLeftRadius, style.borderTopRightRadius, style.borderBottomRightRadius, style.borderBottomLeftRadius].map((value) => {
                const [horizontal, vertical = horizontal] = value.replace(/calc\(infinity \* 1px\)/g, "1e20px").split(/\s+/);
                const resolve = (part: string, size: number) => (parseFloat(part) || 0) * (part.endsWith("%") ? size / 100 : 1);
                return { x: resolve(horizontal, r.width), y: resolve(vertical, r.height) };
            });
            const [tl, tr, br, bl] = radii;
            // CSS reduces all radii by the same factor when adjacent corners overlap.
            const factor = Math.min(1, r.width / (tl.x + tr.x), r.width / (bl.x + br.x), r.height / (tl.y + bl.y), r.height / (tr.y + br.y));
            for (const radius of radii) {
                radius.x *= factor;
                radius.y *= factor;
            }
            const halfWidth = r.width / 2;
            const halfHeight = r.height / 2;
            // Use a subpixel allowance for shape classification only, never for hit coordinates or viewport bounds.
            const circular = recordingCard && Math.abs(r.width - r.height) < 0.01
                && radii.every(({ x, y }) => Math.abs(x - halfWidth) < 0.01 && Math.abs(y - halfHeight) < 0.01);
            const covered: string[] = [];
            const rectangularPoints: Array<[string, number, number]> = [
                ["centre", (r.left + r.right) / 2, (r.top + r.bottom) / 2],
                ["top-left", r.left + 4, r.top + 4],
                ["bottom-right", r.right - 4, r.bottom - 4],
            ];
            const sample = ([point, x, y]: [string, number, number]): HitReading => {
                const hit = document.elementFromPoint(x, y);
                const localX = x - r.left;
                const localY = y - r.top;
                const left = localX < halfWidth;
                const top = localY < halfHeight;
                const radius = top ? (left ? tl : tr) : (left ? bl : br);
                const dx = Math.max(0, radius.x - (left ? localX : r.width - localX));
                const dy = Math.max(0, radius.y - (top ? localY : r.height - localY));
                return {
                    point, x, y,
                    hit: hit ? `${hit.tagName.toLowerCase()}${hit.id ? `#${hit.id}` : ""}${hit.classList.length ? `.${Array.from(hit.classList).join(".")}` : ""}` : null,
                    passed: hit !== null && el.contains(hit),
                    insideShape: localX >= 0 && localX <= r.width && localY >= 0 && localY <= r.height
                        && ((dx === 0 || radius.x === 0 || dy === 0 || radius.y === 0) || Math.hypot(dx / radius.x, dy / radius.y) <= 1),
                };
            };
            const rectangularHits = rectangularPoints.map(sample);
            const diagonal = Math.min(halfWidth, halfHeight) / Math.SQRT2 - 4 / Math.SQRT2;
            const curvedHits = circular ? ([
                ["top-left curved edge", r.left + halfWidth - diagonal, r.top + halfHeight - diagonal],
                ["bottom-right curved edge", r.left + halfWidth + diagonal, r.top + halfHeight + diagonal],
            ] satisfies Array<[string, number, number]>).map(sample) : undefined;
            for (const hit of curvedHits ? [rectangularHits[0], ...curvedHits] : rectangularHits) {
                if (!hit.passed) covered.push(`${hit.point} <- ${hit.hit ?? "nothing"}`);
            }
            controls.push({ name: name(el), disabled: (el as HTMLButtonElement).disabled === true, reachable: inWindow && inRoot, covered, clipped: clipped(el),
                rectangularHits: recordingCard ? rectangularHits : undefined, curvedHits,
                circular: recordingCard ? circular : undefined, bounds: recordingCard ? [r.left, r.top, r.right, r.bottom] : undefined,
            });
        }
        if (scroller) scroller.scrollTop = 0;
        if (isPopup) (root as HTMLElement).scrollTop = 0;
        const lineSelector = root.hasAttribute("data-e2e-recording-card") ? "span, p" : 'p[role="alert"], p[role="status"]';
        const lines = Array.from(root.querySelectorAll(lineSelector)).filter(visible).map((el) => ({ text: name(el), clipped: clipped(el) }));
        // The thumbs group, and everything under it in its column.
        const group = Array.from(root.querySelectorAll('[role="group"][aria-label="Rate how the agent handled this call"]')).find(visible);
        let thumbs: Reading["thumbs"] = null;
        if (group && group.parentElement) {
            const column = group.parentElement;
            const parts = Array.from(column.children).filter(visible);
            // The middle of what the body shows (its scrollbar, when it has one, left out).
            const bodyBox = scroller ? scroller.getBoundingClientRect() : root.getBoundingClientRect();
            // The popup may still be settling from its opening (a slight scale): client sizes are unscaled, boxes are scaled.
            const scale = scroller && scroller.offsetWidth > 0 ? bodyBox.width / scroller.offsetWidth : 1;
            const bodyCentre = scroller ? bodyBox.left + (scroller.clientLeft + scroller.clientWidth / 2) * scale : bodyBox.left + bodyBox.width / 2;
            const columnLeft = column.getBoundingClientRect().left;
            const round = (n: number) => Math.round(n * 100) / 100;
            thumbs = {
                names: parts.map((part) => (part === group ? "thumbs" : name(part))),
                fromBodyCentre: parts.map((part) => { const r = part.getBoundingClientRect(); return round(r.left + r.width / 2 - bodyCentre); }),
                fromColumnLeft: parts.map((part) => round(part.getBoundingClientRect().left - columnLeft)),
            };
        }
        const rect = root.getBoundingClientRect();
        return {
            thumbs,
            missing: false, rect: recordingCard ? [rect.left, rect.top, rect.right, rect.bottom] : [rect.left, rect.top, rect.right, rect.bottom].map(Math.round),
            inside: recordingCard ? rect.left >= 0 && rect.top >= 0 && rect.right <= innerWidth && rect.bottom <= innerHeight
                : rect.left >= -1 && rect.top >= -1 && rect.right <= innerWidth + 1 && rect.bottom <= innerHeight + 1,
            scrollBefore, scrollAfter: recordingCard ? scrollOffsets(root) : undefined,
            scrollsInside: scroller ? scroller.scrollHeight > scroller.clientHeight + 1 : false,
            controls, lines,
            noSpill: document.documentElement.scrollWidth <= innerWidth, scrollWidth: document.documentElement.scrollWidth, innerWidth,
            toasts: toasts.map(name), toastOverArea: toasts.some((toast) => crosses(toast.getBoundingClientRect(), rect)),
        };
    };

    win.__cr = {
        popup: () => measure(Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible).find((dialog) => {
            const titleId = dialog.getAttribute("aria-labelledby");
            return Boolean(titleId && document.getElementById(titleId)?.textContent === "Call review");
        }) ?? null, true),
        area: (selector: string) => measure(Array.from(document.querySelectorAll(selector)).find(visible) ?? null, false),
    };
}

const readPopup = (page: Page) => page.evaluate(() => (window as unknown as { __cr: Probe }).__cr.popup());
const readArea = (page: Page, selector: string) => page.evaluate((s) => (window as unknown as { __cr: Probe }).__cr.area(s), selector);

const READINGS_DIR = process.env.CALL_REVIEW_MEASUREMENTS_DIR;
function record(entry: Record<string, unknown>) {
    if (!READINGS_DIR) return;
    fs.mkdirSync(READINGS_DIR, { recursive: true });
    fs.appendFileSync(path.join(READINGS_DIR, "readings.jsonl"), `${JSON.stringify({ project: test.info().project.name, ...entry })}\n`);
}

type Where = { role: Role; width: number; height: number; theme: Theme };

/** One state, measured as it stands. `needs` are the controls that must be there, by name. */
function expectFits(reading: Reading, where: Where, state: string, needs: Array<string | RegExp>, lines: string[]) {
    const what = `${state} (${where.role.label} ${where.width}x${where.height} ${where.theme})`;
    record({ surface: state.startsWith("recordings") ? "recordings" : "popup", state, role: where.role.label, size: `${where.width}x${where.height}`, theme: where.theme, reading });
    expect(reading.missing, `${what}: found`).toBe(false);
    for (const need of needs) {
        expect(reading.controls.filter((control) => (typeof need === "string" ? control.name === need : need.test(control.name))).length, `${what}: control ${need}`).toBe(1);
    }
    expect(reading.lines.map((line) => line.text), `${what}: lines`).toEqual(lines);
    // Inside the device window, or its content scrolls inside it; either way every control is reached.
    expect(reading.inside, `${what}: inside the device window ${JSON.stringify(reading.rect)}`).toBe(true);
    expect(reading.controls.filter((control) => !control.reachable).map((control) => control.name), `${what}: controls not reachable`).toEqual([]);
    expect(reading.controls.filter((control) => control.covered.length > 0).map((control) => `${control.name}: ${control.covered.join("; ")}`), `${what}: covered controls`).toEqual([]);
    expect(reading.noSpill, `${what}: page spill (scrollWidth ${reading.scrollWidth} > ${reading.innerWidth})`).toBe(true);
    expect(reading.controls.filter((control) => control.clipped).map((control) => control.name), `${what}: clipped buttons`).toEqual([]);
    expect(reading.lines.filter((line) => line.clipped).map((line) => line.text), `${what}: clipped lines`).toEqual([]);
    if (state.startsWith("recordings")) {
        // Recordings keeps the thumbs and the lines under them on the left of their column. No thumbs: nothing to place.
        if (reading.thumbs) expect(reading.thumbs.fromColumnLeft.filter((offset) => Math.abs(offset) > 1), `${what}: left-aligned ${JSON.stringify(reading.thumbs)}`).toEqual([]);
    } else {
        // In the popup the thumbs group, and every line under it, is centred in the popup's body (within 2px).
        expect(reading.thumbs, `${what}: the thumbs`).not.toBeNull();
        expect(reading.thumbs?.names[0], `${what}: the thumbs come first`).toBe("thumbs");
        expect((reading.thumbs?.fromBodyCentre ?? []).filter((offset) => Math.abs(offset) > 2), `${what}: centred in the popup body ${JSON.stringify(reading.thumbs)}`).toEqual([]);
    }
}

/** Reads the popup (or, for a "recordings" state, the feedback bar), checks it, and keeps a picture when asked to. */
async function shot(page: Page, where: Where, state: string, needs: Array<string | RegExp>, lines: string[]) {
    expectFits(state.startsWith("recordings") ? await readArea(page, "[data-e2e-feedback-bar]") : await readPopup(page), where, state, needs, lines);
    if (READINGS_DIR && process.env.CALL_REVIEW_PICTURES) {
        const file = `${where.role.label} ${where.width}x${where.height} ${where.theme} ${state}`.replace(/[^a-z0-9]+/gi, "-");
        await page.screenshot({ path: path.join(READINGS_DIR, "pictures", `${file}.png`) });
    }
}

const THUMB_UP = /^(Rate this conversation good|Rated good — click to keep)$/;
const THUMB_DOWN = /^(Rate this conversation poor|Rated poor — click to keep)$/;

async function openCallHistory(page: Page, where: Where) {
    await page.setViewportSize({ width: where.width, height: where.height });
    await page.goto("/calls", { waitUntil: "domcontentloaded" });
    await page.locator(`[data-call-row="${ENDING.id}"]`).waitFor({ timeout: 60_000 });
    expect(await page.evaluate(() => document.documentElement.classList.contains("dark")), "theme").toBe(where.theme === "dark");
}

// In-page clicks: Playwright's own click scrolls the popup's clipped panel on small screens.
const press = (page: Page, selector: string) => page.locator(selector).first().evaluate((el) => (el as HTMLElement).click());

// ───────────────────────── the popup, every state / size / theme, for the two roles that can save ─────────────────────────

test("isolated Play overlap probe detects an obstruction and clears after removal", async ({ page }) => {
    await page.setContent('<div data-e2e-recording-card><button style="width:36px;height:36px;border-radius:50%">Play</button></div>');
    await page.evaluate(installProbe);
    const selector = "[data-e2e-recording-card]";
    const before = (await readArea(page, selector)).controls[0];
    expect(before.circular).toBe(true);
    const point = before.curvedHits?.[0];
    expect(point).toMatchObject({ passed: true, insideShape: true });
    if (!point) throw new Error("Missing curved sample");
    await page.evaluate(({ x, y }) => {
        const overlay = document.createElement("div");
        overlay.id = "sample-obstruction";
        Object.assign(overlay.style, { position: "fixed", left: `${x - 2}px`, top: `${y - 2}px`, width: "4px", height: "4px", zIndex: "10" });
        document.body.append(overlay);
    }, point);
    const blocked = (await readArea(page, selector)).controls[0];
    expect(blocked.curvedHits?.[0]).toMatchObject({ passed: false, insideShape: true, hit: "div#sample-obstruction" });
    expect(blocked.covered).toHaveLength(1);
    await page.locator("#sample-obstruction").evaluate((el) => el.remove());
    const restored = (await readArea(page, selector)).controls[0];
    expect(restored.curvedHits?.[0]).toMatchObject({ passed: true, insideShape: true });
    expect(restored.covered).toEqual([]);
});

for (const role of [ACCOUNT_ADMIN, MEMBER]) {
    for (const [width, height] of SIZES) {
        for (const theme of THEMES) {
            test(`${role.label} ${width}x${height} ${theme}: the Call review popup in its nine states`, async ({ page }) => {
                const where: Where = { role, width, height, theme };
                const server = await openApp(page, { theme, role });
                server.holdRead = true;
                await openCallHistory(page, where);
                const popup = page.getByRole("dialog", { name: "Call review" });
                const up = popup.getByRole("button", { name: THUMB_UP });
                const down = popup.getByRole("button", { name: THUMB_DOWN });
                const footer = (name: "Maybe later" | "Done") => popup.getByRole("button", { name, exact: true });
                const close = async (name: "Maybe later" | "Done") => {
                    await footer(name).evaluate((el) => (el as HTMLElement).click());
                    await expect(popup).toHaveCount(0);
                };
                const openFor = async (call: { number: string }) => {
                    await press(page, `button[aria-label="Review call with ${call.number}"]`);
                    await expect(popup).toBeVisible();
                    await expect(popup).toHaveAccessibleDescription(`How did the AI handle the call with ${call.number}?`);
                };
                await expect(popup, "no popup before the call ends").toHaveCount(0);

                // ── the call ends: the popup opens by itself ──
                server.ended = true;
                await expect(popup).toBeVisible({ timeout: 20_000 });
                await expect(popup).toHaveAccessibleDescription(`How did the AI handle the call with ${ENDING.number}?`);

                // 1. loading the earlier review
                await expect.poll(() => server.reads[ENDING.id] ?? 0).toBe(1);
                await expect(up).toBeDisabled();
                await expect(down).toBeDisabled();
                await expect(popup.locator("svg.animate-spin")).toHaveCount(0);
                await shot(page, where, "1 loading the earlier review", [THUMB_UP, THUMB_DOWN, "Open call details", "Maybe later"], []);

                // 2. no earlier review (404)
                server.holdRead = false;
                server.release();
                await expect(up).toBeEnabled();
                await expect(down).toBeEnabled();
                await expect(up).toHaveAttribute("aria-pressed", "false");
                await expect(down).toHaveAttribute("aria-pressed", "false");
                await expect(popup.getByText(SENTENCE)).toHaveCount(0);
                await shot(page, where, "2 no earlier review (404)", [THUMB_UP, THUMB_DOWN, "Open call details", "Maybe later"], []);

                // 5. saving (spinner)
                server.holdSave = true;
                await up.evaluate((el) => (el as HTMLElement).click());
                await expect.poll(() => server.saves.length).toBe(1);
                await expect(up.locator("svg.animate-spin")).toHaveCount(1);
                await expect(up).toBeDisabled();
                await expect(down).toBeDisabled();
                await shot(page, where, "5 saving (spinner)", [THUMB_UP, THUMB_DOWN, "Open call details", "Maybe later"], []);
                // A first thumb sends only a rating.
                expect(server.saves[0]).toEqual({ callId: ENDING.id, body: { rating: 5 } });

                // 6. saved ("Review saved" and "Done")
                server.holdSave = false;
                server.release();
                await expect(popup.getByRole("status")).toHaveText("Review saved");
                await expect(footer("Done")).toBeVisible();
                await expect(up).toHaveAttribute("aria-pressed", "true");
                await shot(page, where, "6 saved", [THUMB_UP, THUMB_DOWN, "Open call details", "Done"], ["Review saved"]);
                await close("Done");

                // 3. earlier review thumbs up
                await openFor(UP);
                await expect(up).toBeEnabled();
                await expect(up).toHaveAttribute("aria-pressed", "true");
                await expect(down).toHaveAttribute("aria-pressed", "false");
                await shot(page, where, "3 earlier review thumbs up", [THUMB_UP, THUMB_DOWN, "Open call details", "Maybe later"], []);
                await close("Maybe later");

                // 4. earlier review thumbs down
                await openFor(DOWN);
                await expect(down).toBeEnabled();
                await expect(down).toHaveAttribute("aria-pressed", "true");
                await expect(up).toHaveAttribute("aria-pressed", "false");
                await shot(page, where, "4 earlier review thumbs down", [THUMB_UP, THUMB_DOWN, "Open call details", "Maybe later"], []);

                // 7. save failed: the line under the thumbs, no toast
                await up.evaluate((el) => (el as HTMLElement).click());
                await expect(popup.getByRole("alert")).toHaveText(SAVE_REFUSAL);
                await expect(up).toBeEnabled();
                // Long enough for a toast to have been drawn, had one been raised.
                await page.waitForTimeout(700);
                await expect(page.locator(TOASTS), "no toast for the failed save").toHaveCount(0);
                const saveFailed = await readPopup(page);
                expect(saveFailed.toasts, "no toast for the failed save").toEqual([]);
                await shot(page, where, "7 save failed", [THUMB_UP, THUMB_DOWN, "Open call details", "Maybe later"], [SAVE_REFUSAL]);
                // A thumb leaves the stored tags and comment to the server, including on retry.
                expect(server.saves[1]).toEqual({ callId: DOWN.id, body: { rating: 5 } });
                await close("Maybe later");

                // 8. read failed: the sentence and Try again (the app reads three times, 1 s and 2 s apart, before it gives up)
                await openFor(FAILED);
                await expect(popup.getByText(SENTENCE, { exact: true })).toBeVisible({ timeout: 20_000 });
                const again = popup.getByRole("button", { name: "Try again", exact: true });
                await expect(again).toBeEnabled();
                await expect(up).toBeDisabled();
                await expect(down).toBeDisabled();
                const readsBefore = server.reads[FAILED.id];
                // The failed read is shown by the line only. Long enough for a toast to have been drawn, had one been raised.
                await page.waitForTimeout(700);
                await expect(page.locator(TOASTS), "no toast for the failed read").toHaveCount(0);
                expect((await readPopup(page)).toasts, "no toast for the failed read").toEqual([]);
                await shot(page, where, "8 read failed", [THUMB_UP, THUMB_DOWN, "Try again", "Open call details", "Maybe later"], [SENTENCE]);
                // A press on either thumb sends nothing.
                await up.evaluate((el) => (el as HTMLElement).click());
                await down.evaluate((el) => (el as HTMLElement).click());
                await page.waitForTimeout(300);
                expect(server.saves.length, "no save while the read is failed").toBe(2);

                // 9. after Try again succeeds
                server.failedReadWorks = true;
                await again.evaluate((el) => (el as HTMLElement).click());
                await expect(up).toBeEnabled({ timeout: 20_000 });
                expect(server.reads[FAILED.id], "Try again read the review again").toBe(readsBefore + 1);
                await expect(popup.getByText(SENTENCE)).toHaveCount(0);
                await expect(popup.getByRole("button", { name: "Try again" })).toHaveCount(0);
                await expect(down).toHaveAttribute("aria-pressed", "true");
                await shot(page, where, "9 after Try again succeeds", [THUMB_UP, THUMB_DOWN, "Open call details", "Maybe later"], []);
                // The thumbs work as before: the save keeps the earlier tags and comment.
                await up.evaluate((el) => (el as HTMLElement).click());
                await expect(popup.getByRole("status")).toHaveText("Review saved");
                expect(server.saves[2]).toEqual({ callId: FAILED.id, body: { rating: 5 } });
                expect(server.saves.length).toBe(3);
                await close("Done");

                expect(server.unanswered, "requests no mock answered").toEqual([]);
            });
        }
    }
}

// ───────────────────────── a read-only member: the call ends and no popup opens ─────────────────────────

for (const [width, height] of SIZES) {
    for (const theme of THEMES) {
        test(`${READ_ONLY_MEMBER.label} ${width}x${height} ${theme}: a call ends and no popup opens`, async ({ page }) => {
            const where: Where = { role: READ_ONLY_MEMBER, width, height, theme };
            const server = await openApp(page, { theme, role: READ_ONLY_MEMBER });
            await openCallHistory(page, where);
            // This person's review button is off, so the popup cannot be opened by hand either.
            await expect(page.locator(`button[aria-label="Review call with ${ENDING.number}"]`).first()).toBeDisabled();
            server.ended = true;
            // The page has read the list with the call ended (it asks every 3 s while a call is live)…
            await expect.poll(() => server.listReadsSinceEnded, { timeout: 20_000 }).toBeGreaterThan(0);
            // …and has drawn it: nothing in the list is live any more, so the list is no longer asked for.
            await page.waitForTimeout(1500);
            const settled = server.listReadsSinceEnded;
            await page.waitForTimeout(3500);
            await expect(page.getByRole("dialog")).toHaveCount(0);
            await expect(page.getByText("Call review", { exact: true })).toHaveCount(0);
            expect(server.reads[ENDING.id] ?? 0, "the earlier review is not read").toBe(0);
            expect(server.saves, "nothing saved").toEqual([]);
            const noSpill = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth);
            expect(noSpill, "page spill").toBe(true);
            record({ surface: "popup", state: "read-only member: no popup", role: READ_ONLY_MEMBER.label, size: `${width}x${height}`, theme, reading: { dialogs: 0, noSpill, listReadsSinceEnded: settled } });
            expect(server.unanswered, "requests no mock answered").toEqual([]);
        });
    }
}

// ───────────────────────── Recordings: the same thumbs, read failed, for each role that sees them ─────────────────────────

// All three roles can list recordings (recordings:read). The feedback bar shows only to the two that can save a review (calls:create).
for (const [width, height] of SIZES) {
    for (const theme of THEMES) {
        test(`recordings, ${READ_ONLY_MEMBER.label} ${width}x${height} ${theme}: no feedback buttons or panels, and nothing saved`, async ({ page }, testInfo) => {
            const where: Where = { role: READ_ONLY_MEMBER, width, height, theme };
            const saves = { voiceNote: 0, writtenFeedback: 0 };
            page.on("request", (request) => {
                const path = new URL(request.url()).pathname;
                if (request.method() === "POST" && /\/api\/v1\/calls\/[^/]+\/feedback\/?$/.test(path)) saves.voiceNote++;
                if (request.method() === "PUT" && /\/api\/v1\/calls\/[^/]+\/review\/?$/.test(path)) saves.writtenFeedback++;
            });
            let evidence: Record<string, unknown> = {};
            try {
                const server = await openApp(page, { theme, role: READ_ONLY_MEMBER, recordings: true });
                await page.setViewportSize({ width, height });
                await page.goto("/recordings", { waitUntil: "domcontentloaded" });
                await page.getByRole("button", { name: "Play recording" }).waitFor({ timeout: 60_000 });
                const card = page.getByText(FAILED.number, { exact: true }).locator("xpath=../../..");
                const layout = await card.evaluate(async (el) => {
                    el.setAttribute("data-e2e-recording-card", "");
                    const bounds = () => {
                        const r = el.getBoundingClientRect();
                        return [r.left, r.top, r.right, r.bottom];
                    };
                    const initial = bounds();
                    let previous = initial;
                    let consecutive = 0;
                    let frames = 0;
                    for (; frames < 150 && consecutive < 6; frames++) {
                        await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
                        const current = bounds();
                        let animating = false;
                        for (let node: Element | null = el; node; node = node.parentElement) {
                            animating ||= node.getAnimations().some((animation) =>
                                animation.playState === "running" && Number.isFinite(animation.effect?.getComputedTiming().endTime));
                        }
                        const stable = document.fonts.status === "loaded" && !animating
                            && current.every((value, index) => Math.abs(value - previous[index]) < 0.01);
                        consecutive = stable ? consecutive + 1 : 0;
                        previous = current;
                    }
                    return { initial, settled: previous, stable: consecutive === 6, frames };
                });
                const reading = await readArea(page, "[data-e2e-recording-card]");
                const settledInside = layout.settled[0] >= 0 && layout.settled[1] >= 0
                    && layout.settled[2] <= width && layout.settled[3] <= height;
                const scrollReachable = Boolean(reading.scrollAfter?.some((offset) => offset.scrollable))
                    && reading.controls.length > 0 && reading.controls.every((control) => control.reachable);
                const feedback = {
                    thumbs: await page.getByRole("group", { name: "Rate how the agent handled this call" }).count()
                        + await page.getByRole("button", { name: THUMB_UP }).count()
                        + await page.getByRole("button", { name: THUMB_DOWN }).count(),
                    voiceNote: await page.getByRole("button", { name: "Record a voice note", exact: true }).count(),
                    written: await page.getByRole("button", { name: "Write feedback", exact: true }).count(),
                    panels: await page.getByRole("textbox", { name: "Written feedback about this call" }).count()
                        + await page.getByRole("button", { name: "Record", exact: true }).count()
                        + await page.getByRole("button", { name: "Try again", exact: true }).count(),
                };
                evidence = { reading, layout, settledInside, scrollReachable, feedback };
                expect.soft(await page.evaluate(() => document.documentElement.classList.contains("dark")), "theme").toBe(theme === "dark");
                expect.soft(feedback, "feedback absence").toEqual({ thumbs: 0, voiceNote: 0, written: 0, panels: 0 });
                expect.soft(await page.locator(TOASTS).count(), "toasts").toBe(0);
                expect.soft(reading.missing).toBe(false);
                expect.soft(layout.stable, "card bounds settled within 150 frames").toBe(true);
                expect.soft(settledInside || scrollReachable, "card fits or all controls reachable in scrollable container").toBe(true);
                expect.soft(reading.controls.filter((control) => !control.reachable || control.covered.length > 0 || control.clipped)).toEqual([]);
                expect.soft(reading.noSpill).toBe(true);
                expect.soft(reading.lines.map((line) => line.text)).toContain("Audio loads only when you press play.");
                expect.soft(reading.lines.filter((line) => line.clipped)).toEqual([]);
                expect.soft(server.reads[FAILED.id] ?? 0).toBe(0);
                expect.soft(server.saves, "nothing saved").toEqual([]);
                expect.soft(server.unanswered, "requests no mock answered").toEqual([]);
                expect.soft(reading.controls.map((control) => control.name)).toEqual(["Play recording"]);
                for (const control of reading.controls) {
                    expect.soft(control.rectangularHits, `${control.name}: exact samples`).toHaveLength(3);
                    expect.soft(control.rectangularHits?.filter((hit) =>
                        !hit.passed && (!(control.name === "Play recording" && control.circular) || hit.point === "centre" || hit.insideShape)
                    ), `${control.name}: required exact samples`).toEqual([]);
                    if (control.name === "Play recording") {
                        expect.soft(control.circular, "Play rendered shape").toBe(true);
                        expect.soft(control.curvedHits, "Play curved-edge samples").toHaveLength(2);
                        expect.soft(control.curvedHits?.filter((hit) => !hit.passed || !hit.insideShape), "Play curved-edge hits").toEqual([]);
                    }
                }
                if (width === 320 && height === 568 && theme === "light") {
                    const fixture = await page.context().newPage();
                    try {
                        await fixture.setContent('<div data-e2e-recording-card><button style="width:60px;height:30px;border-radius:0">Rectangle</button></div>');
                        await fixture.evaluate(installProbe);
                        const rectangle = await readArea(fixture, "[data-e2e-recording-card]");
                        evidence.rectangleFixture = rectangle.controls;
                        expect.soft(rectangle.controls).toHaveLength(1);
                        for (const control of rectangle.controls) {
                            const [left, top, right, bottom] = control.bounds ?? [];
                            expect.soft(control.circular).toBe(false);
                            expect.soft(control.curvedHits).toBeUndefined();
                            expect.soft(control.rectangularHits?.map(({ x, y, passed, insideShape }) => [x, y, passed, insideShape])).toEqual([
                                [(left + right) / 2, (top + bottom) / 2, true, true],
                                [left + 4, top + 4, true, true],
                                [right - 4, bottom - 4, true, true],
                            ]);
                        }
                    } finally {
                        await fixture.close();
                    }
                }
            } finally {
                record({ surface: "recordings", state: "recordings read-only member: no feedback buttons or panels",
                    role: where.role.label, size: `${width}x${height}`, theme, repeat: testInfo.repeatEachIndex, ...evidence, saves: { ...saves },
                });
                expect.soft(saves.voiceNote, "voice-note POST requests").toBe(0);
                expect.soft(saves.writtenFeedback, "written-feedback PUT requests").toBe(0);
            }
        });
    }
}

for (const role of [ACCOUNT_ADMIN, MEMBER]) {
    for (const [width, height] of SIZES) {
        for (const theme of THEMES) {
            test(`recordings, ${role.label} ${width}x${height} ${theme}: the thumbs with the earlier review not loaded`, async ({ page }) => {
                const where: Where = { role, width, height, theme };
                const server = await openApp(page, { theme, role, recordings: true });
                await page.setViewportSize({ width, height });
                await page.goto("/recordings", { waitUntil: "domcontentloaded" });
                const group = page.getByRole("group", { name: "Rate how the agent handled this call" });
                await group.waitFor({ timeout: 60_000 });
                expect(await page.evaluate(() => document.documentElement.classList.contains("dark")), "theme").toBe(theme === "dark");
                await expect(page.getByText(SENTENCE, { exact: true })).toBeVisible({ timeout: 20_000 });
                const again = page.getByRole("button", { name: "Try again", exact: true });
                await expect(again).toBeEnabled();
                await expect(group.getByRole("button", { name: THUMB_UP })).toBeDisabled();
                await expect(group.getByRole("button", { name: THUMB_DOWN })).toBeDisabled();
                // The bar the thumbs sit in: thumbs, Try again, voice note and written feedback.
                await group.evaluate((el) => el.parentElement?.parentElement?.parentElement?.setAttribute("data-e2e-feedback-bar", ""));
                const AREA = "[data-e2e-feedback-bar]";
                // The failed read is shown by the line only. Long enough for a toast to have been drawn, had one been raised.
                await page.waitForTimeout(700);
                await expect(page.locator(TOASTS), "no toast for the failed read").toHaveCount(0);
                expect((await readArea(page, AREA)).toasts, "no toast for the failed read").toEqual([]);
                await shot(page, where, "recordings read failed", [THUMB_UP, THUMB_DOWN, "Try again", "Record a voice note", "Write feedback"], [SENTENCE]);
                // A press on either thumb sends nothing.
                for (const thumb of [THUMB_UP, THUMB_DOWN]) await group.getByRole("button", { name: thumb }).evaluate((el) => (el as HTMLElement).click());
                await page.waitForTimeout(300);
                expect(server.saves, "no save while the read is failed").toEqual([]);
                expect(server.unanswered, "requests no mock answered").toEqual([]);
            });
        }
    }
}
