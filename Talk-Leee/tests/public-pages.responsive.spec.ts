import { expect, test, type Locator, type Page } from "@playwright/test";

/*
 * W9b. A browser test of how the public pages sit on screens of every size:
 * nothing sticks out sideways, the main button is big enough for a thumb, the
 * header menu works (the drawer below 1200 px, the bar from 1200 px), the footer
 * links can be tapped, and a long documentation heading wraps. The app is the
 * production build on http://127.0.0.1:3100 with NO backend; the only API
 * answers are faked below. No picture comparisons.
 *
 * One page load serves all the checks of one page at one size: each check is a
 * test.step, a failed check is recorded and the next one still runs, and the
 * test fails once at the end with every failure named.
 *
 *   T1 no horizontal scroll (the failure names the widest offending elements)
 *   T2 the main call-to-action is visible and at least 44 px tall (phone sizes, width < 768)
 *   T3 the header: the drawer below 1200 px, the horizontal bar from 1200 px (home and /pricing/)
 *   T4 the footer links are visible and tappable (phone sizes; home, /pricing/, /privacy/)
 *   T5 documentation headings wrap and do not overflow (phone sizes; the docs pages)
 *
 * Any request to another origin (fonts, analytics, frames) is aborted, so a
 * missing network cannot fail the spec. The sign-up invitation that appears 10 s
 * after load (src/components/ui/signup-popup.tsx) is hidden with a style rule, as
 * ./hover-lift.spec.ts does, so it can never cover something being measured.
 */

test.setTimeout(60_000);

const FALLBACK_ORIGIN = "http://127.0.0.1:3100";
// navbar.tsx:317, :321, :500: the horizontal bar shows from this width; below it the drawer is used.
const DESKTOP_MENU_MIN_WIDTH = 1200;
// The "phone sizes" of the brief: narrower than a tablet in portrait.
const PHONE_MAX_WIDTH = 768;
const MIN_TAP_HEIGHT_CTA = 44;
const MIN_TAP_HEIGHT_MENU = 40;

// The 12 sizes ./responsive.overlap.spec.ts lists, plus three widths around the menu's switch.
const SIZES = [
    { label: "1920x1080", width: 1920, height: 1080 },
    { label: "1536x900", width: 1536, height: 900 },
    { label: "1440x900", width: 1440, height: 900 },
    { label: "1366x768", width: 1366, height: 768 },
    { label: "1024x768", width: 1024, height: 768 },
    { label: "768x1024", width: 768, height: 1024 },
    { label: "1024x1366", width: 1024, height: 1366 },
    { label: "414x896", width: 414, height: 896 },
    { label: "390x844", width: 390, height: 844 },
    { label: "375x812", width: 375, height: 812 },
    { label: "375x667", width: 375, height: 667 },
    { label: "320x568", width: 320, height: 568 },
    { label: "1100x800", width: 1100, height: 800 },
    { label: "1199x800", width: 1199, height: 800 },
    { label: "1200x800", width: 1200, height: 800 },
] as const;

type Cta = { kind: "named"; role: "link" | "button"; name: string } | { kind: "first-card" };

type PageSpec = {
    path: string;
    /** The page's main action, or none when the page has no button or form (legal text, documentation). */
    cta?: Cta;
    /** T3: check the header here (it is the same component everywhere, so two pages). */
    header?: true;
    /** T4: check the footer links here. */
    footer?: true;
    /** T5: check every heading of this documentation page; `longHeading` must also wrap. */
    docs?: { longHeading?: string };
};

