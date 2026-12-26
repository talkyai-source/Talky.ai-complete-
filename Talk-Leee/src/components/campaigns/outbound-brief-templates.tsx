import { useId, useRef } from "react";
import { ChevronDown, ListChecks } from "lucide-react";
import type { CampaignBriefDraft } from "@/lib/campaign-brief";
import { PERSONAS } from "@/lib/campaign-personas";
import type { PersonaType } from "@/lib/dashboard-api";

export const outboundSummaries: Record<PersonaType, string> = {
    lead_gen: "Qualify an inquiry and find out what the person needs.",
    customer_support: "Follow up on a request or confirm attendance.",
    receptionist: "Return a call and take a message for your team.",
};

type Template = {
    title: string;
    persona: PersonaType;
    objective: string;
    role: string;
    guidance: string;
};

const templates: Template[] = [
    {
        title: "Qualify an inquiry",
        persona: "lead_gen",
        objective: "Find out what the person needs and whether they want a follow-up.",
        role: "Person who requested information",
        guidance: "Ask what they need and when. If they want to speak with the team, ask how they prefer to be contacted. Leave any quote or commitment to the team.",
    },
    {
        title: "Confirm attendance",
        persona: "customer_support",
        objective: "Ask whether the registered attendee still plans to attend.",
        role: "Registered attendee",
        guidance: "Use the event details the team provided. If attendance is uncertain or plans have changed, ask what the team should follow up on. Leave changes to the team.",
    },
    {
        title: "Return an appointment request",
        persona: "receptionist",
        objective: "Ask which day and time the person prefers for their appointment.",
        role: "Person who requested an appointment",
        guidance: "Ask for a preferred time and an alternative. Repeat them back and explain that the team must confirm availability. Never say a slot is booked or reserved.",
    },
];

type Props = {
    persona: PersonaType;
    brief: CampaignBriefDraft;
    guidance: string;
    onChoose: (template: Template) => void;
};

export function OutboundBriefTemplates({ persona, brief, guidance, onChoose }: Props) {
    const details = useRef<HTMLDetailsElement>(null);
    const prefix = useId();
    const current = templates.find((item) =>
        item.persona === persona && item.objective === brief.opening_objective
        && item.role === brief.decision_maker_role && item.guidance === guidance,
    );
    // Only replace our own unedited text. This also protects a restored draft.
    if (brief.approved_next_actions.length || (!current && (
        brief.opening_objective || brief.decision_maker_role || guidance
    ))) return null;

    function choose(item: Template) {
        onChoose(item);
        const panel = details.current;
        if (panel) {
            panel.open = false;
            panel.querySelector("summary")?.focus();
        }
    }

    return (
        <details ref={details} className="group rounded-xl border border-emerald-700/20 bg-emerald-50/50 dark:bg-emerald-950/20">
            <summary
                data-outbound-template=""
                className="flex cursor-pointer list-none items-center gap-2 rounded-xl px-3 py-3 text-sm font-medium text-emerald-900 focus-visible:outline-2 dark:text-emerald-200 [&::-webkit-details-marker]:hidden"
            >
                <ListChecks className="size-4 shrink-0" aria-hidden="true" />
                {current ? (
                    <span className="min-w-0 font-semibold [overflow-wrap:anywhere]">
                        <span className="mr-2 hidden font-normal sm:inline">Template</span>
                        {current.title}
                    </span>
                ) : "Start with a template"}
                <ChevronDown className="ml-auto size-4 shrink-0 group-open:rotate-180" aria-hidden="true" />
            </summary>
            <div className="space-y-2 px-3 pb-3">
                <p className="text-sm text-muted-foreground">
                    Choose a persona and an editable brief. Your other settings stay the same.
                </p>
                {templates.map((item) => (
                    <button
                        key={item.persona}
                        type="button"
                        aria-label={item.title}
                        aria-describedby={`${prefix}-${item.persona}`}
                        aria-pressed={current === item}
                        onClick={() => choose(item)}
                        className="block w-full rounded-lg border bg-background p-3 text-left text-sm hover:border-emerald-600 aria-pressed:border-emerald-600"
                    >
                        <span className="font-semibold">{item.title}</span>
                        <span id={`${prefix}-${item.persona}`} className="text-muted-foreground">
                            <span className="block text-xs sm:ml-2 sm:inline">
                                {PERSONAS.find((p) => p.value === item.persona)?.title}
                            </span>
                            {" "}
                            <span className="mt-1 block">{item.objective}</span>
                        </span>
                    </button>
                ))}
                <p className="text-xs text-muted-foreground">
                    You can switch templates until you edit the brief. Your team confirms any appointment.
                </p>
            </div>
        </details>
    );
}
