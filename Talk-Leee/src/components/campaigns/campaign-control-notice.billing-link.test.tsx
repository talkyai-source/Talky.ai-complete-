import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { CampaignControlNoticeBox } from "@/components/campaigns/campaign-control-notice";

// The notice of a refused start on the Campaigns list (and of a start on the
// campaign page): a "View billing" link goes under the lines only when the
// refusal was for the AppSumo license.
afterEach(cleanup);
const LINE = "Spring push: not started — Calling is paused. A workspace admin can review the license and prepaid minutes in Billing.";

test("a license refusal: the sentence, then a View billing link to Billing", () => {
    render(<CampaignControlNoticeBox notice={{ kind: "error", lines: [LINE], billingLink: true }} />);
    const box = screen.getByRole("alert");
    const link = screen.getByRole("link", { name: "View billing" });
    // The page address is /billing/; the test DOM has no trailing-slash setting, so the slash is not compared.
    assert.equal(link.getAttribute("href")?.replace(/\/$/, ""), "/billing");
    assert.equal(box.contains(link), true);
    const paragraphs = Array.from(box.querySelectorAll("p")).map((p) => p.textContent);
    assert.deepEqual(paragraphs, [LINE, "View billing"], "the link is under the sentence");
});

test("any other notice has no link", () => {
    render(<CampaignControlNoticeBox notice={{ kind: "error", lines: ["Spring push: not started — This account is on hold, so campaigns cannot start. Contact support."] }} />);
    assert.equal(screen.queryByRole("link"), null);
    assert.equal(screen.getByRole("alert").querySelectorAll("p").length, 1);
});
