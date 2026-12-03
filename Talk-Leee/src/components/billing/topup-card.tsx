"use client";

import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { BillingSupport, ProviderRefundFacts } from "@/components/billing/invoice-view";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import {
  AlertTriangle,
  Loader2,
  Plus,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  Zap,
} from "lucide-react";
import { isApiClientError } from "@/lib/http-client";
import { failedReadMessage } from "@/components/states/page-states";
import { approvedCheckoutUrl } from "@/lib/billing-purchase";
import { LocalMinorAmount } from "@/components/billing/local-money";
import { localAmountText, useDisplayCurrency } from "@/components/pricing/local-price";
import { usdFromMinor } from "@/lib/display-currency";
import { useAuth } from "@/lib/auth-context";
import { queryKeys } from "@/lib/api-hooks";
import { billingKeys } from "@/lib/billing-api";
import { classifyBillingRefusal, recordBillingRefusal, sameBillingReason, useBillingRefusal } from "@/lib/billing-refusal";
import {
  canTopUp,
  formatMoney,
  isLowBalance,
  useReturnedTopupOrder,
  ORDER_STATUS_LABEL,
  ORDER_STATUS_TONE,
  returnOutcome,
  TOPUP_SETTLE_POLL_MS,
  TOPUP_SETTLE_TIMEOUT_MS,
  topupsClosedReason,
  capturePaypalOrder,
  topupKeys,
  useBillingConfig,
  useStartPaypalTopup,
  useStartTopup,
  useTopupBalance,
  useTopupOrders,
  useTopupPackages,
  type TopupOrder,
  type TopupPackage,
} from "@/lib/topup-api";

/** The backend's own words where it gave any, never a cause we made up. */
function formatTopupError(err: unknown): string {
  if (isApiClientError(err)) {
    if (err.status === 403) return "You do not have permission to view billing for this account.";
    if (err.status === 401) return "Your session has expired.";
    return err.message;
  }
  return failedReadMessage(err, "The request did not complete.");
}

/** The general sentence: no bundle on offer, or top-ups closed with no reason given. */
const NO_BUNDLES_TEXT = "No top-up bundles are available on your account right now. Contact the billing team for a review.";

/** A refusal made before any order or payment existed, in the server's words. */
function refusedBeforeOrder(err: unknown): string | null {
  return isApiClientError(err) && err.status !== undefined && [400, 403, 409].includes(err.status) ? err.message : null;
}

const ORDER_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const PAYPAL_PENDING_TEXT = "PayPal is still confirming this payment. Your AI minutes are added as soon as it is confirmed.";
const PAYPAL_NOT_APPROVED_TEXT = "The PayPal payment was not completed. You have not been charged.";
const PAYPAL_FAILED_TEXT = "PayPal could not take this payment. You have not been charged.";
const PAYPAL_REVIEW_TEXT = "This payment needs a manual check. Nothing has been added to your AI minutes yet. Please contact support and give the order reference below.";
const PAYPAL_UNCONFIRMED_TEXT = "We could not confirm the payment yet. If PayPal took it, your AI minutes are added shortly.";
/** What the capture call answered: its status, or "error" when the call itself failed. */
type PaypalCaptureState = "paid" | "pending" | "not_approved" | "failed" | "review" | "error";

