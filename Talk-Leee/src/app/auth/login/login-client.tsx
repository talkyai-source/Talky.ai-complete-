"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import {
    ArrowLeft,
    ArrowRight,
    Eye,
    EyeOff,
    Loader2,
    Lock,
    Mail,
    ShieldAlert,
} from "lucide-react";
import { AnimatePresence, motion } from "framer-motion";
import { z } from "zod";
import { Button } from "@/components/ui/button";
import {
    Card,
    CardContent,
    CardDescription,
    CardFooter,
    CardHeader,
    CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api } from "@/lib/api";
import { failedReadMessage } from "@/components/states/page-states";
import { useAuth } from "@/lib/auth-context";
import { getRequestIdentityGeneration, markFreshLogin, subscribeRequestIdentityGeneration } from "@/lib/http-client";
import { postAuthDashboard } from "@/lib/post-auth-navigation";
import { takeSignInEnded } from "@/lib/sign-in-ended";
import MFAVerification from "@/components/auth/mfa-verification";
import PasskeyLogin from "@/components/auth/passkey-login";
import { useTurnstile } from "@/components/auth/turnstile-widget";
import { AskAiSignInNotice, clearAskAiSignInFlag, hasAskAiSignInFlag } from "@/components/auth/askai-signin-notice";
import { nextFromAddress, signUpHref } from "@/app/auth/register/register-next";

// ─── Types ───────────────────────────────────────────────────────────────────
type Step = "email" | "password" | "mfa" | "passkey";
type LoginTokens = {
    access_token: string;
    // AH-Phase-G: refresh_token field dropped. Phase 7 removed every
    // frontend reader; the HttpOnly talky_rt cookie is the canonical
    // refresh store. The backend still emits refresh_token in the
    // response body (lib/api.ts Zod schema keeps parsing it) but
    // login-client doesn't consume it.
    role?: string;
    user_id?: string;
    tenant_id?: string;
    email?: string;
    business_name?: string | null;
    minutes_remaining?: number | null;
    minutes_state?: "known" | "unlimited" | "unavailable";
};

// ─── Validation ──────────────────────────────────────────────────────────────
const emailSchema = z.string().email("Please enter a valid email address");

// ─── Animation variants ─────────────────────────────────────────────────────
const stepVariants = {
    enter: (dir: number) => ({ x: dir > 0 ? 24 : -24, opacity: 0 }),
    center: { x: 0, opacity: 1 },
    exit: (dir: number) => ({ x: dir > 0 ? -24 : 24, opacity: 0 }),
};
const stepTransition = { duration: 0.2, ease: "easeInOut" as const };

// ─── HIBP Password Breach Check (k-anonymity) ───────────────────────────────
async function checkPasswordBreach(password: string): Promise<number> {
    try {
        const encoder = new TextEncoder();
        const data = encoder.encode(password);
        const hashBuffer = await crypto.subtle.digest("SHA-1", data);
        const hashHex = Array.from(new Uint8Array(hashBuffer))
            .map((b) => b.toString(16).padStart(2, "0"))
            .join("")
            .toUpperCase();
        const prefix = hashHex.slice(0, 5);
        const suffix = hashHex.slice(5);

        const res = await fetch(`https://api.pwnedpasswords.com/range/${prefix}`, {
            cache: "force-cache",
        });
        if (!res.ok) return 0;

        const text = await res.text();
        for (const line of text.split("\n")) {
            const [hash, count] = line.split(":");
            if (hash?.trim() === suffix) return parseInt(count?.trim() ?? "0", 10);
        }
        return 0;
    } catch {
        return 0;
    }
}

