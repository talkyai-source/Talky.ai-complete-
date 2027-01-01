/**
 * P-15: the notification centre is a modal window. Opening it moves keyboard
 * focus into it, Tab stays inside, and closing it with Escape returns focus to
 * the bell. Before, focus stayed on the bell and Tab walked out of the window.
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";

import { NotificationBell } from "@/components/notifications/notification-bell";

afterEach(() => { cleanup(); });

const bell = () => screen.getByRole("button", { name: "Open notification center" });
const centre = () => screen.queryByRole("dialog", { name: "Notifications" });
const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });

async function openCentre() {
    render(<NotificationBell />);
    bell().focus();
    await act(async () => { fireEvent.click(bell()); });
    await settle();
    return centre()!;
}

test("opening the notification centre moves focus into it", async () => {
    const dialog = await openCentre();
    assert.equal(dialog !== null, true);
    assert.equal(dialog.contains(document.activeElement), true);
});

test("Tab and Shift+Tab stay inside the notification centre", async () => {
    const dialog = await openCentre();
    const controls = Array.from(dialog.querySelectorAll<HTMLElement>("button:not([disabled]), a[href]"));
    assert.equal(controls.length > 0, true);
    const last = controls[controls.length - 1];
    last.focus();
    // Prevented means the window handled it; not prevented means the browser moves focus out.
    assert.equal(!fireEvent.keyDown(last, { key: "Tab" }), true);
    assert.equal(dialog.contains(document.activeElement), true);
    assert.equal(!fireEvent.keyDown(document.activeElement as HTMLElement, { key: "Tab", shiftKey: true }), true);
    assert.equal(dialog.contains(document.activeElement), true);
});

test("Escape closes the notification centre and returns focus to the bell", async () => {
    await openCentre();
    await act(async () => { fireEvent.keyDown(window, { key: "Escape" }); });
    await settle();
    assert.equal(document.activeElement === bell(), true);
});
