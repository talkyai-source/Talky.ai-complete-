"use client";

import Link from "next/link";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowRight, CheckCircle2, Loader2, LockKeyhole, RefreshCw } from "lucide-react";
import { useAuth } from "@/lib/auth-context";
import { isApiClientError } from "@/lib/http-client";
import { takeSignInEnded } from "@/lib/sign-in-ended";
import { confirmDeal, dealDate, dealError, dealRefused, requestCodeReview, type Confirmation, type DealAccount } from "@/lib/appsumo";
import { DealBalance, DealLimits, useDealAccount } from "@/components/billing/appsumo-card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { signInHref, signUpHref } from "@/app/auth/register/register-next";
import { useDealOffer } from "./landing";

const RETURN_PATH = "/appsumo/";
const CLOSED: [string, string] = ["New activations are paused", "Your AppSumo purchase stays valid. Open it again when activations reopen, or contact support if you need it sooner."];
const EXPIRED = "Your confirmation expired. Return to your purchase in AppSumo and choose Redeem again.";
const results: Record<string, [string, string]> = {
  closed: CLOSED,
  invalid: ["We couldn’t verify the link", "Return to your purchases in AppSumo and select Redeem again in this browser."],
  missing: ["This link has no license", "The link may have been used or expired. Open the purchase in AppSumo and select Redeem again."],
  cancelled: ["Activation cancelled", "You can return to your AppSumo purchase whenever you’re ready to continue."],
  pending: ["Your license is still being verified", "Wait a few minutes, then open your purchase in AppSumo and select Redeem again. Contact support if this keeps happening."],
  bound: ["This license is already linked", "Sign in to the original workspace to see your minutes. Contact support if you need help finding it."],
  unavailable: ["Activation is temporarily unavailable", "Try again from your AppSumo purchase in a few minutes. If you already linked the license, check Billing."],
};

function Heading({ title, children }: { title: string; children: ReactNode }) {
  return <div className="space-y-2">
    <h2 className="text-2xl font-semibold tracking-tight">{title}</h2>
    <div className="text-sm leading-6 text-muted-foreground">{children}</div>
  </div>;
}

function Loading() {
  return <p role="status" className="flex items-center gap-2 text-sm">
    <Loader2 aria-hidden className="size-4 animate-spin motion-reduce:animate-none" /> Checking your workspace…
  </p>;
}

function Steps({ current }: { current: 1 | 2 | 3 }) {
  return <ol aria-label="Activation progress" className="flex items-center justify-between gap-2 text-xs font-medium">
    {["Sign in", "Confirm", "Ready"].map((step, i) => <li key={step}
      aria-current={current === i + 1 ? "step" : undefined}
      className={"flex items-center gap-1.5 " + (i + 1 <= current ? "text-foreground" : "text-muted-foreground")}>
      {i + 1 < current
        ? <CheckCircle2 aria-label="Completed" className="size-5 text-emerald-700 dark:text-emerald-400" />
        : <span aria-hidden className={"flex size-5 items-center justify-center rounded-full border " +
          (i + 1 === current ? "border-primary bg-primary text-primary-foreground" : "")}>{i + 1}</span>}
      {step}
    </li>)}
  </ol>;
}

function BillingLink() {
  return <Button asChild variant="outline"><Link href="/billing/">View billing</Link></Button>;
}

function SignIn({ recent = false }: { recent?: boolean }) {
  return <>
    <Steps current={1} />
    <Heading title={recent ? "Sign in again to confirm" : "Choose your Talk-Lee account"}>
      {recent
        ? "For your protection, use a recent sign-in to change the calling plan for this workspace."
        : "Sign in to the workspace you want to use or create a new account. You’ll review the tier and workspace before linking. No payment card is required."}
    </Heading>
    <div className="flex flex-col gap-3 sm:flex-row">
      <Button asChild><Link href={signInHref(RETURN_PATH)} prefetch={false}>Sign in <ArrowRight aria-hidden /></Link></Button>
      {!recent && <Button asChild variant="outline"><Link href={signUpHref(RETURN_PATH)} prefetch={false}>Create an account</Link></Button>}
    </div>
    <p className="flex items-start gap-2 text-xs leading-5 text-muted-foreground">
      <LockKeyhole className="mt-0.5 size-4 shrink-0" aria-hidden />
      Use this browser for the whole process. A redemption link can only be confirmed once.
    </p>
  </>;
}

