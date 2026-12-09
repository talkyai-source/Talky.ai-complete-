import { mkdirSync } from "node:fs";
import path from "node:path";
import { PUBLIC_CATALOG_READS } from "./support/public-pricing";
import { expect, test, type Page } from "@playwright/test";

/*
 * The billing switch of the pricing page (src/app/pricing/billing-period.tsx), measured in a real browser:
 * "Annual [switch] Monthly", Annual chosen at first with the knob on the left, Monthly with the knob on the
 * right and the switch filled #0D9488.
 *
 * 13 sizes x light and dark x both states = 52 cases. Each case loads the page once and checks:
 *   - the labels' order on screen and the switch in the middle of its row;
 *   - the knob's side;
 *   - the computed colours, and the colours actually painted (read from a picture of the row);
 *   - contrast of the switch against the page and of the knob against the switch (at least 3 to 1);
 *   - the colours with the pointer resting on the switch;
 *   - the switch and both labels inside the window, not covered, not clipped, and no sideways scroll;
 *   - the plan prices and the plan links follow the switch;
 *   - Space and Enter flip it and the focus ring is drawn;
 *   - below 1200px, with the phone menu OPENED: the menu lies cleanly over the switch and the labels (the
 *     switch never shows on top of the menu), and the switch takes clicks again once the menu is closed.
 *
 * Run by hand, against the production build made with NEXT_PUBLIC_API_BASE_URL=http://localhost:3100/api/v1
 * and served on port 3100 (the same rule as ./hover-lift.spec.ts). It is not in the CI list.
 * PRICING_SWITCH_SHOTS=<folder> also saves a picture of the switch area at 390x844 and 1440x900.
 */

const ORIGIN = "http://localhost:3100";
test.use({ baseURL: ORIGIN });
test.setTimeout(120_000);

const SIZES: Array<[number, number]> = [
    [320, 568], [360, 740], [375, 667], [390, 844], [414, 896], [768, 1024], [820, 1180],
    [1024, 768], [1280, 800], [1366, 768], [1440, 900], [1536, 864], [1920, 1080],
];
const THEMES = ["light", "dark"] as const;
const STATES = ["Annual", "Monthly"] as const;
type Theme = (typeof THEMES)[number];
type State = (typeof STATES)[number];
type Rgb = [number, number, number];

// navbar.tsx:327: below this width the header links live in the phone menu.
const DESKTOP_MENU_MIN_WIDTH = 1200;
const SHOT_SIZES = new Set(["390x844", "1440x900"]);
const TEAL: Rgb = [13, 148, 136]; // #0D9488
// The shared switch's own colours (src/components/ui/switch.tsx:28, :35; src/app/globals.css --foreground / --background).
const ANNUAL_FILL: Record<Theme, Rgb> = { light: [23, 23, 23], dark: [237, 237, 237] };
const KNOB: Record<Theme, Rgb> = { light: [255, 255, 255], dark: [18, 18, 18] };
const MIN_CONTRAST = 3;
// The focus ring: 2px ring outside a 2px gap (switch.tsx:27).
const RING = 4;
// How far inside an edge a covering test is made.
const INSET = 4;

