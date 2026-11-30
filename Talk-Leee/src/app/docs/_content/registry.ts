// The documentation page registry: the single source for the sidebar, the
// index page, the static params of /docs/[slug], the sitemap entries and
// the registry test. `file` is a markdown file in this folder (the leading
// underscore keeps the folder out of routing). Order is the reading order.
export interface DocsPage {
  slug: string;
  title: string;
  description: string;
  file: string;
}

export const DOCS_INDEX_TITLE = "Talk-Lee Documentation";
export const DOCS_INDEX_DESCRIPTION =
  "Step-by-step guidance for using the Talk-Lee web application: campaigns, contacts, inbound calls, Call History, billing, settings and more.";

export const docsPages: DocsPage[] = [
  {
    slug: "getting-started",
    title: "Getting Started",
    description:
      "What is available before you sign in, how to create an account and sign in, and how to find your way around the dashboard.",
    file: "getting-started.md",
  },
  {
    slug: "outbound-campaigns",
    title: "Outbound Campaigns",
    description:
      "Create and manage outbound campaigns, add documents to its Knowledge Base, and test the agent before launch.",
    file: "outbound-campaigns.md",
  },
  {
    slug: "contacts",
    title: "Contacts",
    description: "Upload contacts by CSV or from Salesforce, add one contact, format phone numbers, and see the Do-Not-Call list (account administrators change it).",
    file: "contacts.md",
  },
  {
    slug: "inbound",
    title: "Inbound Campaigns",
    description: "Set up an AI agent to answer incoming calls, manage inbound campaigns, and test them.",
    file: "inbound.md",
  },
  {
    slug: "calls-and-recordings",
    title: "Call History and Recordings",
    description: "Review transcripts and summaries in Call History, listen to saved audio in Recordings, and explore Analytics.",
    file: "calls-and-recordings.md",
  },
  {
    slug: "follow-ups",
    title: "Follow-ups",
    description: "Notifications, Agent Reviews and assistant actions that follow up on your calls.",
    file: "follow-ups.md",
  },
  {
    slug: "connectors",
    title: "Connectors",
    description: "Connect, reconnect and disconnect external services such as CRM providers.",
    file: "connectors.md",
  },
  {
    slug: "ai-options",
    title: "AI Options",
    description: "Account-level AI, voice and model settings, voice tuning, and latency benchmarking.",
    file: "ai-options.md",
  },
  {
    slug: "billing",
    title: "Billing and Usage",
    description: "Review your plan and usage, buy top-ups of AI minutes, change plan, and find invoices.",
    file: "billing.md",
  },
  {
    slug: "settings-and-security",
    title: "Settings and Security",
    description:
      "Your account security, and the profile, devices, telephony and recording settings.",
    file: "settings-and-security.md",
  },
  {
    slug: "workflows",
    title: "Recommended End-to-End Workflow",
    description: "The recommended order of steps for a new outbound campaign and for a new inbound agent.",
    file: "workflows.md",
  },
  {
    slug: "troubleshooting",
    title: "Troubleshooting",
    description: "Quick fixes for common problems, and what to have ready when you contact support.",
    file: "troubleshooting.md",
  },
  {
    slug: "glossary",
    title: "Glossary",
    description: "The terms used across Talk-Lee and what they mean.",
    file: "glossary.md",
  },
];

export function findDocsPage(slug: string): DocsPage | undefined {
  return docsPages.find((page) => page.slug === slug);
}
