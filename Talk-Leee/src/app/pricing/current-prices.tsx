"use client";

import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { LocalMinorAmount, LocalPurchasedPrice, LocalYearlySaving } from "@/components/billing/local-money";
import Link from "next/link";
import { apiBaseUrl } from "@/lib/env";
import { useBillingInterval } from "./billing-period";
import { readPublicPricing, unavailablePricing, type PublicPricing } from "./public-pricing-data";
import { PayAsYouGoCard } from "./pay-as-you-go";
import type { CatalogPlan } from "./catalog";

const PricingContext = createContext<PublicPricing>(unavailablePricing);

export function PublicPlanCatalog({ initial, children }: { initial: PublicPricing; children: ReactNode }) {
  const [refreshed, setRefreshed] = useState<{ source: PublicPricing; pricing: PublicPricing } | null>(null);
  // A new server navigation supersedes any browser result for the previous page.
  const pricing = refreshed?.source === initial ? refreshed.pricing : initial;
  useEffect(() => {
    let generation = 0;
    function refresh(known: PublicPricing) {
      const request = ++generation;
      void readPublicPricing(apiBaseUrl(), known).then(result => {
        if (request === generation) setRefreshed({ source: initial, pricing: result });
      });
    }
    // Reuse verified server reads on hydration. An unavailable source can
    // recover from the browser independently of the two other catalogs.
    if (Object.values(initial).includes(null)) refresh(initial);
    function onPageShow(event: PageTransitionEvent) {
      if (!event.persisted) return;
      setRefreshed({ source: initial, pricing: unavailablePricing });
      refresh(unavailablePricing);
    }
    window.addEventListener("pageshow", onPageShow);
    return () => {
      generation++;
      window.removeEventListener("pageshow", onPageShow);
    };
  }, [initial]);
  return <PricingContext.Provider value={pricing}>{children}</PricingContext.Provider>;
}

export function PricingAvailabilityNotice() {
  const pricing = useContext(PricingContext);
  if (!Object.values(pricing).includes(null)) return null;
  return <p className="mt-3 text-sm">Some current prices are unavailable.{" "}
    <Link href="/contact/" className="underline underline-offset-4">Contact us about pricing.</Link>
  </p>;
}

export function PayAsYouGoSection(props: Omit<React.ComponentProps<typeof PayAsYouGoCard>, "bundles">) {
  return <PayAsYouGoCard {...props} bundles={useContext(PricingContext).payg} />;
}

type PlanId = CatalogPlan["id"];
function usePlanOffer(id: PlanId, interval?: "month" | "year") {
  const selected = useBillingInterval();
  const catalog = useContext(PricingContext).plans;
  const plan = catalog?.find(item => item.id === id);
  const options = plan?.price_options ?? [];
  const price = options.find(item => item.kind === "stripe" && item.active && item.interval === (interval ?? selected));
  return { price, options };
}

export function AvailablePlanAction({ id, children }: { id: PlanId; children: ReactNode }) {
  return usePlanOffer(id).price?.checkout_available ? <>{children}</> : null;
}

export function CurrentPlanPrice({ id, interval, annualDetail = false }: {
  id: PlanId; interval?: "month" | "year"; annualDetail?: boolean;
}) {
  const { price, options } = usePlanOffer(id, interval);
  if (!price?.checkout_available) return <>See Billing for current availability</>;
  return <>
    <LocalPurchasedPrice price={price} />
    {annualDetail && price.interval === "year" && <span className="block text-sm font-medium">
      <LocalYearlySaving year={price} options={options.filter(option => option.checkout_available)} />
    </span>}
  </>;
}

export function CurrentPlanLimit({ id, field }: { id: PlanId; field: "minutes" | "concurrent_calls" }) {
  const plans = useContext(PricingContext).plans;
  const plan = plans?.find(item => item.id === id);
  if (!plan) return <>See Billing</>;
  if (field === "minutes" && plan.minutes === 0) return <>Unlimited</>;
  return <>{plan[field].toLocaleString("en-US")}{field === "minutes" ? "/month" : ""}</>;
}

export function SubscriberBundles({ className, style }: { className: string; style: React.CSSProperties }) {
  const bundles = useContext(PricingContext).subscriber;
  if (!bundles) return <p className="mt-4">Subscriber bundle prices are unavailable.</p>;
  if (!bundles.length) return <p className="mt-4">Check Billing for the bundles currently offered to your account.</p>;
  return <ul className="mt-8 grid grid-cols-1 md:grid-cols-3 gap-4">
    {bundles.map(bundle => <li key={bundle.code} className={className} style={style}>
      <span className="text-2xl font-bold"><LocalMinorAmount minor={bundle.price_cents} currency={bundle.currency} exponent={bundle.currency_exponent} /></span>
      <p className="mt-2">{bundle.minutes.toLocaleString("en-US")} AI minutes</p>
      <p className="mt-1 text-sm">{new Intl.NumberFormat("en-US", {
        style: "currency", currency: bundle.currency, minimumFractionDigits: bundle.currency_exponent,
        maximumFractionDigits: bundle.currency_exponent + 2,
      }).format(bundle.price_cents / (10 ** bundle.currency_exponent * bundle.minutes))} per AI minute</p>
    </li>)}
  </ul>;
}