const hex = (c: Rgb) => `#${c.map((v) => v.toString(16).padStart(2, "0")).join("").toUpperCase()}`;
const same = (a: Rgb, b: Rgb, tolerance = 0) => a.every((v, i) => Math.abs(v - b[i]) <= tolerance);
function luminance([r, g, b]: Rgb): number {
    const channel = (v: number) => { const c = v / 255; return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
}
function contrast(a: Rgb, b: Rgb): number {
    const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return Number(((hi + 0.05) / (lo + 0.05)).toFixed(2));
}

async function preparePage(page: Page, theme: Theme) {
    // Registered first, so it runs last: any other origin is aborted (a missing network must not fail a case).
    await page.route((url) => /^https?:$/.test(url.protocol) && url.origin !== ORIGIN, (route) => route.abort());
    // No backend: the catalogue reads are answered, every other API read is "signed out" (as ./public-pages.responsive.spec.ts).
    await page.route(
        (url) => /\/api\/v1(?:\/|$)/.test(url.pathname),
        (route) => {
            const request = route.request();
            if (request.resourceType() === "document") return route.fallback();
            const apiPath = new URL(request.url()).pathname.replace(/^.*?\/api\/v1(?=\/|$)/, "").replace(/\/+$/, "");
            const offer = PUBLIC_CATALOG_READS.find((read) => read.path === apiPath);
            if (request.method() === "GET" && offer) return route.fulfill({ status: 200, json: offer.body });
            return route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({ detail: "Authorization required" }) });
        },
    );
    await page.addInitScript(([chosen]) => {
        try { window.localStorage.setItem("talklee.theme", chosen); } catch { /* storage unavailable */ }
        // Test only: the sign-up invitation floats over the page 10 s after load; it is not what is measured here.
        const hide = () => {
            const style = document.createElement("style");
            style.textContent = "[data-signup-popup]{display:none !important}";
            document.documentElement.appendChild(style);
        };
        if (document.documentElement) hide(); else document.addEventListener("DOMContentLoaded", hide);
    }, [theme] as const);
}

const switchOf = (page: Page) => page.locator("main").getByRole("switch", { name: "Annual", exact: true });

