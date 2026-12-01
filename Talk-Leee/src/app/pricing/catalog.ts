export const PUBLIC_PLANS = [
  { id: "basic", name: "Basic" },
  { id: "business", name: "Business" },
] as const;

export type CatalogPlan = typeof PUBLIC_PLANS[number];

// This published premium add-on is separate from the subscription catalog.
export const ELEVENLABS_MONTHLY_USD = 50;