export function TopupCard({
  // Test seams only; production always settles on the exported timings.
  settlePollMs = TOPUP_SETTLE_POLL_MS,
  settleTimeoutMs = TOPUP_SETTLE_TIMEOUT_MS,
}: { settlePollMs?: number; settleTimeoutMs?: number } = {}) {
  const params = useSearchParams();
  const qc = useQueryClient();
  const { refreshUser } = useAuth();
  const display = useDisplayCurrency();

  const returned = params.get("topup"); // "success" | "cancelled" | null
  const returnedOrder = params.get("order_id");
  const returnedProvider = params.get("provider");
  const orderId = returnedOrder && params.getAll("order_id").length === 1 && ORDER_ID.test(returnedOrder)
    ? returnedOrder.toLowerCase() : null;
  const knownReturn = returned === "success" || returned === "cancelled";
  const stripeReturn = knownReturn && (returnedProvider === null || returnedProvider === "stripe");
  const stripeOrderId = stripeReturn ? orderId : null;

  // A PayPal return: the server takes and verifies the payment (one capture
  // call); the address alone never proves it. A missing or malformed order
  // reference cannot be captured and reads as not completed.
  const paypalSuccess = returnedProvider === "paypal" && returned === "success";
  const paypalOrderId = paypalSuccess ? orderId : null;
  const paypalMalformed = paypalSuccess && paypalOrderId === null;
  const [paypalCapture, setPaypalCapture] = useState<{ orderId: string; state: PaypalCaptureState } | null>(null);
  const paypalState: PaypalCaptureState | null = paypalOrderId !== null && paypalCapture?.orderId === paypalOrderId ? paypalCapture.state : null;
  const paypalFinalNo = paypalMalformed || paypalState === "not_approved" || paypalState === "failed" || paypalState === "review";

  const settling = returned === "success" && (stripeOrderId !== null || paypalOrderId !== null) && !paypalFinalNo;
  const returnKey = `${returnedProvider ?? "stripe"}:${orderId}`;
  const [expiredReturn, setExpiredReturn] = useState<string | null>(null);
  useEffect(() => {
    if (!settling) return;
    const timer = setTimeout(() => setExpiredReturn(returnKey), settleTimeoutMs);
    return () => clearTimeout(timer);
  }, [settling, returnKey, settleTimeoutMs]);
  const settleActive = settling && expiredReturn !== returnKey;
  const paypalOrder = (orders: TopupOrder[] | undefined) =>
    orders?.find((order) => order.id.toLowerCase() === orderId) ?? null;
  const packagesQ = useTopupPackages();
  const ordersQ = useTopupOrders(paypalOrderId && settleActive ? (orders) =>
    returnOutcome(returned, orders !== undefined, paypalOrder(orders)) === "unconfirmed" ? settlePollMs : false : undefined);
  const stripeOrderQ = useReturnedTopupOrder(stripeOrderId, settleActive ? settlePollMs : undefined);
  const savedOrder = stripeOrderId ? stripeOrderQ.data ?? null : returnedProvider === "paypal" ? paypalOrder(ordersQ.data) : null;
  const loaded = stripeOrderId ? stripeOrderQ.isSuccess && stripeOrderQ.isFetchedAfterMount : ordersQ.isSuccess;
  const outcome = returnOutcome(returned, loaded, savedOrder);
  const balanceQ = useTopupBalance(settleActive && outcome === "unconfirmed" && !stripeOrderQ.isError ? settlePollMs : undefined);
  const start = useStartTopup();
  const recordedRefusal = useBillingRefusal("topup");
  // Known before a click (GET /billing/config): the server's reason when it
  // says top-ups are closed. Null when open or when that read gave no answer,
  // and then the card behaves as it did without the read.
  const configQ = useBillingConfig();
  const closedReason = topupsClosedReason(configQ.data);
  // The server says top-ups are closed, with or without a reason: no Buy is offered.
  const topupsClosed = configQ.data?.topups_open === false;
  // One reason is shown once: a refusal recorded after a click that says the
  // same thing as the reason already known is not repeated.
  const refusal = recordedRefusal && closedReason && sameBillingReason(recordedRefusal.message, closedReason) ? null : recordedRefusal;

  // A verified payment changes every minute figure in the app at once: the
  // overview's included minutes (billing plan/usage), the dashboard summary
  // and the settings "AI minutes remaining" (user.minutes_remaining from
  // /auth/me). Once per order; the card's own queries were just polled.
  const creditedFor = useRef<string | null>(null);
  const savedId = savedOrder?.id ?? null;
  useEffect(() => {
    if (paypalFinalNo || outcome !== "paid" || !savedId || creditedFor.current === savedId) return;
    creditedFor.current = savedId;
    void qc.invalidateQueries({ queryKey: topupKeys.orders() });
    void qc.invalidateQueries({ queryKey: topupKeys.balance() });
    for (const queryKey of [billingKeys.plan(), billingKeys.usage(), billingKeys.dailyUsage(), queryKeys.dashboardSummary()]) {
      void qc.invalidateQueries({ queryKey });
    }
    void refreshUser({ silent: true });
  }, [paypalFinalNo, outcome, savedId, qc, refreshUser]);

  // One capture per returned order. The promise is held in a ref (written and
  // read only inside the effect) so a double render or strict mode cannot start it twice.
  const captureCall = useRef<{ orderId: string; promise: Promise<void> } | null>(null);
  useEffect(() => {
    if (paypalOrderId === null) return;
    if (captureCall.current?.orderId === paypalOrderId) return;
    const orderId = paypalOrderId;
    const promise = capturePaypalOrder(orderId)
      .then(
        (result): PaypalCaptureState => result.status,
        (err: unknown): PaypalCaptureState => (isApiClientError(err) && err.status === 409 ? "review" : "error"),
      )
      .then((state) => {
        setPaypalCapture({ orderId, state });
        // Read the saved order and balance again now that the server has acted.
        void qc.invalidateQueries({ queryKey: topupKeys.orders() });
        void qc.invalidateQueries({ queryKey: topupKeys.balance() });
      });
    captureCall.current = { orderId, promise };
  }, [paypalOrderId, qc]);

  const balance = balanceQ.data ?? null;
  const packages = packagesQ.data ?? [];
  // The server offers pay-as-you-go bundles only to accounts without a paid plan.
  const payAsYouGo = packages.length > 0 && packages.every((pkg) => pkg.audience === "payg");
  const orders = ordersQ.data ?? [];

  // A failed balance or catalogue fetch is not an empty catalogue. Before this
  // gate, a 403 on the balance left `balance` null and the card spun forever on
  // "Loading bundles…", and a failed catalogue said "No top-up bundles are
  // available on your account" — both of which describe an account state that
  // nothing had checked.
  const catalogueFailed = balanceQ.isError || packagesQ.isError;
  const catalogueError = balanceQ.isError ? balanceQ.error : packagesQ.error;

  const paypalStart = useStartPaypalTopup();
  const pending = start.isPending || paypalStart.isPending;
  const [chosen, setChosen] = useState<string | null>(null);
  const [mockNotice, setMockNotice] = useState<string | null>(null);
  // The order was created but the payment page could not be opened.
  const [notice, setNotice] = useState<string | null>(null);
  const paypalOpen = configQ.data?.paypal_topups_open === true;

  async function buyPaypal(pkg: TopupPackage) {
    if (pending) return;
    setMockNotice(null);
    setNotice(null);
    setChosen(pkg.code);
    start.reset();
    try {
      const result = await paypalStart.mutateAsync(pkg.code);
      try {
        // Leaves the app; only PayPal's own hosts are followed.
        window.location.assign(approvedCheckoutUrl(result.checkout_url, "paypal"));
      } catch (err) {
        setNotice(`${err instanceof Error ? err.message : "The payment page could not be opened."} Check your saved orders before trying again.`);
        setChosen(null);
      }
    } catch {
      setChosen(null);
    }
  }

  async function buy(pkg: TopupPackage) {
    if (pending) return; // the double-click guard — a second order is a second charge
    setMockNotice(null);
    setNotice(null);
    setChosen(pkg.code);
    paypalStart.reset();
    try {
      const result = await start.mutateAsync(pkg.code);

      // Mock mode means no payment provider is configured on this
      // environment. Following the fake checkout URL would land the customer
      // on a success page for a payment that never happened and then spin
      // forever waiting for a webhook that will never arrive. Say so instead.
      if (result?.mock_mode) {
        setMockNotice(
          result.message ??
            "Card payments are not configured on this environment yet, so this " +
              "purchase cannot be completed. This read cannot confirm payment status.",
        );
        setChosen(null);
        return;
      }

      if (result?.checkout_url) {
        // Leaves the app entirely. The button stays disabled behind us because
        // `pending` never clears before navigation. Only Stripe's own checkout
        // host is followed, as for plan checkout.
        try {
          window.location.assign(approvedCheckoutUrl(result.checkout_url));
        } catch (err) {
          // The order may already exist: say why the payment page did not open.
          setNotice(`${err instanceof Error ? err.message : "The payment page could not be opened."} Check your saved orders before trying again.`);
          setChosen(null);
        }
      } else {
        setNotice("The payment page could not be opened because no payment address came back. Check your saved orders before trying again.");
        setChosen(null);
      }
    } catch (err) {
      // A refusal the backend can only make after the click (test-mode team
      // list, tenant state, top-ups switched off) is remembered so the same
      // purchase is not offered again this session.
      if (isApiClientError(err)) {
        const known = classifyBillingRefusal(err.status, err.code, err.message);
        if (known) recordBillingRefusal(known);
      }
      setChosen(null);
    }
  }

  // `balance` is null while the first fetch is in flight, so the catalogue is
  // hidden until we know — showing Buy buttons to an unlimited tenant for a
  // second and then pulling them away is worse than a beat of nothing.
  const offerTopups = canTopUp(balance);
  const unlimited = balance?.unlimited ?? false;
  const lowBalance = isLowBalance(balance);
  // Bundles the server still lists while it says top-ups are closed.
  const closedWithBundles = topupsClosed && !catalogueFailed && !unlimited && offerTopups && !packagesQ.isLoading && packages.length > 0;
  const bestValueCode = packages.length > 1 && packages.every((pkg) => pkg.currency === packages[0].currency && pkg.currency_exponent === packages[0].currency_exponent)
    ? packages.reduce((best, pkg) =>
        pkg.price_per_minute_cents < best.price_per_minute_cents ? pkg : best,
      ).code
    : null;

  return (
    <Card>
      <CardHeader className="space-y-1 p-4">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <CardTitle className="flex items-center gap-1.5 text-base">
              <Zap className="h-4 w-4" aria-hidden /> {payAsYouGo ? "Pay as you go" : "Top up AI minutes"}
            </CardTitle>
            <CardDescription className="text-xs">
              {payAsYouGo
                ? "No monthly fee. Buy AI minutes when you need them; they carry over until used. Credit follows verified payment."
                : "Add AI minutes to your paid plan. They are used after your monthly AI minutes and carry over until used. Credit follows verified payment."}
            </CardDescription>
          </div>
          {balance && !unlimited ? (
            <div className="text-right">
              <div className="flex items-baseline justify-end gap-1.5 whitespace-nowrap">
                <span className="text-[11px] font-semibold text-muted-foreground">
                  AI minutes remaining
                </span>
                <span
                  className={`text-base font-bold tabular-nums ${
                    lowBalance ? "text-amber-600 dark:text-amber-400" : "text-foreground"
                  }`}
                >
                  {balance.remaining_minutes.toLocaleString()}
                </span>
              </div>
              <div className="whitespace-nowrap text-[11px] text-muted-foreground tabular-nums">
                {balance.used_minutes.toLocaleString()} of{" "}
                {balance.allocated.toLocaleString()} used
                {balance.purchased_minutes > 0 ? (
                  <>
                    {" · "}
                    {balance.purchased_minutes.toLocaleString()} topped up
                    {" · "}
                    {balance.topup_minutes_left.toLocaleString()} top-up left
                  </>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>
      </CardHeader>

      <CardContent className="space-y-3 p-4 pt-0">
        {/* ── returning from the payment page ── */}
        {returned && <div role="status" className="space-y-2 rounded-lg border p-3 text-sm">
          {paypalFinalNo ? (
            <p>{paypalState === "review" ? PAYPAL_REVIEW_TEXT : paypalMalformed || paypalState === "not_approved" ? PAYPAL_NOT_APPROVED_TEXT : PAYPAL_FAILED_TEXT}</p>
          ) : outcome === "paid" && savedOrder ? (
            <p className="font-semibold text-emerald-700 dark:text-emerald-400">
              {ORDER_STATUS_LABEL.paid}: {savedOrder.minutes.toLocaleString()} AI minutes. The saved order confirms this payment.
            </p>
          ) : outcome === "failed" ? (
            <p className="font-semibold text-red-700 dark:text-red-400">
              {ORDER_STATUS_LABEL.failed}: the saved order shows that this payment failed.
            </p>
          ) : outcome === "refunded" || outcome === "disputed" ? (
            <p>{ORDER_STATUS_LABEL[outcome]} for this order.</p>
          ) : outcome === "cancelled" ? (
            <p>Checkout was cancelled. No payment was taken for this attempt.</p>
          ) : (
            <p>Returned from checkout. This browser return does not confirm a payment, cancellation or AI minute credit. Check the saved order status below.</p>
          )}
          {stripeReturn && !stripeOrderId ? (
            <p>This return link has no valid order reference. Check your saved orders or contact billing support.</p>
          ) : stripeOrderId && stripeOrderQ.isError ? (
            <p>We could not verify the order in this return link. Refresh its status or contact billing support.</p>
          ) : stripeOrderId && loaded && savedOrder?.status === "pending" ? (
            <p>The saved order is still pending.</p>
          ) : null}
          {paypalState === "pending" ? <p>{PAYPAL_PENDING_TEXT}</p> : null}
          {paypalState === "error" ? <p>{PAYPAL_UNCONFIRMED_TEXT}</p> : null}
          {savedOrder && loaded && <p className="break-all">Order reference: {savedOrder.id}</p>}
          <Button variant="outline" size="sm" onClick={() => { if (stripeOrderId) void stripeOrderQ.refetch(); void ordersQ.refetch(); void balanceQ.refetch(); }}>Refresh saved status</Button>
        </div>}

        {mockNotice ?? notice ? (
          <div
            role="alert"
            className="flex items-start gap-3 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" aria-hidden />
            <span>{mockNotice ?? notice}</span>
          </div>
        ) : null}

        {closedWithBundles ? (
          // The backend's own reason (the general sentence when it gave none),
          // once, above the bundles it will refuse.
          <div
            role="alert"
            className="flex items-start gap-3 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" aria-hidden />
            <span>{closedReason ?? NO_BUNDLES_TEXT}</span>
          </div>
        ) : refusal ? (
          // The backend's own words, once, above the bundles it refused.
          <div
            role="alert"
            className="flex items-start gap-3 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" aria-hidden />
            <span>{refusal.message}</span>
          </div>
        ) : start.isError || paypalStart.isError ? (
          <div
            role="alert"
            className="flex items-start gap-3 rounded-lg border border-red-500/30 bg-red-500/10 p-3 text-sm"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-red-600 dark:text-red-400" aria-hidden />
            <span>
              {refusedBeforeOrder(start.isError ? start.error : paypalStart.error) ?? (
                <>
                  The purchase result was not confirmed. Review saved orders before trying again.
                  Contact the billing team if the saved status remains unclear.
                </>
              )}
            </span>
          </div>
        ) : null}

        {/* ── the catalogue ── */}
        {catalogueFailed ? (
          <div
            role="alert"
            className="flex flex-col gap-3 rounded-lg border border-red-500/30 bg-red-500/10 p-3 text-sm sm:flex-row sm:items-center sm:justify-between"
          >
            <div className="flex items-start gap-3">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-red-600 dark:text-red-400" aria-hidden />
              <div className="text-red-800 dark:text-red-300">
                <div className="font-semibold">Your AI minute balance did not load.</div>
                <div className="text-xs opacity-90">
                  {formatTopupError(catalogueError)} This read cannot confirm payment status, and no
                  bundles are shown until we can read your balance.
                </div>
              </div>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="self-start sm:self-auto"
              onClick={() => {
                void balanceQ.refetch();
                void packagesQ.refetch();
              }}
            >
              <RotateCcw className="mr-1 h-4 w-4" aria-hidden /> Retry
            </Button>
          </div>
        ) : unlimited ? (
          <p className="rounded-lg border border-border bg-muted/40 p-3 text-sm text-muted-foreground">
            Your plan has unlimited AI minutes, so there is nothing to top up.
          </p>
        ) : !offerTopups || packagesQ.isLoading || (packages.length === 0 && configQ.isLoading) ? (
          <div className="flex items-center justify-center py-8 text-muted-foreground">
            <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden /> Loading bundles…
          </div>
        ) : packages.length === 0 && closedReason !== null ? (
          // The server's own reason, in place of the general sentence below.
          <p className="rounded-lg border border-border bg-muted/40 p-3 text-sm text-muted-foreground">
            {closedReason}
          </p>
        ) : packages.length === 0 ? (
          <p className="rounded-lg border border-border bg-muted/40 p-3 text-sm text-muted-foreground">
            {NO_BUNDLES_TEXT}
          </p>
        ) : (
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
            {packages.map((pkg) => {
              const busy = start.isPending && chosen === pkg.code;
              const paypalBusy = paypalStart.isPending && chosen === pkg.code;
              const bestValue = pkg.code === bestValueCode;
              return (
                <div
                  key={pkg.code}
                  className={`relative flex flex-col rounded-lg border p-3 transition-colors ${
                    bestValue ? "border-primary/50 bg-primary/[0.04]" : "border-border hover:border-primary/50"
                  }`}
                >
                  {bestValue ? (
                    <div className="absolute right-2 top-2 inline-flex items-center gap-1 rounded-full bg-primary px-2 py-0.5 text-[9px] font-bold uppercase tracking-wide text-primary-foreground">
                      <Sparkles className="h-2.5 w-2.5" aria-hidden /> Best value
                    </div>
                  ) : null}
                  <div className="text-lg font-bold tabular-nums text-foreground">
                    {pkg.minutes.toLocaleString()}
                  </div>
                  <div className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
                    AI minutes
                  </div>
                  <div className="mt-1.5 text-sm font-semibold text-foreground">
                    <LocalMinorAmount minor={pkg.price_cents} currency={pkg.currency} exponent={pkg.currency_exponent} />
                  </div>
                  {pkg.expires_days ? (
                    <div className="flex items-center gap-1 text-[11px] text-muted-foreground">
                      <ShieldCheck className="h-3 w-3" aria-hidden />
                      Valid for {pkg.expires_days} days
                    </div>
                  ) : (
                    <div className="flex items-center gap-1 text-[11px] text-muted-foreground">
                      <ShieldCheck className="h-3 w-3" aria-hidden />
                      Never expires
                    </div>
                  )}
                  <Button
                    size="sm"
                    className="mt-2 w-full"
                    onClick={() => buy(pkg)}
                    disabled={pending || refusal !== null || topupsClosed || pkg.currency === null || pkg.currency_exponent === null}
                    aria-label={`Buy ${pkg.minutes} AI minutes for ${localAmountText(display, usdFromMinor(pkg.price_cents, pkg.currency, pkg.currency_exponent), formatMoney(pkg.price_cents, pkg.currency, pkg.currency_exponent))}`}
                  >
                    {busy ? (
                      <>
                        <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden />
                        Opening checkout…
                      </>
                    ) : (
                      <>
                        <Plus className="mr-2 h-4 w-4" aria-hidden /> Buy
                      </>
                    )}
                  </Button>
                  {paypalOpen ? (
                    <Button
                      size="sm"
                      variant="outline"
                      className="mt-1.5 w-full"
                      onClick={() => buyPaypal(pkg)}
                      disabled={pending || pkg.currency === null || pkg.currency_exponent === null}
                      aria-label={`Pay with PayPal for ${pkg.minutes} AI minutes for ${localAmountText(display, usdFromMinor(pkg.price_cents, pkg.currency, pkg.currency_exponent), formatMoney(pkg.price_cents, pkg.currency, pkg.currency_exponent))}`}
                    >
                      {paypalBusy ? (
                        <>
                          <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden />
                          Opening PayPal…
                        </>
                      ) : (
                        "Pay with PayPal"
                      )}
                    </Button>
                  ) : null}
                </div>
              );
            })}
          </div>
        )}

        {/* ── what has been bought ── */}
        {ordersQ.isError ? (
          <div
            role="alert"
            className="flex items-start gap-3 rounded-lg border border-red-500/30 bg-red-500/10 p-3 text-sm"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-red-600 dark:text-red-400" aria-hidden />
            <span className="text-red-800 dark:text-red-300">
              Your recent top-ups did not load, so this list is not shown. Any
              purchase you have made is unaffected.{" "}
              <button
                type="button"
                className="font-semibold underline underline-offset-2"
                onClick={() => void ordersQ.refetch()}
              >
                Retry
              </button>
            </span>
          </div>
        ) : ordersQ.isLoading ? <p role="status">Loading saved top-up orders…</p> : orders.length > 0 ? (
          <div className="pt-2">
            <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              Recent top-ups
            </div>
            <ul className="divide-y divide-border rounded-lg border border-border">
              {orders.slice(0, 6).map((o) => (
                <li key={o.id} className="flex items-center justify-between gap-3 p-3 text-sm">
                  <div className="min-w-0">
                    <div className="font-medium text-foreground tabular-nums">
                      {o.minutes.toLocaleString()} AI minutes ·{" "}
                      <LocalMinorAmount minor={o.price_cents} currency={o.currency} exponent={o.currency_exponent} />
                    </div>
                    <div className="text-xs text-muted-foreground">
                      {o.paid_at
                        ? new Date(o.paid_at).toLocaleString()
                        : o.created_at
                          ? new Date(o.created_at).toLocaleString()
                          : ""}
                    </div>
                    <p className="mt-1 break-all text-xs text-muted-foreground">Order: {o.id}{o.provider_payment_id ? ` · Payment: ${o.provider_payment_id}` : ""}</p>
                    {(o.status === "refunded" || o.status === "disputed" || o.refund_details.refunds?.length || o.refund_details.captured_at) ? <div className="mt-3"><ProviderRefundFacts refunds={o.refund_details.refunds} detailStatus={o.refund_details.detail_status} capturedAt={o.refund_details.captured_at} /></div> : null}
                  </div>
                  <span
                    className={`shrink-0 rounded-full px-2.5 py-0.5 text-xs font-semibold ${ORDER_STATUS_TONE[o.status] ?? "bg-muted text-muted-foreground"}`}
                  >
                    {ORDER_STATUS_LABEL[o.status] ?? o.status}
                  </span>
                </li>
              ))}
            </ul>
          </div>
        ) : <p className="text-sm text-muted-foreground">No saved top-up orders recorded.</p>}
        <BillingSupport reference={loaded ? savedOrder?.id : undefined} />
      </CardContent>
    </Card>
  );
}
