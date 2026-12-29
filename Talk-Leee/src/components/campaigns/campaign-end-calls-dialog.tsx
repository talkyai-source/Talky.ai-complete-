"use client";

/**
 * The question before Pause or Stop. Both hang up the campaign's live calls at
 * once, so the person sees how many calls that is and can still say no.
 * (The command bar asks its own question for "all active campaigns".)
 */
import { useRef, useState } from "react";

import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { dashboardApi, type Campaign } from "@/lib/dashboard-api";

type EndCallsAction = "pause" | "stop";
type EndCallsTarget = Pick<Campaign, "id" | "name">;
/** undefined = still counting, null = the count could not be read. */
type LiveCalls = number | null | undefined;
type Question = { action: EndCallsAction; targets: EndCallsTarget[]; live: LiveCalls; answer: (yes: boolean) => void };

const COUNT_AT_MOST = 10;

async function countLiveCalls(targets: EndCallsTarget[]): Promise<number | null> {
    if (targets.length > COUNT_AT_MOST) return null;
    try {
        const answers = await Promise.all(targets.map((target) => dashboardApi.getCampaign(target.id)));
        let total = 0;
        for (const answer of answers) {
            const live = answer.progress?.live_calls;
            if (typeof live !== "number") return null;
            total += live;
        }
        return total;
    } catch {
        return null;
    }
}

export function endCallsText(action: EndCallsAction, live: LiveCalls): string {
    const calls = live === undefined ? "Checking for live calls…"
        : live === null ? "Any call in progress will be cut off now."
            : live === 0 ? "No call is live right now."
                : live === 1 ? "1 live call will be cut off now."
                    : `${live} live calls will be cut off now.`;
    const after = action === "pause" ? "No new calls go out until you resume." : "No new calls go out until you start again.";
    return `${calls} ${after}`;
}

/** `ask` resolves true when the person confirms, false when they say no. */
export function useEndCallsQuestion() {
    const [question, setQuestion] = useState<Question | null>(null);
    const latest = useRef(0);

    function ask(action: EndCallsAction, targets: EndCallsTarget[]): Promise<boolean> {
        const number = ++latest.current;
        void countLiveCalls(targets).then((live) => {
            // A count that arrives after the answer belongs to no open question.
            if (latest.current === number) setQuestion((current) => (current ? { ...current, live } : current));
        });
        return new Promise((resolve) => {
            setQuestion({ action, targets, live: undefined, answer: resolve });
        });
    }

    function reply(yes: boolean) {
        question?.answer(yes);
        setQuestion(null);
    }

    return { question, ask, reply };
}

export function CampaignEndCallsDialog({ dialog }: { dialog: ReturnType<typeof useEndCallsQuestion> }) {
    const { question, reply } = dialog;
    const verb = question?.action === "stop" ? "Stop" : "Pause";
    const many = (question?.targets.length ?? 0) > 1;
    return (
        <ConfirmDialog
            open={question !== null}
            onOpenChange={(open) => { if (!open) reply(false); }}
            title={many ? `${verb} ${question?.targets.length} campaigns?` : `${verb} "${question?.targets[0]?.name ?? ""}"?`}
            description=""
            warningText={question ? endCallsText(question.action, question.live) : ""}
            confirmLabel={many ? `${verb} campaigns` : `${verb} campaign`}
            onConfirm={() => reply(true)}
        />
    );
}
