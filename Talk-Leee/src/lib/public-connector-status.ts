import type { Availability } from "@/components/ui/availability-label";

// The ONE place the public site says how open each connector is (owner
// decision O4, defaults by the code). The names are the dashboard's card names
// (src/app/connectors/page.tsx); a test reads that file and compares. Change a
// status here, nowhere else, when the owner confirms production.
export type PublicConnectorStatus = Availability;

export type PublicConnector = {
    /** Exactly as the dashboard card shows it. */
    name: string;
    status: PublicConnectorStatus;
    /** One true sentence of what it does (the dashboard card's own wording). */
    does: string;
    /** What the customer must do. */
    customerMust: string;
};

export const PUBLIC_CONNECTORS: readonly PublicConnector[] = [
    {
        name: "Google Calendar",
        status: "Limited",
        does: "Lets the assistant read your upcoming events and book, change or cancel meetings.",
        customerMust: "Connect Google Calendar under Connectors. Used by the assistant in the dashboard, not by calls.",
    },
    {
        name: "Gmail",
        status: "Limited",
        does: "Lets the assistant read your inbox and send emails from your account. A call can send a follow-up email.",
        customerMust: "Connect Gmail under Connectors. A call sends email only when the campaign has an email action and the caller confirms the address.",
    },
    {
        name: "HubSpot",
        // Not switched on in production: the dashboard card reads "Unavailable".
        // Back to "Available" only when a sign-in from that card works there.
        status: "Limited",
        does: "Logs calls on the matching HubSpot contact, and creates the contact when an email is known.",
        customerMust: "Its card under Connectors shows Unavailable until HubSpot is switched on for the service; contact support to turn it on. With a Business plan or prepaid AI minutes, connect HubSpot and calls are logged when CRM call logging is enabled for your account.",
    },
    {
        name: "Google Drive",
        status: "Limited",
        does: "Lets the assistant list your files and read text files.",
        customerMust: "Connect Google Drive under Connectors. Used by the assistant in the dashboard, not by calls.",
    },
    {
        name: "Salesforce",
        status: "Limited",
        does: "Logs calls as Salesforce Tasks, creates Leads for new callees, and lets Salesforce request a call on an outgoing campaign.",
        customerMust: "Its card appears under Connectors once Salesforce is switched on for the service. With a Business plan or prepaid AI minutes, connect Salesforce and turn on call logging in its settings.",
    },
];
