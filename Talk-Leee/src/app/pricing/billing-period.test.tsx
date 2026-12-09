import { test, afterEach } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BillingPeriod } from "./billing-period";
import { Switch } from "@/components/ui/switch";
import { ensureDom } from "@/test-utils/dom";

ensureDom();
afterEach(() => cleanup());

// The pricing cards and plan links share this switch, with annual selected first.
test("BillingPeriod starts on annual and exposes the period as a data attribute", () => {
  render(
    <BillingPeriod>
      <p>child</p>
    </BillingPeriod>,
  );
  const sw = screen.getByRole("switch", { name: "Annual" });
  assert.equal(sw.getAttribute("aria-checked"), "true");
  const wrapper = screen.getByText("child").closest("[data-billing]");
  assert.ok(wrapper);
  assert.equal(wrapper.getAttribute("data-billing"), "annual");
});

test("BillingPeriod switches to monthly and back without removing children", () => {
  render(
    <BillingPeriod>
      <p>child</p>
    </BillingPeriod>,
  );
  const sw = screen.getByRole("switch", { name: "Annual" });
  const wrapper = screen.getByText("child").closest("[data-billing]")!;

  fireEvent.click(sw);
  assert.equal(sw.getAttribute("aria-checked"), "false");
  assert.equal(wrapper.getAttribute("data-billing"), "monthly");
  assert.ok(screen.getByText("child"));

  fireEvent.click(sw);
  assert.equal(sw.getAttribute("aria-checked"), "true");
  assert.equal(wrapper.getAttribute("data-billing"), "annual");
});

// --- The pricing page's own look for the shared switch: Annual on the left, Monthly on the right. ---

const MIRROR = "-scale-x-100";
const TEAL = ["border-[#0D9488]", "bg-[#0D9488]", "hover:bg-[#0D9488]"];
const GREY = ["bg-muted/60", "border-input", "hover:bg-muted"];

function renderSwitch() {
  render(
    <BillingPeriod>
      <p>child</p>
    </BillingPeriod>,
  );
  const sw = screen.getByRole("switch", { name: "Annual" });
  const classes = () => sw.className.split(/\s+/);
  return { sw, classes };
}

test("the label Annual comes before the switch and the label Monthly after it, both hidden from screen readers", () => {
  const { sw } = renderSwitch();
  const row = sw.parentElement!;
  const order = Array.from(row.children).map((node) => (node === sw ? "[switch]" : (node.textContent ?? "").trim()));
  assert.deepEqual(order, ["Annual", "[switch]", "Monthly"]);
  const annual = screen.getByText("Annual");
  const monthly = screen.getByText("Monthly");
  assert.ok(Boolean(annual.compareDocumentPosition(sw) & Node.DOCUMENT_POSITION_FOLLOWING), "Annual is before the switch");
  assert.ok(Boolean(sw.compareDocumentPosition(monthly) & Node.DOCUMENT_POSITION_FOLLOWING), "Monthly is after the switch");
  assert.equal(annual.getAttribute("aria-hidden"), "true");
  assert.equal(monthly.getAttribute("aria-hidden"), "true");
});

test("Annual chosen: mirrored, today's dark fill and edge, no teal", () => {
  const { sw, classes } = renderSwitch();
  assert.equal(sw.getAttribute("aria-checked"), "true");
  assert.ok(classes().includes(MIRROR), "mirrored");
  assert.ok(classes().includes("bg-foreground"));
  assert.ok(classes().includes("border-foreground"));
  assert.doesNotMatch(sw.className, /0D9488/i);
});

test("Monthly chosen: mirrored, #0D9488 fill, edge and hover, and no grey fill, edge or hover left", () => {
  const { sw, classes } = renderSwitch();
  fireEvent.click(sw);
  assert.equal(sw.getAttribute("aria-checked"), "false");
  assert.ok(classes().includes(MIRROR), "mirrored");
  for (const name of TEAL) assert.ok(classes().includes(name), `has ${name}`);
  for (const name of [...GREY, "bg-foreground", "border-foreground"]) assert.ok(!classes().includes(name), `has no ${name}`);
  // The 1px edge and the focus ring are the shared switch's own.
  assert.ok(classes().includes("border"));
  assert.ok(classes().includes("focus-visible:ring-2"));

  fireEvent.click(sw);
  assert.ok(classes().includes(MIRROR), "still mirrored back on Annual");
  assert.doesNotMatch(sw.className, /0D9488/i);
});

test("Space and Enter flip the switch", async () => {
  const user = userEvent.setup({ document });
  const { sw } = renderSwitch();
  const wrapper = sw.closest("[data-billing]")!;
  await user.tab();
  assert.ok(document.activeElement === sw, "Tab reaches the switch");
  await user.keyboard(" ");
  assert.equal(sw.getAttribute("aria-checked"), "false");
  assert.equal(wrapper.getAttribute("data-billing"), "monthly");
  await user.keyboard("{Enter}");
  assert.equal(sw.getAttribute("aria-checked"), "true");
  assert.equal(wrapper.getAttribute("data-billing"), "annual");
  await user.keyboard("{Enter}");
  assert.equal(sw.getAttribute("aria-checked"), "false");
  await user.keyboard(" ");
  assert.equal(sw.getAttribute("aria-checked"), "true");
});

test("the shared switch on its own is not mirrored and not teal, on or off", () => {
  for (const checked of [true, false]) {
    render(<Switch checked={checked} onCheckedChange={() => {}} ariaLabel={`plain ${checked}`} />);
    const plain = screen.getByRole("switch", { name: `plain ${checked}` });
    assert.ok(!plain.className.split(/\s+/).includes(MIRROR));
    assert.doesNotMatch(plain.className, /0D9488/i);
  }
});
