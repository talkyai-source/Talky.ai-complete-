import { expect, test, type Page } from "@playwright/test";

/*
 * Four public Industries pages after five mid-page buttons and one section were
 * removed:
 *   /industries/healthcare/             "Healthcare AI Capabilities"                -> "Discuss Your Workflow"
 *   /industries/real-estate/            "Capture Buyers While They're Ready to Act" -> "Get Started"
 *   /industries/real-estate/            "How It Works"                              -> "Get Started"
 *   /industries/professional-services/  the whole "Pricing" section ("View Pricing")
 *   /industries/education/              "What We Do"                                -> "Get Started"
 *   /industries/education/              "How It Works"                              -> "Book a Demo"
 *
 * The app is the production build on http://127.0.0.1:3100 with NO backend; every
 * API read is answered 401 ("signed out") and any other origin is aborted. Run
 * with --project=chromium.
 *
 * On each page, at each of 13 sizes, in light and dark:
 *   S1 the removed items are gone
 *   S2 each section that lost its button ends on its own content, and the space
 *      before the next section is the same as between the page's other sections;
 *      on Professional Services the space between "AI Capabilities for
 *      Professional Services" and "Frequently Asked Questions" is that same space
 *   S3 the controls that stay have the same label and target
 *   S4 every visible control is inside the window, or comes inside it by scrolling
 *   S5 nothing covers a control (centre and two corners, 4px in; a round control
 *      is measured 4px inside its curved edge)
 *   S6 the page is not wider than the window
 *   S7 no control clips its own content
 * Below 1200px the navbar's menu is opened and measured with S4-S7, first as it
 * opens and again with its three groups opened.
 *
 * The sign-up invitation that appears 10 s after load (src/components/ui/signup-popup.tsx)
 * is hidden with a style rule, as ./public-pages.responsive.spec.ts does. It is
 * hidden only here; the website is not changed.
 */

test.setTimeout(90_000);

const FALLBACK_ORIGIN = "http://127.0.0.1:3100";
// navbar.tsx: the horizontal bar shows from this width; below it the menu is used.
const DESKTOP_MENU_MIN_WIDTH = 1200;
const THEME_STORAGE_KEY = "talklee.theme"; // components/providers/theme-provider.tsx

const SIZES = [
    { width: 320, height: 568 },
    { width: 360, height: 740 },
    { width: 375, height: 667 },
    { width: 390, height: 844 },
    { width: 414, height: 896 },
    { width: 768, height: 1024 },
    { width: 820, height: 1180 },
    { width: 1024, height: 768 },
    { width: 1280, height: 800 },
    { width: 1366, height: 768 },
    { width: 1440, height: 900 },
    { width: 1536, height: 864 },
    { width: 1920, height: 1080 },
] as const;

const THEMES = ["light", "dark"] as const;
type Theme = (typeof THEMES)[number];

type LinkRow = { label: string; href: string; place: string };
/** A section measured for its end: found by its eyebrow or heading, it ends on its cards. */
type WatchedSection = { marker: string; cards: number; next: string };
type PageCase = {
    name: string;
    path: string;
    heading: string;
    /** A picture that changes the page's height once loaded. */
    picture?: string;
    sections: number;
    /** Sections that lost a button, or (Professional Services) the section before the removed one. */
    watched: WatchedSection[];
    /** Text that must not be anywhere in the page's own content. */
    goneText: string[];
    /** Section headings that must not exist. */
    goneHeadings: string[];
    /** The page's own links, in document order, after the change. */
    links: LinkRow[];
};