/** Everything about the switch that can be read in one go (run in the page). */
function readSwitch(args: { ring: number; inset: number }) {
    type Box = { left: number; top: number; right: number; bottom: number; width: number; height: number };
    const sw = document.querySelector<HTMLElement>('main button[role="switch"][aria-label="Annual"]')!;
    const knob = sw.firstElementChild as HTMLElement;
    const row = sw.parentElement as HTMLElement;
    const kids = Array.from(row.children) as HTMLElement[];
    const first = kids[0];
    const last = kids[kids.length - 1];
    const box = (el: Element): Box => { const r = el.getBoundingClientRect(); return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height }; };
    const name = (el: Element | null) => (el ? `<${el.tagName.toLowerCase()}${el.getAttribute("aria-label") ? ` "${el.getAttribute("aria-label")}"` : ""}> "${(el.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 24)}"` : "nothing");

    // Any CSS colour (the page's is written in oklch) as the sRGB bytes the browser paints.
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 1;
    const ctx = canvas.getContext("2d", { willReadFrequently: true })!;
    const rgba = (color: string): number[] => {
        if (!CSS.supports("color", color)) return [-1, -1, -1, -1];
        ctx.clearRect(0, 0, 1, 1);
        ctx.fillStyle = color;
        ctx.fillRect(0, 0, 1, 1);
        return Array.from(ctx.getImageData(0, 0, 1, 1).data);
    };

    const swStyle = getComputedStyle(sw);
    const edges = [swStyle.borderTopColor, swStyle.borderRightColor, swStyle.borderBottomColor, swStyle.borderLeftColor].map(rgba);

    // What is behind the switch: the nearest box above it that has a colour of its own.
    let behind: { color: number[]; by: string; image: boolean } = { color: [-1, -1, -1, -1], by: "nothing", image: false };
    let image = false;
    for (let node: HTMLElement | null = row; node; node = node.parentElement) {
        const style = getComputedStyle(node);
        if (style.backgroundImage !== "none") image = true;
        const color = rgba(style.backgroundColor);
        if (color[3] > 0) { behind = { color, by: `<${node.tagName.toLowerCase()}>`, image }; break; }
    }

    // Covering: the element at a point must be the item itself or inside it.
    const hit = (x: number, y: number, owner: Element, what: string) => {
        const el = document.elementFromPoint(x, y);
        return { what, ok: Boolean(el && owner.contains(el)), got: name(el) };
    };
    const hits: Array<{ what: string; ok: boolean; got: string }> = [];
    for (const [label, el] of [["label Annual", first], ["label Monthly", last]] as const) {
        const r = box(el);
        hits.push(hit((r.left + r.right) / 2, (r.top + r.bottom) / 2, el, `${label} centre`));
        hits.push(hit(r.left + args.inset, r.top + args.inset, el, `${label} top left`));
        hits.push(hit(r.right - args.inset, r.bottom - args.inset, el, `${label} bottom right`));
    }
    // The switch and the knob are round: the two corner points are taken inside the curve, along the diagonal
    // from the corner circle's centre.
    const s = box(sw);
    const radius = s.height / 2;
    const step = (radius - args.inset) / Math.SQRT2;
    hits.push(hit((s.left + s.right) / 2, (s.top + s.bottom) / 2, sw, "switch centre"));
    hits.push(hit(s.left + radius - step, s.top + radius - step, sw, "switch top left curve"));
    hits.push(hit(s.right - radius + step, s.bottom - radius + step, sw, "switch bottom right curve"));
    const k = box(knob);
    const kx = (k.left + k.right) / 2;
    const ky = (k.top + k.bottom) / 2;
    const kstep = (k.width / 2 - args.inset) / Math.SQRT2;
    hits.push(hit(kx, ky, knob, "knob centre"));
    hits.push(hit(kx - kstep, ky - kstep, knob, "knob top left curve"));
    hits.push(hit(kx + kstep, ky + kstep, knob, "knob bottom right curve"));

    // Clipping: no box above an item that cuts its content may be smaller than the item (the switch with its focus ring).
    const clipped: string[] = [];
    for (const [label, el, grow] of [["label Annual", first, 0], ["switch with its focus ring", sw, args.ring], ["label Monthly", last, 0]] as const) {
        const r = box(el);
        for (let node = el.parentElement; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (style.overflowX === "visible" && style.overflowY === "visible") continue;
            if (node === document.documentElement || node === document.body) continue; // the window itself is checked on its own
            const a = box(node);
            if (r.left - grow < a.left - 0.5 || r.right + grow > a.right + 0.5 || r.top - grow < a.top - 0.5 || r.bottom + grow > a.bottom + 0.5) {
                clipped.push(`${label} is cut by ${name(node)}`);
            }
        }
    }
    for (const [label, el] of [["label Annual", first], ["label Monthly", last]] as const) {
        if (el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight) clipped.push(`${label} is larger than its own box (${el.scrollWidth}x${el.scrollHeight} in ${el.clientWidth}x${el.clientHeight})`);
    }

    return {
        theme: document.documentElement.classList.contains("dark") ? "dark" : document.documentElement.classList.contains("light") ? "light" : "none",
        checked: sw.getAttribute("aria-checked"),
        billing: row.parentElement?.getAttribute("data-billing") ?? null,
        order: kids.map((el) => (el === sw ? "[switch]" : (el.textContent ?? "").trim())),
        hiddenLabels: [first.getAttribute("aria-hidden"), last.getAttribute("aria-hidden")],
        row: box(row), first: box(first), sw: s, knob: k, last: box(last),
        fill: rgba(swStyle.backgroundColor), edges, knobColor: rgba(getComputedStyle(knob).backgroundColor), behind,
        hovered: sw.matches(":hover"),
        shadow: swStyle.boxShadow,
        hits, clipped,
        innerWidth: window.innerWidth, innerHeight: window.innerHeight, scrollWidth: document.documentElement.scrollWidth,
    };
}

/** Reads the switch once its colours and its knob have stopped changing. */
async function readSettled(page: Page) {
    let last = "";
    let reading = await page.evaluate(readSwitch, { ring: RING, inset: INSET });
    for (let i = 0, steady = 0; i < 40 && steady < 3; i += 1) {
        const now = JSON.stringify([reading.fill, reading.edges, reading.knob.left, reading.sw.top]);
        steady = now === last ? steady + 1 : 0;
        last = now;
        if (steady < 3) { await page.waitForTimeout(80); reading = await page.evaluate(readSwitch, { ring: RING, inset: INSET }); }
    }
    return reading;
}