const PAGES: PageSpec[] = [
    // The home page has no button in its hero (ui/helix-hero.tsx); the closing section's button is its main action (home/cta-section.tsx:32-38).
    { path: "/", cta: { kind: "named", role: "link", name: "Get Started Now" }, header: true, footer: true },
    // pricing/plan-cta.tsx:49 label "Select <plan>"; the first plan is the first action.
    { path: "/pricing/", cta: { kind: "named", role: "link", name: "Select Basic" }, header: true, footer: true },
    { path: "/docs/", docs: {} },
    { path: "/docs/getting-started/", docs: {} },
    // The longest heading of all the documentation pages: docs/_content/inbound.md ("## What the agent does with ...", 61 characters).
    { path: "/docs/inbound/", docs: { longHeading: "What the agent does with callbacks, bookings and transfers" } },
    // home/contact-section.tsx:223 and book-a-demo/demo-booking.tsx:259.
    { path: "/contact/", cta: { kind: "named", role: "button", name: "Submit" } },
    { path: "/book-a-demo/", cta: { kind: "named", role: "button", name: "Save and choose a time" } },
    { path: "/privacy/", footer: true },
    { path: "/terms/" },
    { path: "/accessibility/" },
    // The three overview pages are lists of cards (home/category-overview.tsx:52-60); the first card is the main action.
    { path: "/products/", cta: { kind: "first-card" } },
    { path: "/use-cases/", cta: { kind: "first-card" } },
    { path: "/industries/", cta: { kind: "first-card" } },
    // industries/healthcare/page.tsx:267-270, the first button of its hero.
    { path: "/industries/healthcare/", cta: { kind: "named", role: "link", name: "Get Started" } },
    // use-cases/*/page.tsx: the hero's first (primary) button is "Book a Demo" on both.
    { path: "/use-cases/automated-lead-qualification/", cta: { kind: "named", role: "link", name: "Book a Demo" } },
    { path: "/use-cases/customer-services-support/", cta: { kind: "named", role: "link", name: "Book a Demo" } },
    // ai-voice-dialer/page.tsx:208, ai-assist/page.tsx:172, ai-voice-agent/page.tsx:375: the primary button is "Get Started".
    { path: "/ai-voice-dialer/", cta: { kind: "named", role: "link", name: "Get Started" } },
    { path: "/ai-assist/", cta: { kind: "named", role: "link", name: "Get Started" } },
    { path: "/ai-voice-agent/", cta: { kind: "named", role: "link", name: "Get Started" } },
];

/* ------------------------------------------------------------------------- */
/* Set-up                                                                     */
/* ------------------------------------------------------------------------- */

function baseOrigin(): string {
    return new URL(test.info().project.use.baseURL ?? FALLBACK_ORIGIN).origin;
}

async function preparePage(page: Page) {
    const origin = baseOrigin();
    // Registered first, so it runs last: any other origin is aborted (a missing network must not fail a test).
    await page.route((url) => /^https?:$/.test(url.protocol) && url.origin !== origin, (route) => route.abort());
    // The home page's hero video (inline script in app/page.tsx) is a large file the measurements do not need.
    await page.route("**/*.mp4", (route) => route.abort());
    // No backend: the pricing page's bundle list is answered (pricing/pay-as-you-go.tsx:22, shape as in
    // ./public-conversion-flow.spec.ts); every other API read is a 401, which is "signed out".
    await page.route(
        (url) => /\/api\/v1(?:\/|$)/.test(url.pathname),
        (route) => {
            const request = route.request();
            if (request.resourceType() === "document") return route.fallback();
            const path = new URL(request.url()).pathname.replace(/^.*?\/api\/v1(?=\/|$)/, "").replace(/\/+$/, "");
            if (request.method() === "GET" && path === "/plans/payg") {
                return route.fulfill({
                    status: 200,
                    contentType: "application/json",
                    body: JSON.stringify({ packages: [{ code: "payg_125", minutes: 125, price_cents: 5000, currency: "usd", currency_exponent: 2 }] }),
                });
            }
            return route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({ detail: "Authorization required" }) });
        },
    );
    // The sign-up invitation floats over the page after 10 s; it is not what is measured here (same rule as ./hover-lift.spec.ts:125-130).
    await page.addInitScript(() => {
        const hide = () => {
            const style = document.createElement("style");
            style.textContent = "[data-signup-popup]{display:none !important}";
            document.documentElement.appendChild(style);
        };
        if (document.documentElement) hide();
        else document.addEventListener("DOMContentLoaded", hide);
    });
}

/** The page's main action, outside the header and the footer. */
function ctaLocator(page: Page, cta: Cta): Locator {
    if (cta.kind === "first-card") return page.locator('main ul[role="list"] a:not(nav *)').first(); // category-overview.tsx:52-60
    const outsideChrome = page.locator("a:not(nav *):not(footer *), button:not(nav *):not(footer *)");
    return page.getByRole(cta.role, { name: cta.name, exact: true }).and(outsideChrome).first();
}

