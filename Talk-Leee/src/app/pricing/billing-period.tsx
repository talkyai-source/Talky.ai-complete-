"use client";

import { createContext, useContext, useState, type ReactNode } from "react";
import { Switch } from "@/components/ui/switch";

// The period chosen on this page, for the plan buttons: they carry it to the
// dashboard's plan page. Annual until the visitor switches (the first paint).
const BillingIntervalContext = createContext<"month" | "year">("year");
export function useBillingInterval(): "month" | "year" {
  return useContext(BillingIntervalContext);
}

// The selected period drives the current offer and its matching purchase link.
export function BillingPeriod({ children }: { children: ReactNode }) {
  const [annual, setAnnual] = useState(true);

  return (
    <div className="group/billing" data-billing={annual ? "annual" : "monthly"}>
      <div className="mt-14 grid grid-cols-[1fr_auto_1fr] items-center gap-3 text-sm sm:text-base font-semibold text-primary dark:text-foreground">
        <span aria-hidden="true" className="justify-self-end">
          Monthly
        </span>
        <Switch checked={annual} onCheckedChange={setAnnual} ariaLabel="Annual" />
        <span aria-hidden="true" className="justify-self-start">
          Annual
        </span>
      </div>
      <BillingIntervalContext.Provider value={annual ? "year" : "month"}>{children}</BillingIntervalContext.Provider>
    </div>
  );
}
