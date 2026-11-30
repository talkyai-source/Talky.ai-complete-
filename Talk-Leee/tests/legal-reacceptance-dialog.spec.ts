import { expect, test, type Route } from "@playwright/test";
import * as fs from "node:fs";
import * as path from "node:path";
import { E2E_AUTH_TOKEN, E2E_PERMISSIONS, E2E_USER, mockDashboardApi, signInAsE2eUser } from "./support/session";

/*
 * The terms re-acceptance dialog (src/components/auth/legal-reacceptance-dialog.tsx), OPENED on /dashboard and
 * measured in five states (not ticked, ticked, saving, both error sentences) at 13 sizes, in light and dark, for an
 * account admin and for a non-admin member.
 *
 * Every /api/v1 request is answered here in the backend's own shapes; nothing reaches a backend:
 *  - GET /auth/me: MeResponse (backend/app/api/v1/endpoints/auth/schemas.py) with the three legal fields of
 *    acceptance_status (backend/app/domain/services/legal_acceptance.py).
 *  - POST /auth/legal-acceptance: 503 (core/error_handlers.py), 422 with the new versions (legal_acceptance.py), 200.
 *  - GET /rbac/users/me/permissions: open while terms are owed (core/security/legal_gate.py OPEN_ROUTES).
 *  - GET /health: 200 (it has no signed-in user, so the gate does not apply).
 *  - every other read while terms are owed: 403 legal_acceptance_required, as the gate answers.
 * A request nothing here answers fails the test: a write other than the acceptance while terms are owed, a read
 * with no mock once they are accepted, or a request to another origin.
 *
 * Run by hand (it is not part of CI) against a build made with NEXT_PUBLIC_API_BASE_URL=http://localhost:3100/api/v1
 * and served on port 3100 (localhost, not 127.0.0.1: the page and its API must share one origin, as the mocks send
 * no CORS headers):
 *   npx next start -p 3100
 *   npx playwright test tests/legal-reacceptance-dialog.spec.ts --project=chromium
 * Set LEGAL_DIALOG_MEASUREMENTS_DIR to a folder to have every reading written there (parts/, screenshots/ at 320
 * and 360 wide, and measurements.json).
 */

const ORIGIN = "http://localhost:3100";
test.use({ baseURL: ORIGIN });
test.setTimeout(240_000);

const SIZES: Array<[number, number]> = [
    [320, 568], [360, 740], [375, 667], [390, 844], [414, 896], [768, 1024], [820, 1180],
    [1024, 768], [1280, 800], [1366, 768], [1440, 900], [1536, 864], [1920, 1080],
];
const THEMES = ["light", "dark"] as const;
const ROLES = ["tenant_admin", "user"] as const;
const STATES = ["01_not_ticked", "02_ticked", "03_saving", "04_error_could_not_save", "05_error_terms_updated_again"] as const;
type State = (typeof STATES)[number];
const TITLE = "Our terms have been updated";
const ERROR_SAVE = "We could not save your acceptance. Please try again.";
const ERROR_MOVED = "The terms were updated again. Please read them and try again.";
const LEGAL_MESSAGE = "Accept the current Terms and Privacy Policy to continue";
const FIRST = { terms_version: "2026-11-01", privacy_version: "2026-11-02" };
const MOVED = { terms_version: "2026-12-01", privacy_version: "2026-12-02" };
const envelope = (code: string, message: string, details: unknown) => ({ error: { code, message, details, request_id: "req-e2e" } });

const MEASUREMENTS_DIR = process.env.LEGAL_DIALOG_MEASUREMENTS_DIR ?? "";
const PARTS = MEASUREMENTS_DIR ? path.join(MEASUREMENTS_DIR, "parts") : "";
const SHOTS = MEASUREMENTS_DIR ? path.join(MEASUREMENTS_DIR, "screenshots") : "";

