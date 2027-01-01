"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { isApiClientError } from "@/lib/http-client";
import { classifyBillingRefusal } from "@/lib/billing-refusal";
import { billingInlineError } from "@/lib/billing-api";

import { z } from "zod";
import { currencyCode, currencyExponent, formatMinorMoney, ledgerListSchema, type BillingLedgerEntry } from "@/lib/billing-read";

const recordedDate = z.string().datetime({ offset: true }).nullable();
export const topupPackageSchema = z.object({ code: z.string(), name: z.string(), minutes: z.number().int().positive(),
  price_cents: z.number().int().safe().nonnegative(), currency: currencyCode, currency_exponent: currencyExponent,
  expires_days: z.number().int().positive().nullable(), price_per_minute_cents: z.number().finite().nonnegative(),
  // "subscriber" top-ups add to a paid plan; "payg" bundles need no plan.
  audience: z.enum(["subscriber", "payg"]).default("subscriber"),
});
export type TopupPackage = z.infer<typeof topupPackageSchema>;
export const topupBalanceSchema = z.object({ allocated: z.number().finite(), used_minutes: z.number().finite().nonnegative(),
  remaining_minutes: z.number().finite(), unlimited: z.boolean(), exhausted: z.boolean(), purchased_minutes: z.number().finite(),
  // Bought minutes still unused: they carry over until used.
  topup_minutes_left: z.number().finite().nonnegative().default(0),
});
export type TopupBalance = z.infer<typeof topupBalanceSchema>;
export const topupOrderSchema = z.object({ id: z.guid(), package_code: z.string(), minutes: z.number().int().safe(),
  price_cents: z.number().int().safe(), currency: currencyCode, currency_exponent: currencyExponent,
  status: z.enum(["pending", "paid", "failed", "cancelled", "refunded", "disputed"]),
  created_at: recordedDate, paid_at: recordedDate, provider_payment_id: z.string().nullable(),
  refund_details: z.object({ detail_status: z.enum(["complete", "partial", "unavailable"]), captured_at: recordedDate,
    source_event_id: z.string().nullable(), refunds: z.array(z.object({ id: z.string(),
      status: z.enum(["pending", "requires_action", "succeeded", "failed", "canceled"]).nullable(),
      amount: z.number().int().safe().nullable(), currency: currencyCode, currency_exponent: currencyExponent, created_at: recordedDate,
    })).nullable(),
  }),
});
export type TopupOrder = z.infer<typeof topupOrderSchema>;
export type LedgerEntry = BillingLedgerEntry;

export const topupKeys = {
  packages: () => ["billing", "topups", "packages"] as const,
  balance: () => ["billing", "topups", "balance"] as const,
  orders: () => ["billing", "topups", "orders"] as const,
  order: (id: string | null) => ["billing", "topups", "order", id] as const,
  ledger: () => ["billing", "topups", "ledger"] as const,
  config: () => ["billing", "config"] as const,
};

export function useTopupPackages() {
  return useQuery({
    queryKey: topupKeys.packages(),
    // Shown in place by the top-up card; no pop-up repeats it.
    meta: { inlineError: billingInlineError },
    queryFn: async () => z.array(topupPackageSchema).parse(await api.request({ path: "/billing/topups/packages" })),
    // The catalogue changes about as often as the pricing page does.
    staleTime: 5 * 60 * 1000,
  });
}

// GET /billing/config: whether the top-up checkout would refuse this caller,
// and the server's reason, known before a click.
export const billingConfigSchema = z.object({
  topups_open: z.boolean(),
  topups_unavailable_reason: z.string().nullable().optional(),
  // Older servers do not send these two: a missing or malformed value means PayPal is closed.
  paypal_topups_open: z.boolean().optional().catch(false),
  paypal_topups_unavailable_reason: z.string().nullable().optional().catch(null),
});
export type BillingConfig = z.infer<typeof billingConfigSchema>;