/** The colours really painted at some points of the window (from a picture of that part of it). */
async function paintedAt(page: Page, clip: { x: number; y: number; width: number; height: number }, points: Array<{ x: number; y: number }>): Promise<Rgb[]> {
    const picture = await page.screenshot({ clip, animations: "disabled", caret: "hide" });
    return page.evaluate(async ({ data, points }) => {
        const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
        const bitmap = await createImageBitmap(new Blob([bytes], { type: "image/png" }));
        const canvas = document.createElement("canvas");
        canvas.width = bitmap.width;
        canvas.height = bitmap.height;
        const ctx = canvas.getContext("2d", { willReadFrequently: true })!;
        ctx.drawImage(bitmap, 0, 0);
        return points.map((p) => Array.from(ctx.getImageData(Math.floor(p.x), Math.floor(p.y), 1, 1).data).slice(0, 3) as [number, number, number]);
    }, { data: picture.toString("base64"), points: points.map((p) => ({ x: p.x - clip.x, y: p.y - clip.y })) });
}

/** The plan cards' prices and where the two plan buttons go. */
async function readPlans(page: Page) {
    return page.evaluate(() => {
        const section = document.querySelector<HTMLElement>('main section[aria-label="Plans"]')!;
        const text = section.innerText.replace(/\s+/g, " ");
        const target = (label: string) => {
            const link = Array.from(section.querySelectorAll<HTMLAnchorElement>("a")).find((a) => (a.textContent ?? "").trim() === label);
            return decodeURIComponent(link?.getAttribute("href") ?? "");
        };
        return { prices: text.match(/\$[\d,]+\.\d{2} \/ (?:month|year)/g) ?? [], saving: /vs monthly/.test(text), basic: target("Select Basic"), business: target("Select Business") };
    });
}

// tests/support/public-pricing.ts: Basic 99.00 a month or 986.00 a year, Business 299.00 or 2,978.00.
function plansProblems(plans: Awaited<ReturnType<typeof readPlans>>, state: State): string[] {
    const problems: string[] = [];
    const interval = state === "Annual" ? "year" : "month";
    const wanted = state === "Annual" ? ["$986.00 / year", "$2,978.00 / year"] : ["$99.00 / month", "$299.00 / month"];
    for (const price of wanted) if (!plans.prices.includes(price)) problems.push(`${state}: the plan cards do not show ${price} (they show ${plans.prices.join(", ") || "no price"})`);
    if (state === "Monthly" && plans.prices.some((price) => price.endsWith("/ year"))) problems.push(`Monthly: a yearly price is still shown (${plans.prices.join(", ")})`);
    if (plans.saving !== (state === "Annual")) problems.push(`${state}: the yearly saving line is ${plans.saving ? "shown" : "missing"}`);
    for (const [label, href] of [["Select Basic", plans.basic], ["Select Business", plans.business]] as const) {
        if (!href.includes(`interval=${interval}`)) problems.push(`${state}: ${label} goes to "${href}", not interval=${interval}`);
    }
    return problems;
}