// ───────────── the measurement, run in the page ─────────────
function installMeasure() {
    const w = window as unknown as { __legalDialog?: () => unknown };
    if (w.__legalDialog) return;
    const visible = (el: Element) => {
        if (!el.isConnected) return false;
        if (!(el as HTMLElement).checkVisibility({ checkOpacity: false, checkVisibilityCSS: true })) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0.5 && r.height > 0.5;
    };
    const r1 = (n: number) => Math.round(n * 10) / 10;
    const box = (r: DOMRect) => ({ left: r1(r.left), top: r1(r.top), right: r1(r.right), bottom: r1(r.bottom), width: r1(r.width), height: r1(r.height) });
    const ownText = (el: Element) => Array.from(el.childNodes).some((n) => n.nodeType === 3 && (n.textContent ?? "").trim().length > 0);
    const name = (el: Element) => {
        const tag = el.tagName.toLowerCase();
        const type = el.getAttribute("type");
        const text = ((el as HTMLElement).innerText || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim().slice(0, 70);
        return `${tag}${tag === "input" && type ? `[${type}]` : ""}:${text}`;
    };
    const inViewport = (r: DOMRect) => r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight;
    // Lines of text inside an element: distinct line boxes of its text nodes.
    const lines = (el: Element) => {
        const tops: number[] = [];
        const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        for (let n = walker.nextNode(); n; n = walker.nextNode()) {
            if (!(n.textContent ?? "").trim()) continue;
            const range = document.createRange();
            range.selectNodeContents(n);
            for (const rect of Array.from(range.getClientRects())) {
                if (rect.width < 0.5) continue;
                if (!tops.some((t) => Math.abs(t - rect.top) < 6)) tops.push(rect.top);
            }
        }
        return tops.length;
    };

    w.__legalDialog = () => {
        const dlg = Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible).pop() as HTMLElement | undefined;
        const spill = { scrollWidth: document.documentElement.scrollWidth, innerWidth, innerHeight, ok: document.documentElement.scrollWidth <= innerWidth };
        if (!dlg) return { present: false, spill };
        const body = Array.from(dlg.children).find((c) => /(auto|scroll)/.test(getComputedStyle(c).overflowY)) as HTMLElement | undefined;
        const footer = dlg.lastElementChild as HTMLElement;
        const row = footer.firstElementChild as HTMLElement;
        const d = dlg.getBoundingClientRect();
        const panelRight = d.right - parseFloat(getComputedStyle(dlg).borderRightWidth);

        // The footer row, exactly as shown (nothing has been scrolled by this script yet).
        const rowButtons = Array.from(row.querySelectorAll("button")) as HTMLButtonElement[];
        const signOut = rowButtons.find((b) => /Sign(ing)? out/.test(b.innerText));
        const accept = rowButtons.find((b) => /Accept and continue|Saving/.test(b.innerText));
        const rowStyle = getComputedStyle(row);
        const footerStyle = getComputedStyle(footer);
        const fr = footer.getBoundingClientRect();
        const contentLeft = fr.left + parseFloat(footerStyle.borderLeftWidth) + parseFloat(footerStyle.paddingLeft);
        const contentRight = fr.right - parseFloat(footerStyle.borderRightWidth) - parseFloat(footerStyle.paddingRight);
        const one = (b: HTMLButtonElement | undefined) => {
            if (!b) return null;
            const r = b.getBoundingClientRect();
            return {
                text: b.innerText.replace(/\s+/g, " ").trim(), rect: box(r), lines: lines(b), wraps: lines(b) > 1, disabled: b.disabled,
                scrollWidth: b.scrollWidth, clientWidth: b.clientWidth,
                pastRowRight: r1(r.right - contentRight), pastRowLeft: r1(contentLeft - r.left),
                pastPanelRight: r1(r.right - panelRight), pastPanelLeft: r1(d.left - r.left),
                fromRowLeft: r1(r.left - contentLeft), fromRowRight: r1(contentRight - r.right),
            };
        };
        const so = signOut ? signOut.getBoundingClientRect() : null;
        const ac = accept ? accept.getBoundingClientRect() : null;
        const sameLine = so && ac ? so.top < ac.bottom && ac.top < so.bottom : null;
        const footerRow = {
            rowRect: box(row.getBoundingClientRect()), rowScrollWidth: row.scrollWidth, rowClientWidth: row.clientWidth,
            rowContentWidth: r1(contentRight - contentLeft), columnGap: rowStyle.columnGap, rowGap: rowStyle.rowGap, flexWrap: rowStyle.flexWrap,
            children: row.children.length,
            signOut: one(signOut), accept: one(accept),
            sameLine,
            gapPx: so && ac && sameLine ? r1(ac.left - so.right) : null,
            rowGapPx: so && ac && !sameLine ? r1(so.top - ac.bottom) : null,
            acceptAboveSignOut: so && ac ? ac.bottom <= so.top + 0.5 : null,
            rectsOverlap: so && ac ? so.left < ac.right && ac.left < so.right && so.top < ac.bottom && ac.top < so.bottom : null,
            neededWidth: so && ac ? r1(so.width + ac.width + parseFloat(rowStyle.columnGap || "0")) : null,
        };

        // Every control: a, button, input. Body controls are brought into the body's view by scrolling the body only.
        const controls = (Array.from(dlg.querySelectorAll("button,a,input,textarea,select")).filter(visible) as HTMLElement[]).map((el) => {
            let scrolledBody = false;
            if (body && body.contains(el)) {
                const b = body.getBoundingClientRect();
                const r0 = el.getBoundingClientRect();
                if (r0.top < b.top || r0.bottom > b.bottom) { body.scrollTop += r0.top - b.top - 8; scrolledBody = true; }
            }
            const r = el.getBoundingClientRect();
            const dd = dlg.getBoundingClientRect();
            const clip = body && body.contains(el) ? body.getBoundingClientRect() : dd;
            const reachable = r.left >= dd.left - 0.5 && r.right <= dd.right + 0.5 && r.top >= clip.top - 0.5 && r.bottom <= clip.bottom + 0.5 && inViewport(r);
            const disabled = (el as HTMLButtonElement).disabled === true;
            const passThrough = getComputedStyle(el).pointerEvents === "none";
            // An inline link can run over two lines: its corners are those of its first and last line boxes.
            const rects = Array.from(el.getClientRects()).filter((x) => x.width > 0.5 && x.height > 0.5);
            const first = rects[0] ?? r;
            const last = rects[rects.length - 1] ?? r;
            // 4px in: a point nearer the corner lies outside the rounded corner (6-8px radius) and hits the parent.
            const inset = Math.min(4, first.width / 4, first.height / 4);
            const points: Array<[string, number, number]> = [
                ["centre", first.left + first.width / 2, first.top + first.height / 2],
                ["top-left", first.left + inset, first.top + inset],
                ["bottom-right", last.right - inset, last.bottom - inset],
            ];
            const misses: string[] = [];
            for (const [label, x, y] of points) {
                const top = document.elementFromPoint(x, y);
                // A disabled button lets the pointer through (disabled:pointer-events-none): what is hit must then be
                // one of its own ancestors, which shows nothing else lies over it.
                const ok = Boolean(top && (passThrough ? top.contains(el) : el.contains(top)));
                if (!ok) misses.push(`${label} ${Math.round(x)},${Math.round(y)} hit ${top ? name(top) || top.tagName.toLowerCase() : "nothing"}`);
            }
            return { name: name(el), disabled, rect: box(r), lineBoxes: rects.length, reachable, hit: misses.length === 0, misses, scrolledBody };
        });
        if (body) body.scrollTop = 0;

        // Clipping: every element with its own text (inline boxes have no client size), and every container.
        const clippedText: string[] = [];
        const overflowing: string[] = [];
        const textElements: Array<{ name: string; scrollWidth: number; clientWidth: number; scrollHeight: number; clientHeight: number; lines: number }> = [];
        for (const el of [dlg, ...Array.from(dlg.querySelectorAll("*"))] as HTMLElement[]) {
            if (!visible(el) || el.closest("svg")) continue;
            if (getComputedStyle(el).display === "inline") continue;
            const over = el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight;
            const scrollable = el === body; // the body is meant to scroll up and down
            if (ownText(el)) {
                textElements.push({ name: name(el), scrollWidth: el.scrollWidth, clientWidth: el.clientWidth, scrollHeight: el.scrollHeight, clientHeight: el.clientHeight, lines: lines(el) });
                if (over) clippedText.push(`${name(el)} (scroll ${el.scrollWidth}x${el.scrollHeight}, client ${el.clientWidth}x${el.clientHeight})`);
            } else if (over && !(scrollable && el.scrollWidth <= el.clientWidth)) {
                const cls = (el.getAttribute("class") ?? "").split(/\s+/).slice(0, 4).join(".");
                overflowing.push(`${el.tagName.toLowerCase()}.${cls} (scroll ${el.scrollWidth}x${el.scrollHeight}, client ${el.clientWidth}x${el.clientHeight})`);
            }
        }

        const alert = dlg.querySelector('[role="alert"]') as HTMLElement | null;
        let error: { text: string | null; rect: ReturnType<typeof box>; lines: number; inViewAsShown: boolean } | null = null;
        if (alert) {
            const r = alert.getBoundingClientRect();
            const b = body ? body.getBoundingClientRect() : d;
            error = { text: alert.textContent, rect: box(r), lines: lines(alert), inViewAsShown: r.top >= b.top - 0.5 && r.bottom <= b.bottom + 0.5 && inViewport(r) };
        }
        const checkbox = dlg.querySelector('input[type="checkbox"]') as HTMLInputElement | null;
        const dd = dlg.getBoundingClientRect();
        return {
            present: true,
            dialog: {
                rect: box(dd), insideViewport: inViewport(dd), scrollWidth: dlg.scrollWidth, clientWidth: dlg.clientWidth, scrollHeight: dlg.scrollHeight, clientHeight: dlg.clientHeight,
                bodyScrollsInside: body ? body.scrollHeight > body.clientHeight : false,
                scroll: { panelLeft: dlg.scrollLeft, panelTop: dlg.scrollTop },
            },
            spill, footerRow, controls, clippedText, overflowing, textElements, error,
            checkbox: checkbox ? { checked: checkbox.checked, disabled: checkbox.disabled } : null,
            darkClassOn: document.documentElement.classList.contains("dark"),
            visibleText: dlg.innerText.replace(/\s+/g, " ").trim(),
        };
    };
}