const PAGES: PageCase[] = [
    {
        name: "healthcare",
        path: "/industries/healthcare/",
        heading: "Healthcare Call Intake",
        picture: "Enter your email and request a demo.",
        sections: 12,
        watched: [{ marker: "Healthcare AI Capabilities", cards: 4, next: "Talk to an AI Expert" }],
        goneText: ["Discuss Your Workflow"],
        goneHeadings: [],
        links: [
            { label: "Get Started", href: "/auth/register", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "Talk to an AI Expert" },
            { label: "Create Your Account", href: "/auth/register", place: "Stop losing patients to missed calls." },
            { label: "Book a Live Demo", href: "/book-a-demo", place: "Stop losing patients to missed calls." },
        ],
    },
    {
        name: "real-estate",
        path: "/industries/real-estate/",
        heading: "AI for Real Estate",
        sections: 14,
        watched: [
            { marker: "Capture Buyers While They\u2019re Ready to Act", cards: 4, next: "Let AI Manage the Routine Work" },
            { marker: "How It Works", cards: 4, next: "Everything Your Real Estate Team Needs" },
        ],
        goneText: [],
        goneHeadings: [],
        links: [
            { label: "Get Started", href: "/auth/register", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "Why Real Estate Teams Choose Talk-Lee AI" },
            { label: "Book a Demo", href: "/book-a-demo", place: "Your Next Listing Lead Could Be Calling" },
            { label: "Get Started", href: "/auth/register", place: "Your Next Listing Lead Could Be Calling" },
        ],
    },
    {
        name: "professional-services",
        path: "/industries/professional-services/",
        heading: "AI for Professional Services",
        sections: 13,
        watched: [{ marker: "AI Capabilities for Professional Services", cards: 7, next: "Frequently Asked Questions" }],
        goneText: ["View Pricing", "Prices are fixed and public"],
        goneHeadings: ["Pricing"],
        links: [
            { label: "Get Started", href: "/auth/register", place: "header" },
            { label: "Book a Private Demo", href: "/book-a-demo", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "Could Your Next Client Be Calling Right Now?" },
        ],
    },
    {
        name: "education",
        path: "/industries/education/",
        heading: "AI for Education",
        sections: 11,
        watched: [
            { marker: "What We Do", cards: 9, next: "Clear Answers. Captured Requests. Your Team in Control." },
            { marker: "How It Works", cards: 4, next: "One Voice Agent for Routine Student Calls" },
        ],
        goneText: [],
        goneHeadings: [],
        links: [
            { label: "Get Started", href: "/auth/register", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "header" },
            { label: "Get Started", href: "/auth/register", place: "Stop Losing Students to Missed Calls" },
            { label: "Book a Live Demo", href: "/book-a-demo", place: "Stop Losing Students to Missed Calls" },
        ],
    },
];

/* ------------------------------------------------------------------------- */
/* Set-up                                                                     */
/* ------------------------------------------------------------------------- */

async function preparePage(page: Page, theme: Theme) {
    const origin = new URL(test.info().project.use.baseURL ?? FALLBACK_ORIGIN).origin;
    // Registered first, so it runs last: any other origin is aborted (a missing network must not fail a test).
    await page.route((url) => /^https?:$/.test(url.protocol) && url.origin !== origin, (route) => route.abort());
    // No backend: every API read is a 401, which is "signed out".
    await page.route(
        (url) => /\/api\/v1(?:\/|$)/.test(url.pathname),
        (route) => {
            if (route.request().resourceType() === "document") return route.fallback();
            return route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({ detail: "Authorization required" }) });
        },
    );
    await page.addInitScript(
        ({ key, value }) => {
            window.localStorage.setItem(key, value);
            // The sign-up invitation floats over the page after 10 s; it is not what is measured here
            // (same rule as ./public-pages.responsive.spec.ts).
            const hide = () => {
                const style = document.createElement("style");
                style.textContent = "[data-signup-popup]{display:none !important}";
                document.documentElement.appendChild(style);
            };
            if (document.documentElement) hide();
            else document.addEventListener("DOMContentLoaded", hide);
        },
        { key: THEME_STORAGE_KEY, value: theme },
    );
}

