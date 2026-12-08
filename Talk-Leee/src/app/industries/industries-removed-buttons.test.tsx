/**
 * Four Industries pages after five mid-page buttons and one section were removed:
 *   Healthcare            "Healthcare AI Capabilities"                  -> "Discuss Your Workflow"
 *   Real Estate           "Capture Buyers While They're Ready to Act"   -> "Get Started"
 *   Real Estate           "How It Works"                                -> "Get Started"
 *   Professional Services the whole "Pricing" section ("View Pricing")
 *   Education             "What We Do"                                  -> "Get Started"
 *   Education             "How It Works"                                -> "Book a Demo"
 *
 * Every other control on the four pages stays with the same label and target,
 * including the two mid-page "Book a Demo" buttons that were not on the list
 * (Healthcare "Talk to an AI Expert", Real Estate "Why Real Estate Teams Choose
 * Talk-Lee AI"), the navbar and the footer.
 *
 * The pages are rendered as a signed-out visitor. Server rendering keeps the auth
 * effects from making requests, while the real Link and Button components emit
 * the markup. Only text and arrays are compared, never DOM nodes.
 */
import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { PathnameContext } from "next/dist/shared/lib/hooks-client-context.shared-runtime";

import { ThemeProvider } from "@/components/providers/theme-provider";
import { AuthProvider } from "@/lib/auth-context";
import EducationPage from "./education/page";
import HealthcarePage from "./healthcare/page";
import ProfessionalServicesPage from "./professional-services/page";
import RealEstatePage from "./real-estate/page";

type LinkRow = { label: string; href: string; place: string };
/** A section that lost its button: found by its eyebrow or heading, it now ends on its cards. */
type TrimmedSection = { marker: string; cards: number; removedLabel: string; next: string };
type PageCase = {
    route: string;
    Page: React.ComponentType;
    sections: number;
    trimmed: TrimmedSection[];
    /** The page's own links, in document order, after the change. */
    links: LinkRow[];
};

const PAGES: PageCase[] = [
    {
        route: "/industries/healthcare/",
        Page: HealthcarePage,
        sections: 12,
        trimmed: [
            { marker: "Healthcare AI Capabilities", cards: 4, removedLabel: "Discuss Your Workflow", next: "Talk to an AI Expert" },
        ],
        links: [
            { label: "Get Started", href: "/auth/register", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "Talk to an AI Expert" },
            { label: "Create Your Account", href: "/auth/register", place: "Stop losing patients to missed calls." },
            { label: "Book a Live Demo", href: "/book-a-demo", place: "Stop losing patients to missed calls." },
        ],
    },
    {
        route: "/industries/real-estate/",
        Page: RealEstatePage,
        sections: 14,
        trimmed: [
            { marker: "Capture Buyers While They’re Ready to Act", cards: 4, removedLabel: "Get Started", next: "Let AI Manage the Routine Work" },
            { marker: "How It Works", cards: 4, removedLabel: "Get Started", next: "Everything Your Real Estate Team Needs" },
        ],
        links: [
            { label: "Get Started", href: "/auth/register", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "Why Real Estate Teams Choose Talk-Lee AI" },
            { label: "Book a Demo", href: "/book-a-demo", place: "Your Next Listing Lead Could Be Calling" },
            { label: "Get Started", href: "/auth/register", place: "Your Next Listing Lead Could Be Calling" },
        ],
    },
    {
        route: "/industries/professional-services/",
        Page: ProfessionalServicesPage,
        sections: 13,
        trimmed: [],
        links: [
            { label: "Get Started", href: "/auth/register", place: "header" },
            { label: "Book a Private Demo", href: "/book-a-demo", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "Could Your Next Client Be Calling Right Now?" },
        ],
    },
    {
        route: "/industries/education/",
        Page: EducationPage,
        sections: 11,
        trimmed: [
            { marker: "What We Do", cards: 9, removedLabel: "Get Started", next: "Clear Answers. Captured Requests. Your Team in Control." },
            { marker: "How It Works", cards: 4, removedLabel: "Book a Demo", next: "One Voice Agent for Routine Student Calls" },
        ],
        links: [
            { label: "Get Started", href: "/auth/register", place: "header" },
            { label: "Book a Demo", href: "/book-a-demo", place: "header" },
            { label: "Get Started", href: "/auth/register", place: "Stop Losing Students to Missed Calls" },
            { label: "Book a Live Demo", href: "/book-a-demo", place: "Stop Losing Students to Missed Calls" },
        ],
    },
];