type Rect = { left: number; top: number; right: number; bottom: number; width: number; height: number };
type FooterControl = {
    text: string; rect: Rect; wraps: boolean; disabled: boolean; scrollWidth: number; clientWidth: number;
    pastRowRight: number; pastRowLeft: number; pastPanelRight: number; pastPanelLeft: number; fromRowLeft: number; fromRowRight: number;
};
type Reading = {
    present: boolean;
    dialog?: { rect: Rect; insideViewport: boolean; scrollWidth: number; clientWidth: number; scrollHeight: number; clientHeight: number };
    spill: { scrollWidth: number; innerWidth: number; ok: boolean };
    footerRow?: {
        sameLine: boolean | null; acceptAboveSignOut: boolean | null; rectsOverlap: boolean | null; flexWrap: string;
        signOut: FooterControl | null; accept: FooterControl | null;
    };
    controls?: Array<{ name: string; reachable: boolean; hit: boolean; misses: string[] }>;
    clippedText?: string[];
    overflowing?: string[];
    error?: { text: string | null; inViewAsShown: boolean } | null;
    checkbox?: { checked: boolean; disabled: boolean } | null;
    darkClassOn?: boolean;
};

/** Everything wrong with one reading, in plain words; an empty list is a pass. */
function problemsOf(reading: Reading, at: { width: number; theme: string; state: State }): string[] {
    const bad: string[] = [];
    if (!reading.present || !reading.dialog || !reading.footerRow) return ["dialog missing"];
    const { dialog, footerRow: f } = reading;
    if (reading.darkClassOn !== (at.theme === "dark")) bad.push(`theme is not ${at.theme}`);
    if (!dialog.insideViewport) bad.push(`dialog outside viewport ${JSON.stringify(dialog.rect)}`);
    if (dialog.scrollWidth > dialog.clientWidth) bad.push(`dialog content wider than the dialog (scroll ${dialog.scrollWidth}, client ${dialog.clientWidth})`);
    if (dialog.scrollHeight > dialog.clientHeight) bad.push(`dialog content taller than the dialog (scroll ${dialog.scrollHeight}, client ${dialog.clientHeight})`);
    for (const c of reading.controls ?? []) {
        if (!c.reachable) bad.push(`not reachable: ${c.name}`);
        if (!c.hit) bad.push(`covered or cut: ${c.name} (${c.misses.join("; ")})`);
    }
    if ((reading.controls ?? []).length !== 6) bad.push(`expected 6 controls (three links, the checkbox, two buttons), found ${(reading.controls ?? []).length}`);
    if (!reading.spill.ok) bad.push(`page spill ${reading.spill.scrollWidth} > ${reading.spill.innerWidth}`);
    for (const c of reading.clippedText ?? []) bad.push(`clipped text: ${c}`);
    for (const c of reading.overflowing ?? []) bad.push(`overflowing box: ${c}`);
    if (reading.error && !reading.error.inViewAsShown) bad.push("the error line is not in view");

    const { signOut, accept } = f;
    if (!signOut || !accept) return [...bad, "a footer control is missing"];
    for (const [label, c] of [["sign-out", signOut], ["accept button", accept]] as const) {
        if (c.wraps) bad.push(`${label} wraps to two lines`);
        if (c.pastRowRight > 0.5) bad.push(`${label} runs ${c.pastRowRight}px past the footer row on the right`);
        if (c.pastRowLeft > 0.5) bad.push(`${label} runs ${c.pastRowLeft}px past the footer row on the left`);
        if (c.pastPanelRight > 0) bad.push(`${label} runs ${c.pastPanelRight}px past the dialog's right edge`);
        if (c.pastPanelLeft > 0) bad.push(`${label} runs ${c.pastPanelLeft}px past the dialog's left edge`);
    }
    if (f.rectsOverlap) bad.push("footer controls overlap");

    if (at.width >= 360) {
        if (!f.sameLine) bad.push("the two footer controls are not on one row");
    } else if (at.state !== "03_saving") {
        // 320 wide: the two do not fit on one row. The button sits on the top row at the right, Sign out below at the left.
        if (!f.acceptAboveSignOut) bad.push("the button is not on the row above Sign out");
        if (Math.abs(accept.fromRowRight) > 0.5) bad.push(`the button is ${accept.fromRowRight}px from the right end of the footer row`);
        if (Math.abs(signOut.fromRowLeft) > 0.5) bad.push(`Sign out is ${signOut.fromRowLeft}px from the left end of the footer row`);
        if (accept.scrollWidth > accept.clientWidth) bad.push("the button's words are cut off");
    }
    return bad;
}

