/**
 * A confirmation belongs to one question. While its request runs the dialog
 * stays (Cancel is off, so Escape and the backdrop are too), and an answer that
 * arrives after the dialog was closed never touches the next question.
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import React, { useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { ConfirmDialog } from "@/components/ui/confirm-dialog";

afterEach(() => cleanup());

type Answer = { resolve: () => void; reject: (error: Error) => void };

/** Two rows, one shared dialog. `closeFirst`: the page closes the dialog itself before the answer. */
function Rows({ answers, closeFirst }: { answers: Record<string, Answer>; closeFirst: boolean }) {
    const [target, setTarget] = useState<string | null>(null);
    return (
        <>
            {["A", "B"].map((name) => <button key={name} type="button" onClick={() => setTarget(name)}>{`Remove ${name}`}</button>)}
            <ConfirmDialog
                open={target !== null}
                onOpenChange={(open) => { if (!open) setTarget(null); }}
                intent="delete"
                title={`Remove ${target ?? ""}?`}
                warningText="This removes the row."
                confirmLabel="Remove"
                pendingLabel="Removing…"
                onConfirm={() => {
                    const name = target!;
                    if (closeFirst) setTarget(null);
                    return new Promise<void>((resolve, reject) => { answers[name] = { resolve, reject }; });
                }}
            />
        </>
    );
}

const dialogTitle = () => screen.queryByRole("dialog")?.getAttribute("aria-label") ?? null;
const confirm = () => fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Remove" }));

test("while the request runs, Escape and the backdrop leave the dialog open, like Cancel", async () => {
    const answers: Record<string, Answer> = {};
    render(<Rows answers={answers} closeFirst={false} />);
    fireEvent.click(screen.getByRole("button", { name: "Remove A" }));
    confirm();
    await waitFor(() => assert.equal(screen.queryByRole("button", { name: "Removing…" }) !== null, true));
    fireEvent.keyDown(window, { key: "Escape" });
    fireEvent.click(document.querySelector(".backdrop-blur-\\[2px\\]")!);
    assert.equal(dialogTitle(), "Remove A?");
    await act(async () => { answers.A!.reject(new Error("A is protected")); });
    assert.equal(screen.queryByText("A is protected") !== null, true, "the refusal is shown where it was asked");
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => assert.equal(dialogTitle(), null));
});

for (const outcome of ["success", "failure"] as const) {
    test(`a late ${outcome} of a closed confirmation leaves the next confirmation alone`, async () => {
        const answers: Record<string, Answer> = {};
        render(<Rows answers={answers} closeFirst />);
        fireEvent.click(screen.getByRole("button", { name: "Remove A" }));
        confirm();
        await waitFor(() => assert.equal(dialogTitle(), null));
        fireEvent.click(screen.getByRole("button", { name: "Remove B" }));
        assert.equal(dialogTitle(), "Remove B?");
        await act(async () => {
            if (outcome === "success") answers.A!.resolve();
            else answers.A!.reject(new Error("A is protected"));
        });
        assert.equal(dialogTitle(), "Remove B?", "B is still being asked");
        assert.equal(screen.queryByText("A is protected") === null, true, "A's refusal is not shown for B");
        assert.equal((screen.getByRole("button", { name: "Remove" }) as HTMLButtonElement).disabled, false);
    });
}
