"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { useAuth } from "@/lib/auth-context";
import { readOffer, type DealOffer } from "@/lib/appsumo";
import { DealLimits } from "@/components/billing/appsumo-card";
import { signInHref } from "@/app/auth/register/register-next";

/** The server decides whether activations are open. The page never assumes it. */
export function useDealOffer(enabled: boolean) {
  return useQuery({
    queryKey: ["appsumo-offer"],
    queryFn: ({ signal }) => readOffer(signal),
    enabled,
    staleTime: 0,
    gcTime: 0,
    retry: false,
  });
}

function firstStep(offer: DealOffer | undefined): [string, string] {
  if (!offer) return ["Open your purchase in AppSumo", "Select Redeem next to Talk-Lee. If you received a code instead, keep it at hand."];
  return offer.code_redemption
    ? ["Copy your code", "Open your purchase in AppSumo and copy the Talk-Lee code. Keep it private."]
    : ["Open your purchase in AppSumo", "Select Redeem next to Talk-Lee. AppSumo brings you back here."];
}

const link = "font-medium text-foreground underline underline-offset-4";

export function Landing({ result }: { result: string }) {
  const { user, status } = useAuth();
  const visitor = !user && status !== "loading" && status !== "uninitialized" && !result;
  const query = useDealOffer(visitor);
  if (!visitor || query.isLoading || query.data?.open === false) return null;
  const steps: [string, string][] = [
    firstStep(query.data),
    ["Sign in or create an account", "Use the workspace that should hold the deal. You need to be its administrator."],
    ["Check and confirm", "You see the tier, the minutes and the limits before anything is linked."],
  ];
  const tiers = query.data?.tiers ?? [];
  return <div className="mt-10 space-y-10">
    <section aria-labelledby="deal-steps">
      <h2 id="deal-steps" className="text-xl font-semibold tracking-tight">How to activate</h2>
      <ol className="mt-4 space-y-4">
        {steps.map(([title, text], index) => <li key={title} className="flex gap-3">
          <span aria-hidden className="flex size-7 shrink-0 items-center justify-center rounded-full border bg-background text-sm font-semibold">{index + 1}</span>
          <div className="min-w-0">
            <p className="font-medium">{title}</p>
            <p className="mt-0.5 text-sm leading-6 text-muted-foreground">{text}</p>
          </div>
        </li>)}
      </ol>
    </section>
    {tiers.length > 0 && <section aria-labelledby="deal-tiers">
      <h2 id="deal-tiers" className="text-xl font-semibold tracking-tight">What each tier includes</h2>
      <ul className="mt-4 space-y-4">
        {tiers.map((tier) => <li key={tier.tier + ":" + tier.partner_plan_name} className="rounded-2xl border bg-card p-5 text-card-foreground">
          <h3 className="break-words font-semibold">Tier {tier.tier} · {tier.partner_plan_name}</h3>
          <p className="mt-1 mb-4 text-sm">{tier.minutes.toLocaleString("en")} AI minutes each month</p>
          <DealLimits plan={tier} />
          <p className="mt-4 text-sm leading-6 text-muted-foreground">
            {tier.allow_topups ? "You can buy more minutes later. They carry over." : "Extra minutes are not available on this tier."}
          </p>
        </li>)}
      </ul>
      <p className="mt-3 text-sm leading-6 text-muted-foreground">
        Included minutes reset monthly from the day you activate, and unused ones expire. Your phone provider may charge separately.
      </p>
    </section>}
    <section aria-labelledby="deal-help" className="border-t pt-6 text-sm leading-6 text-muted-foreground">
      <h2 id="deal-help" className="text-base font-semibold text-foreground">Good to know</h2>
      <ul className="mt-2 list-disc space-y-1.5 pl-5">
        <li>You already paid AppSumo. Activation asks for no card and no second payment.</li>
        <li>Already activated? <Link className={link} href={signInHref("/billing/")} prefetch={false}>Sign in to Billing</Link> to see your minutes and limits.</li>
        <li>Change your tier or ask for a refund in AppSumo. The change then shows here.</li>
        <li>Something not working? <Link className={link} href="/contact">Contact support</Link> and leave out codes and passwords.</li>
      </ul>
    </section>
  </div>;
}