/** The server's reason when it says top-ups are closed; null when open, not known, or given no reason. */
export function topupsClosedReason(config: BillingConfig | null | undefined): string | null {
  if (!config || config.topups_open !== false) return null;
  return config.topups_unavailable_reason?.trim() || null;
}

export function useBillingConfig() {
  return useQuery({
    queryKey: topupKeys.config(),
    // A read that fails or does not have this shape answers null ("not
    // known"): the card then behaves as it did before this read existed, and
    // an optional read raises no error toast.
    queryFn: async (): Promise<BillingConfig | null> => {
      try {
        return billingConfigSchema.parse(await api.request({ path: "/billing/config", timeoutMs: 8_000 }));
      } catch {
        return null;
      }
    },
    staleTime: 5 * 60 * 1000,
  });
}

export function useTopupBalance(pollMs?: number) {
  return useQuery({
    queryKey: topupKeys.balance(),
    // Shown in place by the top-up card; no pop-up repeats it.
    meta: { inlineError: billingInlineError },
    queryFn: async () => topupBalanceSchema.parse(await api.request({ path: "/billing/topups/balance" })),
    refetchInterval: pollMs,
  });
}

/** `pollMs` may decide from the orders read so far (undefined until one succeeds). */
export function useTopupOrders(pollMs?: number | ((orders: TopupOrder[] | undefined) => number | false)) {
  return useQuery({
    queryKey: topupKeys.orders(),
    // Shown in place by the top-up card; no pop-up repeats it.
    meta: { inlineError: billingInlineError },
    queryFn: async () => {
      const r = await api.request<{ orders: TopupOrder[] }>({
        path: "/billing/topups/orders",
      });
      return z.object({ orders: z.array(topupOrderSchema) }).parse(r).orders;
    },
    refetchInterval: typeof pollMs === "function" ? (query) => pollMs(query.state.data) : pollMs,
  });
}

// The single-order endpoint returns the saved purchase, without the history-only refund fields.
const returnedOrderSchema = topupOrderSchema.omit({ provider_payment_id: true, refund_details: true }).extend({
  minutes: z.number().int().safe().positive(),
});
type ReturnedOrder = z.infer<typeof returnedOrderSchema>;

export function useReturnedTopupOrder(id: string | null, pollMs?: number) {
  return useQuery({
    queryKey: topupKeys.order(id),
    // Shown in place by the top-up card; no pop-up repeats it.
    meta: { inlineError: billingInlineError },
    enabled: id !== null,
    refetchOnMount: "always",
    queryFn: async () => {
      if (id === null) throw new Error("Missing order reference.");
      const order = returnedOrderSchema.parse(await api.request({ path: `/billing/topups/${id}` }));
      if (order.id.toLowerCase() !== id) throw new Error("The saved order reference did not match.");
      return order;
    },
    retry: false,
    refetchInterval: (query) => pollMs && query.state.status !== "error" &&
      (!query.state.data || query.state.data.status === "pending") ? pollMs : false,
  });
}

export const TOPUP_SETTLE_POLL_MS = 3000;
export const TOPUP_SETTLE_TIMEOUT_MS = 120_000;

export function returnOutcome(returned: string | null, loaded: boolean, order: ReturnedOrder | null) {
  if (!loaded || !order || (returned !== "success" && returned !== "cancelled") || order.status === "pending") {
    return "unconfirmed";
  }
  return order.status;
}

export function useTopupLedger() {
  return useQuery({
    queryKey: topupKeys.ledger(),
    queryFn: async () => {
      const r = await api.request<{ entries: LedgerEntry[] }>({
        path: "/billing/topups/ledger",
      });
      return ledgerListSchema.parse(r);
    },
  });
}

export type CheckoutResult = {
  order_id: string;
  session_id: string;
  checkout_url: string;
  minutes: number;
  price_cents: number;
  currency: string;
  mock_mode: boolean;
  message?: string | null;
};

