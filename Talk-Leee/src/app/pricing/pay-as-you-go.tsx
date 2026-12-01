"use client";

import type { CSSProperties, ReactNode } from "react";
import type { PaygBundle } from "./public-pricing-data";
import { BILLING_CURRENCY, formatEstimate } from "@/lib/display-currency";
import { useDisplayCurrency } from "@/components/pricing/local-price";
export type { PaygBundle } from "./public-pricing-data";

export function formatBundlePrice(bundle: PaygBundle): string {
  const exponent = bundle.currency_exponent ?? 2;
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: bundle.currency.toUpperCase(),
    minimumFractionDigits: exponent,
    maximumFractionDigits: exponent,
  }).format(bundle.price_cents / 10 ** exponent);
}

export function PayAsYouGoCard({ bundles, className, style, titleClassName, bodyClassName, action }: {
  bundles: PaygBundle[] | null;
  className?: string;
  style?: CSSProperties;
  titleClassName?: string;
  bodyClassName?: string;
  action?: ReactNode;
}) {
  const display = useDisplayCurrency();
  return (
    <div className={className} style={style}>
      <h2 className={titleClassName}>Pay as you go</h2>
      <p className="mt-3 text-2xl md:text-3xl font-bold tracking-tight text-primary dark:text-foreground">No monthly fee</p>
      <p className={bodyClassName}>
        Buy prepaid AI minutes to run calling campaigns. Unused minutes carry over.
        You can log calls to a connected CRM when call logging is enabled for your account.
        Contact support to confirm your live-support allowance.
      </p>
      {bundles === null ? (
        <p className={bodyClassName}>Pay-as-you-go prices are unavailable.</p>
      ) : bundles.length > 0 ? (
        <ul className="mt-4 space-y-2 text-sm sm:text-base text-gray-700 dark:text-muted-foreground" aria-label="Pay-as-you-go bundles">
          {bundles.map((bundle) => (
            <li key={bundle.code}>
              &bull; {bundle.minutes.toLocaleString("en-US")} AI minutes:{" "}
              {/* The estimate converts from dollars, so it leads only for a dollar price. */}
              {display && bundle.currency.toUpperCase() === BILLING_CURRENCY ? (
                <>
                  <span data-testid="local-estimate">
                    ≈ {formatEstimate(bundle.price_cents / 10 ** (bundle.currency_exponent ?? 2), display.rate, display.currency)}
                  </span>{" "}
                  ({formatBundlePrice(bundle)} charged in US dollars)
                </>
              ) : formatBundlePrice(bundle)}
            </li>
          ))}
        </ul>
      ) : (
        <p className={bodyClassName}>Check Billing for current pay-as-you-go availability.</p>
      )}
      {action && bundles && bundles.length > 0 ? <div className="mt-6 flex justify-center">{action}</div> : null}
    </div>
  );
}
