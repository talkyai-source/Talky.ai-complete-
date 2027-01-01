"use client";

import type { ReactNode } from "react";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { ArrowRight, Bot, CalendarDays, Megaphone, PhoneCall, Users } from "lucide-react";
import { Button } from "@/components/ui/button";
import { dealDate, dealError, readDeal, type DealAccount, type DealTerms } from "@/lib/appsumo";
import { isApiClientError } from "@/lib/http-client";

const format = new Intl.NumberFormat("en");

export function useDealAccount(scope: string | undefined) {
  const tenant = scope?.split(":")[0] ?? "";
  return useQuery({
    queryKey: ["billing", "appsumo", scope],
    queryFn: ({ signal }) => readDeal(tenant, signal),
    enabled: Boolean(tenant),
    gcTime: 0,
    staleTime: 0,
    retry: false,
    refetchOnWindowFocus: "always",
    // Both screens that use this read show its failure in place with a way to retry, so no
    // pop-up repeats it. An ended sign-in still gets the app's own notice.
    meta: { inlineError: (error: unknown) => !(isApiClientError(error) && (error.code === "unauthorized" || error.status === 401)) },
  });
}

export function DealLimits({ plan, counts }: { plan: DealTerms; counts?: DealAccount["counts"] }) {
  const lines = [
    { icon: Users, title: "Seats", value: plan.users, used: counts?.users },
    { icon: Bot, title: "Active agents", value: plan.agents, used: counts?.agents },
    { icon: Megaphone, title: "Campaigns", value: plan.campaigns, used: counts?.campaigns },
    { icon: PhoneCall, title: "Calls at once", value: plan.concurrent_calls, used: counts?.calls },
  ];
  // The server refuses new calls while seats, agents or campaigns are above the tier. Calls at once is not one of them.
  const invited = counts?.invitations ?? 0;
  const above = Boolean(counts && (counts.users > plan.users || counts.agents > plan.agents
    || counts.campaigns > plan.campaigns));
  const list = (
    <dl className="grid grid-cols-2 gap-x-5 gap-y-4 border-y border-border/70 py-5 sm:grid-cols-4">
      {lines.map(({ icon: Icon, title, value, used }) => (
        <div key={title} className="min-w-0">
          <dt className="flex items-center gap-1.5 text-xs leading-5 text-muted-foreground">
            <Icon aria-hidden className="size-3.5 shrink-0" />{title}
          </dt>
          <dd className="mt-1 text-xl font-semibold tracking-tight tabular-nums">
            {used === undefined ? format.format(value) : `${format.format(used)} of ${format.format(value)}`}
          </dd>
        </div>
      ))}
    </dl>
  );
  if (!above && !invited) return list;
  return (
    <div className="space-y-3">
      {list}
      {invited > 0 && (
        <p className="text-sm leading-6 text-muted-foreground">
          {invited === 1 ? "1 open invitation also holds a seat." : `${format.format(invited)} open invitations also hold a seat each.`}
        </p>
      )}
      {above && (
        <p className="text-sm leading-6 text-amber-800 dark:text-amber-300">
          New calls are paused because you use more than your tier includes. Remove what you do not need, or change your tier in AppSumo.
        </p>
      )}
    </div>
  );
}