for (const role of ROLES) {
    for (const [width, height] of SIZES) {
        for (const theme of THEMES) {
            test(`${role === "tenant_admin" ? "admin" : "non-admin"} ${width}x${height} ${theme}: every dialog state opened and measured`, async ({ page }) => {
                await page.setViewportSize({ width, height });
                const records: Array<Record<string, unknown>> = [];
                const problems: string[] = [];
                const seen: string[] = [];
                const unanswered: string[] = [];
                const posts: Array<{ body: unknown; answered: number }> = [];
                const me = { required: true, ...FIRST };
                let meReads = 0;
                let answer: 200 | 422 | 503 = 503;
                let hold = false;
                let open: () => void = () => {};
                let gate = new Promise<void>((resolve) => { open = resolve; });

                // A request to any other origin is one nothing here answers.
                page.on("request", (request) => {
                    const url = request.url();
                    if (/^(data|blob|about):/.test(url) || url.startsWith(`${ORIGIN}/`)) return;
                    unanswered.push(`${request.method()} ${url}`);
                });
                const isApi = (url: URL) => /\/api\/v1(?:\/|$)/.test(url.pathname);
                const apiPath = (route: Route) => new URL(route.request().url()).pathname.replace(/^.*?\/api\/v1/, "").replace(/\/+$/, "");
                const json = (route: Route, status: number, body: unknown, headers?: Record<string, string>) =>
                    route.fulfill({ status, contentType: "application/json", headers, body: JSON.stringify(body) });

                // Registered first, so it runs last: whatever no mock answered.
                await page.route(isApi, async (route) => {
                    const request = route.request();
                    if (request.resourceType() === "document") return route.fallback();
                    unanswered.push(`${request.method()} ${apiPath(route)}`);
                    return json(route, 404, envelope("not_found", "Not Found", null));
                });
                // The signed-in shell and the dashboard's reads: used only once the terms are accepted.
                await signInAsE2eUser(page);
                await page.context().addCookies([{ name: "talklee_auth_token", value: E2E_AUTH_TOKEN, url: ORIGIN }]);
                await mockDashboardApi(page);
                // Registered last, so it runs first: the session, the acceptance, and the gate while terms are owed.
                await page.route(isApi, async (route) => {
                    const request = route.request();
                    if (request.resourceType() === "document") return route.fallback();
                    const p = apiPath(route);
                    const method = request.method();
                    seen.push(`${method} ${p}`);
                    if (method === "GET" && p === "/auth/me") {
                        meReads += 1;
                        return json(route, 200, { ...E2E_USER, reporting_timezone: null, role, legal_acceptance_required: me.required, terms_version: me.terms_version, privacy_version: me.privacy_version });
                    }
                    if (method === "GET" && p === "/rbac/users/me/permissions") return json(route, 200, { permissions: [...E2E_PERMISSIONS] });
                    if (method === "GET" && p === "/health") return json(route, 200, { status: "ok" });
                    if (method === "POST" && p === "/auth/legal-acceptance") {
                        const sent = request.postDataJSON();
                        if (hold) { await gate; gate = new Promise<void>((resolve) => { open = resolve; }); }
                        posts.push({ body: sent, answered: answer });
                        if (answer === 200) {
                            me.required = false;
                            return json(route, 200, { accepted: true, terms_version: me.terms_version, privacy_version: me.privacy_version });
                        }
                        if (answer === 422) {
                            // The versions moved on since the page loaded: the refusal names the new ones and /auth/me now reports them.
                            Object.assign(me, MOVED);
                            return json(route, 422, envelope("legal_acceptance_required", LEGAL_MESSAGE, MOVED));
                        }
                        return json(route, 503, envelope("service_unavailable", "The service is temporarily overloaded. Please retry shortly.", null), { "Retry-After": "5" });
                    }
                    if (!me.required) return route.fallback();
                    // While the terms are owed every other read is refused; no other write is expected at all.
                    if (method === "GET") return json(route, 403, envelope("legal_acceptance_required", LEGAL_MESSAGE, { terms_version: me.terms_version, privacy_version: me.privacy_version }));
                    unanswered.push(`${method} ${p}`);
                    return json(route, 404, envelope("not_found", "Not Found", null));
                });
                await page.addInitScript((t) => {
                    try {
                        window.localStorage.setItem("talklee.theme", t);
                        window.localStorage.setItem("talklee.sidebar.state.v1", JSON.stringify({ collapsed: false, mobileOpen: false }));
                    } catch { /* storage unavailable */ }
                }, theme);
                await page.addInitScript(installMeasure);

                const dialog = page.getByRole("dialog", { name: TITLE });
                const record = async (state: State, note?: string) => {
                    await page.waitForTimeout(250);
                    const reading = (await page.evaluate(() => (window as unknown as { __legalDialog: () => unknown }).__legalDialog())) as Reading;
                    const bad = problemsOf(reading, { width, theme, state });
                    records.push({ role, width, height, theme, state, ...(note ? { note } : {}), pass: bad.length === 0, problems: bad, ...reading });
                    for (const b of bad) problems.push(`${state}: ${b}`);
                    if (SHOTS && width <= 360) {
                        fs.mkdirSync(SHOTS, { recursive: true });
                        await page.screenshot({ path: path.join(SHOTS, `${width}x${height}-${theme}-${role}-${state}.png`) });
                    }
                    return reading;
                };
                // In-page clicks: a Playwright click scrolls an overflow-hidden panel to reach a cut-off control.
                const press = (label: RegExp) => dialog.getByRole("button", { name: label }).evaluate((el) => (el as HTMLElement).click());

                await page.goto("/dashboard", { waitUntil: "domcontentloaded" });
                await expect(dialog).toBeVisible({ timeout: 60_000 });
                await page.waitForTimeout(1200); // the page behind settles (its refused reads, fonts)

                // 1. not ticked
                await expect(dialog.getByRole("button", { name: "Accept and continue" })).toBeDisabled();
                await record("01_not_ticked");

                // 2. ticked
                await dialog.getByRole("checkbox").evaluate((el) => (el as HTMLElement).click());
                await expect(dialog.getByRole("button", { name: "Accept and continue" })).toBeEnabled();
                await record("02_ticked");

                // 3. saving (the POST is held)
                hold = true; answer = 503;
                await press(/Accept and continue/);
                await expect(dialog.getByRole("button", { name: "Saving..." })).toBeDisabled();
                await expect(dialog.getByRole("checkbox")).toBeDisabled();
                await record("03_saving");

                // 4. 503: the first error sentence
                open();
                await expect(dialog.getByRole("alert")).toHaveText(ERROR_SAVE);
                await record("04_error_could_not_save", "POST /auth/legal-acceptance answered 503 service_unavailable");

                // 5. 422: the second error sentence, and /auth/me is read again for the new versions
                hold = false; answer = 422;
                const readsBefore = meReads;
                await press(/Accept and continue/);
                await expect(dialog.getByRole("alert")).toHaveText(ERROR_MOVED);
                await record("05_error_terms_updated_again", "POST /auth/legal-acceptance answered 422 legal_acceptance_required");
                await expect.poll(() => meReads).toBeGreaterThan(readsBefore);

                // Every reading is written before anything about it is asserted, so a failing run still leaves its numbers.
                const writePart = () => {
                    if (!PARTS) return;
                    fs.mkdirSync(PARTS, { recursive: true });
                    fs.writeFileSync(path.join(PARTS, `${role}-${width}x${height}-${theme}.json`), JSON.stringify({ role, width, height, theme, posts, requestsSeen: Array.from(new Set(seen)).sort(), unanswered, records }, null, 1));
                };
                writePart();
                console.log(`[legal-dialog] ${role} ${width}x${height} ${theme}: ${records.length} states, ${records.filter((r) => !r.pass).length} failed reading(s), ${problems.length} problem(s)`);
                for (const p of problems) console.log(`   ! ${p}`);
                expect(problems, "layout problems, by state").toEqual([]);
                expect(records.map((r) => r.state)).toEqual([...STATES]);
                expect(posts).toEqual([{ body: FIRST, answered: 503 }, { body: FIRST, answered: 422 }]);

                // 200: the new versions are sent, the dialog closes and the page is loaded again without it.
                answer = 200;
                await page.waitForTimeout(600); // the silent re-read of /auth/me has brought the new versions
                const summaryReads = seen.filter((r) => r === "GET /dashboard/summary").length;
                const loaded = page.waitForEvent("load", { timeout: 30_000 });
                await press(/Accept and continue/);
                await loaded;
                // The loaded page reads its data again, and this time the reads are not refused.
                await expect.poll(() => seen.filter((r) => r === "GET /dashboard/summary").length, { timeout: 30_000 }).toBeGreaterThan(summaryReads);
                await page.waitForTimeout(2000); // its own reads have been made
                await expect(page.getByRole("dialog")).toHaveCount(0);
                writePart();
                expect(posts[2]).toEqual({ body: MOVED, answered: 200 });
                expect(posts).toHaveLength(3);
                expect(unanswered, "requests no mock answered").toEqual([]);
            });
        }
    }
}