async function openAndWaitUntilReady(page: Page, spec: PageSpec) {
    await page.goto(spec.path, { waitUntil: "domcontentloaded" });
    await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible({ timeout: 15_000 });
    await expect(page.locator("footer").first()).toBeVisible({ timeout: 15_000 });
    if (spec.cta) await expect(ctaLocator(page, spec.cta)).toBeVisible({ timeout: 15_000 });
    // Web fonts change line breaks; measure only after they are in.
    await page.evaluate(() => document.fonts?.ready);
}

/** Runs one check as a step; a failure is recorded (first lines of the message) and the next check still runs. */
async function check(failures: string[], id: string, body: () => Promise<void>) {
    try {
        await test.step(id, body);
    } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        failures.push(`${id}: ${message.split("\n").slice(0, 8).join(" | ")}`);
    }
}

/* ------------------------------------------------------------------------- */
/* T1 no horizontal scroll                                                    */
/* ------------------------------------------------------------------------- */

type Overflow = { clientWidth: number; scrollWidth: number; offenders: string[] };

/** Page width, and the elements (in the page, not in the fixed header) whose right edge is beyond the viewport, widest first. */
async function measureOverflow(page: Page): Promise<Overflow> {
    return page.evaluate(() => {
        const root = document.documentElement;
        const clientWidth = root.clientWidth;
        const found: Array<{ over: number; text: string }> = [];
        for (const el of Array.from(document.body.querySelectorAll<HTMLElement>("*"))) {
            const rect = el.getBoundingClientRect();
            if (rect.width === 0 && rect.height === 0) continue;
            const over = rect.right - clientWidth;
            if (over <= 1) continue;
            // A fixed box (or one inside it) never widens the page; an ancestor that clips or scrolls sideways
            // holds the box in itself (that ancestor is measured on its own).
            let skip = false;
            for (let node: HTMLElement | null = el; node && node !== document.body; node = node.parentElement) {
                const style = getComputedStyle(node);
                if (style.position === "fixed" || (node !== el && style.overflowX !== "visible")) {
                    skip = true;
                    break;
                }
            }
            if (skip) continue;
            const classes = (typeof el.className === "string" ? el.className : "").trim().split(/\s+/).slice(0, 4).join(".").slice(0, 60);
            const words = (el.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 30);
            found.push({
                over,
                text: `<${el.tagName.toLowerCase()}${el.id ? `#${el.id}` : ""}${classes ? `.${classes}` : ""}> +${Math.round(over)}px "${words}"`,
            });
        }
        found.sort((a, b) => b.over - a.over);
        return { clientWidth, scrollWidth: root.scrollWidth, offenders: found.slice(0, 5).map((item) => item.text) };
    });
}

async function expectNoHorizontalScroll(page: Page) {
    // Entrance animations can move a box for a moment; the page must settle inside the width.
    await expect(async () => {
        const result = await measureOverflow(page);
        if (result.scrollWidth > result.clientWidth + 1) {
            throw new Error(
                `page is ${result.scrollWidth}px wide in a ${result.clientWidth}px window. Widest offenders: ${result.offenders.join(" ; ") || "none found (check the body and html overflow)"}`,
            );
        }
    }).toPass({ timeout: 5_000 });
}

/* ------------------------------------------------------------------------- */
/* T2 the main call-to-action                                                 */
/* ------------------------------------------------------------------------- */

async function expectCtaTall(page: Page, cta: Cta) {
    const target = ctaLocator(page, cta);
    await expect(target).toBeVisible();
    const box = await target.boundingBox();
    expect(box, "the main action has a box").not.toBeNull();
    expect(box?.height ?? 0, `the main action is at least ${MIN_TAP_HEIGHT_CTA}px tall`).toBeGreaterThanOrEqual(MIN_TAP_HEIGHT_CTA - 0.5);
}

/* ------------------------------------------------------------------------- */
/* T3 the header                                                              */
/* ------------------------------------------------------------------------- */

