"use client";

import Link from "next/link";
import { AlertTriangle } from "lucide-react";
import { useOutboundRoute } from "@/lib/telephony-api";

/**
 * Tells a new customer before their first campaign that no phone line can dial
 * out yet, from the same check a campaign start uses. A line that is ready, an
 * account on a cloud provider and a check that could not be read show nothing:
 * the campaign's own Start check still decides.
 */
export function PhoneLineNotice() {
    const { data: route } = useOutboundRoute(60_000);
    if (!route || route.ready) return null;
    return (
        <div role="status" className="mt-4 flex items-start gap-2 rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-300">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
            <p className="min-w-0">
                <strong className="font-semibold">Your account can&apos;t make outbound calls yet.</strong>{" "}
                {route.reason || "No phone line is ready to dial out."}{" "}
                You can already build your agent and test it in the browser.{" "}
                <Link href="/settings" prefetch={false} className="font-medium underline underline-offset-4">Open Settings</Link>
            </p>
        </div>
    );
}
