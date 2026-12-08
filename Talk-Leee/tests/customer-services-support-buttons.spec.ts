import { expect, test, type Page } from "@playwright/test";

/*
 * The public page /use-cases/customer-services-support/ after two "Book a Demo"
 * buttons were removed: one under the picture of "Automate Customer Support With
 * AI" and one under the cards of "What we provide".
 *
 * The app is the production build on http://127.0.0.1:3100 with NO backend; every
 * API read is answered 401 ("signed out") and any other origin is aborted. Run
 * with --project=chromium.
 *
 * At each of 13 sizes, in light and dark:
 *   S1 neither section has a button or a link
 *   S2 each section ends on its own content, and the space before the next
 *      section is the same as between the page's other sections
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

const PAGE_PATH = "/use-cases/customer-services-support/";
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

const AUTOMATE_SECTION = "Automate Customer Support With AI";
const PROVIDE_SECTION = "What we provide";
const FAQ_SECTION = "Frequently Asked Questions";
const CLOSING_SECTION = "See your AI customer support agent in action.";

/** The page's own links, in document order, after the change. */
const REMAINING_LINKS = [
    { label: "Book a Demo", href: "/book-a-demo", place: "header" },
    { label: "Get Started", href: "/auth/register", place: "header" },
    { label: "pricing page", href: "/pricing", place: FAQ_SECTION },
    { label: "Book a Demo", href: "/book-a-demo", place: CLOSING_SECTION },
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

async function openAndWaitUntilReady(page: Page, theme: Theme) {
    await page.goto(PAGE_PATH, { waitUntil: "domcontentloaded" });
    await expect(page.getByRole("heading", { level: 1, name: "AI Customer Support" })).toBeVisible({ timeout: 15_000 });
    await expect(page.locator("html")).toHaveClass(new RegExp(`(?:^|\\s)${theme}(?:\\s|$)`), { timeout: 15_000 });
    // The footer's Login entry appears once the app knows the visitor is signed out.
    await expect(page.locator("footer").getByRole("link", { name: "Login", exact: true })).toBeVisible({ timeout: 15_000 });
    // The picture that now ends the first section: bring it in and wait for it.
    const picture = page.getByAltText("Inbound campaign list showing a reception line marked active and ready");
    await picture.scrollIntoViewIfNeeded();
    await expect.poll(() => picture.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0), { timeout: 15_000 }).toBe(true);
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
    found: boolean;
    index: number;
    controls: number;
    saysBookADemo: boolean;
    /** Space between the lowest painted box inside the section and the section's bottom edge. */
    emptyTail: number;
    /** Space between the last child's bottom edge (its margin included) and the section's bottom edge. */
    lastChildTail: number;
    paddingBottom: number;
    pictures: number;
    cards: number;
    /** Space between the section's own content (the picture's frame, or the lowest card) and the section's bottom edge. */
    contentTail: number;
    gapToNext: number | null;
};

type LayoutReport = {
    sectionCount: number;
    headerGap: number;
    gaps: number[];
    automate: SectionReport;
    provide: SectionReport;
    links: Array<{ label: string; href: string; place: string }>;
    buttons: number;
};