function PrepaidEnabled({ children }: { children?: ReactNode }) {
  return <>
    <Heading title="Prepaid calling is enabled">Calls use your purchased minutes. See how many are left in Billing. Previously blocked calls stay stopped.</Heading>
    {children}
    <div><BillingLink /></div>
  </>;
}

export function Activation({ result }: { result: string }) {
  const { user, status, profileReadError, refreshUser } = useAuth();
  const settled = status !== "loading" && status !== "uninitialized";
  const offer = useDealOffer(!user && settled && !result);
  // An ended sign-in leaves a marker in this tab (the sign-in page reads the same one). It is
  // written when the profile read is refused, so it is looked for once that read has settled.
  const signedOut = settled && !user;
  const [signInEnded, setSignInEnded] = useState(false);
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- the marker lives in sessionStorage, readable only after the profile read.
    if (signedOut && takeSignInEnded()) setSignInEnded(true);
  }, [signedOut]);
  const notice = Object.prototype.hasOwnProperty.call(results, result) ? results[result] : undefined;
  if (notice) return <>
    <Heading title={notice[0]}>{notice[1]}</Heading>
    <div className="flex flex-wrap gap-3">{user ? <BillingLink /> :
      <Button asChild variant="outline"><Link href={signInHref("/billing/")}>Sign in to Billing</Link></Button>}
      <Button asChild variant="ghost"><Link href="/contact">Contact support</Link></Button>
    </div>
  </>;
  if (!settled) return <Loading />;
  const anonymous = isApiClientError(profileReadError) && (profileReadError.status === 401 || profileReadError.code === "unauthorized");
  if (profileReadError && !anonymous && !user) return <>
    <Heading title="We couldn’t load your account">Check your connection and try again before you continue.</Heading>
    <Button onClick={() => void refreshUser()}>Try again</Button>
  </>;
  if (!user) {
    // A buyer without an account must not create one for an activation the server would refuse.
    if (offer.isLoading) return <Loading />;
    if (offer.data?.open === false) return <>
      <Heading title={CLOSED[0]}>{CLOSED[1]}</Heading>
      <div className="flex flex-wrap gap-3">
        <Button asChild variant="outline"><Link href={signInHref("/billing/")}>Sign in to Billing</Link></Button>
        <Button asChild variant="ghost"><Link href="/contact">Contact support</Link></Button>
      </div>
    </>;
    return <>
      {signInEnded && <p id="sign-in-ended-line" className="text-sm text-amber-700 dark:text-amber-300">
        Your sign-in has ended. Please sign in again to continue.
      </p>}
      <SignIn />
    </>;
  }
  if (!user.tenant_id || !user.id || user.role !== "tenant_admin") return <>
    <Heading title="A workspace administrator is needed">Sign in as the verified admin for the workspace where you want to use this license.</Heading>
    <Button asChild><Link href={signInHref(RETURN_PATH)} prefetch={false}>Switch account</Link></Button>
  </>;
  const scope = user.tenant_id + ":" + user.id;
  return <Workspace key={scope} scope={scope} email={user.email} />;
}