async function openAndWaitUntilReady(page: Page, target: PageCase, theme: Theme) {
    await page.goto(target.path, { waitUntil: "domcontentloaded" });
    await expect(page.getByRole("heading", { level: 1, name: target.heading, exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(page.locator("html")).toHaveClass(new RegExp(`(?:^|\\s)${theme}(?:\\s|$)`), { timeout: 15_000 });
    // The footer's Login entry appears once the app knows the visitor is signed out.
    await expect(page.locator("footer").getByRole("link", { name: "Login", exact: true })).toBeVisible({ timeout: 15_000 });
    if (target.picture) {
        // A picture above the measured sections: bring it in and wait for it.
        const picture = page.getByAltText(target.picture);
        await picture.scrollIntoViewIfNeeded();
        await expect.poll(() => picture.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0), { timeout: 15_000 }).toBe(true);
    }
    // Web fonts change line breaks; measure only after they are in.
    await page.evaluate(() => document.fonts?.ready);
    await page.evaluate(() => window.scrollTo(0, 0));
}

/** Runs one check as a step; a failure is recorded and the next check still runs. */
async function check(failures: string[], id: string, body: () => Promise<void>) {
    try {
        await test.step(id, body);
    } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        failures.push(`${id}: ${message.split("\n").slice(0, 12).join(" | ")}`);
    }
}

function note(description: string) {
    test.info().annotations.push({ type: "measured", description });
}

/* ------------------------------------------------------------------------- */
/* S1-S3 the sections and the links that stay                                 */
/* ------------------------------------------------------------------------- */

type SectionReport = {
    marker: string;
    found: boolean;
    index: number;
    controls: number;
    /** Space between the lowest painted box inside the section and the section's bottom edge. */
    emptyTail: number;
    /** Space between the last child's bottom edge (its margin included) and the section's bottom edge. */
    lastChildTail: number;
    paddingBottom: number;
    /** Children of the last block, and how many of them are cards. */
    lastBlockChildren: number;
    cards: number;
    /** Space between the lowest card and the section's bottom edge. */
    contentTail: number;
    gapToNext: number | null;
    nextHeading: string;
};

type LayoutReport = {
    sectionCount: number;
    headings: string[];
    ownText: string;
    headerGap: number;
    gaps: number[];
    watched: SectionReport[];
    links: LinkRow[];
    buttons: number;
};

async function measureLayout(page: Page, target: PageCase): Promise<LayoutReport> {
    return page.evaluate(
        (markers) => {
            const text = (element: Element | null | undefined) => (element?.textContent ?? "").replace(/\s+/g, " ").trim();
            const round = (value: number) => Math.round(value * 100) / 100;
            const container = Array.from(document.querySelectorAll("main > div")).find((block) => block.querySelector(":scope > header"));
            if (!container) throw new Error("the page has no <main><div> with a top block");
            const header = container.querySelector(":scope > header");
            const sections = Array.from(container.querySelectorAll<HTMLElement>(":scope > section"));
            const gaps = sections.slice(0, -1).map((section, index) =>
                round(sections[index + 1].getBoundingClientRect().top - section.getBoundingClientRect().bottom));

            const report = (marker: string) => {
                const index = sections.findIndex((section) => Array.from(section.querySelectorAll("h2, p")).some((element) => text(element) === marker));
                const empty = {
                    marker, found: false, index, controls: 0, emptyTail: 0, lastChildTail: 0, paddingBottom: 0,
                    lastBlockChildren: 0, cards: 0, contentTail: 0, gapToNext: null, nextHeading: "",
                };
                if (index < 0) return empty;
                const section = sections[index];
                const box = section.getBoundingClientRect();
                const last = section.lastElementChild as HTMLElement | null;
                if (!last) return { ...empty, found: true };
                let lowest = -Infinity;
                for (const element of Array.from(section.querySelectorAll<HTMLElement>("*"))) {
                    const rect = element.getBoundingClientRect();
                    if (rect.width > 0 && rect.height > 0) lowest = Math.max(lowest, rect.bottom);
                }
                // The cards are the children of the grid that ends the section.
                const cards = Array.from(last.children).filter((child) => child.querySelector("h3"));
                const contentBottom = cards.length > 0 ? Math.max(...cards.map((element) => element.getBoundingClientRect().bottom)) : NaN;
                return {
                    marker,
                    found: true,
                    index,
                    controls: section.querySelectorAll("a, button, [role='button'], input, select, textarea").length,
                    emptyTail: round(box.bottom - lowest),
                    lastChildTail: round(box.bottom - last.getBoundingClientRect().bottom - (parseFloat(getComputedStyle(last).marginBottom) || 0)),
                    paddingBottom: parseFloat(getComputedStyle(section).paddingBottom) || 0,
                    lastBlockChildren: last.children.length,
                    cards: cards.length,
                    contentTail: round(box.bottom - contentBottom),
                    gapToNext: index < gaps.length ? gaps[index] : null,
                    nextHeading: text(sections[index + 1]?.querySelector("h2, h3")),
                };
            };

            const place = (link: Element) => {
                if (link.closest("header")) return "header";
                const heading = link.closest("section")?.querySelector("h2, h3");
                return heading ? text(heading) : "(no section)";
            };

            return {
                sectionCount: sections.length,
                headings: sections.map((section) => text(section.querySelector("h2"))),
                ownText: text(container),
                headerGap: header && sections[0] ? round(sections[0].getBoundingClientRect().top - header.getBoundingClientRect().bottom) : NaN,
                gaps,
                watched: markers.map(report),
                links: Array.from(container.querySelectorAll("a")).map((link) => ({
                    label: text(link),
                    href: (link.getAttribute("href") ?? "").replace(/(?<=.)\/$/, ""),
                    place: place(link),
                })),
                buttons: container.querySelectorAll("button:not(a button)").length,
            };
        },
        target.watched.map((section) => section.marker),
    );
}

function expectSectionEndsOnItsContent(layout: LayoutReport, section: SectionReport, expected: WatchedSection) {
    const name = expected.marker;
    expect(section.found, `the section "${name}" is on the page`).toBe(true);
    expect(section.controls, `"${name}" has no button, link or field`).toBe(0);
    expect(section.cards, `"${name}" ends on its ${expected.cards} cards`).toBe(expected.cards);
    expect(section.lastBlockChildren, `the last block of "${name}" holds only its cards`).toBe(expected.cards);
    expect(section.paddingBottom, `"${name}" has no padding below its content`).toBe(0);
    expect(Math.abs(section.lastChildTail), `"${name}": no space below its last block`).toBeLessThanOrEqual(0.5);
    expect(Math.abs(section.contentTail), `"${name}": its cards reach the section's bottom edge`).toBeLessThanOrEqual(0.5);
    expect(Math.abs(section.emptyTail), `"${name}": no empty space at its end`).toBeLessThanOrEqual(0.5);
    expect(section.nextHeading, `the section after "${name}"`).toBe(expected.next);

    // The space before the next section is the same as between the page's other sections.
    const watchedIndexes = layout.watched.map((watched) => watched.index);
    const otherGaps = layout.gaps.filter((_, index) => !watchedIndexes.includes(index));
    expect(otherGaps.length, "the page has other sections to compare with").toBeGreaterThanOrEqual(5);
    expect(Math.max(...otherGaps) - Math.min(...otherGaps), `the other sections are evenly spaced (${otherGaps.join(", ")})`).toBeLessThanOrEqual(0.5);
    expect(section.gapToNext, `"${name}" is followed by a section`).not.toBeNull();
    expect(Math.abs((section.gapToNext ?? NaN) - otherGaps[0]), `the space after "${name}" (${section.gapToNext}px) equals the space between the other sections (${otherGaps[0]}px)`).toBeLessThanOrEqual(0.5);
    expect(Math.abs(layout.headerGap - otherGaps[0]), `the space after the page's top block (${layout.headerGap}px) is the same (${otherGaps[0]}px)`).toBeLessThanOrEqual(0.5);
}

/* ------------------------------------------------------------------------- */
/* S4, S5, S7 the controls                                                    */
/* ------------------------------------------------------------------------- */

type ControlReport = { count: number; names: string[]; problems: string[] };

/**
 * Measures every visible link, button and group header: of the whole page ("page"), or of
 * the opened navbar menu ("menu"). Each one is first brought into the window by scrolling.
 */
async function measureControls(page: Page, scope: "page" | "menu"): Promise<ControlReport> {
    return page.evaluate((mode) => {
        const viewportWidth = window.innerWidth;
        const viewportHeight = window.innerHeight;
        const problems: string[] = [];
        const names: string[] = [];
        const root: ParentNode | null = mode === "menu" ? document.querySelector(".home-mobile-panel") : document;
        if (!root) return { count: 0, names, problems: ["the menu panel is not in the page"] };
        const describe = (element: Element | null) =>
            element ? `<${element.tagName.toLowerCase()}> "${(element.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 24)}"` : "nothing";

        for (const control of Array.from(root.querySelectorAll<HTMLElement>("a[href], button, summary"))) {
            if (control.closest("[data-signup-popup]")) continue;
            // Not shown: display none, visibility hidden, fully transparent, or inside a closed group.
            if (!control.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) continue;
            control.scrollIntoView({ block: mode === "menu" ? "nearest" : "center", inline: "nearest", behavior: "instant" });
            // A box of 1px or less is not shown either: the "Skip to main content" link is a 1x1px
            // box until the keyboard reaches it, so it is not measured here.
            const rects = Array.from(control.getClientRects()).filter((rect) => rect.width > 1 && rect.height > 1);
            if (rects.length === 0) continue;
            const label = (control.getAttribute("aria-label") ?? control.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 32) || "(unnamed)";
            // The footer is asked first: its link columns sit in a <nav> of their own.
            const where = control.closest("footer") ? "footer" : control.closest("nav") ? "navbar" : control.closest("main") ? "page" : "floating";
            const name = `${where}: ${label}`;
            names.push(name);

            // S4 inside the window once scrolled to.
            const box = control.getBoundingClientRect();
            if (box.left < -0.5 || box.top < -0.5 || box.right > viewportWidth + 0.5 || box.bottom > viewportHeight + 0.5) {
                problems.push(`"${name}" is outside the window (${Math.round(box.left)},${Math.round(box.top)} to ${Math.round(box.right)},${Math.round(box.bottom)} in ${viewportWidth}x${viewportHeight})`);
                continue;
            }

            // S5 nothing covers it: the centre and two corners, 4px in. On a rounded corner the
            // point is 4px inside the curve, on the diagonal of the corner's circle.
            const style = getComputedStyle(control);
            const first = rects[0];
            const last = rects[rects.length - 1];
            const inset = (rect: DOMRect, declared: string) => {
                const raw = parseFloat(declared) || 0;
                const asPixels = declared.trim().endsWith("%") ? (raw / 100) * Math.min(rect.width, rect.height) : raw;
                const radius = Math.min(asPixels, rect.width / 2, rect.height / 2);
                return radius > 4 ? radius - (radius - 4) / Math.SQRT2 : 4;
            };
            const topLeftInset = inset(first, style.borderTopLeftRadius);
            const bottomRightInset = inset(last, style.borderBottomRightRadius);
            const points = [
                { at: "centre", x: first.left + first.width / 2, y: first.top + first.height / 2 },
                { at: "top-left corner", x: first.left + topLeftInset, y: first.top + topLeftInset },
                { at: "bottom-right corner", x: last.right - bottomRightInset, y: last.bottom - bottomRightInset },
            ];
            for (const point of points) {
                const hit = document.elementFromPoint(point.x, point.y);
                if (!hit || !control.contains(hit)) {
                    problems.push(`"${name}" is covered at its ${point.at} (${Math.round(point.x)},${Math.round(point.y)}) by ${describe(hit)}`);
                }
            }

            // S7 it does not clip its own content.
            if (control.scrollWidth > control.clientWidth) problems.push(`"${name}" clips sideways (${control.scrollWidth} > ${control.clientWidth})`);
            if (control.scrollHeight > control.clientHeight) problems.push(`"${name}" clips downwards (${control.scrollHeight} > ${control.clientHeight})`);
        }
        return { count: names.length, names, problems };
    }, scope);
}

/* ------------------------------------------------------------------------- */
/* S6 the page is not wider than the window                                   */
/* ------------------------------------------------------------------------- */

async function expectNoSpill(page: Page) {
    const widths = await page.evaluate(() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth }));
    expect(widths.scrollWidth, `the page (${widths.scrollWidth}px) is not wider than the window (${widths.innerWidth}px)`).toBeLessThanOrEqual(widths.innerWidth);
}

