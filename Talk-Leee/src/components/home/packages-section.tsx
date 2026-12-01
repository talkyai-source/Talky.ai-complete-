"use client";

import { motion, useAnimationControls } from "framer-motion";
import type { Variants } from "framer-motion";
import {
  CalendarDays,
  Check,
  Eye,
  Headphones,
  PhoneCall,
  PhoneIncoming,
  PhoneOutgoing,
  Settings,
  SlidersHorizontal,
  Sparkles,
  Globe,
  Smile,
} from "lucide-react";

export function PackagesSection() {
  const controls = useAnimationControls();

  const gridVariants: Variants = {
    hidden: {},
    show: {
      transition: {
        staggerChildren: 0.14,
        delayChildren: 0.06,
      },
    },
  };

  const cardVariants: Variants = {
    hidden: { opacity: 0, y: 16 },
    show: {
      opacity: 1,
      y: 0,
      transition: {
        duration: 0.35,
        ease: "easeOut",
      },
    },
  };

  return (
    <>
      <section className="bg-cyan-50 dark:bg-black py-16 lg:py-20 px-4 md:px-6 lg:px-8">
        <div className="max-w-7xl mx-auto">
          <div className="text-center max-w-3xl mx-auto mb-10 lg:mb-12 space-y-3">
            <motion.h2
              initial={{ opacity: 0, y: 20 }}
              whileInView={{ opacity: 1, y: 0 }}
              viewport={{ once: true }}
              className="text-3xl md:text-4xl font-bold tracking-tight text-primary dark:text-foreground"
            >
              Choose a Voice for Your Workflow
            </motion.h2>
            <motion.p
              initial={{ opacity: 0, y: 20 }}
              whileInView={{ opacity: 1, y: 0 }}
              viewport={{ once: true }}
              transition={{ delay: 0.1 }}
              className="text-base sm:text-lg font-light text-gray-700 dark:text-muted-foreground"
            >
              <span className="font-semibold">Speech recognition is English only in this release, and there is no language setting.</span>
            </motion.p>
          </div>

          <div className="mx-auto max-w-4xl grid grid-cols-1 sm:grid-cols-2 gap-4">
            {[
              {
                icon: Globe,
                title: "Voices for your campaign",
                description: "Callers hear the voice you choose for the campaign. Speech recognition is English only in this release.",
              },
              {
                icon: Sparkles,
                title: "Authentic brand identity",
                description: "Clone a voice with ElevenLabs (a paid add-on) where it is enabled.",
              },
              {
                icon: Headphones,
                title: "Diverse accents and tones",
                description: "Preview the available voices before choosing one for your campaign.",
              },
              {
                icon: PhoneCall,
                title: "Consistent customer experience",
                description: "Test your selected voice on the inbound and outbound workflows you plan to use.",
              },
            ].map((item) => (
              <div
                key={item.title}
                className="rounded-2xl border border-border/70 bg-transparent backdrop-blur-sm p-6 transition-transform duration-200 ease-out hover:scale-[1.02]"
                style={{
                  backgroundImage: "var(--home-card-gradient)",
                  backgroundSize: "cover",
                  backgroundRepeat: "no-repeat",
                }}
              >
                <div className="flex items-center gap-3">
                  <div className="flex h-10 w-10 items-center justify-center rounded-full border border-border/70 bg-white shadow-sm">
                    <item.icon className="h-5 w-5 text-black" aria-hidden />
                  </div>
                  <div className="text-base font-semibold text-primary dark:text-foreground">{item.title}</div>
                </div>
                <div className="mt-3 text-sm sm:text-base text-gray-700 dark:text-muted-foreground leading-relaxed">
                  {item.description}
                </div>
              </div>
            ))}
          </div>
        </div>
      </section>

      <section id="how-it-works" className="bg-cyan-50 dark:bg-black py-16 lg:py-20 px-4 md:px-6 lg:px-8">
        <div className="max-w-7xl mx-auto">
          <div className="text-center max-w-3xl mx-auto mb-10 lg:mb-12 space-y-3">
            <motion.h2
              initial={{ opacity: 0, y: 20 }}
              whileInView={{ opacity: 1, y: 0 }}
              viewport={{ once: true }}
              className="text-3xl md:text-4xl font-bold tracking-tight text-primary dark:text-foreground"
            >
              How Our AI Voice Agent Platform Works
            </motion.h2>
            <motion.p
              initial={{ opacity: 0, y: 20 }}
              whileInView={{ opacity: 1, y: 0 }}
              viewport={{ once: true }}
              transition={{ delay: 0.1 }}
              className="text-base sm:text-lg font-light text-gray-700 dark:text-muted-foreground"
            >
              <span className="font-semibold">Start Small or Scale Big.</span> Launch one campaign and add more within your plan’s
              limits. With a Business plan or prepaid AI minutes, you can log calls to a connected HubSpot or Salesforce account when call logging is enabled.
            </motion.p>
          </div>

          <motion.div
            variants={gridVariants}
            initial="hidden"
            animate={controls}
            viewport={{ amount: 0.35 }}
            onViewportEnter={() => {
              void controls.start("show");
            }}
            onViewportLeave={() => {
              controls.set("hidden");
            }}
            className="grid grid-cols-1 md:grid-cols-2 gap-4 lg:gap-6"
          >
            {[
              {
                icon: SlidersHorizontal,
                title: "Make AI Agents Your Own",
                points: [
                  "Give the agent your campaign’s approved answers.",
                  "Use your own SIP trunk or request a phone number.",
                  "Design agent behavior with the three-step campaign wizard.",
                  "Refine your script and settings after reviewing calls.",
                ],
              },
              {
                icon: Smile,
                title: "Natural Conversations",
                points: [
                  "AI voice agents that let customers speak naturally, interrupt, and change topics.",
                  "Streaming speech for configured calling workflows.",
                  "Speech recognition is English only in this release.",
                  "Calling availability follows your configuration and service limits.",
                ],
              },
              {
                icon: Eye,
                title: "Always Know What’s Happening",
                points: [
                  "Stay in control with Call History and captured details.",
                  "Set goals and track performance.",
                  "Review transcripts and, where enabled, recordings.",
                  "Live call status, with transcripts shortly after each call.",
                ],
              },
              {
                icon: Settings,
                title: "Operates Like Software",
                points: [
                  "Manage call volume within your configured limits.",
                  "Choose a campaign persona and its approved actions.",
                  "Duplicate a campaign to reuse its settings.",
                  "Review completed calls in Call History.",
                ],
              },
            ].map((item) => (
              <motion.div
                key={item.title}
                variants={cardVariants}
                className="rounded-2xl border border-border/70 bg-transparent backdrop-blur-sm p-6 transition-transform duration-200 ease-out hover:scale-[1.02]"
                style={{
                  backgroundImage: "var(--home-card-gradient)",
                  backgroundSize: "cover",
                  backgroundRepeat: "no-repeat",
                }}
              >
                <div className="flex items-center gap-3">
                  <div className="flex h-10 w-10 items-center justify-center rounded-full border border-border/70 bg-white shadow-sm">
                    <item.icon className="h-5 w-5 text-black" aria-hidden />
                  </div>
                  <div className="text-lg font-semibold text-primary dark:text-foreground">{item.title}</div>
                </div>
                <ul className="mt-4 space-y-2">
                  {item.points.map((point) => (
                    <li key={point} className="flex items-start gap-2.5">
                      <Check className="mt-[2px] h-4 w-4 shrink-0 text-gray-900 dark:text-foreground" aria-hidden />
                      <span className="text-sm sm:text-base text-gray-700 dark:text-muted-foreground leading-relaxed">
                        {point}
                      </span>
                    </li>
                  ))}
                </ul>
              </motion.div>
            ))}
          </motion.div>
        </div>
      </section>

      <section id="use-cases" className="bg-cyan-50 dark:bg-black py-16 lg:py-20 px-4 md:px-6 lg:px-8">
        <div className="max-w-7xl mx-auto">
          <div className="text-center max-w-3xl mx-auto mb-10 lg:mb-12 space-y-3">
            <motion.h2
              initial={{ opacity: 0, y: 20 }}
              whileInView={{ opacity: 1, y: 0 }}
              viewport={{ once: true }}
              className="text-3xl md:text-4xl font-bold tracking-tight text-primary dark:text-foreground"
            >
              Use Cases for AI Call Automation
            </motion.h2>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4 lg:gap-6 max-w-5xl mx-auto">
            {[
              {
                icon: PhoneOutgoing,
                title: "Outbound Calls",
                description:
                  "Call contacts from an outbound campaign within its calling hours. Review outcomes and captured answers in Call History.",
              },
              {
                icon: PhoneIncoming,
                title: "Inbound Calls",
                description:
                  "When inbound calling is enabled, answer calls on an assigned number and record the caller’s request.",
              },
            ].map((item) => (
              <div
                key={item.title}
                className="rounded-2xl border border-border/70 bg-transparent backdrop-blur-sm p-6 transition-transform duration-200 ease-out hover:scale-[1.02]"
                style={{
                  backgroundImage: "var(--home-card-gradient)",
                  backgroundSize: "cover",
                  backgroundRepeat: "no-repeat",
                }}
              >
                <div className="flex items-center gap-3">
                  <div className="flex h-10 w-10 items-center justify-center rounded-full border border-border/70 bg-white shadow-sm">
                    <item.icon className="h-5 w-5 text-black" aria-hidden />
                  </div>
                  <div className="text-lg font-semibold text-primary dark:text-foreground">{item.title}</div>
                </div>
                <div className="mt-2 text-sm sm:text-base text-gray-700 dark:text-muted-foreground leading-relaxed">{item.description}</div>
              </div>
            ))}
          </div>

          <div className="mt-10 max-w-5xl mx-auto text-center">
            <div className="text-xl font-semibold text-primary dark:text-foreground">Personalize Every Conversation</div>
            <div className="mt-2 text-sm sm:text-base text-gray-700 dark:text-muted-foreground leading-relaxed">
              Use Talk-Lee’s AI voice agents to deliver natural conversations, each introduced as an AI.
            </div>
          </div>

          <div className="mt-10 grid grid-cols-1 lg:grid-cols-3 gap-4 lg:gap-6 max-w-6xl mx-auto">
            {[
              {
                icon: CalendarDays,
                title: "Capture Scheduling Requests",
                description:
                  "AI voice agents note the time a caller prefers on incoming calls, and schedule callbacks on outgoing campaigns.",
                points: [
                  "Callbacks on outgoing campaigns",
                  "Incoming requests noted for your team",
                ],
              },
              {
                icon: Headphones,
                title: "Automate Customer Support Inquiries",
                description: "Configure inbound call handling using approved information and your account and provider limits.",
                points: [
                  "Configured hours and call limits",
                  "Log calls to a connected HubSpot or Salesforce account with a Business plan or prepaid AI minutes when call logging is enabled",
                  "Add .md or .txt support documents to the Knowledge Base",
                ],
              },
              {
                icon: PhoneCall,
                title: "Cold Calling for Sales Teams",
                description:
                  "Put sales on autopilot with AI voice agents that qualify leads, follow up, and schedule callbacks on outgoing calls.",
                points: ["Automated follow‑ups", "Lead qualification on autopilot", "Calls within your plan’s limits"],
              },
            ].map((item) => (
              <div
                key={item.title}
                className="rounded-2xl border border-border/70 bg-transparent backdrop-blur-sm p-6 transition-transform duration-200 ease-out hover:scale-[1.02]"
                style={{
                  backgroundImage: "var(--home-card-gradient)",
                  backgroundSize: "cover",
                  backgroundRepeat: "no-repeat",
                }}
              >
                <div className="flex items-center gap-3">
                  <div className="flex h-10 w-10 items-center justify-center rounded-full border border-border/70 bg-white shadow-sm">
                    <item.icon className="h-5 w-5 text-black" aria-hidden />
                  </div>
                  <div className="text-lg font-semibold text-primary dark:text-foreground">{item.title}</div>
                </div>
                <div className="mt-2 text-sm sm:text-base text-gray-700 dark:text-muted-foreground leading-relaxed">
                  {item.description}
                </div>
                <ul className="mt-4 space-y-2">
                  {item.points.map((point) => (
                    <li key={point} className="flex items-start gap-2.5">
                      <Check className="mt-[2px] h-4 w-4 shrink-0 text-gray-900 dark:text-foreground" aria-hidden />
                      <span className="text-sm text-gray-700 dark:text-muted-foreground leading-relaxed">{point}</span>
                    </li>
                  ))}
                </ul>
              </div>
            ))}
          </div>
        </div>
      </section>
    </>
  );
}