function CodeEntry({ account, disabled, onReview }: {
  account: DealAccount;
  disabled: boolean;
  onReview: () => Promise<unknown>;
}) {
  const field = useRef<HTMLInputElement>(null);
  const alive = useRef(true);
  const submitting = useRef(false);
  const [checking, setChecking] = useState(false);
  const [message, setMessage] = useState("");
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);

  async function review() {
    if (disabled || submitting.current || !field.current) return;
    const code = field.current.value.trim();
    if (!/^TL[A-Z2-7]{32}$/.test(code)) {
      setMessage("Paste the full code from your purchase, including the letters TL.");
      field.current.focus();
      return;
    }
    field.current.value = "";
    submitting.current = true;
    setChecking(true);
    setMessage("");
    try {
      await requestCodeReview(account.tenant_id, code, () => alive.current);
      if (alive.current) await onReview();
    } catch (error) {
      if (alive.current) setMessage(dealError(error));
    } finally {
      submitting.current = false;
      if (alive.current) setChecking(false);
    }
  }

  return <>
    <Steps current={2} />
    {account.prepaid_resumed && <p role="status" className="rounded-xl bg-muted/70 p-4 text-sm leading-6">
      Prepaid calling is enabled for this workspace. Enter a code only if you made a new purchase.
      {" "}<Link className="font-medium underline underline-offset-4" href="/billing/">View billing</Link>
    </p>}
    <Heading title="Enter your AppSumo code">
      {account.pending_problem ? "Your last review has expired. " : ""}
      Check the tier and included minutes before linking your purchase to{" "}
      <strong className="[overflow-wrap:anywhere]">{account.workspace}</strong>.
    </Heading>
    <form className="space-y-4" autoComplete="off" onSubmit={(event) => {
      event.preventDefault();
      void review();
    }}>
      <div className="space-y-2">
        <label className="text-sm font-medium" htmlFor="license-code">Redemption code</label>
        <Input id="license-code" type="password" autoComplete="off" spellCheck={false} autoCapitalize="none"
          ref={field} maxLength={64} required disabled={checking} aria-invalid={Boolean(message)}
          aria-describedby={message ? "license-code-help license-code-error" : "license-code-help"} />
        <p id="license-code-help" className="text-xs leading-5 text-muted-foreground">
          Paste the code from your purchase. Keep it private, including when you contact support.
        </p>
        {message && <p id="license-code-error" role="alert" className="text-sm text-destructive">{message}</p>}
      </div>
      <div className="flex flex-col gap-3 sm:flex-row">
        <Button type="submit" disabled={checking || disabled}>
          {checking ? "Checking code…" : "Review license"} <ArrowRight aria-hidden />
        </Button>
        <Button asChild variant="ghost"><Link href={signInHref(RETURN_PATH)} prefetch={false}>Use another account</Link></Button>
      </div>
    </form>
  </>;
}