export function DealBalance({ account }: { account: DealAccount }) {
  const { usage, current, renews_at: renewsAt } = account;
  if (!usage) return null;
  return (
    <div className="space-y-4">
      {current && renewsAt && (
        <div>
          <div className="flex flex-wrap items-end justify-between gap-x-4 gap-y-1">
            <p className="text-sm font-medium">Included AI minutes left</p>
            <p className="text-lg font-semibold tabular-nums">
              {format.format(usage.included_minutes_left)} <span className="text-sm font-normal text-muted-foreground">of {format.format(current.minutes)}</span>
            </p>
          </div>
          <progress aria-label="Included AI minutes remaining" value={usage.included_minutes_left} max={current.minutes}
            className="mt-2 block h-2 w-full overflow-hidden rounded-full bg-muted accent-emerald-600 [&::-webkit-progress-bar]:bg-muted [&::-webkit-progress-value]:rounded-full [&::-webkit-progress-value]:bg-emerald-600 [&::-moz-progress-bar]:bg-emerald-600" />
          <p className="mt-2 flex items-start gap-1.5 text-xs leading-5 text-muted-foreground">
            <CalendarDays className="mt-0.5 size-3.5 shrink-0" aria-hidden />
            <span>Resets <time dateTime={renewsAt}>{dealDate(renewsAt)}</time>. Unused included minutes expire at reset.</span>
          </p>
        </div>
      )}
      <dl className="flex flex-wrap gap-x-8 gap-y-3">
        {current && <div><dt className="text-xs text-muted-foreground">Used this period</dt>
          <dd className="mt-1 font-semibold tabular-nums">{format.format(usage.used_minutes)} min</dd></div>}
        <div><dt className="text-xs text-muted-foreground">Purchased minutes left</dt>
          <dd className="mt-1 font-semibold tabular-nums">{format.format(usage.purchased_minutes_left)} min</dd></div>
        {current && <div><dt className="text-xs text-muted-foreground">Total available</dt>
          <dd className="mt-1 font-semibold tabular-nums">{format.format(usage.remaining_minutes)} min</dd></div>}
      </dl>
    </div>
  );
}

export function DealBillingPanel({ account, topupSlot }: { account: DealAccount; topupSlot?: ReactNode }) {
  const current = account.current;
  const paused = account.status === "paused";
  return (
    <>
      <section aria-labelledby="deal-title" className="space-y-5 rounded-2xl border bg-card p-5 text-card-foreground shadow-sm sm:p-6">
        <header className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <p className="mb-1 text-xs font-semibold text-muted-foreground">AppSumo license</p>
            <h2 id="deal-title" className="break-words text-xl font-semibold tracking-tight">
              {current ? "Tier " + current.tier + " · " + current.partner_plan_name : "Calling paused"}
            </h2>
          </div>
          <span className={paused ? "rounded-full bg-amber-500/15 px-3 py-1 text-xs font-medium text-amber-800 dark:text-amber-300"
            : "rounded-full bg-emerald-500/10 px-3 py-1 text-xs font-medium text-emerald-800 dark:text-emerald-300"}>
            {paused ? "License ended" : "Active"}
          </span>
        </header>
        {current && <DealLimits plan={current} counts={account.counts} />}
        <DealBalance account={account} />
        <p className="text-sm leading-6 text-muted-foreground">
          {paused
            ? "The license ended. New calls are paused and purchased minutes are preserved. A workspace admin can choose prepaid calling."
            : current?.allow_topups
              ? "Included minutes are used first. Purchased minutes carry over. Change your tier in AppSumo."
              : "Change your tier in AppSumo. This tier does not offer additional minute purchases."}
        </p>
        {paused && account.owner && <Button asChild><Link href="/appsumo/">Review prepaid calling <ArrowRight aria-hidden /></Link></Button>}
      </section>
      {current?.allow_topups && topupSlot ? <div className="space-y-1.5">
        <p data-topup-optional className="text-xs font-semibold text-muted-foreground">Optional</p>
        {topupSlot}
      </div> : null}
    </>
  );
}

export function DealBillingCard({ scope, topupSlot }: { scope?: string; topupSlot?: ReactNode }) {
  const query = useDealAccount(scope);
  if (query.isLoading) return <p role="status">Checking your AppSumo license…</p>;
  const data = query.data;
  if (query.isError || !data?.enabled || data.status === "none") {
    return <section className="space-y-3 rounded-xl border p-5">
      <p role="alert">{dealError(query.error)}</p>
      <Button variant="outline" disabled={query.isFetching} onClick={() => void query.refetch()}>Check again</Button>
    </section>;
  }
  return <DealBillingPanel account={data} topupSlot={topupSlot} />;
}