/* ------------------------------------------------------------------------- */
/* The navbar's menu, opened                                                  */
/* ------------------------------------------------------------------------- */

async function openMenu(page: Page) {
    const nav = page.getByRole("navigation", { name: "Primary" });
    await expect(nav.locator("ul.navbarDesktopNav")).toBeHidden();
    await page.getByLabel("Open navigation menu").click();
    const panel = page.getByRole("menu", { name: "Mobile" });
    await expect(panel).toBeVisible();
    // The menu slides in with a clip-path (globals.css); it is fully open once the clip is gone.
    await expect
        .poll(() =>
            panel.evaluate((element) => {
                const style = getComputedStyle(element);
                return style.opacity === "1" && /^inset\(0(px)?(\s0(px)?){0,3}\)$/.test(style.clipPath);
            }),
        )
        .toBe(true);
    // The Login entry appears once the app knows the visitor is signed out.
    await expect(panel.getByRole("link", { name: "Login", exact: true })).toBeVisible({ timeout: 10_000 });
    return panel;
}

type PanelReport = { left: number; top: number; right: number; bottom: number; scrollWidth: number; clientWidth: number; innerWidth: number; innerHeight: number };

async function expectMenuFits(page: Page, state: string) {
    const panel = await page.locator(".home-mobile-panel").evaluate((element): PanelReport => {
        const rect = element.getBoundingClientRect();
        return {
            left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom,
            scrollWidth: element.scrollWidth, clientWidth: element.clientWidth,
            innerWidth: window.innerWidth, innerHeight: window.innerHeight,
        };
    });
    expect(panel.left, `${state}: the menu's left edge is inside the window`).toBeGreaterThanOrEqual(-0.5);
    expect(panel.top, `${state}: the menu's top edge is inside the window`).toBeGreaterThanOrEqual(-0.5);
    expect(panel.right, `${state}: the menu's right edge is inside the window`).toBeLessThanOrEqual(panel.innerWidth + 0.5);
    expect(panel.bottom, `${state}: the menu's bottom edge is inside the window`).toBeLessThanOrEqual(panel.innerHeight + 0.5);
    // The menu scrolls downwards by design (globals.css, overflow-y: auto); it must never scroll sideways.
    expect(panel.scrollWidth, `${state}: the menu does not clip sideways`).toBeLessThanOrEqual(panel.clientWidth);
    await expectNoSpill(page);
}