function Workspace({ scope, email }: { scope: string; email: string }) {
  const query = useDealAccount(scope);
  const { refreshUser } = useAuth();
  const cache = useQueryClient();
  const alive = useRef(true);
  const running = useRef(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const [resumeState, setResumeState] = useState<"idle" | "unconfirmed" | "confirmed">("idle");
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);

  async function submit(tenantId: string, action: Confirmation) {
    if (running.current || !alive.current || query.isFetching) return;
    running.current = true;
    setBusy(true);
    setProblem("");
    setResumeState(action.kind === "resume" ? "unconfirmed" : "idle");
    try {
      await confirmDeal(tenantId, action, () => alive.current);
      if (!alive.current) {
        void cache.invalidateQueries({ queryKey: ["billing"], refetchType: "none" });
        return;
      }
      if (action.kind === "resume") setResumeState("confirmed");
      await Promise.all([
        cache.invalidateQueries({ queryKey: ["billing"] }),
        refreshUser({ silent: true }),
      ]);
    } catch (error) {
      // The server may have committed before the response failed. Leave the next read to the buyer.
      void cache.invalidateQueries({ queryKey: ["billing"], refetchType: "none" });
      if (alive.current) {
        if (dealRefused(error)) setResumeState("idle");
        setProblem(dealError(error, true));
      }
    } finally {
      running.current = false;
      if (alive.current) setBusy(false);
    }
  }

  if (query.isLoading || busy) return <Loading />;
  if (query.isError || !query.data || problem) return <>
    <Heading title="Check your license"><p role="alert">{problem || dealError(query.error)}</p></Heading>
    <div className="flex flex-wrap items-center gap-3">
      <Button disabled={query.isFetching} onClick={() => {
        void query.refetch().then(() => { if (alive.current) setProblem(""); });
      }}><RefreshCw aria-hidden /> Refresh details</Button>
      <Link className="text-sm underline underline-offset-4" href={signInHref(RETURN_PATH)}>Sign in again</Link>
    </div>
  </>;
  const saved = query.data;
  if (!saved.enabled) return <Heading title="Activation isn’t open">Contact support if you received a purchase confirmation.</Heading>;
  if (!saved.owner) return <Heading title="You need admin access">Ask the verified workspace administrator to complete activation.</Heading>;
  const open = saved.intake_open !== false;
  const view = open ? saved : { ...saved, pending: null, pending_problem: null };
  // The saved choice decides. This page's own memory is gone after a reload or a new sign-in.
  const resumed = view.status === "none" && view.prepaid_resumed === true;
  if (open && view.code_redemption && !view.pending && view.status === "none" && resumeState === "idle"
    && (view.recent_sign_in || !resumed)) {
    if (!view.recent_sign_in) return <SignIn recent />;
    return <CodeEntry account={view} disabled={query.isFetching} onReview={() => query.refetch()} />;
  }
  const expired = view.pending_problem === "invalid_ticket" && !view.code_redemption
    ? <p role="status" className="rounded-xl bg-muted/70 p-4 text-sm leading-6">{EXPIRED}</p> : null;
  if (view.pending_problem && !view.code_redemption && !(expired && (resumed || view.status === "paused"))) return <>
    <Heading title={view.pending_problem === "already_bound" ? "This license belongs to another workspace" : "Your confirmation expired"}>
      {view.pending_problem === "already_bound"
        ? "Sign in to the original workspace to review its license. You can’t transfer a license here."
        : "Return to your purchase in AppSumo and choose Redeem again."}
    </Heading>
    <Button asChild variant="outline"><Link href={signInHref(RETURN_PATH)}>Switch account</Link></Button>
  </>;
  if (view.pending || view.status === "paused") {
    if (!view.recent_sign_in) return <SignIn recent />;
    return <>
      {expired}
      <Review key={view.pending?.version ?? "resume"} account={view} email={email}
        disabled={query.isFetching} onConfirm={(action) => void submit(view.tenant_id, action)} />
    </>;
  }
  if (view.current) return <>
    <Steps current={3} />
    <Heading title="Your license is active">
      <span className="break-words font-medium text-foreground">{view.workspace}</span> is using AppSumo Tier {view.current.tier}.
      {" "}Check your balance and reset date below.
    </Heading>
    <DealBalance account={view} />
    <div className="flex flex-col gap-3 sm:flex-row">
      <Button asChild><Link href="/campaigns/new" prefetch={false}>Create a campaign <ArrowRight aria-hidden /></Link></Button>
      <BillingLink />
    </div>
    <section aria-labelledby="first-call" className="space-y-3 border-t pt-5 text-sm leading-6">
      <h3 id="first-call" className="text-base font-semibold">Before your first call</h3>
      <ol className="list-decimal space-y-2 pl-5 text-muted-foreground marker:font-medium marker:text-foreground">
        <li>Choose an agent name and voice, add instructions and save your campaign.
          {" "}<Link className="font-medium text-foreground underline underline-offset-4" href="/docs/outbound-campaigns/">Read the campaign guide</Link>.</li>
        <li>Use <strong>Test agent</strong> to rehearse in your browser. Check how it answers a question and handles an interruption.</li>
        <li>Open <Link className="font-medium text-foreground underline underline-offset-4" href="/settings" prefetch={false}>Settings</Link>
          {" "}and choose Telephony. Check the line status and any separate carrier charges.
          {" "}<Link className="font-medium text-foreground underline underline-offset-4" href="/docs/settings-and-security/">Phone setup guide</Link>.</li>
        <li>Confirm permission and calling hours before dialing a test number.</li>
      </ol>
      <p className="text-muted-foreground">Need help?
        {" "}<Link className="font-medium text-foreground underline underline-offset-4" href="/contact">Contact support</Link>
        {" "}with the time of the issue and what you tried. Leave out codes and customer details.</p>
    </section>
  </>;
  if (resumeState === "unconfirmed" && view.status === "none" && !resumed) {
    if (!view.recent_sign_in) return <SignIn recent />;
    return <>
      <Heading title="Check your prepaid balance">
        We couldn’t confirm whether prepaid calling resumed. Check your plan and purchased minutes in Billing before you place a call.
      </Heading>
      <div className="flex flex-wrap items-center gap-3">
        <BillingLink />
        <Link className="text-sm underline underline-offset-4" href="/contact">Contact support</Link>
      </div>
    </>;
  }
  if (resumed || (resumeState === "confirmed" && view.status === "none")) return <PrepaidEnabled>
    {expired}
    {open && resumeState === "idle" && !expired && <p className="text-sm leading-6 text-muted-foreground">
      {view.code_redemption
        ? <>Bought a new deal? <Link className="font-medium text-foreground underline underline-offset-4" href={signInHref(RETURN_PATH)} prefetch={false}>Sign in again</Link> to enter its code.</>
        : "Bought a new deal? Open it in AppSumo and select Redeem."}
    </p>}
  </PrepaidEnabled>;
  if (!open) return <>
    <Heading title={CLOSED[0]}>{CLOSED[1]}</Heading>
    <div className="flex flex-wrap gap-3">
      <BillingLink />
      <Button asChild variant="ghost"><Link href="/contact">Contact support</Link></Button>
    </div>
  </>;
  return <>
    <Heading title="Start from your AppSumo purchase">Open the purchase in AppSumo and select Redeem. Use this browser to sign in and confirm the workspace.</Heading>
    <BillingLink />
  </>;
}