export function useStartTopup() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (packageCode: string) =>
      api.request<CheckoutResult>({
        path: "/billing/topups/checkout",
        method: "POST",
        body: { package_code: packageCode },
      }),
    // The four purchase refusals are shown once, inline above the bundles
    // (billing-refusal.ts); every other failure keeps its toast.
    meta: { inlineError: (error: unknown) => isApiClientError(error) && classifyBillingRefusal(error.status, error.code, error.message) !== null },
    onSuccess: () => {
      // Refresh the saved order. A pending row remains unconfirmed and does
      // not establish whether the provider collected a payment.
      qc.invalidateQueries({ queryKey: topupKeys.orders() });
    },
  });
}

// ── PayPal top-ups ──────────────────────────────────────────────────────────

export const paypalCheckoutSchema = z.object({
  order_id: z.guid(), paypal_order_id: z.string().min(1), checkout_url: z.string().url(),
  minutes: z.number().finite(), price_cents: z.number().finite(), currency: z.string(),
});
export type PaypalCheckoutResult = z.infer<typeof paypalCheckoutSchema>;

export const paypalCaptureSchema = z.object({
  order_id: z.string(), status: z.enum(["paid", "pending", "not_approved", "failed"]),
  minutes: z.number().finite().nullable().optional(),
});
export type PaypalCaptureResult = z.infer<typeof paypalCaptureSchema>;

export async function startPaypalCheckout(packageCode: string): Promise<PaypalCheckoutResult> {
  return paypalCheckoutSchema.parse(await api.request({
    path: "/billing/topups/paypal/checkout", method: "POST", body: { package_code: packageCode },
  }));
}

/** Takes the money: the server verifies the payment with PayPal. Safe to call twice. */
export async function capturePaypalOrder(orderId: string): Promise<PaypalCaptureResult> {
  return paypalCaptureSchema.parse(await api.request({
    path: "/billing/topups/paypal/capture", method: "POST", body: { order_id: orderId }, timeoutMs: 30_000,
  }));
}

export function useStartPaypalTopup() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (packageCode: string) => startPaypalCheckout(packageCode),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: topupKeys.orders() });
    },
  });
}

// ── the decisions the card makes, as functions rather than inline JSX ──
//
// These are pulled out because each one is a rule with a wrong answer that
// costs something real, and a rule buried in a ternary inside a render tree is
// a rule nobody can test.

/**
 * An unlimited plan must never be offered a top-up.
 *
 * `minutes_allocated <= 0` is the unlimited sentinel across this system. The
 * backend refuses to add minutes to such a tenant, so showing them a Buy
 * button offers a purchase that would take their money and change nothing.
 */
export function canTopUp(balance: TopupBalance | null): boolean {
  if (!balance) return false;
  return !balance.unlimited;
}

/** Amber when under 15% remains — enough warning to buy before calls stop. */
export function isLowBalance(balance: TopupBalance | null): boolean {
  if (!balance || balance.unlimited) return false;
  if (balance.allocated <= 0) return false;
  return balance.remaining_minutes / balance.allocated < 0.15;
}

/** Missing currency or precision is unavailable, never an assumed GBP price. */
export function formatMoney(minor: number, currency: string | null, exponent: number | null) {
  return formatMinorMoney(minor, currency, exponent);
}

export const ORDER_STATUS_LABEL: Record<TopupOrder["status"], string> = {
  pending: "Payment unconfirmed",
  paid: "Paid order",
  failed: "Payment failed",
  cancelled: "Cancelled",
  refunded: "Refund accounting recorded",
  disputed: "Dispute accounting recorded",
};

export const ORDER_STATUS_TONE: Record<TopupOrder["status"], string> = {
  pending: "bg-amber-500/10 text-amber-700 dark:text-amber-400",
  paid: "bg-emerald-500/10 text-emerald-700 dark:text-emerald-400",
  failed: "bg-red-500/10 text-red-700 dark:text-red-400",
  cancelled: "bg-muted text-muted-foreground",
  refunded: "bg-blue-500/10 text-blue-600 dark:text-blue-400",
  disputed: "bg-red-500/10 text-red-700 dark:text-red-400",
};
