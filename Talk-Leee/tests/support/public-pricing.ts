type PriceOption = {
    id: string; kind: "stripe"; interval: "month" | "year"; interval_count: 1; amount_minor: number;
    currency: "usd"; currency_exponent: 2; active: true; checkout_available: true; unavailable_reason: null;
};
function option(id: string, interval: "month" | "year", amount: number): PriceOption {
    return {
        id, kind: "stripe", interval, interval_count: 1, amount_minor: amount, currency: "usd", currency_exponent: 2,
        active: true, checkout_available: true, unavailable_reason: null,
    };
}

// The plan ids and names the pricing page shows (src/app/pricing/catalog.ts:21-22). The four price ids differ, so a
// request that names the wrong plan or the wrong period is told apart by its price_option_id alone.
const BASIC_MONTH = "11111111-1111-4111-8111-111111111101";
const BASIC_YEAR = "11111111-1111-4111-8111-111111111102";
const BUSINESS_MONTH = "22222222-2222-4222-8222-222222222201";
const BUSINESS_YEAR = "22222222-2222-4222-8222-222222222202";
export const PRICE_IDS = {
    Basic: { month: BASIC_MONTH, year: BASIC_YEAR },
    Business: { month: BUSINESS_MONTH, year: BUSINESS_YEAR },
} as const;

/* GET /billing/plans: BillingCatalog (src/lib/billing-purchase.ts:21; rows built in BE/domain/services/billing_catalog.py). */
export const CATALOG = [
    {
        id: "basic", name: "Basic", description: "For a first calling team", minutes: 300, concurrent_calls: 3,
        features: ["Outbound campaigns"], popular: false, billing_mode: "live",
        price_options: [option(BASIC_MONTH, "month", 9900), option(BASIC_YEAR, "year", 98600)],
    },
    {
        id: "business", name: "Business", description: "For a larger team", minutes: 1000, concurrent_calls: 10,
        features: ["Outbound campaigns", "CRM connectors"], popular: true, billing_mode: "live",
        price_options: [option(BUSINESS_MONTH, "month", 29900), option(BUSINESS_YEAR, "year", 297800)],
    },
];

const bundle = { minutes: 125, price_cents: 5000, currency: "usd", currency_exponent: 2 };

export const PUBLIC_CATALOG_READS = [
    { path: "/plans", body: CATALOG },
    { path: "/plans/payg", body: { checkout_available: true, packages: [{ code: "payg_125", ...bundle }] } },
    { path: "/plans/subscriber-bundles", body: [{ code: "usd_125", ...bundle }] },
];
