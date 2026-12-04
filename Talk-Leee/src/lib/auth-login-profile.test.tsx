import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import { useLayoutEffect } from "react";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { AuthProvider, useAuth } from "@/lib/auth-context";
import { api, sharedHttpClient } from "@/lib/api";
import { clearFreshLoginGrace } from "@/lib/http-client";
import { PRIVACY_POLICY_VERSION } from "@/lib/privacy-policy-dates";

// QA F1-32 (QA-UI-119): right after signing in, times were shown in the
// browser's zone: the login answer carries no account time zone, and the
// profile (/auth/me) was only read again on the next reload. A sign-in now
// reads the profile once, fenced to that sign-in.
const originalGetMe = api.getMe;
const originalLogout = api.logout;
type Me = Awaited<ReturnType<typeof api.getMe>>;
const profile = (id: string, tenant: string, zone: string): Me => ({
    id, tenant_id: tenant, email: `${id}@example.test`, role: "tenant_admin", minutes_remaining: 10, minutes_state: "known",
    account_timezone: zone,
} as Me);
let auth: ReturnType<typeof useAuth>;
function Probe() {
    const current = useAuth();
    useLayoutEffect(() => { auth = current; });
    return null;
}
function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((yes) => { resolve = yes; });
    return { promise, resolve };
}
afterEach(() => {
    cleanup();
    api.getMe = originalGetMe;
    api.logout = originalLogout;
    window.localStorage.clear();
    clearFreshLoginGrace();
});

/** A signed-out provider (its bootstrap read finds no session). */
async function signedOut(reads: Array<ReturnType<typeof deferred<Me>>>) {
    let call = 0;
    api.getMe = () => {
        call += 1;
        if (call === 1) return Promise.reject(new Error("no session"));
        return reads[call - 2].promise;
    };
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => assert.equal(auth.status, "anonymous"));
}
function signIn(id: string, tenant: string) {
    act(() => { auth.applyLoginResult({ user_id: id, tenant_id: tenant, email: `${id}@example.test`, role: "tenant_admin" }); });
}

test("a completed older /auth/me response allows the local privacy notice, but a malformed version list is refused", async (t) => {
    const older = profile("user-a", "tenant-a", "Europe/London");
    let body: unknown = older;
    t.mock.method(sharedHttpClient(), "request", async () => body);
    assert.deepEqual((await api.getMe()).privacy_notice_dismissed_versions, []);
    assert.equal((await api.getMe()).privacy_notice_dismissals_available, undefined);
    body = { ...older, privacy_notice_dismissed_versions: [], privacy_notice_dismissals_available: false };
    assert.equal((await api.getMe()).privacy_notice_dismissals_available, false);
    body = { ...older, privacy_notice_dismissals_available: "false" };
    await assert.rejects(api.getMe());
    body = { ...older, privacy_notice_dismissed_versions: [17] };
    await assert.rejects(api.getMe());
});

test("the notice's versions follow the current sign-in and refresh, including a late response for the previous person", async () => {
    const first = deferred<Me>();
    const second = deferred<Me>();
    const refresh = deferred<Me>();
    await signedOut([first, second, refresh]);
    signIn("user-a", "tenant-a");
    signIn("user-b", "tenant-b");
    await act(async () => {
        first.resolve({ ...profile("user-a", "tenant-a", "UTC"), privacy_notice_dismissed_versions: [PRIVACY_POLICY_VERSION] });
        await first.promise;
    });
    assert.equal(auth.user?.id, "user-b");
    assert.equal(auth.user?.privacy_notice_dismissed_versions, undefined);
    await act(async () => {
        second.resolve({ ...profile("user-b", "tenant-b", "UTC"), privacy_notice_dismissed_versions: [] });
        await second.promise;
    });
    assert.deepEqual(auth.user?.privacy_notice_dismissed_versions, []);
    await act(async () => {
        const pending = auth.refreshUser({ silent: true });
        refresh.resolve({ ...profile("user-b", "tenant-b", "UTC"), privacy_notice_dismissed_versions: [PRIVACY_POLICY_VERSION] });
        await pending;
    });
    assert.deepEqual(auth.user?.privacy_notice_dismissed_versions, [PRIVACY_POLICY_VERSION]);
});

test("a sign-in reads the profile once, so the account time zone is known without a reload", async () => {
    const read = deferred<Me>();
    await signedOut([read]);
    signIn("user-a", "tenant-a");
    assert.equal(auth.user?.id, "user-a");
    assert.equal(auth.user?.account_timezone, undefined, "the login answer has no zone");
    await act(async () => { read.resolve(profile("user-a", "tenant-a", "Asia/Karachi")); await read.promise; });
    assert.equal(auth.user?.account_timezone, "Asia/Karachi");
});

test("a profile read that answers after a sign-out is discarded", async () => {
    const read = deferred<Me>();
    await signedOut([read]);
    api.logout = async () => undefined;
    signIn("user-a", "tenant-a");
    await act(async () => { await auth.logout(); });
    assert.equal(auth.user, null);
    await act(async () => { read.resolve(profile("user-a", "tenant-a", "Asia/Karachi")); await read.promise; });
    assert.equal(auth.user, null, "the signed-out tab did not come back");
});

test("a profile read for a superseded sign-in is discarded", async () => {
    const first = deferred<Me>();
    const second = deferred<Me>();
    await signedOut([first, second]);
    signIn("user-a", "tenant-a");
    signIn("user-b", "tenant-b");
    await act(async () => { first.resolve(profile("user-a", "tenant-a", "Asia/Karachi")); await first.promise; });
    assert.equal(auth.user?.id, "user-b", "the earlier sign-in's profile did not replace the later one");
    await act(async () => { second.resolve(profile("user-b", "tenant-b", "Europe/London")); await second.promise; });
    assert.equal(auth.user?.account_timezone, "Europe/London");
});

test("a profile for a different account than the sign-in is not applied", async () => {
    const read = deferred<Me>();
    await signedOut([read]);
    signIn("user-b", "tenant-b");
    await act(async () => { read.resolve(profile("user-a", "tenant-a", "Asia/Karachi")); await read.promise; });
    assert.equal(auth.user?.id, "user-b", "the tab was not switched to another account");
    assert.equal(auth.user?.account_timezone, undefined);
});