async function expectDrawerWorks(page: Page) {
    const nav = page.getByRole("navigation", { name: "Primary" }); // navbar.tsx:303-304
    // The bar is not shown below 1200 px.
    await expect(nav.locator("ul.navbarDesktopNav")).toBeHidden(); // navbar.tsx:500
    const menuButton = page.getByLabel("Open navigation menu"); // navbar.tsx:333
    await expect(menuButton).toBeVisible();
    const buttonBox = await menuButton.boundingBox();
    expect(buttonBox?.height ?? 0, "the menu button is tall enough to tap").toBeGreaterThanOrEqual(MIN_TAP_HEIGHT_MENU - 0.5); // globals.css:468-471 (2.5rem)
    await menuButton.click();

    const panel = page.getByRole("menu", { name: "Mobile" }); // navbar.tsx:364
    await expect(panel).toBeVisible();
    // The drawer slides in with a clip-path (globals.css:665-697); it takes no taps until the clip is gone.
    await expect
        .poll(() =>
            panel.evaluate((element) => {
                const style = getComputedStyle(element);
                return style.opacity === "1" && /^inset\(0(px)?(\s0(px)?){0,3}\)$/.test(style.clipPath);
            }),
        )
        .toBe(true);
    // The Login entry appears once the app knows the visitor is signed out (navbar.tsx:181-190).
    await expect(panel.getByRole("link", { name: "Login", exact: true })).toBeVisible({ timeout: 10_000 });
    // Open the three groups, as a user does to reach their links (navbar.tsx:394-419).
    const groups = panel.locator("summary");
    expect(await groups.count(), "the drawer has its three groups (Products, Use Cases, Industries)").toBe(3);
    for (let index = 0; index < 3; index += 1) await groups.nth(index).click();

    const result = await panel.evaluate((element, minHeight) => {
        const viewportWidth = document.documentElement.clientWidth;
        const viewportHeight = window.innerHeight;
        const problems: string[] = [];
        const drawer = element.getBoundingClientRect();
        if (drawer.left < -0.5 || drawer.right > viewportWidth + 0.5) {
            problems.push(`the drawer spans ${Math.round(drawer.left)}..${Math.round(drawer.right)}px in a ${viewportWidth}px window`);
        }
        const entries = Array.from(element.querySelectorAll<HTMLElement>("a[href], summary"));
        for (const entry of entries) {
            const name = (entry.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 30) || "(unnamed)";
            // The drawer scrolls (globals.css:675); bring the entry in as a user would.
            entry.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" });
            const style = getComputedStyle(entry);
            const rect = entry.getBoundingClientRect();
            if (style.visibility === "hidden" || style.display === "none" || rect.width < 1 || rect.height < 1) {
                problems.push(`"${name}" is not visible`);
                continue;
            }
            if (rect.top < -0.5 || rect.bottom > viewportHeight + 0.5 || rect.left < -0.5 || rect.right > viewportWidth + 0.5) {
                problems.push(`"${name}" is outside the window (${Math.round(rect.left)},${Math.round(rect.top)} to ${Math.round(rect.right)},${Math.round(rect.bottom)} in ${viewportWidth}x${viewportHeight})`);
            }
            if (rect.height < minHeight - 0.5) problems.push(`"${name}" is ${Math.round(rect.height)}px tall`);
            const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
            if (!hit || !entry.contains(hit)) {
                const cover = hit ? `<${hit.tagName.toLowerCase()}> "${(hit.textContent ?? "").trim().slice(0, 20)}"` : "nothing";
                problems.push(`"${name}" is covered at its centre by ${cover}`);
            }
        }
        return { count: entries.length, problems };
    }, MIN_TAP_HEIGHT_MENU);

    // Close it again: an open drawer's overlay (globals.css:642-663) would cover the page for the checks that follow.
    await panel.getByRole("button", { name: "Close navigation menu" }).click(); // navbar.tsx:384-392
    await expect(panel).toBeHidden();
    expect(result.count, "the drawer's entries were read (links and groups)").toBeGreaterThanOrEqual(18);
    expect(result.problems, "every drawer entry is visible and can be tapped").toEqual([]);
}

