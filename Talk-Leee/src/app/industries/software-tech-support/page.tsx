import type { Metadata } from "next";
import Link from "next/link";
import { Navbar } from "@/components/home/navbar";
import { Footer } from "@/components/home/footer";
import { Button } from "@/components/ui/button";
import { pageTitle } from "@/lib/site-metadata";

export const metadata: Metadata = {
  title: pageTitle("AI Voice Agents for Software Support"),
  description:
    "Answer routine support calls for software companies from approved information and collect problem details for your technical team. A transfer to a person works only when it is set up.",
};

export default function SoftwareTechSupportIndustryPage() {
  const accentCardClassName =
    "group rounded-2xl border border-border/70 bg-transparent backdrop-blur-sm p-6 shadow-sm transition-[transform,filter,border-color,box-shadow] duration-200 ease-out hover:-translate-y-0.5 hover:after:absolute hover:after:inset-x-0 hover:after:top-full hover:after:box-content hover:after:h-0.5 hover:after:border-transparent hover:after:[border-bottom-width:inherit] hover:after:content-[''] hover:brightness-[1.02] hover:border-border hover:shadow-md";
  const accentCardStyle = {
    backgroundImage: "var(--home-card-gradient)",
    backgroundSize: "cover",
    backgroundRepeat: "no-repeat",
  } as const;

  const eyebrowClassName =
    "text-xs sm:text-sm font-semibold uppercase tracking-[0.2em] text-blue-600 dark:text-blue-400";
  const headingClassName = "text-2xl md:text-3xl font-semibold text-primary dark:text-foreground";
  const cardTitleClassName = "text-lg md:text-xl font-semibold text-primary dark:text-foreground";
  const bodyClassName =
    "mt-4 text-sm sm:text-base md:text-lg text-gray-700 dark:text-muted-foreground leading-relaxed";
  const cardBodyClassName = "mt-3 text-sm sm:text-base text-gray-700 dark:text-muted-foreground leading-relaxed";
  const buttonSizeClassName = "rounded-full min-h-12 sm:min-h-14 h-auto whitespace-normal text-center max-w-full px-8 sm:px-10 text-sm sm:text-base font-semibold";
  const primaryButtonClassName = `${buttonSizeClassName} bg-blue-600 hover:bg-blue-700 text-white`;
  const outlineButtonClassName = `${buttonSizeClassName} bg-blue-950 hover:bg-blue-950 text-white hover:text-white border-blue-950 hover:border-blue-950 dark:bg-blue-900 dark:hover:bg-blue-900 dark:text-white dark:hover:text-white dark:border-blue-900 dark:hover:border-blue-900`;

  const supportChallengeBullets = [
    "Answers from approved information",
    "Fewer routine calls for your team",
    "Setup and feature questions answered",
    "Requests captured for review",
    "Configured business hours",
    "Answers from your support documents",
  ];

  const supportChallengeStats = [
    { value: "Enquiry", label: "Intake" },
    { value: "Configured", label: "Hours" },
    { value: "Call", label: "History" },
  ];

  const differenceAreas = [
    {
      title: "AI SaaS Customer Support",
      description:
        "Answer common product, account, billing and subscription questions from approved information.",
    },
    {
      title: "AI Tech Support Automation",
      description:
        "Use approved troubleshooting information and collect problem details for your technical team to review.",
    },
    {
      title: "AI Voice Agents for SaaS",
      description:
        "Use approved answers for routine questions and capture requests for review. Live transfer to a person is available when it is set up for the campaign.",
    },
    {
      title: "AI Onboarding Support Automation",
      description:
        "Answer setup, feature and first-use questions from new customers, using your approved knowledge.",
    },
    {
      title: "AI Call Automation for Tech",
      description:
        "Manage configured incoming calls and collect the caller’s request for your team to review.",
    },
  ];

  const teamGains = [
    {
      title: "Fewer Routine Calls",
      description: "Answer common questions from approved information before they reach your support team.",
    },
    {
      title: "Faster Resolution",
      description: "Use approved support information to answer routine questions.",
    },
    {
      title: "Easier Onboarding",
      description: "Answer setup and feature questions so new users can get started.",
    },
    {
      title: "Better Call Support",
      description: "Answer routine calls from approved information while your team focuses on important conversations.",
    },
    {
      title: "Consistent Service",
      description: "Give the agent approved support documents to use when answering questions.",
    },
    {
      title: "Clear Limits",
      description: "Handle customer calls within your account call limits and your plan or Pay as you go minutes.",
    },
  ];

  const audiences = [
    {
      title: "For SaaS Startups",
      description:
        "Answer routine support calls from approved information before you build a large support team.",
    },
    {
      title: "For Growing Software Companies",
      description:
        "Answer routine calls within your account call limits as your customer base grows.",
    },
    {
      title: "For B2B Technology Providers",
      description: "Answer routine business customer calls and record specialized requests for the right team to review.",
    },
    {
      title: "For Larger Software Teams",
      description:
        "Give consistent approved answers on routine calls and record requests for your teams to review.",
    },
  ];

  const callSteps = [
    {
      title: "Listen",
      description: "AI understands what the customer is asking in natural language.",
    },
    {
      title: "Understand",
      description: "The system identifies the customer’s intent and determines the appropriate next step.",
    },
    {
      title: "Assist",
      description: "AI provides answers from approved information, or an enabled action.",
    },
    {
      title: "Connect",
      description: "Complex requests can be captured for your team to review.",
    },
  ];

  const humanTouchPoints = [
    "Natural conversations",
    "Intelligent request recognition",
    "Approved answers and enabled actions",
    "Requests for team review",
    "Configured business hours",
    "Call history to review",
  ];

  const faqs = [
    {
      question: "What can AI automate for a software company?",
      answer:
        "Use approved information for routine technical and onboarding questions, and collect requests for review. Available actions depend on your configuration.",
    },
    {
      question: "Can AI answer calls outside office hours?",
      answer:
        "Yes, within the hours you configure for the campaign. You set when the agent is active and how calls outside them are handled.",
    },
    {
      question: "Can AI voice agents handle technical calls?",
      answer:
        "AI voice agents can use approved information for routine questions and collect problem details for your technical team to review.",
    },
    {
      question: "Can AI help with software onboarding?",
      answer:
        "Yes, from the knowledge you upload. It can explain setup steps and features and answer common questions by phone.",
    },
    {
      question: "Will customers still be able to reach human agents?",
      answer: "Yes. When a transfer is set up for the campaign, the agent can transfer a live call to a person on your list. Otherwise it can collect a request for your team to review; this does not arrange a callback.",
    },
    {
      question: "Is this suitable for growing SaaS companies?",
      answer:
        "It can answer routine calls within your account call limits and your plan or Pay as you go minutes.",
    },
  ];

  return (
    <main className="home-navbar-offset bg-cyan-50 dark:bg-black">
      <Navbar />
      <div className="mx-auto w-full max-w-6xl px-4 md:px-6 lg:px-8 py-16 md:py-20">
        <header className="text-center">
          <h1 className="text-3xl sm:text-4xl md:text-5xl font-bold tracking-tight text-primary dark:text-foreground">
            Smarter Software Support With AI
          </h1>
          <p className="mt-4 text-base sm:text-lg md:text-xl text-gray-700 dark:text-muted-foreground">
            Answer Routine Support Calls
          </p>
          <p className="mt-6 text-sm sm:text-base md:text-lg text-gray-700 dark:text-muted-foreground leading-relaxed max-w-4xl mx-auto">
            Talk-Lee AI helps software companies answer routine support calls from approved information, guide new users, and
            record requests for their team to review.
          </p>
          <div className="mt-8 flex flex-col sm:flex-row items-center justify-center gap-3 sm:gap-4">
            <Button asChild size="lg" className={primaryButtonClassName}>
              <Link href="/book-a-demo">
                Book a Demo
              </Link>
            </Button>
            <Button asChild size="lg" variant="outline" className={outlineButtonClassName}>
              <Link href="/auth/register">
                Get Started
              </Link>
            </Button>
          </div>
          <p className="mt-6 text-sm sm:text-base font-medium text-gray-700 dark:text-muted-foreground">
            Setup depends on your phone line, approved knowledge and campaign.
          </p>
        </header>

        <section className="mt-14">
          <p className={eyebrowClassName}>The Support Challenge</p>
          <h2 className={`mt-3 ${headingClassName}`}>Turn Every Customer Question Into a Quick Solution</h2>
          <p className={bodyClassName}>
            As your customer base grows, so does the pressure on your support team. Repetitive questions, technical
            requests, onboarding issues, and incoming calls can consume valuable hours every day.
          </p>
          <p className={bodyClassName}>
            Talk-Lee AI handles routine conversations automatically while keeping your team available for the issues that
            genuinely need human expertise.
          </p>
          <div className={`mt-8 ${accentCardClassName}`} style={accentCardStyle}>
            <ul className="space-y-2 text-sm sm:text-base text-gray-700 dark:text-muted-foreground">
              {supportChallengeBullets.map((bullet) => (
                <li key={bullet}>&bull; {bullet}</li>
              ))}
            </ul>
          </div>
          <div className="mt-8 grid grid-cols-1 md:grid-cols-3 gap-4">
            {supportChallengeStats.map((stat) => (
              <div key={stat.label} className={`${accentCardClassName} text-center`} style={accentCardStyle}>
                <p className="text-3xl md:text-4xl font-bold tracking-tight text-primary dark:text-foreground">
                  {stat.value}
                </p>
                <p className="mt-3 text-sm sm:text-base text-gray-700 dark:text-muted-foreground">{stat.label}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="mt-14">
          <p className={eyebrowClassName}>Where AI Makes a Difference</p>
          <h2 className={`mt-3 ${headingClassName}`}>One AI Layer Across the Customer Journey</h2>
          <p className={bodyClassName}>
            From customer support to onboarding and technical assistance, AI helps software teams automate interactions
            and deliver faster service.
          </p>
          <div className="mt-8 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
            {differenceAreas.map((area) => (
              <div key={area.title} className={accentCardClassName} style={accentCardStyle}>
                <h3 className={cardTitleClassName}>{area.title}</h3>
                <p className={cardBodyClassName}>{area.description}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="mt-14">
          <p className={eyebrowClassName}>What Your Team Gets Back</p>
          <h2 className={`mt-3 ${headingClassName}`}>Give Your People More Time to Build, Not Repeat</h2>
          <p className={bodyClassName}>
            AI isn&rsquo;t just about answering customers. It&rsquo;s about removing the repetitive work that slows your
            organization down.
          </p>
          <div className="mt-8 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
            {teamGains.map((gain) => (
              <div key={gain.title} className={accentCardClassName} style={accentCardStyle}>
                <h3 className={cardTitleClassName}>{gain.title}</h3>
                <p className={cardBodyClassName}>{gain.description}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="mt-14">
          <p className={eyebrowClassName}>From Sign-Up to Long-Term Success</p>
          <h2 className={`mt-3 ${headingClassName}`}>Keep Customers Moving Forward</h2>
          <p className={bodyClassName}>
            The customer journey doesn&rsquo;t end when someone creates an account. Questions can appear during setup,
            feature adoption, troubleshooting, billing, and everyday product use.
          </p>
          <p className={bodyClassName}>
            Talk-Lee AI provides assistance throughout that journey, helping customers stay productive and giving your
            team greater visibility into where support is needed.
          </p>
        </section>

        <section className="mt-14">
          <p className={eyebrowClassName}>Built for Software Teams</p>
          <h2 className={`mt-3 ${headingClassName}`}>Designed to Fit the Way Your Business Works</h2>
          <p className={bodyClassName}>
            Talk-Lee AI adapts to startups, SaaS companies, and growing technology teams with flexible automation for
            support, onboarding, calls, and customer communication.
          </p>
          <div className="mt-8 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            {audiences.map((audience) => (
              <div key={audience.title} className={accentCardClassName} style={accentCardStyle}>
                <h3 className={cardTitleClassName}>{audience.title}</h3>
                <p className={cardBodyClassName}>{audience.description}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="mt-14">
          <p className={eyebrowClassName}>A Better Way to Handle Customer Calls</p>
          <h2 className={`mt-3 ${headingClassName}`}>Capture the Reason for a Support Call</h2>
          <p className={bodyClassName}>
            When customers call, they shouldn&rsquo;t have to navigate endless menus or explain the same problem multiple
            times.
          </p>
          <p className={bodyClassName}>
            Talk-Lee AI identifies the reason for the call, handles supported requests, gathers relevant information, and
            records requests that need your team&rsquo;s review.
          </p>
          <div className="mt-8 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            {callSteps.map((step) => (
              <div key={step.title} className={accentCardClassName} style={accentCardStyle}>
                <h3 className={cardTitleClassName}>{step.title}</h3>
                <p className={cardBodyClassName}>{step.description}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="mt-14">
          <h2 className={headingClassName}>Intelligent Automation Without Losing the Human Touch</h2>
          <p className={bodyClassName}>
            Talk-Lee AI supports routine call intake and request capture. Your team can review the records and decide
            what follow-up is appropriate.
          </p>
          <div className={`mt-8 ${accentCardClassName}`} style={accentCardStyle}>
            <ul className="space-y-2 text-sm sm:text-base text-gray-700 dark:text-muted-foreground">
              {humanTouchPoints.map((point) => (
                <li key={point}>&bull; {point}</li>
              ))}
            </ul>
          </div>
        </section>

        <section className="mt-14">
          <h2 className={headingClassName}>Frequently Asked Questions</h2>
          <div className="mt-8 grid grid-cols-1 md:grid-cols-2 gap-4">
            {faqs.map((faq) => (
              <div key={faq.question} className={accentCardClassName} style={accentCardStyle}>
                <h3 className={cardTitleClassName}>{faq.question}</h3>
                <p className={cardBodyClassName}>{faq.answer}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="mt-14">
          <div className="rounded-3xl border border-border/70 bg-background/70 dark:bg-white/5 backdrop-blur-sm p-8 md:p-12 text-center shadow-sm transition-[transform,box-shadow,border-color] duration-200 ease-out hover:-translate-y-0.5 hover:after:absolute hover:after:inset-x-0 hover:after:top-full hover:after:box-content hover:after:h-0.5 hover:after:border-transparent hover:after:[border-bottom-width:inherit] hover:after:content-[''] hover:shadow-md hover:border-border">
            <h2 className={headingClassName}>Ready to Build a Smarter Support Experience?</h2>
            <p className="mt-4 text-sm sm:text-base md:text-lg text-gray-700 dark:text-muted-foreground leading-relaxed max-w-3xl mx-auto">
              Give customers faster answers and give your team more time to focus on what matters.
            </p>
            <div className="mt-8 flex flex-col sm:flex-row items-center justify-center gap-3 sm:gap-4">
              <Button asChild size="lg" className={primaryButtonClassName}>
                <Link href="/auth/register">
                  Get Started
                </Link>
              </Button>
              <Button asChild size="lg" variant="outline" className={outlineButtonClassName}>
                <Link href="/book-a-demo">
                  Book a Demo
                </Link>
              </Button>
              <Button asChild size="lg" variant="outline" className={outlineButtonClassName}>
                <Link href="/pricing">
                  View Pricing
                </Link>
              </Button>
            </div>
          </div>
        </section>
      </div>
      <Footer />
    </main>
  );
}
