/**
 * S-02: a notice that carries an address ("New reply on SUP-…") opens it when
 * pressed. Before, pressing it only marked it read. A notice without an
 * address still only marks itself read.
 */
import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, beforeEach, test } from "node:test";
import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { notificationsStore } from "@/lib/notifications";

const pushed: string[] = [];
const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
loader._load = function (id, ...args) {
    if (id === "next/navigation") return { useRouter: () => ({ push: (href: string) => { pushed.push(href); } }) };
    return originalLoad.call(this, id, ...args);
};
let NotificationCenter: React.ComponentType;
try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- synchronous scoped boundary stub above
    NotificationCenter = require("./notification-center").NotificationCenter;
} finally {
    loader._load = originalLoad;
}

beforeEach(() => { pushed.length = 0; notificationsStore.setIdentity({ tenantId: "centre", userId: "someone" }); });
afterEach(() => { cleanup(); notificationsStore.setIdentity(null); });

test("pressing a 'New reply' notice opens its ticket and marks it read", () => {
    render(<NotificationCenter />);
    act(() => { notificationsStore.create({ type: "info", title: "New reply on SUP-000010", message: "The support team answered. Open the ticket to read it.", data: { kind: "support_reply", ticket_id: "t-1", href: "/support/tickets/t-1" } }); });
    const row = screen.getByText("New reply on SUP-000010").closest("button")!;
    act(() => { fireEvent.click(row); });
    assert.deepEqual(pushed, ["/support/tickets/t-1"]);
    assert.equal(screen.getByText("New reply on SUP-000010").closest("button")!.getAttribute("aria-label"), "Notification");
});

test("a notice without an address only marks itself read", () => {
    render(<NotificationCenter />);
    act(() => { notificationsStore.create({ type: "info", title: "Saved" }); });
    act(() => { fireEvent.click(screen.getByText("Saved").closest("button")!); });
    assert.deepEqual(pushed, []);
    assert.equal(screen.getByText("Saved").closest("button")!.getAttribute("aria-label"), "Notification");
});

test("an address that leaves the app is never opened", () => {
    render(<NotificationCenter />);
    act(() => { notificationsStore.create({ type: "info", title: "Elsewhere", data: { href: "https://example.com/x" } }); });
    act(() => { fireEvent.click(screen.getByText("Elsewhere").closest("button")!); });
    assert.deepEqual(pushed, []);
});