/* ------------------------------------------------------------------------- */
/* The cases                                                                  */
/* ------------------------------------------------------------------------- */

for (const target of PAGES) {
    for (const size of SIZES) {
        const sizeLabel = `${size.width}x${size.height}`;
        const usesMenu = size.width < DESKTOP_MENU_MIN_WIDTH;

        for (const theme of THEMES) {
            test.describe(`industries buttons: ${target.name} at ${sizeLabel}, ${theme}`, () => {
                test.use({ viewport: { width: size.width, height: size.height }, colorScheme: theme });

                test(`${target.name} page at ${sizeLabel} ${theme}`, async ({ page }) => {
                    await preparePage(page, theme);
                    await openAndWaitUntilReady(page, target, theme);
                    const failures: string[] = [];
                    const layout = await measureLayout(page, target);
                    const watchedIndexes = layout.watched.map((section) => section.index);
                    const otherGaps = layout.gaps.filter((_, index) => !watchedIndexes.includes(index));
                    note(JSON.stringify({
                        kind: "page",
                        page: target.name,
                        size: sizeLabel,
                        theme,
                        sections: layout.sectionCount,
                        headerGap: layout.headerGap,
                        otherGapMin: Math.min(...otherGaps),
                        otherGapMax: Math.max(...otherGaps),
                        watched: layout.watched.map((section) => ({ marker: section.marker, gapToNext: section.gapToNext, emptyTail: section.emptyTail, controls: section.controls, cards: section.cards })),
                    }));

                    await check(failures, "S1 the removed items are gone", async () => {
                        expect(layout.sectionCount, `the page has its ${target.sections} sections`).toBe(target.sections);
                        for (const section of layout.watched) {
                            expect(section.found, `the section "${section.marker}" is on the page`).toBe(true);
                            expect(section.controls, `"${section.marker}" has no button, link or field`).toBe(0);
                        }
                        for (const gone of target.goneText) expect(layout.ownText.includes(gone), `the page does not say "${gone}"`).toBe(false);
                        for (const gone of target.goneHeadings) expect(layout.headings.includes(gone), `no section is headed "${gone}"`).toBe(false);
                    });
                    await check(failures, "S2 each section ends on its own content, with the usual space after it", async () => {
                        expect(layout.watched.length).toBe(target.watched.length);
                        for (let index = 0; index < target.watched.length; index += 1) {
                            expectSectionEndsOnItsContent(layout, layout.watched[index], target.watched[index]);
                        }
                    });
                    await check(failures, "S3 the controls that stay have the same label and target", async () => {
                        expect(layout.links).toEqual(target.links);
                        expect(layout.buttons, "the page has no button outside a link").toBe(0);
                        const pageLinks = page.locator("main > div:has(> header) a");
                        await expect(pageLinks).toHaveCount(target.links.length);
                        for (let index = 0; index < target.links.length; index += 1) {
                            await pageLinks.nth(index).scrollIntoViewIfNeeded();
                            await expect(pageLinks.nth(index)).toBeVisible();
                        }
                        if (!usesMenu) {
                            const navDemo = page.getByRole("navigation", { name: "Primary" }).getByRole("link", { name: "Book a Demo", exact: true });
                            await expect(navDemo).toBeVisible();
                            await expect(navDemo).toHaveAttribute("href", /^\/book-a-demo\/?$/);
                        }
                    });
                    await check(failures, "S4 S5 S7 every control is inside the window, uncovered and unclipped", async () => {
                        const controls = await measureControls(page, "page");
                        note(JSON.stringify({ kind: "controls", count: controls.count, problems: controls.problems.length }));
                        const onPage = controls.names.filter((name) => name.startsWith("page: "));
                        expect(onPage, "the page's own controls were measured").toEqual(target.links.map((link) => `page: ${link.label}`));
                        expect(controls.names.some((name) => name.startsWith("navbar: ")), "navbar controls were measured").toBe(true);
                        expect(controls.names.filter((name) => name.startsWith("footer: ")).length, "footer controls were measured").toBeGreaterThanOrEqual(12);
                        expect(controls.problems).toEqual([]);
                    });
                    await check(failures, "S6 the page is not wider than the window", async () => {
                        const widths = await page.evaluate(() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth }));
                        note(JSON.stringify({ kind: "width", scrollWidth: widths.scrollWidth, innerWidth: widths.innerWidth }));
                        await expectNoSpill(page);
                    });

                    expect(failures, `${target.path} at ${sizeLabel}, ${theme}`).toEqual([]);
                });

                if (!usesMenu) return;

                test(`${target.name} menu opened at ${sizeLabel} ${theme}`, async ({ page }) => {
                    await preparePage(page, theme);
                    await openAndWaitUntilReady(page, target, theme);
                    const failures: string[] = [];
                    const panel = await openMenu(page);
                    const measured = { kind: "menu", page: target.name, size: sizeLabel, theme, asItOpens: 0, groupsOpened: 0, problems: 0 };

                    await check(failures, "the menu as it opens", async () => {
                        await expectMenuFits(page, "as it opens");
                        const controls = await measureControls(page, "menu");
                        measured.asItOpens = controls.count;
                        measured.problems += controls.problems.length;
                        expect(controls.count, "the menu's entries were read").toBeGreaterThanOrEqual(8);
                        expect(controls.problems).toEqual([]);
                    });
                    await check(failures, "the menu with its three groups opened", async () => {
                        await panel.evaluate((element) => element.scrollTo(0, 0));
                        const groups = panel.locator("summary");
                        await expect(groups).toHaveCount(3);
                        for (let index = 0; index < 3; index += 1) await groups.nth(index).click();
                        await expectMenuFits(page, "groups opened");
                        const controls = await measureControls(page, "menu");
                        measured.groupsOpened = controls.count;
                        measured.problems += controls.problems.length;
                        expect(controls.count, "the menu's entries were read (links, groups and the close button)").toBeGreaterThanOrEqual(18);
                        expect(controls.problems).toEqual([]);
                    });
                    await check(failures, "the menu keeps its \"Book a Demo\" and \"Pricing\" entries", async () => {
                        const demo = panel.getByRole("link", { name: "Book a Demo", exact: true });
                        await expect(demo).toHaveCount(1);
                        await expect(demo).toHaveAttribute("href", /^\/book-a-demo\/?$/);
                        const pricing = panel.getByRole("link", { name: "Pricing", exact: true });
                        await expect(pricing).toHaveCount(1);
                        await expect(pricing).toHaveAttribute("href", /^\/pricing\/?$/);
                    });
                    note(JSON.stringify(measured));

                    expect(failures, `the menu on ${target.path} at ${sizeLabel}, ${theme}`).toEqual([]);
                });
            });
        }
    }
}
