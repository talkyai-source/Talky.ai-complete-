import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { PUBLIC_PLANS } from "./catalog";

const backend = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../../backend");
const read = (file: string) => readFileSync(path.join(backend, file), "utf8");

// These check the release's seed data. The public page reads the active catalog,
// including later Admin edits; pricing-page.test.tsx deliberately uses different prices.
test("both public plan IDs have monthly and annual Stripe catalog entries", () => {
    const stripe = read("scripts/stripe_catalog_setup.py");
    for (const plan of PUBLIC_PLANS) {
        const pattern = new RegExp(`"${plan.id}":\\s*\\("[^"]* ${plan.name}",\\s*\\{([^}]*)\\}`);
        const entry = pattern.exec(stripe);
        assert.ok(entry, `Stripe setup includes ${plan.name}`);
        for (const period of ["month", "year"]) {
            const amount = new RegExp(`"${period}":\\s*(\\d+)`).exec(entry[1]);
            assert.ok(amount && Number(amount[1]) > 0, `${plan.name} has a positive ${period} amount`);
        }
    }
});

test("the separately managed subscriber and prepaid audiences have their own initial bundles", () => {
    for (const [file, prefix] of [
        ["Alembic/versions/0071_paid_only_billing.py", "usd"],
        ["Alembic/versions/0083_pay_as_you_go.py", "payg"],
    ]) {
        const rows = [...read(file).matchAll(new RegExp(`\\('${prefix}_(\\d+)', '[^']*', (\\d+), (\\d+), 'USD'`, "g"))];
        assert.deepEqual(rows.map(([, code, minutes, cents]) => [Number(code), Number(minutes), Number(cents)]),
            [[125, 125, 5000], [175, 175, 7000], [250, 250, 10000]]);
    }
});
