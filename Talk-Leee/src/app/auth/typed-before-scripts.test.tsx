import React from "react";
import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import { renderToString } from "react-dom/server";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { PathnameContext, SearchParamsContext } from "next/dist/shared/lib/hooks-client-context.shared-runtime";
import { AuthProvider } from "@/lib/auth-context";
import { api } from "@/lib/api";
import { ApiClientError } from "@/lib/http-client";
import LoginClientPage from "./login/login-client";
import RegisterClientPage from "./register/register-client";

// AppSumo Day 2, task 5: the server sends the form as HTML, so a visitor can
// type before the page's scripts start. That text must stay in the field and
// be the text the form sends. Each test builds the server's HTML, types into
// it, and only then starts the page (hydration), as a slow connection does.

const original = { getMe: api.getMe, start: api.signupStart, fetch: globalThis.fetch };
let container: HTMLElement | undefined;
afterEach(() => {
    cleanup();
    container?.remove();
    container = undefined;
    api.getMe = original.getMe; api.signupStart = original.start;
    globalThis.fetch = original.fetch;
    localStorage.clear(); sessionStorage.clear();
});

const router = { push() {}, replace() {}, refresh() {}, back() {}, forward() {}, async prefetch() {} } as unknown as React.ContextType<typeof AppRouterContext>;

function tree(page: React.ReactNode, pathname: string, query: Record<string, string>) {
    return <AppRouterContext.Provider value={router}><PathnameContext.Provider value={pathname}>
        <SearchParamsContext.Provider value={new URLSearchParams(query)}><AuthProvider>{page}</AuthProvider></SearchParamsContext.Provider>
    </PathnameContext.Provider></AppRouterContext.Provider>;
}

/** The server's HTML in the document, before any script has run. */
function serverHtml(page: React.ReactNode, pathname: string, query: Record<string, string> = {}) {
    globalThis.fetch = async () => { throw new Error("Network disabled for this test."); };
    api.getMe = async () => { throw new ApiClientError({ status: 401, code: "unauthorized", message: "Sign in", url: "/auth/me", method: "GET" }); };
    container = document.createElement("div");
    document.body.appendChild(container);
    container.innerHTML = renderToString(tree(page, pathname, query));
    return {
        field: (id: string) => container!.querySelector<HTMLInputElement>(`#${id}`)!,
        /** The page's scripts start, then the sign-in check answers and the page updates. */
        start: async () => {
            render(tree(page, pathname, query), { container: container!, hydrate: true });
            await act(async () => { await new Promise((resolve) => setTimeout(resolve, 30)); });
        },
    };
}

test("sign-in: an email typed before the scripts start stays and is the one used", async () => {
    const page = serverHtml(<LoginClientPage />, "/auth/login");
    assert.equal(page.field("email").value, "", "the server sends an empty field");
    page.field("email").value = "early@example.com";
    await page.start();
    assert.equal((screen.getByLabelText("Email") as HTMLInputElement).value, "early@example.com");
    fireEvent.click(screen.getByRole("button", { name: "Continue with password" }));
    await waitFor(() => assert.equal(screen.queryByText("Signing in as early@example.com") !== null, true));
});

test("sign-in: an email passed in the address still fills the field", async () => {
    const page = serverHtml(<LoginClientPage />, "/auth/login", { email: "address@example.com" });
    assert.equal(page.field("email").value, "address@example.com", "the server fills it");
    await page.start();
    assert.equal((screen.getByLabelText("Email") as HTMLInputElement).value, "address@example.com");
    fireEvent.click(screen.getByRole("button", { name: "Continue with password" }));
    await waitFor(() => assert.equal(screen.queryByText("Signing in as address@example.com") !== null, true));
});

test("sign-in: an email from the address that the visitor typed over keeps what was typed", async () => {
    const page = serverHtml(<LoginClientPage />, "/auth/login", { email: "address@example.com" });
    page.field("email").value = "early@example.com";
    await page.start();
    assert.equal((screen.getByLabelText("Email") as HTMLInputElement).value, "early@example.com");
});

test("sign-in: an untouched field stays empty and the visitor can type as before", async () => {
    const page = serverHtml(<LoginClientPage />, "/auth/login");
    await page.start();
    const field = screen.getByLabelText("Email") as HTMLInputElement;
    assert.equal(field.value, "");
    fireEvent.change(field, { target: { value: "later@example.com" } });
    assert.equal(field.value, "later@example.com");
    fireEvent.change(field, { target: { value: "" } });
    assert.equal(field.value, "", "clearing the field is not undone");
});

for (const [name, query] of [["plain", {}], ["from /appsumo", { next: "/appsumo/" }]] as Array<[string, Record<string, string>]>) {
    test(`sign-up (${name}): name, business name and email typed before the scripts start stay and are sent`, async () => {
        const sent: string[][] = [];
        api.signupStart = (async (...args: string[]) => {
            sent.push(args.slice(0, 3));
            return { message: "Verification code sent! Check your email.", expires_in_minutes: 10, email: args[2]! };
        }) as unknown as typeof api.signupStart;
        const page = serverHtml(<RegisterClientPage />, "/auth/register", query);
        for (const id of ["name", "businessName", "email"]) assert.equal(page.field(id).value, "");
        page.field("name").value = "Early Name";
        page.field("businessName").value = "Early Business";
        page.field("email").value = "early@example.com";
        await page.start();
        assert.equal((screen.getByLabelText("Your Name") as HTMLInputElement).value, "Early Name");
        assert.equal((screen.getByLabelText("Business Name") as HTMLInputElement).value, "Early Business");
        assert.equal((screen.getByLabelText("Work Email") as HTMLInputElement).value, "early@example.com");
        fireEvent.click(screen.getByRole("button", { name: "Get started" }));
        await screen.findByRole("heading", { name: "Verify your email" });
        assert.deepEqual(sent, [["Early Name", "Early Business", "early@example.com"]]);
    });
}

test("sign-up: one field typed early keeps it, and the others take what is typed later", async () => {
    const sent: string[][] = [];
    api.signupStart = (async (...args: string[]) => {
        sent.push(args.slice(0, 3));
        return { message: "Verification code sent! Check your email.", expires_in_minutes: 10, email: args[2]! };
    }) as unknown as typeof api.signupStart;
    const page = serverHtml(<RegisterClientPage />, "/auth/register");
    page.field("businessName").value = "Early Business";
    await page.start();
    assert.equal((screen.getByLabelText("Your Name") as HTMLInputElement).value, "");
    assert.equal((screen.getByLabelText("Business Name") as HTMLInputElement).value, "Early Business");
    fireEvent.change(screen.getByLabelText("Your Name"), { target: { value: "Later Name" } });
    fireEvent.change(screen.getByLabelText("Work Email"), { target: { value: "later@example.com" } });
    assert.equal((screen.getByLabelText("Business Name") as HTMLInputElement).value, "Early Business");
    fireEvent.click(screen.getByRole("button", { name: "Get started" }));
    await screen.findByRole("heading", { name: "Verify your email" });
    assert.deepEqual(sent, [["Later Name", "Early Business", "later@example.com"]]);
});

test("sign-up: untouched fields stay empty", async () => {
    const page = serverHtml(<RegisterClientPage />, "/auth/register");
    await page.start();
    for (const label of ["Your Name", "Business Name", "Work Email"]) assert.equal((screen.getByLabelText(label) as HTMLInputElement).value, "");
});