/** Shared controls that every one of the four pages keeps. */
const NAVBAR_LINKS: Array<[string, string]> = [
    ["Home", "/"],
    ["Pricing", "/pricing"],
    ["Documentation", "/docs"],
    ["Contact Us", "/contact"],
    ["Book a Demo", "/book-a-demo"],
];
const FOOTER_LINKS: Array<[string, string]> = [
    ["Home", "/"],
    ["Products", "/products"],
    ["Use Cases", "/use-cases"],
    ["Industries", "/industries"],
    ["Pricing", "/pricing"],
    ["Contact Us", "/contact"],
    ["Documentation", "/docs"],
    ["Book a Demo", "/book-a-demo"],
    ["Terms of Service", "/terms"],
    ["Privacy Policy", "/privacy"],
    ["Accessibility", "/accessibility"],
    ["Get Started", "/auth/register"],
];

const plain = (element: Element | null | undefined) => (element?.textContent ?? "").replace(/\s+/g, " ").trim();
const target = (link: Element) => (link.getAttribute("href") ?? "").replace(/(?<=.)\/$/, "");

type Rendered = { root: HTMLElement; own: HTMLElement; sections: HTMLElement[] };
const rendered = new Map<string, Rendered>();

function renderPage({ route, Page }: PageCase): Rendered {
    const cached = rendered.get(route);
    if (cached) return cached;
    const router = {
        bfcacheId: "public-page",
        push() {}, replace() {}, refresh() {}, back() {}, forward() {}, prefetch() {},
    } satisfies NonNullable<React.ContextType<typeof AppRouterContext>>;
    const html = renderToStaticMarkup(
        <AppRouterContext.Provider value={router}>
            <PathnameContext.Provider value={route}>
                <AuthProvider>
                    <ThemeProvider>
                        <Page />
                    </ThemeProvider>
                </AuthProvider>
            </PathnameContext.Provider>
        </AppRouterContext.Provider>,
    );
    const root = document.createElement("div");
    root.innerHTML = html;
    // The page's own content: the block that holds the top block and the sections,
    // between the navbar and the footer.
    const own = Array.from(root.querySelectorAll<HTMLElement>("main > div")).find((block) => block.querySelector(":scope > header"));
    assert.ok(own, `${route}: the page has its own content block`);
    const result = { root, own, sections: Array.from(own.querySelectorAll<HTMLElement>(":scope > section")) };
    rendered.set(route, result);
    return result;
}

function findSection(sections: HTMLElement[], marker: string) {
    return sections.findIndex((section) => Array.from(section.querySelectorAll("h2, p")).some((element) => plain(element) === marker));
}

function placeOf(link: Element) {
    if (link.closest("header")) return "header";
    const heading = link.closest("section")?.querySelector("h2, h3");
    return heading ? plain(heading) : "(no section)";
}