async function expectBarFits(page: Page) {
    const nav = page.getByRole("navigation", { name: "Primary" });
    await expect(nav.locator("ul.navbarDesktopNav")).toBeVisible();
    await expect(page.getByLabel("Open navigation menu")).toBeHidden(); // navbar.tsx:321 (min-[1200px]:hidden)
    await expect(nav.getByRole("link", { name: "Login", exact: true })).toBeVisible({ timeout: 10_000 }); // navbar.tsx:678

    const result = await nav.evaluate((navElement) => {
        const problems: string[] = [];
        const viewportWidth = document.documentElement.clientWidth;
        const bar = navElement.getBoundingClientRect();
        if (bar.left < -0.5 || bar.right > viewportWidth + 0.5) problems.push(`the bar spans ${Math.round(bar.left)}..${Math.round(bar.right)}px in a ${viewportWidth}px window`);
        const list = navElement.querySelector("ul.navbarDesktopNav");
        // One entry per <li>: the link, or the button that opens a group (its dropdown is a positioned child, not part of the row).
        const entries = Array.from(list?.children ?? []).map((item) => item.querySelector<HTMLElement>("a, button"));
        const actions = Array.from(navElement.querySelectorAll<HTMLElement>("a.navbarDesktopAction")).filter((element) => element.getBoundingClientRect().width > 0);
        const boxes: Array<{ name: string; rect: DOMRect }> = [];
        for (const element of [...entries, ...actions]) {
            if (!element) {
                problems.push("a bar entry has no link or button");
                continue;
            }
            const name = (element.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 24) || "(unnamed)";
            const rect = element.getBoundingClientRect();
            boxes.push({ name, rect });
            if (rect.left < bar.left - 0.5 || rect.right > bar.right + 0.5 || rect.top < bar.top - 0.5 || rect.bottom > bar.bottom + 0.5) {
                problems.push(`"${name}" (${Math.round(rect.left)}..${Math.round(rect.right)}, ${Math.round(rect.top)}..${Math.round(rect.bottom)}) is outside the bar (${Math.round(bar.left)}..${Math.round(bar.right)}, ${Math.round(bar.top)}..${Math.round(bar.bottom)})`);
            }
            if (element.scrollWidth > element.clientWidth + 1) problems.push(`"${name}" overflows its own box`);
        }
        const rowEntries = boxes.slice(0, entries.length);
        if (rowEntries.length > 0) {
            const tops = rowEntries.map((box) => box.rect.top);
            const heights = rowEntries.map((box) => box.rect.height);
            if (Math.max(...tops) - Math.min(...tops) > 4) problems.push(`the entries are not on one row (tops ${tops.map(Math.round).join(",")})`);
            if (Math.max(...heights) - Math.min(...heights) > 4) problems.push(`an entry wraps (heights ${heights.map(Math.round).join(",")})`);
        }
        return { entryCount: entries.length, problems };
    });

    expect(result.entryCount, "the bar has its seven entries").toBe(7); // navbar.tsx:134-141
    expect(result.problems, "every bar entry lies inside the bar, on one row").toEqual([]);
}

/* ------------------------------------------------------------------------- */
/* T4 the footer links                                                        */
/* ------------------------------------------------------------------------- */

async function expectFooterLinksTappable(page: Page) {
    await expect(page.locator("footer").getByRole("link", { name: "Login", exact: true })).toBeVisible({ timeout: 10_000 }); // footer.tsx:116
    const result = await page.evaluate(() => {
        const viewportWidth = document.documentElement.clientWidth;
        const problems: string[] = [];
        const links = Array.from(document.querySelectorAll<HTMLElement>("footer a[href]"));
        for (const link of links) {
            const name = (link.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 30) || "(unnamed)";
            // Centre it, away from the fixed Ask AI button at the bottom left and from the header.
            link.scrollIntoView({ block: "center", inline: "nearest", behavior: "instant" });
            const style = getComputedStyle(link);
            const rect = link.getBoundingClientRect();
            if (style.visibility === "hidden" || style.display === "none" || rect.width < 1 || rect.height < 1) {
                problems.push(`"${name}" is not visible`);
                continue;
            }
            if (rect.left < -0.5 || rect.right > viewportWidth + 0.5) problems.push(`"${name}" is outside the window width (${Math.round(rect.left)}..${Math.round(rect.right)} in ${viewportWidth})`);
            const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
            if (!hit || !link.contains(hit)) {
                const cover = hit ? `<${hit.tagName.toLowerCase()}> "${(hit.textContent ?? "").trim().slice(0, 20)}"` : "nothing";
                problems.push(`"${name}" is covered at its centre by ${cover}`);
            }
        }
        return { count: links.length, problems };
    });
    expect(result.count, "the footer links were read").toBeGreaterThanOrEqual(12); // footer.tsx:30-37 (6) + :90-135 (7)
    expect(result.problems, "every footer link is visible and tappable").toEqual([]);
}

/* ------------------------------------------------------------------------- */
/* T5 documentation headings                                                  */
/* ------------------------------------------------------------------------- */

