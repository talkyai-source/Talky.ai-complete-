import { z } from "zod";

import { api } from "@/lib/api";
import { isApiClientError } from "@/lib/http-client";

const positive = z.number().int().positive().safe();
const count = z.number().int().nonnegative().safe();
const dateTime = z.string().datetime({ offset: true });
const version = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,31}$/);
const limits = z.object({
  partner_plan_name: z.string().trim().min(1).max(150),
  tier: positive,
  minutes: positive,
  agents: positive,
  users: positive,
  campaigns: positive,
  concurrent_calls: positive,
  allow_topups: z.boolean(),
});
const terms = limits.extend({ version });
const offer = z.object({ open: z.boolean(), code_redemption: z.boolean(), tiers: z.array(limits).max(50) });
const usage = z.object({
  remaining_minutes: count,
  used_minutes: count,
  purchased_minutes_left: count,
  included_minutes_left: count,
});
const counts = z.object({ users: count, agents: count, campaigns: count, calls: count,
  // Open invitations hold a seat. Absent from an older server, null when they could not be read.
  invitations: count.nullable().optional() });
const account = z.object({
  enabled: z.literal(true),
  tenant_id: z.string().uuid(),
  workspace: z.string().trim().min(1),
  owner: z.boolean(),
  code_redemption: z.boolean().optional(),
  intake_open: z.boolean().optional(),
  prepaid_resumed: z.boolean().optional(),
  recent_sign_in: z.boolean(),
  status: z.enum(["none", "active", "paused"]),
  current: terms.extend({ bound_at: dateTime }).nullable(),
  pending: terms.extend({ expires_at: dateTime }).nullable(),
  pending_problem: z.enum(["invalid_ticket", "already_bound"]).nullable(),
  usage: usage.nullable(),
  window_start: dateTime.nullable(),
  renews_at: dateTime.nullable(),
  // Absent from a server older than the website.
  counts: counts.nullable().optional(),
});
const schema = z.discriminatedUnion("enabled", [z.object({ enabled: z.literal(false) }), account]);

export type DealTerms = z.infer<typeof limits>;
export type DealOffer = z.infer<typeof offer>;
export type DealAccount = z.infer<typeof account>;
export type DealView = z.infer<typeof schema>;
export type Confirmation = { kind: "claim"; version: string } | { kind: "resume" };

export function isDealPlan(planId: string | undefined | null): boolean {
  return planId === "appsumo:paused" || Boolean(planId?.startsWith("appsumo-"));
}

export function parseDealView(raw: unknown, tenantId: string): DealView {
  const data = schema.parse(raw);
  if (!data.enabled) return data;
  const active = data.status === "active";
  const hasBalance = data.status !== "none";
  if (data.tenant_id !== tenantId || active !== Boolean(data.current) || active !== Boolean(data.renews_at)
    || active !== Boolean(data.window_start) || hasBalance !== Boolean(data.usage)
    || (data.pending && (!data.owner || data.pending_problem))
    || (data.usage && data.usage.included_minutes_left + data.usage.purchased_minutes_left !== data.usage.remaining_minutes)
    || (data.usage && data.usage.included_minutes_left > (data.current?.minutes ?? 0))
    || (data.window_start && data.renews_at && Date.parse(data.renews_at) <= Date.parse(data.window_start))) {
    throw new Error("Could not verify the workspace license.");
  }
  return data;
}

export async function readDeal(tenantId: string, signal?: AbortSignal) {
  const data = await api.request({ path: "/billing/appsumo", signal, timeoutMs: 10_000 });
  return parseDealView(data, tenantId);
}

/** Public. Shows approved terms only while the server accepts new activations. */
export async function readOffer(signal?: AbortSignal): Promise<DealOffer> {
  try {
    return offer.parse(await api.request({
      path: "/auth/appsumo/offer", signal, timeoutMs: 6_000, skipAuthRefresh: true,
    }));
  } catch (error) {
    // The website can go live before the server has this feature. Nobody can activate there yet.
    if (isApiClientError(error) && error.status === 404) return { open: false, code_redemption: false, tiers: [] };
    throw error;
  }
}