// ─── Main Login Component ────────────────────────────────────────────────────
export default function LoginClientPage() {
    const router = useRouter();
    const searchParams = useSearchParams();

    const [step, setStep] = useState<Step>("email");
    const [direction, setDirection] = useState(1);
    const [email, setEmail] = useState(searchParams?.get("email") ?? "");
    const [password, setPassword] = useState("");
    const [showPassword, setShowPassword] = useState(false);
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState("");
    const [emailError, setEmailError] = useState("");
    const [showPasskey, setShowPasskey] = useState(false);
    const [breachCount, setBreachCount] = useState<number | null>(null);
    const [checkingBreach, setCheckingBreach] = useState(false);
    // Cloudflare accepts a Turnstile token once, so the challenge lives on the
    // password step, beside the one request that spends it.
    const turnstile = useTurnstile("login");
    // Captured from POST /auth/login when mfa_required=true. Forwarded to
    // <MFAVerification /> so it can call /auth/mfa/verify with the right
    // proof — the email field on its own is not accepted by the backend.
    const [mfaChallengeToken, setMfaChallengeToken] = useState<string | null>(null);
    const [completionError, setCompletionError] = useState("");
    const mounted = useRef(false);
    const currentStep = useRef<Step>(step);
    const currentCredentials = useRef({ email, password });
    const completed = useRef(false);
    const passwordAttempt = useRef<{ controller: AbortController; identity: number } | null>(null);
    const retirePasswordAttempt = useCallback(() => {
        const previous = passwordAttempt.current;
        passwordAttempt.current = null;
        previous?.controller.abort();
    }, []);

    useLayoutEffect(() => {
        mounted.current = true;
        const unsubscribe = subscribeRequestIdentityGeneration(() => {
            retirePasswordAttempt();
            if (completed.current) return;
            currentStep.current = "email";
            setStep("email");
            setShowPasskey(false);
            setPassword("");
            setMfaChallengeToken(null);
            setLoading(false);
            setError("Your sign-in changed. Please sign in again.");
        });
        return () => { mounted.current = false; retirePasswordAttempt(); unsubscribe(); };
    }, [retirePasswordAttempt]);
    useLayoutEffect(() => {
        currentStep.current = step;
        currentCredentials.current = { email, password };
        if (step !== "password") retirePasswordAttempt();
    }, [email, password, step, retirePasswordAttempt]);

    const { applyLoginResult } = useAuth();
    const [logoutUnconfirmed, setLogoutUnconfirmed] = useState(false);
    useEffect(() => {
        let pending = new URLSearchParams(window.location.search).get("logout") === "unconfirmed";
        try { pending ||= !!localStorage.getItem("talky.logout.pending"); } catch { /* Query marker still works without storage. */ }
        // The persisted logout receipt is available only after hydration.
        // eslint-disable-next-line react-hooks/set-state-in-effect
        setLogoutUnconfirmed(pending);
    }, []);
    // The marker is consumed on every visit. It only ever sets true: a second
    // (StrictMode) run finds nothing and must not hide the line.
    const [signInEnded, setSignInEnded] = useState(false);
    useEffect(() => {
        // eslint-disable-next-line react-hooks/set-state-in-effect -- the marker lives in sessionStorage, readable only after hydration.
        if (takeSignInEnded()) setSignInEnded(true);
    }, []);
    const emailInputRef = useRef<HTMLInputElement | null>(null);
    // Text typed before the page's scripts started is still in the field, but
    // not in this page's memory, and the next update would empty it. Take it
    // over once, before that update. An email from the address is already in
    // both, so it stays unless the visitor typed over it.
    useLayoutEffect(() => {
        const typed = emailInputRef.current?.value;
        if (typed) setEmail(typed);
    }, []);
    const errorId = useId();

    // Auto-focus email input
    useEffect(() => {
        const t = window.setTimeout(() => {
            if (step === "email") emailInputRef.current?.focus();
        }, 0);
        return () => window.clearTimeout(t);
    }, [step]);

    // ─── Shared post-login handler (deduplicated) ────────────────────
    const handleLoginSuccess = useCallback(
        async (tokens: LoginTokens) => {
            if (!mounted.current || completed.current) return;
            if (!tokens.access_token.trim()) throw new Error("The server did not confirm sign-in. Please start again.");
            // Retire before deliberately adopting our own successful identity.
            // That adoption advances the shared generation synchronously.
            passwordAttempt.current = null;
            completed.current = true;
            try {
                api.setToken(tokens.access_token);
                // Phase 7 universal-auth-state: dropped the
                // `localStorage.setItem("refresh_token", …)` write. Nothing
                // reads it — the backend's `talky_rt` HttpOnly cookie is the
                // canonical refresh-token store; the shared http-client hits
                // /auth/refresh which sends the cookie via credentials: 'include'.
                // The legacy localStorage write was Phase A-era plumbing that
                // never got cleaned up.

                // Seed AuthContext.user from the login response BEFORE the
                // navigation to /dashboard. React 18 batches state updates,
                // so a bare setUser call wouldn't commit before router.push
                // triggers the soft navigation — the dashboard layout would
                // render with user=null and redirect right back to login.
                // flushSync forces React to commit the update synchronously
                // so by the time router.push runs, AuthContext.user is set.
                if (tokens.user_id && tokens.email && tokens.role) {
                    flushSync(() => {
                        applyLoginResult({
                            user_id: tokens.user_id!,
                            tenant_id: tokens.tenant_id,
                            email: tokens.email!,
                            role: tokens.role!,
                            business_name: tokens.business_name,
                            minutes_remaining: tokens.minutes_remaining,
                            minutes_state: tokens.minutes_state,
                            access_token: tokens.access_token,
                        });
                    });
                }

                // Open a short grace window so the dashboard's first /me
                // call cannot trip the session-expired handler back to
                // /auth/login on a freshly-minted token (clock skew /
                // cookie propagation race).
                markFreshLogin();

                // Use the role straight from the login response. Calling
                // /auth/me here used to be the source of a "after login,
                // redirected back to login" bug: any 401 from that round-trip
                // (clock skew on a freshly-issued token, transient backend
                // hiccup, etc.) would trip the http-client's session-expired
                // handler, clear the token we just stored, and bounce the user
                // to /auth/login — making it look like the login never worked.
                // Destination. A visitor sent here by the homepage Ask AI button
                // (per-tab session flag, never a URL parameter) goes back to the
                // homepage to start the call themselves; otherwise use a safe
                // original page or the role dashboard. Read the flag BEFORE clearing it — the notice
                // must not survive a successful login, and the flag is the only
                // record of the arrival. A white-label admin always gets their
                // own dashboard; the proxy would redirect them off "/" anyway.
                const fromAskAi = hasAskAiSignInFlag();
                clearAskAiSignInFlag();
                const destination =
                    fromAskAi && tokens.role !== "white_label_admin"
                        ? "/"
                        : postAuthDashboard(tokens.role, searchParams?.get("next"));

                // Use a hard navigation instead of router.push. A soft navigation
                // races the auth cookie commit: the destination's first protected
                // request can go out before the browser has stored the new
                // HttpOnly talky_at cookie, the dashboard sees no session and
                // bounces straight back to /auth/login. window.location.assign
                // guarantees the cookies are committed before the new page's
                // first request fires and the URL bar updates immediately. The
                // cost is a full page reload (slight flash of background), which
                // is worth it for correctness.
                if (typeof window !== "undefined") {
                    window.location.assign(destination);
                } else {
                    // SSR / no-window fallback (shouldn't happen — this code only
                    // runs from a form-submit handler in a Client Component).
                    router.push(destination);
                }
            } catch {
                if (mounted.current) {
                    setLoading(false);
                    setCompletionError("The server confirmed sign-in, but this page could not finish opening your account. Reload to check your session.");
                }
            }
        },
        [router, applyLoginResult, searchParams],
    );

    // ─── Step navigation ─────────────────────────────────────────────
    function goToStep(next: Step, dir: 1 | -1 = 1) {
        if (!mounted.current || completed.current) return;
        currentStep.current = next;
        if (next !== "password") retirePasswordAttempt();
        setDirection(dir);
        setStep(next);
        setError("");
    }

    // ─── Email validation (Zod) ──────────────────────────────────────
    function validateEmail(): boolean {
        const normalizedEmail = email.trim().toLowerCase();
        const result = emailSchema.safeParse(normalizedEmail);
        if (!result.success) {
            setEmailError(result.error.issues[0]?.message ?? "Invalid email");
            return false;
        }
        setEmailError("");
        setEmail(normalizedEmail);
        return true;
    }

    // ─── Account lockout / rate-limit error parser ───────────────────
    function parseApiError(err: unknown): string {
        if (err instanceof Error) {
            const msg = err.message.toLowerCase();
            if (msg.includes("locked") || msg.includes("too many attempts")) {
                return "Your account has been temporarily locked due to too many failed attempts. Please try again in 15 minutes or reset your password.";
            }
            if (msg.includes("rate limit") || msg.includes("429")) {
                return "Too many requests. Please wait a moment before trying again.";
            }
            return failedReadMessage(err, err.message);
        }
        if (typeof err === "object" && err !== null) {
            return (err as { detail?: string }).detail || "An error occurred";
        }
        return "An unexpected error occurred. Please try again.";
    }

    // ─── Password submit ─────────────────────────────────────────────
    async function handlePasswordSubmit(e: React.FormEvent) {
        e.preventDefault();
        if (!mounted.current || completed.current || currentStep.current !== "password" || passwordAttempt.current
            || currentCredentials.current.email !== email || currentCredentials.current.password !== password) return;
        const operation = { controller: new AbortController(), identity: getRequestIdentityGeneration() };
        passwordAttempt.current = operation;
        const ownsOperation = () => mounted.current && !completed.current && passwordAttempt.current === operation
            && !operation.controller.signal.aborted && currentStep.current === "password"
            && getRequestIdentityGeneration() === operation.identity;
        setLoading(true);
        setError("");

        try {
            const response = await turnstile.run((turnstileToken) =>
                api.login(email, password, { signal: operation.controller.signal, ownsOperation, turnstileToken }));
            if (!ownsOperation()) return;

            if (response.mfa_required) {
                if (!response.mfa_challenge_token) {
                    // Server flagged MFA but didn't issue a token — surface
                    // a real error rather than letting the verify screen
                    // throw the "Refactor login response" stub.
                    setError(
                        "MFA is required but the server didn't return a challenge token. " +
                            "Please try signing in again.",
                    );
                    return;
                }
                passwordAttempt.current = null;
                setLoading(false);
                setMfaChallengeToken(response.mfa_challenge_token);
                goToStep("mfa");
                return;
            }

            await handleLoginSuccess(response as unknown as LoginTokens);
        } catch (err) {
            if (!ownsOperation()) return;
            setError(parseApiError(err));
        } finally {
            if (ownsOperation()) { passwordAttempt.current = null; setLoading(false); }
        }
    }

    // ─── HIBP breach check on password blur ──────────────────────────
    async function handlePasswordBlur() {
        if (!password || password.length < 4) return;
        setCheckingBreach(true);
        const count = await checkPasswordBreach(password);
        setBreachCount(count);
        setCheckingBreach(false);
    }

    // ─── Back handler ────────────────────────────────────────────────
    function handleBack() {
        if (!mounted.current || completed.current || passwordAttempt.current) return;
        goToStep("email", -1);
        setPassword("");
        setMfaChallengeToken(null);
        setShowPasskey(false);
        setBreachCount(null);
    }

    // ─── Step description ────────────────────────────────────────────
    function getStepDescription(): string {
        if (showPasskey) return "Sign in with a passkey";
        if (step === "email") return "Sign in with your email and password";
        if (step === "password") return "Enter your password to continue";
        if (step === "mfa") return "Verify with two-factor authentication";
        if (step === "passkey") return "Sign in with a passkey";
        return "";
    }

    // ─── Render ──────────────────────────────────────────────────────
    return (
        <div className="relative min-h-screen bg-transparent flex items-center justify-center p-4 overflow-hidden">
            {/* Background effects */}
            <div className="absolute inset-0 z-0 pointer-events-none">
                <div className="absolute inset-0 authHeroGradientBase" />
                <div className="absolute -inset-[30%] authHeroGradientBlobs" />
                <div className="absolute inset-0 authHeroGradientVignette" />
                <div className="absolute inset-0 authServicesGrid" />
            </div>

            <div className="relative z-10 w-full max-w-md">
                <AskAiSignInNotice />
                {/* Branding */}
                <div className="text-center mb-8">
                    <Link href="/" className="inline-block">
                        <p className="text-3xl font-bold tracking-tight text-foreground">
                            Talk-Lee
                        </p>
                        <p className="text-sm text-muted-foreground dark:text-cyan-400 mt-1">
                            AI Voice Dialer
                        </p>
                    </Link>
                </div>

                <style>{`.login-card, .login-card:hover, .dark .login-card, .dark .login-card:hover { transform: none !important; translate: none !important; transition: none !important; box-shadow: 0 1px 2px 0 rgb(0 0 0 / 0.05) !important; border-color: inherit !important; } .login-card, .login-card:hover { background-color: white !important; } .dark .login-card, .dark .login-card:hover, .login-card:is(.dark *), .login-card:is(.dark *):hover { background-color: #0f172a !important; box-shadow: 0 1px 2px 0 rgb(0 0 0 / 0.1) !important; }`}</style>
                <Card className="login-card">
                    <CardHeader className="text-center">
                        <CardTitle asChild>
                            <h1>Welcome back</h1>
                        </CardTitle>
                        <CardDescription>{getStepDescription()}</CardDescription>
                        {logoutUnconfirmed && <p role="status" className="mt-3 text-sm text-amber-700 dark:text-amber-300">
                            You signed out on this device, but we could not confirm that the server session ended.
                            Sign in again to review and revoke other sessions in Security settings.
                        </p>}
                        {!logoutUnconfirmed && signInEnded && <p id="sign-in-ended-line" className="mt-3 text-sm text-amber-700 dark:text-amber-300">
                            Your sign-in has ended. Please sign in again to continue.
                        </p>}
                    </CardHeader>

                    <AnimatePresence mode="wait" custom={direction}>
                        {/* ─── EMAIL STEP ──────────────────────────────── */}
                        {step === "email" && !showPasskey ? (
                            <motion.div
                                key="email"
                                custom={direction}
                                variants={stepVariants}
                                initial="enter"
                                animate="center"
                                exit="exit"
                                transition={stepTransition}
                            >
                                <form
                                    onSubmit={(e) => {
                                        e.preventDefault();
                                        if (validateEmail()) goToStep("password");
                                    }}
                                    aria-busy={loading}
                                    aria-describedby={error ? errorId : undefined}
                                >
                                    <CardContent className="space-y-4">
                                        {/* Email field */}
                                        <div className="space-y-2">
                                            <Label htmlFor="email">Email</Label>
                                            <div className="relative">
                                                <Mail
                                                    className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground"
                                                    aria-hidden
                                                />
                                                <Input
                                                    id="email"
                                                    type="email"
                                                    autoComplete="email"
                                                    placeholder="you@example.com"
                                                    value={email}
                                                    onChange={(e) => {
                                                        setEmail(e.target.value);
                                                        if (emailError) setEmailError("");
                                                    }}
                                                    className="pl-10"
                                                    required
                                                    disabled={loading}
                                                    ref={emailInputRef}
                                                    aria-invalid={
                                                        emailError || error ? true : undefined
                                                    }
                                                    aria-describedby={
                                                        [
                                                            emailError ? "email-error" : null,
                                                            error ? errorId : null,
                                                            !logoutUnconfirmed && signInEnded ? "sign-in-ended-line" : null,
                                                        ]
                                                            .filter(Boolean)
                                                            .join(" ") || undefined
                                                    }
                                                />
                                            </div>
                                            {emailError && (
                                                <p
                                                    id="email-error"
                                                    className="text-sm text-red-600 dark:text-red-400"
                                                >
                                                    {emailError}
                                                </p>
                                            )}
                                        </div>

                                        {error && (
                                            <div
                                                id={errorId}
                                                role="alert"
                                                aria-live="assertive"
                                                className="text-sm text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-950 border border-red-200 dark:border-red-800 rounded-md p-3"
                                            >
                                                {error}
                                            </div>
                                        )}
                                    </CardContent>

                                    <CardFooter className="flex flex-col gap-4">
                                        {/* Primary action */}
                                        <Button
                                            type="submit"
                                            className="w-full"
                                            disabled={loading}
                                        >
                                            {loading ? (
                                                <>
                                                    <Loader2
                                                        className="h-4 w-4 animate-spin"
                                                        aria-hidden
                                                    />
                                                    Continuing...
                                                </>
                                            ) : (
                                                <>
                                                    Continue with password
                                                    <ArrowRight
                                                        className="h-4 w-4"
                                                        aria-hidden
                                                    />
                                                </>
                                            )}
                                        </Button>

                                        {/* Alternative login method */}
                                        <div className="flex flex-col items-center gap-2 w-full">
                                            <button
                                                type="button"
                                                onClick={() => setShowPasskey(true)}
                                                className="text-sm text-muted-foreground hover:text-foreground hover:underline"
                                            >
                                                Sign in with passkey
                                            </button>
                                        </div>

                                        <p className="text-sm text-muted-foreground text-center">
                                            New to Talk-Lee?{" "}
                                            <Link
                                                href={signUpHref(nextFromAddress(searchParams))}
                                                className="text-foreground font-medium hover:underline"
                                            >
                                                Create an account
                                            </Link>
                                        </p>
                                    </CardFooter>
                                </form>
                            </motion.div>

                        /* ─── PASSWORD STEP ─────────────────────────── */
                        ) : step === "password" ? (
                            <motion.div
                                key="password"
                                custom={direction}
                                variants={stepVariants}
                                initial="enter"
                                animate="center"
                                exit="exit"
                                transition={stepTransition}
                            >
                                <form
                                    onSubmit={handlePasswordSubmit}
                                    aria-busy={loading}
                                    aria-describedby={error ? errorId : undefined}
                                >
                                    <CardContent className="space-y-4">
                                        {/* Lets a password manager pair the saved login with this email. */}
                                        <input
                                            type="email"
                                            name="username"
                                            autoComplete="username"
                                            value={email}
                                            readOnly
                                            tabIndex={-1}
                                            aria-hidden
                                            className="sr-only"
                                        />
                                        <div className="space-y-2">
                                            <Label htmlFor="login-password">Password</Label>
                                            <div className="relative">
                                                <Lock
                                                    className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground"
                                                    aria-hidden
                                                />
                                                <Input
                                                    id="login-password"
                                                    type={showPassword ? "text" : "password"}
                                                    placeholder="Enter your password"
                                                    value={password}
                                                    onChange={(e) => {
                                                        setPassword(e.target.value);
                                                        setBreachCount(null);
                                                    }}
                                                    onBlur={handlePasswordBlur}
                                                    className="pl-10 pr-10"
                                                    required
                                                    disabled={loading}
                                                    autoComplete="current-password"
                                                    autoFocus
                                                    aria-invalid={error ? true : undefined}
                                                    aria-describedby={error ? errorId : undefined}
                                                />
                                                {/* Password visibility toggle */}
                                                <button
                                                    type="button"
                                                    onClick={() =>
                                                        setShowPassword(!showPassword)
                                                    }
                                                    className="absolute right-0 top-1/2 -translate-y-1/2 p-2.5 text-muted-foreground hover:text-foreground transition-colors"
                                                    aria-label={
                                                        showPassword
                                                            ? "Hide password"
                                                            : "Show password"
                                                    }
                                                >
                                                    {showPassword ? (
                                                        <EyeOff className="h-4 w-4" />
                                                    ) : (
                                                        <Eye className="h-4 w-4" />
                                                    )}
                                                </button>
                                            </div>
                                            <div className="flex items-center justify-between">
                                                <p className="text-xs text-muted-foreground">
                                                    Signing in as {email}
                                                </p>
                                                {/* Forgot password link */}
                                                <Link
                                                    href={`/auth/forgot-password?email=${encodeURIComponent(email)}`}
                                                    className="text-xs text-foreground font-medium hover:underline"
                                                >
                                                    Forgot password?
                                                </Link>
                                            </div>
                                        </div>

                                        {/* Breach detection warning */}
                                        {breachCount !== null && breachCount > 0 && (
                                            <div
                                                role="alert"
                                                className="flex items-start gap-2 text-sm text-amber-700 dark:text-amber-400 bg-amber-50 dark:bg-amber-950/30 border border-amber-200 dark:border-amber-800 rounded-md p-3"
                                            >
                                                <ShieldAlert
                                                    className="h-4 w-4 mt-0.5 shrink-0"
                                                    aria-hidden
                                                />
                                                <p>
                                                    This password has appeared in{" "}
                                                    <strong>
                                                        {breachCount.toLocaleString()}
                                                    </strong>{" "}
                                                    known data breaches. Consider changing it
                                                    after signing in.
                                                </p>
                                            </div>
                                        )}
                                        {checkingBreach && (
                                            <p className="text-xs text-muted-foreground flex items-center gap-1">
                                                <Loader2
                                                    className="h-3 w-3 animate-spin"
                                                    aria-hidden
                                                />
                                                Checking password security...
                                            </p>
                                        )}

                                        {/* Turnstile CAPTCHA (only when a site key is configured) */}
                                        {turnstile.widget}

                                        {error && (
                                            <div
                                                id={errorId}
                                                role="alert"
                                                aria-live="assertive"
                                                className="text-sm text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-950 border border-red-200 dark:border-red-800 rounded-md p-3"
                                            >
                                                {error}
                                            </div>
                                        )}
                                    </CardContent>

                                    <CardFooter className="flex flex-col gap-4">
                                        <Button
                                            type="submit"
                                            className="w-full"
                                            disabled={loading || !!completionError || !password || turnstile.pending}
                                        >
                                            {loading ? (
                                                <>
                                                    <Loader2
                                                        className="h-4 w-4 animate-spin"
                                                        aria-hidden
                                                    />
                                                    Signing in...
                                                </>
                                            ) : (
                                                <>
                                                    Sign in
                                                    <ArrowRight
                                                        className="h-4 w-4"
                                                        aria-hidden
                                                    />
                                                </>
                                            )}
                                        </Button>
                                        <div className="flex items-center justify-between w-full">
                                            <button
                                                type="button"
                                                onClick={handleBack}
                                                className="text-sm text-muted-foreground hover:text-foreground flex items-center gap-1"
                                                disabled={loading}
                                            >
                                                <ArrowLeft className="h-3 w-3" aria-hidden />{" "}
                                                Change email
                                            </button>
                                        </div>
                                    </CardFooter>
                                </form>
                            </motion.div>

                        /* ─── MFA STEP ──────────────────────────────── */
                        ) : step === "mfa" ? (
                            <motion.div
                                key="mfa"
                                custom={direction}
                                variants={stepVariants}
                                initial="enter"
                                animate="center"
                                exit="exit"
                                transition={stepTransition}
                            >
                                <MFAVerification
                                    challengeToken={mfaChallengeToken}
                                    onSuccess={(response) =>
                                        handleLoginSuccess(response as unknown as LoginTokens)
                                    }
                                    onBackClick={() => {
                                        setMfaChallengeToken(null);
                                        handleBack();
                                    }}
                                    onError={(err) => setError(err)}
                                />
                            </motion.div>

                        /* ─── PASSKEY STEP ──────────────────────────── */
                        ) : step === "passkey" || showPasskey ? (
                            <motion.div
                                key="passkey"
                                custom={direction}
                                variants={stepVariants}
                                initial="enter"
                                animate="center"
                                exit="exit"
                                transition={stepTransition}
                            >
                                <div className="space-y-4">
                                    <CardContent className="space-y-4">
                                        <PasskeyLogin
                                            onSuccess={handleLoginSuccess}
                                            onError={(err) => setError(err)}
                                            disabled={loading}
                                        />
                                    </CardContent>
                                    <CardFooter>
                                        <button
                                            type="button"
                                            onClick={handleBack}
                                            className="text-sm text-muted-foreground hover:text-foreground flex items-center justify-center gap-1 w-full py-2"
                                            disabled={loading}
                                        >
                                            <ArrowLeft className="h-3 w-3" aria-hidden />
                                            Back to email
                                        </button>
                                    </CardFooter>
                                </div>
                            </motion.div>
                        ) : null}
                    </AnimatePresence>
                    {completionError && <CardContent className="space-y-3">
                        <p role="alert" className="text-sm text-red-600 dark:text-red-400">{completionError}</p>
                        <Button type="button" className="w-full" onClick={() => {
                            if (mounted.current) window.location.reload();
                        }}>Reload to check sign-in</Button>
                    </CardContent>}
                </Card>

                {/* Terms & Privacy with actual links */}
                <p className="text-xs text-muted-foreground text-center mt-8">
                    By continuing, you agree to our{" "}
                    <Link
                        href="/terms"
                        className="underline hover:text-foreground transition-colors"
                    >
                        Terms of Service
                    </Link>{" "}
                    and{" "}
                    <Link
                        href="/privacy"
                        className="underline hover:text-foreground transition-colors"
                    >
                        Privacy Policy
                    </Link>
                    .
                </p>
            </div>
        </div>
    );
}
