import { BarChart3, Bot, Megaphone, Mic, PhoneCall, Settings, Target, Users } from "lucide-react";

const services = [
  {
    icon: PhoneCall,
    title: "Calls at Once",
    description: "Your plan sets how many calls can run at once, within your campaign and provider limits.",
  },
  {
    icon: Users,
    title: "Knowledge Base",
    description: "Upload .md or .txt files so agents speak with your latest, accurate information.",
  },
  {
    icon: Bot,
    title: "AI Builder",
    description: "Three-step campaign wizard to set agent behavior and knowledge without writing code.",
  },
  {
    icon: Mic,
    title: "White‑Label Program",
    description: "Reselling Talk-Lee AI under your own brand is planned and not available yet. Contact us to register your interest.",
  },
  {
    icon: Settings,
    title: "Requests for Your Team",
    description: "Collect caller requests for review. Transfer needs set-up: approved numbers on outgoing calls; on incoming calls, transfer switched on, a destination on the approved list and a two-way line. An answer is not guaranteed.",
  },
  {
    icon: BarChart3,
    title: "Detailed Reports",
    description: "Review recordings where enabled, transcripts and Analytics charts per campaign.",
  },
  {
    icon: Target,
    title: "Focus on Priorities",
    description: "Let AI handle repetitive calls so your team can focus on impact.",
  },
  {
    icon: Megaphone,
    title: "Outbound Campaigns",
    description: "Import leads for outbound campaigns. With a Business plan or prepaid AI minutes, you can log calls to a connected HubSpot or Salesforce account when call logging is enabled.",
  },
];

export function FeaturesSection() {
  return (
    <section id="services" className="bg-cyan-50 dark:bg-black py-24 px-4 md:px-6 lg:px-8">
      <div className="max-w-7xl mx-auto">
        <div className="text-center max-w-3xl mx-auto mb-16 space-y-4">
          <h2 className="text-3xl md:text-4xl font-bold tracking-tight text-gray-950 dark:text-foreground">
            Talk-Lee AI — The Complete Platform for Automated Phone Calls
          </h2>
          <p className="text-base sm:text-lg font-light text-gray-700 dark:text-muted-foreground">
            Talk-Lee AI is the all‑in‑one platform to automate and scale phone calls with intelligent voice agents.
          </p>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-6 sm:gap-8">
          {services.map((service) => (
            // The card lifts on hover and carries the strip that keeps the pointer on it (see components/ui/card.tsx).
            // "home-services-card" clips its content (globals.css), and would clip that strip too, so it now sits on the
            // wrapper inside: the card keeps the border, the shadow and the card background; the wrapper keeps the padding,
            // the clipping at the card's inner edge and the colour that sweeps in on hover (shown whenever the card is hovered).
            <div
              key={service.title}
              className="group h-full rounded-2xl border border-gray-200 bg-transparent bg-(image:--home-card-gradient) bg-cover bg-no-repeat shadow-sm transition-[transform,filter,border-color,box-shadow] duration-200 ease-out hover:-translate-y-0.5 hover:after:absolute hover:after:inset-x-0 hover:after:top-full hover:after:box-content hover:after:h-[calc((2px-0.5%)/1.01)] hover:after:border-transparent hover:after:[border-bottom-width:inherit] hover:after:content-[''] hover:scale-[1.01] hover:brightness-[1.02] hover:border-gray-200 hover:shadow-md dark:border-border/70"
            >
              <div className="home-services-card bg-none! h-full rounded-[calc(1rem-1px)] p-8 before:rounded-2xl! group-hover:before:opacity-100! group-hover:before:[transform:translate3d(0,0,0)]!">
              <div className="mb-6 flex items-center justify-start">
                <div className="flex h-12 w-12 items-center justify-center rounded-full border border-gray-200 bg-white shadow-sm transition-[background-color,border-color] duration-200 ease-out group-hover:bg-gray-100 dark:border-border/70 dark:bg-white dark:group-hover:bg-gray-100">
                  <service.icon className="h-6 w-6 text-black" aria-hidden />
                </div>
              </div>
              <h3 className="text-lg sm:text-xl font-bold text-gray-950 dark:text-foreground transition-colors duration-200 ease-out">
                {service.title}
              </h3>
              <p className="mt-2 text-sm sm:text-base font-light leading-relaxed text-gray-700 dark:text-muted-foreground">
                {service.description}
              </p>
              </div>
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}
