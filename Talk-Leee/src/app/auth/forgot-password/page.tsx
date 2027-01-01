"use client";

import Link from "next/link";
import { Suspense, useEffect, useId, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import {
    ArrowLeft,
    ArrowRight,
    CheckCircle2,
    KeyRound,
    Loader2,
    Lock,
    Mail,
} from "lucide-react";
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
import { MIN_PASSWORD_LENGTH } from "@/lib/password-policy";
import { useTurnstile } from "@/components/auth/turnstile-widget";

const emailSchema = z.string().email("Please enter a valid email address");
const PASSWORDS_DO_NOT_MATCH = "Passwords do not match.";

type Step = "email" | "reset" | "done";

function ForgotPasswordInner() {
    const router = useRouter();
    const searchParams = useSearchParams();
    const [step, setStep] = useState<Step>("email");
    const [email, setEmail] = useState(searchParams.get("email") ?? "");
    const [code, setCode] = useState("");
    const [newPassword, setNewPassword] = useState("");
    const [confirmPassword, setConfirmPassword] = useState("");
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState("");
    const [message, setMessage] = useState("");
    const [emailError, setEmailError] = useState("");
    // The email step and "Request a new code" each send a reset code, and
    // Cloudflare accepts a Turnstile token once, so each gets its own (QA F4-12).
    const turnstile = useTurnstile("forgot_password");
    const inputRef = useRef<HTMLInputElement | null>(null);
    const errorId = useId();
    const emailErrorId = useId();
    const passwordTooShort = `Password must be at least ${MIN_PASSWORD_LENGTH} characters.`;

    useEffect(() => {
        if (step !== "done") return;
        const timeout = window.setTimeout(() => {
            router.push(`/auth/login?email=${encodeURIComponent(email)}`);
        }, 2500);
        return () => window.clearTimeout(timeout);
    }, [step, email, router]);

    async function handleSendCode(e?: React.FormEvent) {
        e?.preventDefault();
        const normalizedEmail = email.trim().toLowerCase();
        const result = emailSchema.safeParse(normalizedEmail);
        if (!result.success) {
            setEmailError(result.error.issues[0]?.message ?? "Invalid email");
            return;
        }
        setEmailError("");
        setLoading(true);
        setError("");
        setMessage("");

        try {
            await turnstile.run((token) => api.request<unknown>({
                path: "/auth/forgot-password",
                method: "POST",
                body: { email: normalizedEmail, ...(token ? { turnstile_token: token } : {}) },
            }));
            // A successful request does not disclose whether this address
            // has an account or guarantee email delivery.
            setEmail(normalizedEmail);
            setCode("");
            setMessage("If this email is registered, check your inbox and spam folder for a reset code. Delivery may take a few minutes.");
            setStep("reset");
        } catch (err) {
            setError(failedReadMessage(err, "Something went wrong. Please try again."));
        } finally {
            setLoading(false);
        }
    }

    // Which field the current error is about (the error texts are the ones set below).
    const newPasswordError = error === passwordTooShort;
    const confirmPasswordError = error === PASSWORDS_DO_NOT_MATCH;
    const codeError = Boolean(error) && !newPasswordError && !confirmPasswordError;

    async function handleReset(e: React.FormEvent) {
        e.preventDefault();
        setError("");
        if (!/^\d{6}$/.test(code)) {
            setError("Enter the 6-digit code from your email.");
            return;
        }
        if (newPassword.length < MIN_PASSWORD_LENGTH) {
            setError(passwordTooShort);
            return;
        }
        if (newPassword !== confirmPassword) {
            setError(PASSWORDS_DO_NOT_MATCH);
            return;
        }
        setLoading(true);
        try {
            await api.request<unknown>({
                path: "/auth/reset-password",
                method: "POST",
                body: {
                    email,
                    code: code.trim(),
                    new_password: newPassword,
                    confirm_password: confirmPassword,
                },
            });
            setStep("done");
        } catch (err) {
            setError(failedReadMessage(err, "Something went wrong. Please try again."));
        } finally {
            setLoading(false);
        }
    }

    return (
        <div className="relative min-h-screen bg-transparent flex items-center justify-center p-4 overflow-hidden">
            <div className="absolute inset-0 z-0 pointer-events-none">
                <div className="absolute inset-0 authHeroGradientBase" />
                <div className="absolute -inset-[30%] authHeroGradientBlobs" />
                <div className="absolute inset-0 authHeroGradientVignette" />
                <div className="absolute inset-0 authServicesGrid" />
            </div>

            <div className="relative z-10 w-full max-w-md">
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

                <Card>
                    <CardHeader className="text-center">
                        <CardTitle asChild>
                            <h1>
                                {step === "done"
                                    ? "Password reset"
                                    : step === "reset"
                                      ? "Enter your code"
                                      : "Reset your password"}
                            </h1>
                        </CardTitle>
                        <CardDescription>
                            {step === "done"
                                ? "Redirecting you to sign in..."
                                : step === "reset"
                                  ? `Enter a valid 6-digit reset code for ${email}, and choose a new password.`
                                  : "Request a reset code for your registered email address."}
                        </CardDescription>
                    </CardHeader>

                    {step === "done" ? (
                        <>
                            <CardContent>
                                <div className="text-center space-y-3">
                                    <div className="mx-auto w-12 h-12 rounded-full bg-green-100 dark:bg-green-900/30 flex items-center justify-center">
                                        <CheckCircle2 className="h-6 w-6 text-green-600 dark:text-green-400" />
                                    </div>
                                    <p className="text-sm text-muted-foreground">
                                        Your password has been reset. You can now sign in with your new password.
                                    </p>
                                </div>
                            </CardContent>
                            <CardFooter>
                                <Link
                                    href={`/auth/login?email=${encodeURIComponent(email)}`}
                                    className="text-sm text-muted-foreground hover:text-foreground flex items-center justify-center gap-1 w-full py-2"
                                >
                                    <ArrowLeft className="h-3 w-3" aria-hidden />
                                    Go to login
                                </Link>
                            </CardFooter>
                        </>
                    ) : step === "reset" ? (
                        <form
                            onSubmit={handleReset}
                            aria-busy={loading}
                            aria-describedby={error ? errorId : undefined}
                        >
                            <CardContent className="space-y-4">
                                {message && <p role="status" className="text-sm text-muted-foreground">{message}</p>}
                                <div className="space-y-2">
                                    <Label htmlFor="reset-code">Code</Label>
                                    <div className="relative">
                                        <KeyRound
                                            className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground"
                                            aria-hidden
                                        />
                                        <Input
                                            id="reset-code"
                                            type="text"
                                            autoComplete="one-time-code"
                                            inputMode="numeric"
                                            placeholder="123456"
                                            value={code}
                                            onChange={(e) => {
                                                setCode(e.target.value.replace(/[^0-9]/g, "").slice(0, 6));
                                                if (error) setError("");
                                            }}
                                            className="pl-10 font-mono tracking-widest"
                                            required
                                            maxLength={6}
                                            disabled={loading}
                                            autoFocus
                                            aria-invalid={codeError ? true : undefined}
                                            aria-describedby={codeError ? errorId : undefined}
                                        />
                                    </div>
                                </div>
                                <div className="space-y-2">
                                    <Label htmlFor="reset-new-password">New password</Label>
                                    <div className="relative">
                                        <Lock
                                            className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground"
                                            aria-hidden
                                        />
                                        <Input
                                            id="reset-new-password"
                                            type="password"
                                            autoComplete="new-password"
                                            placeholder={`At least ${MIN_PASSWORD_LENGTH} characters`}
                                            value={newPassword}
                                            onChange={(e) => {
                                                setNewPassword(e.target.value);
                                                if (error) setError("");
                                            }}
                                            className="pl-10"
                                            required
                                            minLength={MIN_PASSWORD_LENGTH}
                                            disabled={loading}
                                            aria-invalid={newPasswordError ? true : undefined}
                                            aria-describedby={newPasswordError ? errorId : undefined}
                                        />
                                    </div>
                                </div>
                                <div className="space-y-2">
                                    <Label htmlFor="reset-confirm-password">Confirm new password</Label>
                                    <div className="relative">
                                        <Lock
                                            className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground"
                                            aria-hidden
                                        />
                                        <Input
                                            id="reset-confirm-password"
                                            type="password"
                                            autoComplete="new-password"
                                            placeholder="Repeat new password"
                                            value={confirmPassword}
                                            onChange={(e) => {
                                                setConfirmPassword(e.target.value);
                                                if (error) setError("");
                                            }}
                                            className="pl-10"
                                            required
                                            minLength={MIN_PASSWORD_LENGTH}
                                            disabled={loading}
                                            aria-invalid={confirmPasswordError ? true : undefined}
                                            aria-describedby={confirmPasswordError ? errorId : undefined}
                                        />
                                    </div>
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

                            <CardFooter className="flex flex-col gap-3">
                                <Button type="submit" className="w-full" disabled={loading}>
                                    {loading ? (
                                        <>
                                            <Loader2
                                                className="h-4 w-4 animate-spin"
                                                aria-hidden
                                            />
                                            Resetting...
                                        </>
                                    ) : (
                                        <>
                                            Reset password
                                            <ArrowRight className="h-4 w-4" aria-hidden />
                                        </>
                                    )}
                                </Button>
                                {turnstile.widget}
                                <Button type="button" variant="outline" className="w-full" disabled={loading || turnstile.pending} onClick={() => void handleSendCode()}>
                                    Request a new code
                                </Button>
                                <button
                                    type="button"
                                    onClick={() => {
                                        setStep("email");
                                        setError("");
                                        setMessage("");
                                        setCode("");
                                        setNewPassword("");
                                        setConfirmPassword("");
                                    }}
                                    className="text-sm text-muted-foreground hover:text-foreground flex items-center justify-center gap-1 w-full py-2"
                                    disabled={loading}
                                >
                                    <ArrowLeft className="h-3 w-3" aria-hidden />
                                    Use a different email
                                </button>
                            </CardFooter>
                        </form>
                    ) : (
                        <form
                            onSubmit={handleSendCode}
                            aria-busy={loading}
                            aria-describedby={error ? errorId : undefined}
                        >
                            <CardContent className="space-y-4">
                                <div className="space-y-2">
                                    <Label htmlFor="reset-email">Email</Label>
                                    <div className="relative">
                                        <Mail
                                            className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground"
                                            aria-hidden
                                        />
                                        <Input
                                            id="reset-email"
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
                                            ref={inputRef}
                                            aria-invalid={
                                                emailError || error ? true : undefined
                                            }
                                            aria-describedby={[emailError ? emailErrorId : null, error ? errorId : null].filter(Boolean).join(" ") || undefined}
                                        />
                                    </div>
                                    {emailError && (
                                        <p id={emailErrorId} className="text-sm text-red-600 dark:text-red-400">
                                            {emailError}
                                        </p>
                                    )}
                                </div>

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
                                <Button type="submit" className="w-full" disabled={loading || turnstile.pending}>
                                    {loading ? (
                                        <>
                                            <Loader2
                                                className="h-4 w-4 animate-spin"
                                                aria-hidden
                                            />
                                            Sending...
                                        </>
                                    ) : (
                                        <>
                                            Send reset code
                                            <ArrowRight className="h-4 w-4" aria-hidden />
                                        </>
                                    )}
                                </Button>
                                <Link
                                    href="/auth/login"
                                    className="text-sm text-muted-foreground hover:text-foreground flex items-center justify-center gap-1 w-full py-2"
                                >
                                    <ArrowLeft className="h-3 w-3" aria-hidden />
                                    Back to login
                                </Link>
                            </CardFooter>
                        </form>
                    )}
                </Card>
            </div>
        </div>
    );
}

export default function ForgotPasswordPage() {
    return (
        <main>
            <Suspense>
                <ForgotPasswordInner />
            </Suspense>
        </main>
    );
}