export async function requestCodeReview(tenantId: string, redemptionCode: string, ownsOperation: () => boolean) {
  const result = await api.request({
    path: "/billing/appsumo/code", method: "POST",
    body: { tenant_id: z.string().uuid().parse(tenantId), redemption_code: redemptionCode },
    ownsOperation, timeoutMs: 15_000,
  });
  z.object({ result: z.literal("review") }).parse(result);
}

export async function confirmDeal(tenantId: string, action: Confirmation, ownsOperation: () => boolean) {
  const target = z.string().uuid().parse(tenantId);
  const body = action.kind === "claim" ? { tenant_id: target, version: version.parse(action.version) } : { tenant_id: target };
  const result = await api.request({
    path: "/billing/appsumo/" + action.kind, method: "POST", body, ownsOperation, timeoutMs: 15_000,
  });
  const parsed = z.object({ result: z.enum(["bound", "unchanged", "resumed"]) }).parse(result);
  if ((action.kind === "resume" && parsed.result === "bound") || (action.kind === "claim" && parsed.result === "resumed")) {
    throw new Error("Could not verify the confirmation.");
  }
  return parsed.result;
}

const explanations: Record<string, string> = {
  activation_closed: "New activations are paused. Your purchase stays valid, so you can activate it when they reopen.",
  already_bound: "This license is already linked. Use its original workspace or contact support.",
  owner_required: "Sign in as a verified workspace administrator.",
  recent_login_required: "Sign in again before confirming this change.",
  workspace_changed: "Your workspace changed. Review the workspace name again.",
  account_unavailable: "This workspace cannot change plans right now. Contact support.",
  plan_conflict: "This workspace already has a plan or a purchase in progress. Contact support before switching.",
  deal_users: "Free a seat or remove a pending invitation before linking this tier.",
  deal_campaigns: "This workspace has more campaigns than this tier allows. Review your campaigns first.",
  deal_agents: "Pause a running or scheduled campaign to fit this tier’s agent limit.",
  deal_busy: "Wait for all active calls to finish, then confirm again.",
  invalid_ticket: "This confirmation has expired. Return to AppSumo and select Redeem again.",
  invalid_code: "Check the code or contact support if it has already been used.",
  inactive_license: "This license is inactive. Check its status in AppSumo.",
  terms_changed: "Your tier changed. Check the updated limits before you confirm.",
  prepaid_unavailable: "Your balance is preserved. Prepaid calling is temporarily unavailable.",
  no_paused_license: "This workspace has no paused license. Check the latest billing details.",
  deal_unavailable: "Your license could not be matched to the workspace plan. Contact support.",
};

/** The server answered and changed nothing. Any other failure may have saved the change. */
export function dealRefused(error: unknown): boolean {
  return isApiClientError(error) && typeof error.status === "number"
    && error.status >= 400 && error.status < 500 && error.status !== 408;
}

export function dealError(error: unknown, writing = false): string {
  if (isApiClientError(error)) {
    if (Object.prototype.hasOwnProperty.call(explanations, error.code)) return explanations[error.code]!;
    if (error.status === 401) return "Sign in again to see your license.";
    if (error.status === 403) return "A workspace administrator with billing access must confirm this change.";
    if (error.status === 429) return "Too many attempts. Wait a minute, then try again.";
  }
  if (writing && dealRefused(error)) return "Nothing was changed. Refresh your license details or contact support.";
  return writing
    ? "We couldn’t confirm the result. Refresh your license details before trying again."
    : "We couldn’t load the license for this workspace. Try again or contact support.";
}

export function dealDate(iso: string): string {
  return new Intl.DateTimeFormat("en", {
    dateStyle: "medium", timeStyle: "short", timeZone: "UTC",
  }).format(new Date(iso)) + " UTC";
}
