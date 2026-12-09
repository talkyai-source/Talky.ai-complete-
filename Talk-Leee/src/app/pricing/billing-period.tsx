"use client";

import { createContext, useContext, useState, type ReactNode } from "react";
import { Switch } from "@/components/ui/switch";

// The period chosen on this page, for the plan buttons: they carry it to the
// dashboard's plan page. Annual until the visitor switches (the first paint).
const BillingIntervalContext = createContext<"month" | "year">("year");
export function useBillingInterval(): "month" | "year" {
  return useContext(BillingIntervalContext);
}

// This page only: the shared switch is mirrored, so its "on" side (Annual) is the left side.
const MIRRORED = "-scale-x-100";
// This page only: the Monthly state is teal in light and dark mode, and stays teal under the pointer.
const MONTHLY_TEAL = "border-[#0D9488] bg-[#0D9488] hover:bg-[#0D9488]";

// The selected period drives the current offer and its matching purchase link.
export function BillingPeriod({ children }: { children: ReactNode }) {
  const [annual, setAnnual] = useState(true);

  return (
    <div className="group/billing" data-billing={annual ? "annual" : "monthly"}>
      <div className="mt-14 grid grid-cols-[1fr_auto_1fr] items-center gap-3 text-sm sm:text-base font-semibold text-primary dark:text-foreground">
        <span aria-hidden="true" className="justify-self-end">
          Annual
        </span>
        <Switch
          checked={annual}
          onCheckedChange={setAnnual}
          ariaLabel="Annual"
          className={annual ? MIRRORED : `${MIRRORED} ${MONTHLY_TEAL}`}
        />
        <span aria-hidden="true" className="justify-self-start">
          Monthly
        </span>
      </div>
      <BillingIntervalContext.Provider value={annual ? "year" : "month"}>{children}</BillingIntervalContext.Provider>
    </div>
  );
}