export function Review({ account, email, disabled, onConfirm }: {
  account: DealAccount;
  email: string;
  disabled: boolean;
  onConfirm: (action: Confirmation) => void;
}) {
  const [accepted, setAccepted] = useState(false);
  const plan = account.pending;
  return <>
    {plan && <Steps current={2} />}
    <Heading title={plan ? "Confirm your workspace" : "Resume prepaid calling"}>
      {plan ? "This will link your license to the workspace below. You can’t move it to a different workspace later."
        : "Your AppSumo license ended. You can use separately purchased minutes for new calls. Blocked calls stay stopped."}
    </Heading>
    <div className="space-y-1 rounded-xl bg-muted/70 p-4 [overflow-wrap:anywhere]">
      <p className="text-xs text-muted-foreground">Workspace</p>
      <p className="font-semibold">{account.workspace}</p>
      <p className="text-sm text-muted-foreground">{email}</p>
    </div>
    {plan ? <div className="space-y-4">
      <div>
        <h3 className="break-words text-lg font-semibold">Tier {plan.tier} · {plan.partner_plan_name}</h3>
        <p className="mt-1 text-sm">{plan.minutes.toLocaleString("en")} included AI minutes each month</p>
      </div>
      <DealLimits plan={plan} />
      <p className="text-sm leading-6 text-muted-foreground">
        Minutes reset monthly from activation. Unused included minutes expire at reset.
        {" "}{plan.allow_topups ? "Optional top-ups carry over." : "This tier has no additional minute purchases."}
        {" "}Your phone provider may charge separately.
      </p>
      <p className="text-xs text-muted-foreground">Confirm by <time dateTime={plan.expires_at}>{dealDate(plan.expires_at)}</time>.</p>
    </div> : <DealBalance account={account} />}
    <label className="flex cursor-pointer items-start gap-3 text-sm leading-6">
      <input type="checkbox" checked={accepted} onChange={(event) => setAccepted(event.target.checked)}
        className="mt-1 size-4 shrink-0 accent-primary" />
      <span>{plan ? "Link this license to the workspace shown above." : "Use purchased minutes for future calls in this workspace."}</span>
    </label>
    <div className="flex flex-col items-stretch gap-3 sm:flex-row sm:items-center">
      <Button type="button" disabled={disabled || !accepted} onClick={() => {
        if (!disabled && accepted) onConfirm(plan ? { kind: "claim", version: plan.version } : { kind: "resume" });
      }}>{plan ? "Activate license" : "Enable prepaid calling"} <ArrowRight aria-hidden /></Button>
      {plan ? <Button asChild variant="ghost"><Link href={signInHref(RETURN_PATH)} prefetch={false}>Use another account</Link></Button> : <BillingLink />}
    </div>
  </>;
}