async function measureLayout(page: Page): Promise<LayoutReport> {
    return page.evaluate(
        ({ automate, provide }) => {
            const text = (element: Element) => (element.textContent ?? "").replace(/\s+/g, " ").trim();
            const round = (value: number) => Math.round(value * 100) / 100;
            const container = document.querySelector("main > div");
            if (!container) throw new Error("the page has no <main><div>");
            const header = container.querySelector(":scope > header");
            const sections = Array.from(container.querySelectorAll<HTMLElement>(":scope > section"));
            const gaps = sections.slice(0, -1).map((section, index) =>
                round(sections[index + 1].getBoundingClientRect().top - section.getBoundingClientRect().bottom));

            const report = (marker: string) => {
                const index = sections.findIndex((section) => Array.from(section.querySelectorAll("h2, p")).some((element) => text(element) === marker));
                const empty = {
                    found: false, index, controls: 0, saysBookADemo: false, emptyTail: 0, lastChildTail: 0,
                    paddingBottom: 0, pictures: 0, cards: 0, contentTail: 0, gapToNext: null,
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
                const pictures = last.querySelectorAll("img").length;
                const cards = Array.from(last.children).filter((child) => child.querySelector("h3"));
                // The picture's frame is the box around it; the cards are the grid's children.
                const content = pictures > 0 ? [last.firstElementChild ?? last] : cards;
                const contentBottom = Math.max(...content.map((element) => element.getBoundingClientRect().bottom));
                return {
                    found: true,
                    index,
                    controls: section.querySelectorAll("a, button, [role='button'], input, select, textarea").length,
                    saysBookADemo: /book a demo/i.test(text(section)),
                    emptyTail: round(box.bottom - lowest),
                    lastChildTail: round(box.bottom - last.getBoundingClientRect().bottom - (parseFloat(getComputedStyle(last).marginBottom) || 0)),
                    paddingBottom: parseFloat(getComputedStyle(section).paddingBottom) || 0,
                    pictures,
                    cards: cards.length,
                    contentTail: round(box.bottom - contentBottom),
                    gapToNext: index < gaps.length ? gaps[index] : null,
                };
            };

            const place = (link: Element) => {
                if (link.closest("header")) return "header";
                const section = link.closest("section");
                const heading = section?.querySelector("h2");
                return heading ? text(heading) : "(no section)";
            };

            return {
                sectionCount: sections.length,
                headerGap: header && sections[0] ? round(sections[0].getBoundingClientRect().top - header.getBoundingClientRect().bottom) : NaN,
                gaps,
                automate: report(automate),
                provide: report(provide),
                links: Array.from(container.querySelectorAll("a")).map((link) => ({
                    label: text(link),
                    href: (link.getAttribute("href") ?? "").replace(/(?<=.)\/$/, ""),
                    place: place(link),
                })),
                buttons: container.querySelectorAll("button:not(a button)").length,
            };
        },
        { automate: AUTOMATE_SECTION, provide: PROVIDE_SECTION },
    );
}

function expectSectionHasNoButton(section: SectionReport, name: string) {
    expect(section.found, `the section "${name}" is on the page`).toBe(true);
    expect(section.controls, `"${name}" has no button, link or field`).toBe(0);
    expect(section.saysBookADemo, `"${name}" does not say "Book a Demo"`).toBe(false);
}

function expectSectionEndsOnItsContent(layout: LayoutReport, section: SectionReport, name: string, kind: "picture" | "cards") {
    expect(section.found, `the section "${name}" is on the page`).toBe(true);
    if (kind === "picture") expect(section.pictures, `"${name}" ends on its picture`).toBe(1);
    else expect(section.cards, `"${name}" ends on its six cards`).toBe(6);
    expect(section.paddingBottom, `"${name}" has no padding below its content`).toBe(0);
    expect(Math.abs(section.lastChildTail), `"${name}": no space below its last block`).toBeLessThanOrEqual(0.5);
    expect(Math.abs(section.contentTail), `"${name}": its ${kind} reach the section's bottom edge`).toBeLessThanOrEqual(0.5);
    expect(Math.abs(section.emptyTail), `"${name}": no empty space at its end`).toBeLessThanOrEqual(0.5);

    // The space before the next section is the same as between the page's other sections.
    const otherGaps = layout.gaps.filter((_, index) => index !== layout.automate.index && index !== layout.provide.index);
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

for (const size of SIZES) {
    const sizeLabel = `${size.width}x${size.height}`;
    const usesMenu = size.width < DESKTOP_MENU_MIN_WIDTH;

    for (const theme of THEMES) {
        test.describe(`customer services buttons at ${sizeLabel}, ${theme}`, () => {
            test.use({ viewport: { width: size.width, height: size.height }, colorScheme: theme });

            test(`page at ${sizeLabel} ${theme}`, async ({ page }) => {
                await preparePage(page, theme);
                await openAndWaitUntilReady(page, theme);
                const failures: string[] = [];
                const layout = await measureLayout(page);
                note(`sections ${layout.sectionCount}; space between sections ${layout.gaps.join(", ")}px; after the top block ${layout.headerGap}px; empty space at the end of the two sections ${layout.automate.emptyTail}px and ${layout.provide.emptyTail}px`);

                await check(failures, "S1 neither section has a button", async () => {
                    expect(layout.sectionCount, "the page has its eleven sections").toBe(11);
                    expectSectionHasNoButton(layout.automate, AUTOMATE_SECTION);
                    expectSectionHasNoButton(layout.provide, PROVIDE_SECTION);
                });
                await check(failures, "S2 each section ends on its own content, with the usual space after it", async () => {
                    expectSectionEndsOnItsContent(layout, layout.automate, AUTOMATE_SECTION, "picture");
                    expectSectionEndsOnItsContent(layout, layout.provide, PROVIDE_SECTION, "cards");
                });
                await check(failures, "S3 the controls that stay have the same label and target", async () => {
                    expect(layout.links).toEqual(REMAINING_LINKS);
                    expect(layout.buttons, "the page has no button outside a link").toBe(0);
                    const pageLinks = page.locator("main > div a");
                    await expect(pageLinks).toHaveCount(REMAINING_LINKS.length);
                    for (let index = 0; index < REMAINING_LINKS.length; index += 1) {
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
                    note(`controls measured ${controls.count}`);
                    const onPage = controls.names.filter((name) => name.startsWith("page: "));
                    expect(onPage, "the page's four controls were measured").toEqual(REMAINING_LINKS.map((link) => `page: ${link.label}`));
                    expect(controls.names.some((name) => name.startsWith("navbar: ")), "navbar controls were measured").toBe(true);
                    expect(controls.names.filter((name) => name.startsWith("footer: ")).length, "footer controls were measured").toBeGreaterThanOrEqual(12);
                    expect(controls.problems).toEqual([]);
                });
                await check(failures, "S6 the page is not wider than the window", () => expectNoSpill(page));

                expect(failures, `${PAGE_PATH} at ${sizeLabel}, ${theme}`).toEqual([]);
            });

            if (!usesMenu) return;

            test(`menu opened at ${sizeLabel} ${theme}`, async ({ page }) => {
                await preparePage(page, theme);
                await openAndWaitUntilReady(page, theme);
                const failures: string[] = [];
                const panel = await openMenu(page);

                await check(failures, "the menu as it opens", async () => {
                    await expectMenuFits(page, "as it opens");
                    const controls = await measureControls(page, "menu");
                    note(`menu entries measured as it opens ${controls.count}`);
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
                    note(`menu entries measured with groups opened ${controls.count}`);
                    expect(controls.count, "the menu's entries were read (links, groups and the close button)").toBeGreaterThanOrEqual(18);
                    expect(controls.problems).toEqual([]);
                });
                await check(failures, "the menu keeps its \"Book a Demo\" entry", async () => {
                    const demo = panel.getByRole("link", { name: "Book a Demo", exact: true });
                    await expect(demo).toHaveCount(1);
                    await expect(demo).toHaveAttribute("href", /^\/book-a-demo\/?$/);
                });

                expect(failures, `the menu at ${sizeLabel}, ${theme}`).toEqual([]);
            });
        });
    }
}