async function expectDocsHeadingsFit(page: Page, longHeading: string | undefined) {
    const result = await page.evaluate((longText) => {
        const viewportWidth = document.documentElement.clientWidth;
        const problems: string[] = [];
        const article = document.querySelector("main article"); // docs/layout.tsx:21 (<main>), [slug]/page.tsx:34 (<article>)
        if (!article) return { count: 0, wrapped: false, problems: ["no <main><article> on the page"] };
        const box = article.getBoundingClientRect();
        const headings = Array.from(article.querySelectorAll<HTMLElement>("h1, h2, h3, h4"));
        let wrapped = false;
        for (const heading of headings) {
            const text = (heading.textContent ?? "").trim().replace(/\s+/g, " ");
            const name = text.slice(0, 40);
            const rect = heading.getBoundingClientRect();
            if (heading.scrollWidth > heading.clientWidth + 1) problems.push(`"${name}" is wider than its box (${heading.scrollWidth} > ${heading.clientWidth})`);
            if (rect.left < box.left - 1 || rect.right > box.right + 1) problems.push(`"${name}" leaves its container (${Math.round(rect.left)}..${Math.round(rect.right)} vs ${Math.round(box.left)}..${Math.round(box.right)})`);
            if (rect.right > viewportWidth + 1) problems.push(`"${name}" leaves the window (${Math.round(rect.right)} > ${viewportWidth})`);
            if (longText && text === longText) {
                const style = getComputedStyle(heading);
                const lineHeight = parseFloat(style.lineHeight) || parseFloat(style.fontSize) * 1.3;
                wrapped = rect.height >= lineHeight * 1.5;
            }
        }
        return { count: headings.length, wrapped, problems };
    }, longHeading);

    expect(result.count, "the page's headings were read").toBeGreaterThanOrEqual(1);
    expect(result.problems, "every heading stays inside its container").toEqual([]);
    if (longHeading) expect(result.wrapped, `"${longHeading}" wraps onto a second line`).toBe(true);
}

/* ------------------------------------------------------------------------- */
/* The cases                                                                  */
/* ------------------------------------------------------------------------- */

// Every page at every size is 285 page loads (about 3 minutes with one worker in CI). The
// browser job sets RESPONSIVE_MATRIX=full and runs them all. Without that setting, for a
// quick run, only the CORE part runs: every page at two phone widths and one tablet width,
// and the two pages that carry the header checks at the widths around the menu's switch.
const FULL_MATRIX = process.env.RESPONSIVE_MATRIX === "full";
const CORE_SIZES_EVERY_PAGE = new Set<string>(["320x568", "390x844", "768x1024"]);
const CORE_SIZES_HEADER_PAGES = new Set<string>(["1100x800", "1199x800", "1200x800", "1366x768"]);
const inMatrix = (sizeLabel: string, spec: PageSpec) =>
    FULL_MATRIX || CORE_SIZES_EVERY_PAGE.has(sizeLabel) || (CORE_SIZES_HEADER_PAGES.has(sizeLabel) && Boolean(spec.header));

for (const size of SIZES) {
    const isPhone = size.width < PHONE_MAX_WIDTH;
    const usesDrawer = size.width < DESKTOP_MENU_MIN_WIDTH;

    test.describe(`W9b at ${size.label}`, () => {
        test.use({ viewport: { width: size.width, height: size.height } });

        for (const spec of PAGES) {
            if (!inMatrix(size.label, spec)) continue;
            test(`W9b ${spec.path}`, async ({ page }) => {
                await preparePage(page);
                await openAndWaitUntilReady(page, spec);
                const failures: string[] = [];

                await check(failures, "T1 no horizontal scroll", () => expectNoHorizontalScroll(page));
                if (isPhone && spec.cta) {
                    const cta = spec.cta;
                    await check(failures, `T2 main action is at least ${MIN_TAP_HEIGHT_CTA}px tall`, () => expectCtaTall(page, cta));
                }
                if (spec.header) {
                    await check(failures, usesDrawer ? "T3 the drawer opens and every entry can be tapped" : "T3 the bar's entries fit on one row", () =>
                        usesDrawer ? expectDrawerWorks(page) : expectBarFits(page),
                    );
                }
                if (isPhone && spec.footer) await check(failures, "T4 footer links are tappable", () => expectFooterLinksTappable(page));
                if (isPhone && spec.docs) {
                    const longHeading = spec.docs.longHeading;
                    await check(failures, "T5 documentation headings wrap and stay inside", () => expectDocsHeadingsFit(page, longHeading));
                }

                expect(failures, `${spec.path} at ${size.label}`).toEqual([]);
            });
        }
    });
}
