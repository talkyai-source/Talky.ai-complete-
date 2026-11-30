import { z } from "zod";
import { billingCatalogSchema, type BillingCatalog } from "@/lib/billing-purchase";

const bundle = z.object({
  code: z.string(),
  minutes: z.number().int().positive(),
  price_cents: z.number().int().positive(),
  currency: z.string().regex(/^[a-z]{3}$/i),
  currency_exponent: z.union([z.literal(0), z.literal(2), z.literal(3)]),
});
const bundles = z.array(z.unknown()).transform((rows, ctx) => {
  const verified: PaygBundle[] = [];
  for (const row of rows) {
    const parsed = bundle.safeParse(row);
    if (parsed.success) verified.push(parsed.data);
  }
  if (rows.length && !verified.length) {
    ctx.addIssue({ code: "custom", message: "No bundle price could be verified." });
    return z.NEVER;
  }
  return verified;
});
const plans = billingCatalogSchema.transform(rows => rows.filter(plan => plan.billing_mode === "live"));
const payg = z.object({ checkout_available: z.boolean(), packages: bundles })
  .transform(row => row.checkout_available ? row.packages : []);

export type PaygBundle = z.infer<typeof bundle>;

// null means the read failed. An empty list means the backend has no offer.
export type PublicPricing = {
  plans: BillingCatalog | null;
  subscriber: PaygBundle[] | null;
  payg: PaygBundle[] | null;
};
export const unavailablePricing: PublicPricing = { plans: null, subscriber: null, payg: null };

export async function readPublicPricing(base: string | undefined, known: PublicPricing = unavailablePricing): Promise<PublicPricing> {
  if (!base) return known;
  let endpoint: URL;
  try {
    endpoint = new URL(base);
  } catch {
    return known;
  }
  const loopback = ["127.0.0.1", "localhost", "[::1]"].includes(endpoint.hostname);
  if (endpoint.protocol !== "https:" && !(loopback && endpoint.protocol === "http:")) return known;
  if (endpoint.username || endpoint.password || endpoint.search || endpoint.hash) return known;
  const apiBase = endpoint.href.replace(/\/+$/, "");
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 6000);
  async function read<T>(path: string, schema: z.ZodType<T>, notOffered?: { detail: string; value: T }): Promise<T | null> {
    try {
      const response = await fetch(apiBase + path, {
        method: "GET", cache: "no-store", credentials: "omit", redirect: "error", signal: controller.signal,
      });
      if (response.ok) return schema.parse(await response.json());
      if (response.status === 404 && notOffered && (await response.json())?.detail === notOffered.detail) {
        return notOffered.value;
      }
      return null;
    } catch {
      return null;
    }
  }
  try {
    const [planRows, subscriberRows, paygRows] = await Promise.all([
      known.plans ?? read("/plans/", plans),
      known.subscriber ?? read("/plans/subscriber-bundles", bundles),
      known.payg ?? read("/plans/payg", payg, { detail: "Pay as you go is not offered.", value: [] }),
    ]);
    return { plans: planRows, subscriber: subscriberRows, payg: paygRows };
  } finally {
    clearTimeout(timer);
  }
}