for (const [width, height] of SIZES) {
    for (const theme of THEMES) {
        for (const state of STATES) {
            const size = `${width}x${height}`;
            test(`billing switch ${size} ${theme} ${state}`, async ({ browser }) => {
                const context = await browser.newContext({ viewport: { width, height }, baseURL: ORIGIN, reducedMotion: "reduce", locale: "en-US", timezoneId: "UTC" });
                const page = await context.newPage();
                const problems: string[] = [];
                const sw = switchOf(page);
                const flip = async (to: State) => {
                    await sw.click();
                    await expect(sw).toHaveAttribute("aria-checked", to === "Annual" ? "true" : "false");
                };

                await preparePage(page, theme);
                await page.goto("/pricing/", { waitUntil: "domcontentloaded" });
                await expect(page.getByRole("heading", { level: 1, name: "Pricing" })).toBeVisible({ timeout: 20_000 });
                await expect(sw).toBeVisible();
                await expect(page.locator("main").getByRole("link", { name: "Select Basic", exact: true })).toBeVisible({ timeout: 20_000 });
                await page.evaluate(() => document.fonts?.ready);

                // Annual is chosen at first.
                await expect(sw, "Annual is chosen when the page opens").toHaveAttribute("aria-checked", "true");
                if (state === "Monthly") await flip("Monthly");
                await sw.evaluate((el) => el.scrollIntoView({ block: "center", inline: "nearest", behavior: "instant" }));
                await page.mouse.move(1, height - 1);

                /* ---- place, colours, covering, clipping ---- */
                const r = await readSettled(page);
                if (r.theme !== theme) problems.push(`the page is in ${r.theme} mode, not ${theme}`);
                if (r.checked !== (state === "Annual" ? "true" : "false") || r.billing !== state.toLowerCase()) problems.push(`state: aria-checked ${r.checked}, data-billing ${r.billing}`);
                if (r.order.join(" ") !== "Annual [switch] Monthly") problems.push(`order in the page: ${r.order.join(" ")}`);
                if (r.hiddenLabels.some((value) => value !== "true")) problems.push("a label is not aria-hidden");
                if (r.first.right > r.sw.left + 0.5) problems.push(`Annual (right edge ${r.first.right}) is not left of the switch (left edge ${r.sw.left})`);
                if (r.last.left < r.sw.right - 0.5) problems.push(`Monthly (left edge ${r.last.left}) is not right of the switch (right edge ${r.sw.right})`);
                const middle = (b: { top: number; bottom: number }) => (b.top + b.bottom) / 2;
                if (Math.abs(middle(r.first) - middle(r.sw)) > 1 || Math.abs(middle(r.last) - middle(r.sw)) > 1) problems.push("the labels and the switch are not on one line");
                const swCentre = (r.sw.left + r.sw.right) / 2;
                if (Math.abs(swCentre - (r.row.left + r.row.right) / 2) > 1) problems.push(`the switch (centre ${swCentre}) is not in the middle of its row (${(r.row.left + r.row.right) / 2})`);
                if (Math.abs(swCentre - r.innerWidth / 2) > 12) problems.push(`the switch (centre ${swCentre}) is not in the middle of the ${r.innerWidth}px window`);

                const knobCentre = (r.knob.left + r.knob.right) / 2;
                const knobSide = knobCentre < swCentre ? "left" : knobCentre > swCentre ? "right" : "middle";
                if (knobSide !== (state === "Annual" ? "left" : "right")) problems.push(`${state}: the knob is on the ${knobSide}`);
                if (r.knob.left < r.sw.left || r.knob.right > r.sw.right || r.knob.top < r.sw.top || r.knob.bottom > r.sw.bottom) problems.push("the knob is not inside the switch");

                const fill = r.fill.slice(0, 3) as Rgb;
                const edges = r.edges.map((edge) => edge.slice(0, 3) as Rgb);
                const knob = r.knobColor.slice(0, 3) as Rgb;
                const pageColor = r.behind.color.slice(0, 3) as Rgb;
                const wantedFill = state === "Annual" ? ANNUAL_FILL[theme] : TEAL;
                if (!same(fill, wantedFill) || r.fill[3] !== 255) problems.push(`${state} fill is ${hex(fill)} (alpha ${r.fill[3]}), expected ${hex(wantedFill)}`);
                if (!edges.every((edge, i) => same(edge, wantedFill) && r.edges[i][3] === 255)) problems.push(`${state} edge is ${edges.map(hex).join("/")}, expected ${hex(wantedFill)}`);
                if (!same(knob, KNOB[theme])) problems.push(`the knob is ${hex(knob)}, expected ${hex(KNOB[theme])}`);
                if (r.behind.color[3] !== 255 || r.behind.image) problems.push(`what is behind the switch is not one plain colour (${r.behind.by}, alpha ${r.behind.color[3]}, picture ${r.behind.image})`);
                const switchOnPage = contrast(fill, pageColor);
                const knobOnSwitch = contrast(knob, fill);
                if (switchOnPage < MIN_CONTRAST) problems.push(`switch ${hex(fill)} against page ${hex(pageColor)} is ${switchOnPage} to 1`);
                if (knobOnSwitch < MIN_CONTRAST) problems.push(`knob ${hex(knob)} against switch ${hex(fill)} is ${knobOnSwitch} to 1`);

                for (const [label, b] of [["label Annual", r.first], ["switch", r.sw], ["label Monthly", r.last]] as const) {
                    if (b.left < 0 || b.right > r.innerWidth || b.top < 0 || b.bottom > r.innerHeight) problems.push(`${label} is outside the window (${b.left},${b.top} to ${b.right},${b.bottom} in ${r.innerWidth}x${r.innerHeight})`);
                }
                if (r.sw.left - RING < r.first.right - 0.5 || r.sw.right + RING > r.last.left + 0.5) problems.push("the focus ring would reach a label");
                for (const h of r.hits) if (!h.ok) problems.push(`${h.what} is covered by ${h.got}`);
                problems.push(...r.clipped);
                if (r.scrollWidth > r.innerWidth) problems.push(`the page is ${r.scrollWidth}px wide in a ${r.innerWidth}px window`);

                /* ---- the colours really painted ---- */
                const y = middle(r.sw);
                const clip = { x: Math.max(0, Math.floor(r.first.left) - 8), y: Math.floor(r.row.top) - 12, width: 0, height: Math.ceil(r.row.height) + 24 };
                clip.width = Math.min(width, Math.ceil(r.last.right) + 8) - clip.x;
                const [paintedPage, paintedFill, paintedKnob] = await paintedAt(page, clip, [
                    { x: (r.first.right + r.sw.left) / 2, y }, // the gap between the label Annual and the switch
                    { x: swCentre + (knobSide === "left" ? 11 : -11), y }, // the half of the switch the knob is not on
                    { x: knobCentre, y },
                ]);
                if (!same(paintedFill, wantedFill, 2)) problems.push(`the switch is painted ${hex(paintedFill)}, expected ${hex(wantedFill)}`);
                if (!same(paintedKnob, KNOB[theme], 2)) problems.push(`the knob is painted ${hex(paintedKnob)}, expected ${hex(KNOB[theme])}`);
                if (!same(paintedPage, pageColor, 2)) problems.push(`the page beside the switch is painted ${hex(paintedPage)}, computed ${hex(pageColor)}`);
                const paintedSwitchOnPage = contrast(paintedFill, paintedPage);
                const paintedKnobOnSwitch = contrast(paintedKnob, paintedFill);
                if (paintedSwitchOnPage < MIN_CONTRAST) problems.push(`painted switch against painted page is ${paintedSwitchOnPage} to 1`);
                if (paintedKnobOnSwitch < MIN_CONTRAST) problems.push(`painted knob against painted switch is ${paintedKnobOnSwitch} to 1`);

                const shots = process.env.PRICING_SWITCH_SHOTS;
                if (shots && SHOT_SIZES.has(size)) {
                    mkdirSync(shots, { recursive: true });
                    const top = Math.max(0, Math.floor(r.row.top) - 60);
                    await page.screenshot({ path: path.join(shots, `switch-${state.toLowerCase()}-${theme}-${size}.png`), clip: { x: 0, y: top, width, height: Math.min(height - top, Math.ceil(r.row.height) + 120) }, animations: "disabled", caret: "hide" });
                }

                /* ---- the pointer resting on the switch ---- */
                await page.mouse.move(swCentre + (knobSide === "left" ? 11 : -11), y, { steps: 3 });
                const hover = await readSettled(page);
                const hoverFill = hover.fill.slice(0, 3) as Rgb;
                const hoverEdges = hover.edges.map((edge) => edge.slice(0, 3) as Rgb);
                if (!hover.hovered) problems.push("the pointer did not reach the switch");
                if (!same(hoverFill, wantedFill) || hover.fill[3] !== 255) problems.push(`${state} fill under the pointer is ${hex(hoverFill)} (alpha ${hover.fill[3]}), expected ${hex(wantedFill)}`);
                if (!hoverEdges.every((edge) => same(edge, wantedFill))) problems.push(`${state} edge under the pointer is ${hoverEdges.map(hex).join("/")}, expected ${hex(wantedFill)}`);
                const [paintedHover] = await paintedAt(page, clip, [{ x: swCentre + (knobSide === "left" ? 11 : -11) - 6, y: y - 6 }]);
                if (!same(paintedHover, wantedFill, 2)) problems.push(`the switch under the pointer is painted ${hex(paintedHover)}, expected ${hex(wantedFill)}`);
                await page.mouse.move(1, height - 1);

                /* ---- the prices and the plan links follow the switch ---- */
                const other: State = state === "Annual" ? "Monthly" : "Annual";
                const here = await readPlans(page);
                problems.push(...plansProblems(here, state));
                await flip(other);
                const there = await readPlans(page);
                problems.push(...plansProblems(there, other));
                if (here.prices.join("|") === there.prices.join("|")) problems.push(`the prices did not change with the switch (${here.prices.join(", ")})`);
                const flipped = await readSettled(page);
                const flippedKnob = (flipped.knob.left + flipped.knob.right) / 2 < swCentre ? "left" : "right";
                if (flippedKnob !== (other === "Annual" ? "left" : "right")) problems.push(`after the flip to ${other} the knob is on the ${flippedKnob}`);
                await flip(state);

                /* ---- the keyboard ---- */
                await sw.focus();
                await page.keyboard.press("Shift+Tab");
                await page.keyboard.press("Tab"); // arriving by keyboard is what draws the ring
                if (!(await sw.evaluate((el) => document.activeElement === el))) problems.push("Tab did not come back to the switch");
                const ring = (await readSettled(page)).shadow;
                if (ring === "none") problems.push("no focus ring is drawn on the switch");
                await page.keyboard.press("Space");
                const afterSpace = await sw.getAttribute("aria-checked");
                await page.keyboard.press("Enter");
                const afterEnter = await sw.getAttribute("aria-checked");
                const flippedValue = state === "Annual" ? "false" : "true";
                if (afterSpace !== flippedValue) problems.push(`Space did not flip the switch (aria-checked ${afterSpace})`);
                if (afterEnter === flippedValue || afterEnter === null) problems.push(`Enter did not flip the switch back (aria-checked ${afterEnter})`);
                await sw.evaluate((el) => el.blur());
                await page.mouse.move(1, height - 1);

                /* ---- the phone menu, opened ---- */
                let menu = "not used at this width";
                if (width < DESKTOP_MENU_MIN_WIDTH) {
                    await page.getByLabel("Open navigation menu").click();
                    const panel = page.getByRole("menu", { name: "Mobile" });
                    await expect(panel).toBeVisible();
                    // The menu slides in with a clip-path (globals.css:665-697); measure only once it is fully open.
                    await expect.poll(() => panel.evaluate((el) => {
                        const style = getComputedStyle(el);
                        const overlay = el.parentElement?.querySelector(".home-mobile-overlay");
                        return style.opacity === "1" && /^inset\(0(px)?(\s0(px)?){0,3}\)$/.test(style.clipPath) && (!overlay || getComputedStyle(overlay).opacity === "1");
                    })).toBe(true);
                    const open = await page.evaluate(({ inset }) => {
                        const sw = document.querySelector<HTMLElement>('main button[role="switch"][aria-label="Annual"]')!;
                        const knob = sw.firstElementChild as HTMLElement;
                        const kids = Array.from(sw.parentElement!.children) as HTMLElement[];
                        const panel = document.querySelector<HTMLElement>('[role="menu"][aria-label="Mobile"]')!;
                        const root = panel.parentElement!; // the <details> that holds the menu's panel and its overlay
                        const p = panel.getBoundingClientRect();
                        const points: Array<{ what: string; x: number; y: number }> = [];
                        for (const [what, el] of [["label Annual", kids[0]], ["switch", sw], ["knob", knob], ["label Monthly", kids[kids.length - 1]]] as const) {
                            const b = el.getBoundingClientRect();
                            const curve = what === "switch" || what === "knob" ? (b.height / 2) * (1 - Math.SQRT1_2) + inset * Math.SQRT1_2 : inset;
                            points.push({ what: `${what} centre`, x: (b.left + b.right) / 2, y: (b.top + b.bottom) / 2 });
                            points.push({ what: `${what} top left`, x: b.left + curve, y: b.top + curve });
                            points.push({ what: `${what} bottom right`, x: b.right - curve, y: b.bottom - curve });
                        }
                        const wrong: string[] = [];
                        let underPanel = 0;
                        for (const point of points) {
                            const el = document.elementFromPoint(point.x, point.y);
                            if (point.x >= p.left && point.x <= p.right && point.y >= p.top && point.y <= p.bottom) underPanel += 1;
                            if (!el || !root.contains(el)) wrong.push(`${point.what}: on top there is <${el?.tagName.toLowerCase() ?? "nothing"}> "${(el?.textContent ?? "").trim().slice(0, 20)}", not the menu`);
                        }
                        const s = sw.getBoundingClientRect();
                        const overlap = Math.max(0, Math.min(s.right, p.right) - Math.max(s.left, p.left));
                        return { wrong, underPanel, points: points.length, panelRight: p.right, switchLeft: s.left, switchRight: s.right, panelOverSwitch: overlap <= 0 ? "none" : overlap >= s.width ? "all" : "part" };
                    }, { inset: INSET });
                    for (const line of open.wrong) problems.push(`menu open: ${line}`);
                    menu = `panel ends at ${open.panelRight}px, switch ${open.switchLeft}-${open.switchRight}px: panel over ${open.panelOverSwitch} of the switch; the menu (panel or its overlay) is on top at ${open.points - open.wrong.length}/${open.points} points`;
                    await panel.getByRole("button", { name: "Close navigation menu" }).click();
                    await expect(panel).toBeHidden();
                    const closed = await readSettled(page);
                    for (const h of closed.hits) if (!h.ok) problems.push(`menu closed again: ${h.what} is covered by ${h.got}`);
                    await flip(other);
                    await flip(state);
                }

                console.log(`[switch] ${JSON.stringify({
                    size, theme, state, order: r.order.join(" "), knob: knobSide,
                    fill: hex(fill), edge: hex(edges[0]), knobColor: hex(knob), page: hex(pageColor),
                    switchOnPage, knobOnSwitch,
                    painted: { fill: hex(paintedFill), knob: hex(paintedKnob), page: hex(paintedPage), switchOnPage: paintedSwitchOnPage, knobOnSwitch: paintedKnobOnSwitch },
                    hover: { fill: hex(hoverFill), edge: hex(hoverEdges[0]), painted: hex(paintedHover) },
                    box: { annual: [r.first.left, r.first.right], sw: [r.sw.left, r.sw.right], monthly: [r.last.left, r.last.right], top: r.sw.top },
                    scrollWidth: r.scrollWidth, innerWidth: r.innerWidth,
                    prices: { [state]: here.prices, [other]: there.prices },
                    ring: ring === "none" ? "none" : "drawn", menu, problems: problems.length,
                })}`);
                await context.close();
                expect(problems, `billing switch at ${size}, ${theme}, ${state}`).toEqual([]);
            });
        }
    }
}
