import React from "react";
import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { PathnameContext, SearchParamsContext } from "next/dist/shared/lib/hooks-client-context.shared-runtime";
import { AuthProvider } from "@/lib/auth-context";
import { api } from "@/lib/api";
import { ApiClientError } from "@/lib/http-client";
import RegisterClientPage from "./register-client";

// AppSumo Day 2, task 3: a visitor who came from /appsumo (a safe `next` of
// /appsumo/) is not told to choose a paid plan, at any sign-up step. Every
// other visitor sees the page as it was.

const PLAN_LINE = "Choose a paid plan or buy prepaid AI minutes in Billing.";
const OTHER_LINES = [
    "Check your phone line and caller ID in Settings.",
    "Draft an outbound campaign and add contacts you have permission to call.",
    "After a call, review its outcome and available recordings in Call History.",
];

const original = { getMe: api.getMe, start: api.signupStart, verify: api.signupVerifyCode, fetch: globalThis.fetch };
afterEach(() => {
    cleanup();
    api.getMe = original.getMe; api.signupStart = original.start; api.signupVerifyCode = original.verify;
    globalThis.fetch = original.fetch;
    localStorage.clear(); sessionStorage.clear();
});

function open(next: string | undefined) {
    globalThis.fetch = async () => { throw new Error("Network disabled for this test."); };
    api.getMe = async () => { throw new ApiClientError({ status: 401, code: "unauthorized", message: "Sign in", url: "/auth/me", method: "GET" }); };
    api.signupStart = (async (_name: string, _business: string, email: string) =>
        ({ message: "Verification code sent! Check your email.", expires_in_minutes: 10, email })) as typeof api.signupStart;
    api.signupVerifyCode = (async () => ({ message: "Code accepted." })) as unknown as typeof api.signupVerifyCode;
    const router = { push() {}, replace() {}, refresh() {}, back() {}, forward() {}, async prefetch() {} } as unknown as React.ContextType<typeof AppRouterContext>;
    const query = new URLSearchParams(next === undefined ? {} : { next });
    render(<AppRouterContext.Provider value={router}><PathnameContext.Provider value="/auth/register">
        <SearchParamsContext.Provider value={query}><AuthProvider><RegisterClientPage /></AuthProvider></SearchParamsContext.Provider>
    </PathnameContext.Provider></AppRouterContext.Provider>);
}

function listed(): string[] {
    return Array.from(screen.getByRole("list", { name: "Getting started in your dashboard" }).querySelectorAll("li")).map((item) => item.textContent ?? "");
}

/** The list at each of the three sign-up steps. */
async function listAtEveryStep(next: string | undefined): Promise<string[][]> {
    open(next);
    const seen = [listed()];
    fireEvent.change(screen.getByLabelText("Your Name"), { target: { value: "Example Owner" } });
    fireEvent.change(screen.getByLabelText("Business Name"), { target: { value: "Example" } });
    fireEvent.change(screen.getByLabelText("Work Email"), { target: { value: "owner@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Get started" }));
    await screen.findByRole("heading", { name: "Verify your email" });
    seen.push(listed());
    fireEvent.change(screen.getByLabelText("Verification code"), { target: { value: "123456" } });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("heading", { name: "Set your password" });
    seen.push(listed());
    // Back to the code step and to the first step: the address has not changed.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    await screen.findByRole("heading", { name: "Verify your email" });
    seen.push(listed());
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    await screen.findByRole("heading", { name: "Create your account" });
    seen.push(listed());
    return seen;
}

test("a visitor from /appsumo does not see the paid plan line at any sign-up step", async () => {
    const seen = await listAtEveryStep("/appsumo/");
    assert.equal(seen.length, 5);
    for (const list of seen) assert.deepEqual(list, OTHER_LINES);
    assert.equal((document.body.textContent ?? "").includes(PLAN_LINE), false);
});

test("the encoded address the AppSumo page links to is the same visitor", () => {
    // /auth/register/?next=%2Fappsumo%2F arrives decoded from the address.
    open(decodeURIComponent("%2Fappsumo%2F"));
    assert.deepEqual(listed(), OTHER_LINES);
});

test("a visitor without a next address sees the list as it was, at every step", async () => {
    const seen = await listAtEveryStep(undefined);
    for (const list of seen) assert.deepEqual(list, [PLAN_LINE, ...OTHER_LINES]);
});

for (const next of ["/billing/plans/?interval=year", "/dashboard", "/appsumo", "/appsumo/?result=confirm", "/appsumo/extra/", "https://evil.example/appsumo/", "//evil.example/appsumo/", "/\\appsumo/", "/auth/login?next=/appsumo/", " /appsumo/"]) {
    test(`with ${JSON.stringify(next)} as next the list is as it was`, () => {
        open(next);
        assert.deepEqual(listed(), [PLAN_LINE, ...OTHER_LINES]);
    });
}

test("the rest of the page is the same for both visitors", () => {
    open(undefined);
    const plain = document.body.innerHTML;
    cleanup();
    open("/appsumo/");
    const fromDeal = document.body.innerHTML;
    // Only the plan line and the sign-in link's address differ.
    const normal = (html: string) => html.replace(`<li>${PLAN_LINE}</li>`, "").replace(/href="\/auth\/login[^"]*"/, 'href="SIGN-IN"').replace(/(id|for|aria-[a-z]+)="(_r_|:r)[^"]*"/g, "");
    assert.equal(normal(fromDeal), normal(plain));
    assert.equal(screen.getByRole("link", { name: "Sign in" }).getAttribute("href"), "/auth/login?next=%2Fappsumo%2F");
});