// One file for the whole run: the parts written above, in size, theme and role order.
test.afterAll(() => {
    if (!PARTS || !fs.existsSync(PARTS)) return;
    const sizes = SIZES.map(([w, h]) => `${w}x${h}`);
    type Part = { role: string; width: number; height: number; theme: string; posts: unknown; requestsSeen: string[]; unanswered: string[]; records: Array<{ state: string; pass: boolean; width: number; height: number }> };
    const order = (p: Part) => sizes.indexOf(`${p.width}x${p.height}`) * 10 + (p.theme === "dark" ? 1 : 0) + (p.role === "user" ? 2 : 0);
    const parts = fs.readdirSync(PARTS).filter((f) => f.endsWith(".json")).map((f) => JSON.parse(fs.readFileSync(path.join(PARTS, f), "utf8")) as Part).sort((a, b) => order(a) - order(b));
    const records = parts.flatMap((p) => p.records);
    const failed = records.filter((r) => !r.pass);
    const summary = {
        generated: new Date().toISOString(),
        combinations: parts.length,
        states: [...STATES],
        records: records.length,
        expectedRecords: SIZES.length * THEMES.length * ROLES.length * STATES.length,
        passed: records.length - failed.length,
        failed: failed.length,
        failedBySize: Object.fromEntries(sizes.map((s) => [s, failed.filter((r) => `${r.width}x${r.height}` === s).length] as const).filter(([, n]) => n > 0)),
        failedByState: Object.fromEntries(STATES.map((s) => [s, failed.filter((r) => r.state === s).length] as const)),
    };
    const runs = parts.map((p) => ({ role: p.role, width: p.width, height: p.height, theme: p.theme, posts: p.posts, requestsSeen: p.requestsSeen, unanswered: p.unanswered }));
    fs.writeFileSync(path.join(MEASUREMENTS_DIR, "measurements.json"), JSON.stringify({ summary, runs, records }, null, 1));
});