for (const page of PAGES) {
    for (const trimmed of page.trimmed) {
        test(`${page.route}: "${trimmed.marker}" has no "${trimmed.removedLabel}" button and ends on its ${trimmed.cards} cards`, () => {
            const { sections } = renderPage(page);
            const index = findSection(sections, trimmed.marker);
            assert.notEqual(index, -1, "the section is still on the page");
            const section = sections[index];
            assert.equal(section.querySelectorAll("a, button, [role='button'], input, select, textarea").length, 0, "no link, button or field");
            assert.equal(plain(section).includes(trimmed.removedLabel), false, `the text "${trimmed.removedLabel}" is gone`);
            // The section ends on its own content: the card grid is its last block.
            const last = section.lastElementChild;
            assert.ok(last, "the section has content");
            const children = Array.from(last.children);
            assert.equal(children.length, trimmed.cards, "the last block holds the cards and nothing else");
            assert.equal(children.every((child) => child.querySelector("h3") !== null), true, "every child of the last block is a card");
            // The section that followed the button's section still follows it.
            assert.equal(plain(sections[index + 1]?.querySelector("h2, h3")), trimmed.next);
        });
    }

    test(`${page.route}: the controls that stay have the same label and target`, () => {
        const { own, sections } = renderPage(page);
        assert.equal(sections.length, page.sections, "number of sections");
        const links = Array.from(own.querySelectorAll("a")).map((link) => ({ label: plain(link), href: target(link), place: placeOf(link) }));
        assert.deepEqual(links, page.links);
        assert.equal(own.querySelectorAll("button").length, 0, "the page's own content has no button outside a link");
    });

    test(`${page.route}: the navbar and the footer keep their links`, () => {
        const { root } = renderPage(page);
        const pairs = (selector: string) => Array.from(root.querySelectorAll(selector)).map((link) => `${plain(link)} -> ${target(link)}`);
        const navbar = pairs("nav[aria-label='Primary'] a");
        for (const [label, href] of NAVBAR_LINKS) assert.equal(navbar.includes(`${label} -> ${href}`), true, `navbar: ${label} -> ${href}`);
        const footer = pairs("footer a");
        for (const [label, href] of FOOTER_LINKS) assert.equal(footer.includes(`${label} -> ${href}`), true, `footer: ${label} -> ${href}`);
    });
}

test("healthcare: \"Discuss Your Workflow\" is nowhere on the page", () => {
    const { root } = renderPage(PAGES[0]);
    assert.equal(plain(root).includes("Discuss Your Workflow"), false);
});

test("healthcare and real estate: the two mid-page \"Book a Demo\" buttons that were not on the list stay", () => {
    for (const [page, heading] of [[PAGES[0], "Talk to an AI Expert"], [PAGES[1], "Why Real Estate Teams Choose Talk-Lee AI"]] as const) {
        const { sections } = renderPage(page);
        const section = sections.find((candidate) => plain(candidate.querySelector("h2, h3")) === heading);
        assert.ok(section, `${page.route}: "${heading}" is on the page`);
        assert.deepEqual(Array.from(section.querySelectorAll("a")).map((link) => [plain(link), target(link)]), [["Book a Demo", "/book-a-demo"]]);
    }
});

test("professional services: the whole \"Pricing\" section is gone", () => {
    const { own, sections } = renderPage(PAGES[2]);
    const headings = sections.map((section) => plain(section.querySelector("h2")));
    assert.equal(headings.includes("Pricing"), false, "no section is headed \"Pricing\"");
    assert.equal(plain(own).includes("Prices are fixed and public"), false, "its sentence is gone");
    assert.equal(plain(own).includes("View Pricing"), false, "its button label is gone");
    assert.deepEqual(Array.from(own.querySelectorAll("a")).filter((link) => target(link) === "/pricing").map(plain), [], "the page's own content has no link to /pricing");
    // The two sections that were around it are now neighbours.
    const capabilities = headings.indexOf("AI Capabilities for Professional Services");
    assert.notEqual(capabilities, -1);
    assert.equal(headings[capabilities + 1], "Frequently Asked Questions");
    // "AI Capabilities for Professional Services" ends on its seven cards.
    const last = sections[capabilities].lastElementChild;
    assert.ok(last);
    assert.equal(Array.from(last.children).filter((child) => child.querySelector("h3")).length, 7);
    assert.equal(last.children.length, 7);
});

test("education: the closing box keeps its video icon on \"Book a Live Demo\"", () => {
    const { own } = renderPage(PAGES[3]);
    const withIcon = Array.from(own.querySelectorAll("a")).filter((link) => link.querySelector("svg")).map((link) => [plain(link), target(link)]);
    assert.deepEqual(withIcon, [["Book a Live Demo", "/book-a-demo"]]);
});
