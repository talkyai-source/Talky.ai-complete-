"use client";

import { remainingMinutesLabel } from "@/lib/minutes-allowance";
import { useState, useEffect, useId, useMemo } from "react";
import Link from "next/link";
import { DashboardLayout } from "@/components/layout/dashboard-layout";
import { ErrorState, LoadingState, failedReadRequestId } from "@/components/states/page-states";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Select } from "@/components/ui/select";
import { useNotificationsActions, useNotificationsState } from "@/lib/notifications-client";
import type { NotificationPriority, NotificationRouting, NotificationType } from "@/lib/notifications";
import { Lock } from "lucide-react";
import DeviceList from "@/components/auth/device-list";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { TelephonyBuyCard } from "@/components/settings/telephony-buy-card";
import { TelephonyProvidersSection } from "@/components/settings/telephony-providers-section";
import { RecordingPolicySection } from "@/components/settings/recording-policy-section";
import { ProviderKeysSection } from "@/components/settings/provider-keys-section";
import { useAuth } from "@/lib/auth-context";
import { useAccessToken } from "@/lib/auth-hooks";
import { api } from "@/lib/api";
import { FIELD_NOT_SET_TEXT } from "@/lib/calling-schedule-text";
import { supportedTimeZones } from "@/lib/contact-form";
import { isApiClientError } from "@/lib/http-client";
import { clampIntText } from "@/lib/number-text";
import { Loader2 } from "lucide-react";

const notificationTypes: NotificationType[] = ["success", "warning", "error", "info"];
const priorities: NotificationPriority[] = ["low", "normal", "high"];
const routings: NotificationRouting[] = ["inApp", "none"];

export default function SettingsPage() {
    const { settings, hydrated, persistence } = useNotificationsState();
    const { setSettings, setCategory, create: createNotification } = useNotificationsActions();
    // What the user typed in the duration box, kept as text until blur.
    const [toastTyped, setToastTyped] = useState<string | null>(null);
    // Phase 5 universal-auth-state: token now comes from AuthContext via
    // the reactive useAccessToken() hook. The previous implementation
    // dynamically imported `getBrowserAuthToken` inside a mount-time
    // useEffect — which raced AuthContext bootstrap and snapshotted the
    // token at that moment, so a later /auth/refresh wouldn't reach the
    // MFA / Passkey panels. Empty string preserves the previous truthy
    // gating in the JSX (`token && <Foo token={token}/>`).
    // In cookie-only auth mode the JWT lives in the HttpOnly `talky_at`
    // cookie — JS can't read it, so useAccessToken() returns null. The
    // shared `api` client used by MFASetup / PasskeyRegistration / DeviceList
    // sends the cookie automatically, so a missing bearer here is fine.
    // We still pass `token` as a string prop for the children that accept
    // it, but render-gates below must NOT depend on it being non-empty,
    // or the panels never mount in cookie-only sessions.
    const token = useAccessToken() ?? "";

    // Real profile, loaded from /auth/me via AuthContext.
    const { user, loading: profileLoading, refreshUser, profileReadError } = useAuth();
    const [profileName, setProfileName] = useState("");
    const [profileBusiness, setProfileBusiness] = useState("");
    const [savingProfile, setSavingProfile] = useState(false);
    // The account's reporting timezone (3.7): report dates only, never calling hours.
    const [profileTimezone, setProfileTimezone] = useState("");
    // The server's own refusal (403 / 422) of a timezone save, shown on the field.
    const [timezoneError, setTimezoneError] = useState<string | null>(null);
    const timezoneErrorId = useId();
    const timeZones = useMemo(() => supportedTimeZones(), []);

    useEffect(() => {
        // eslint-disable-next-line react-hooks/set-state-in-effect -- syncs the editable profile fields from AuthContext when the loaded user changes
        setProfileName(user?.name ?? "");
        setProfileBusiness(user?.business_name ?? "");
    }, [user?.name, user?.business_name]);

    useEffect(() => {
        // eslint-disable-next-line react-hooks/set-state-in-effect -- syncs the Timezone field from AuthContext when the account's zone changes
        setProfileTimezone(user?.account_timezone ?? "");
    }, [user?.account_timezone]);

    // Only a tenant admin or above may rename the business (the server refuses others).
    const canEditBusinessName = ["tenant_admin", "partner_admin", "platform_admin", "admin", "owner", "super_admin"].includes(String(user?.role ?? ""));

    // The timezone follows the same server rule (tenant admin or above) and is saved only when it changed.
    const timezoneChanged = canEditBusinessName && profileTimezone !== "" && profileTimezone !== (user?.account_timezone ?? "");

    const profileDirty =
        (user?.name ?? "") !== profileName.trim() ||
        (user?.business_name ?? "") !== profileBusiness.trim() ||
        timezoneChanged;

    async function handleSaveProfile() {
        setSavingProfile(true);
        try {
            const payload: { name?: string; business_name?: string } = {};
            if ((user?.name ?? "") !== profileName.trim()) payload.name = profileName.trim();
            if ((user?.business_name ?? "") !== profileBusiness.trim()) {
                if (!profileBusiness.trim()) throw new Error("Business name cannot be empty");
                payload.business_name = profileBusiness.trim();
            }
            const profileChanged = Object.keys(payload).length > 0;
            if (!profileChanged && !timezoneChanged) return;
            if (profileChanged) await api.updateMe(payload);
            let timezoneRefused = false;
            if (timezoneChanged) {
                try {
                    await api.updateAccountTimezone(profileTimezone);
                    setTimezoneError(null);
                } catch (e: unknown) {
                    // The server's own refusal (not a tenant admin, or not a valid zone) belongs to the field.
                    if (!isApiClientError(e) || (e.status !== 403 && e.status !== 422)) throw e;
                    setTimezoneError(e.message);
                    timezoneRefused = true;
                }
            }
            // The profile is read again: every "Timezone: {zone}" label follows the saved zone.
            if (profileChanged || !timezoneRefused) await refreshUser();
            if (timezoneRefused && !profileChanged) return;
            createNotification({
                type: "success",
                title: "Profile updated",
                message: "Your changes have been saved.",
            });
        } catch (e: unknown) {
            createNotification({
                type: "error",
                title: "Save failed",
                message: e instanceof Error ? e.message : "Unknown error",
            });
        } finally {
            setSavingProfile(false);
        }
    }

    // Phase 5: token sourcing moved to useAccessToken() above. The
    // previous mount-time dynamic-import useEffect is no longer needed.

    return (
        <DashboardLayout title="Settings" description="Configure notifications, telephony, and your account.">
            <div className="mx-auto w-full max-w-5xl space-y-6">
                {/*
                 * Assistant tile — moved here from "AI Options". The
                 * underlying agent backend (langgraph state machine + tool
                 * calls) is feature-complete and the floating chat widget on
                 * every dashboard route already talks to it; the
                 * standalone /assistant management page (configurable
                 * runs / saved actions / scheduled jobs) is queued for
                 * v2 so we surface it here as "Coming soon" rather than
                 * dead space in the sidebar.
                 *
                 * Connectors used to live in this same row as a Quick-link
                 * tile and was promoted to a top-level sidebar item.
                 */}
                {/* QA F1-15: who is in this workspace, and their roles. */}
                <Link
                    href="/team"
                    className="block rounded-2xl border border-border bg-background/70 p-4 backdrop-blur-sm transition-colors hover:bg-background/90 dark:border-white/10 dark:bg-white/5"
                >
                    <span className="text-sm font-semibold text-foreground">Team</span>
                    <span className="mt-1 block text-sm text-muted-foreground">
                        See who is in this workspace and their roles. Admins can change a role or remove someone.
                    </span>
                </Link>

                <div
                    className="rounded-2xl border border-border bg-background/70 p-4 backdrop-blur-sm dark:border-white/10 dark:bg-white/5"
                    aria-label="Assistant — Coming soon"
                >
                    <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                        <div className="min-w-0">
                            <div className="flex items-center gap-2">
                                <span className="text-sm font-semibold text-foreground">Assistant</span>
                                <span className="rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider text-amber-700 dark:text-amber-300">
                                    Coming soon · v2
                                </span>
                            </div>
                            <div className="mt-1 text-sm text-muted-foreground">
                                Configure assistant action plans, scheduled runs, and saved tool presets. The chat assistant in the bottom-right of every dashboard page already works today; the dedicated configuration screen ships with v2.
                            </div>
                        </div>
                        <button
                            type="button"
                            disabled
                            aria-disabled="true"
                            className="inline-flex cursor-not-allowed items-center justify-center rounded-xl border border-border bg-muted px-3 py-2 text-sm font-semibold text-muted-foreground opacity-70"
                        >
                            Coming soon
                        </button>
                    </div>
                </div>

                <Card className="dark:border-white/10 dark:bg-white/5 dark:text-white dark:hover:bg-white/10 dark:hover:shadow-[0_10px_30px_rgba(0,0,0,0.22)]">
                    <CardHeader>
                        <CardTitle className="dark:text-white">Display Preferences</CardTitle>
                        <CardDescription>Toast timing and sound.</CardDescription>
                    </CardHeader>
                    <CardContent className="space-y-5">
                        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                            <div className="space-y-2">
                                <Label htmlFor="toastDuration">Notification display duration (ms)</Label>
                                <Input
                                    id="toastDuration"
                                    type="number"
                                    min={1200}
                                    max={30000}
                                    value={toastTyped ?? settings.toastDurationMs}
                                    disabled={!hydrated}
                                    onChange={(e) => setToastTyped(e.target.value)}
                                    onBlur={() => {
                                        if (toastTyped === null) return;
                                        setSettings({ toastDurationMs: clampIntText(toastTyped, 1200, 30000, settings.toastDurationMs) });
                                        setToastTyped(null);
                                    }}
                                />
                            </div>
                            <div className="space-y-2">
                                <Label>Notification sounds</Label>
                                <div className="flex items-center justify-between rounded-xl border border-gray-200 bg-white px-4 py-3 shadow-sm transition-[transform,background-color,box-shadow,border-color] duration-150 ease-out hover:-translate-y-0.5 hover:after:absolute hover:after:inset-x-0 hover:after:top-full hover:after:box-content hover:after:h-0.5 hover:after:border-transparent hover:after:[border-bottom-width:inherit] hover:after:content-[''] hover:bg-gray-50 hover:shadow-md dark:border-white/10 dark:bg-white/5 dark:hover:bg-white/10 dark:hover:shadow-[0_10px_30px_rgba(0,0,0,0.22)]">
                                    <div className="text-sm font-semibold text-gray-900 dark:text-zinc-100">Enable sounds</div>
                                    <Switch
                                        checked={settings.soundsEnabled}
                                        disabled={!hydrated}
                                        onCheckedChange={(v) => setSettings({ soundsEnabled: v })}
                                        ariaLabel="Enable notification sounds"
                                    />
                                </div>
                            </div>
                        </div>
                    </CardContent>
                </Card>

                <Card className="dark:border-white/10 dark:bg-white/5 dark:text-white dark:hover:bg-white/10 dark:hover:shadow-[0_10px_30px_rgba(0,0,0,0.22)]">
                    <CardHeader>
                        <CardTitle className="dark:text-white">Notification Preferences</CardTitle>
                        <CardDescription>
                            Alerts and history belong to your signed-in account in this browser. Live lead alerts require an open, visible dashboard. External webhook delivery is unavailable.
                            {!hydrated ? " Notifications need a verified account and workspace." : persistence === "memory" ? " Browser storage is unavailable; local history may be lost when you leave." : ""}
                        </CardDescription>
                    </CardHeader>
                    <CardContent className="space-y-4">
                        {notificationTypes.map((type) => (
                            <div key={type} className="rounded-2xl border border-gray-200 bg-white p-4 shadow-sm transition-[transform,background-color,box-shadow,border-color] duration-150 ease-out hover:-translate-y-0.5 hover:after:absolute hover:after:inset-x-0 hover:after:top-full hover:after:box-content hover:after:h-0.5 hover:after:border-transparent hover:after:[border-bottom-width:inherit] hover:after:content-[''] hover:bg-gray-50 hover:shadow-md dark:border-white/10 dark:bg-white/5 dark:hover:bg-white/10 dark:hover:shadow-[0_10px_30px_rgba(0,0,0,0.22)]">
                                <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                                    <div className="min-w-0">
                                        <div className="text-sm font-semibold capitalize text-gray-900 dark:text-zinc-100">{type}</div>
                                    <div className="mt-1 text-sm text-muted-foreground">Choose whether to show a popup and adjust its priority.</div>
                                    </div>
                                    <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-center">
                                        <div className="flex items-center justify-between gap-3 rounded-xl border border-gray-200 bg-white px-4 py-2 shadow-sm transition-[transform,background-color,box-shadow,border-color] duration-150 ease-out hover:-translate-y-0.5 hover:after:absolute hover:after:inset-x-0 hover:after:top-full hover:after:box-content hover:after:h-0.5 hover:after:border-transparent hover:after:[border-bottom-width:inherit] hover:after:content-[''] hover:bg-gray-50 hover:shadow-md dark:border-white/10 dark:bg-white/5 dark:hover:bg-white/10 dark:hover:shadow-[0_10px_30px_rgba(0,0,0,0.22)] sm:w-[220px]">
                                            <div className="text-sm font-semibold text-gray-900 dark:text-zinc-100">Enabled</div>
                                            <Switch
                                                checked={settings.category[type].enabled}
                                                disabled={!hydrated}
                                                onCheckedChange={(v) => setCategory(type, { enabled: v })}
                                                ariaLabel={`Enable ${type} notifications`}
                                            />
                                        </div>
                                        <div className="sm:w-[220px]">
                                            <Select
                                                value={settings.category[type].priority}
                                                disabled={!hydrated}
                                                onChange={(v) => setCategory(type, { priority: v as NotificationPriority })}
                                                ariaLabel={`${type} priority`}
                                            >
                                                {priorities.map((p) => (
                                                    <option key={p} value={p}>
                                                        {p.charAt(0).toUpperCase() + p.slice(1)}
                                                    </option>
                                                ))}
                                            </Select>
                                        </div>
                                        <div className="sm:w-[220px]">
                                            <Select
                                                value={settings.category[type].routing}
                                                disabled={!hydrated}
                                                onChange={(v) => setCategory(type, { routing: v as NotificationRouting })}
                                                ariaLabel={`${type} routing`}
                                            >
                                                {routings.map((r) => (
                                                    <option key={r} value={r}>
                                                        {r === "inApp" ? "In-app popup" : "History only"}
                                                    </option>
                                                ))}
                                            </Select>
                                        </div>
                                    </div>
                                </div>
                            </div>
                        ))}
                    </CardContent>
                </Card>

                <Card className="dark:border-white/10 dark:bg-white/5 dark:text-white dark:hover:bg-white/10 dark:hover:shadow-[0_10px_30px_rgba(0,0,0,0.22)]">
                    <CardHeader>
                        <CardTitle className="dark:text-white">Account & Security</CardTitle>
                        <CardDescription>Profile, authentication, security, and device management.</CardDescription>
                    </CardHeader>
                    <CardContent>
                        <Tabs defaultValue="profile" className="w-full">
                            <TabsList className="grid w-full h-auto grid-cols-6 gap-1 lg:h-10 lg:grid-cols-5 lg:gap-0">
                                <TabsTrigger value="profile" className="col-span-2 px-1 sm:px-3 py-2.5 lg:col-span-1 lg:py-1.5">Profile</TabsTrigger>
                                <TabsTrigger value="security" className="col-span-2 px-1 sm:px-3 py-2.5 lg:col-span-1 lg:py-1.5">Security</TabsTrigger>
                                <TabsTrigger value="devices" className="col-span-2 px-1 sm:px-3 py-2.5 lg:col-span-1 lg:py-1.5">Devices</TabsTrigger>
                                <TabsTrigger value="telephony" className="col-span-2 col-start-2 px-1 sm:px-3 py-2.5 lg:col-span-1 lg:col-start-auto lg:py-1.5">Telephony</TabsTrigger>
                                <TabsTrigger value="recording" className="col-span-2 col-start-4 px-1 sm:px-3 py-2.5 lg:col-span-1 lg:col-start-auto lg:py-1.5">Recording</TabsTrigger>
                            </TabsList>

                            {/* Profile Tab */}
                            <TabsContent value="profile" className="space-y-4">
                                <div className="rounded-2xl border border-gray-200 bg-white p-4 space-y-4 shadow-sm transition-[transform,background-color,box-shadow,border-color] duration-150 ease-out hover:-translate-y-0.5 hover:after:absolute hover:after:inset-x-0 hover:after:top-full hover:after:box-content hover:after:h-0.5 hover:after:border-transparent hover:after:[border-bottom-width:inherit] hover:after:content-[''] hover:bg-gray-50 hover:shadow-md dark:border-white/10 dark:bg-white/5 dark:hover:bg-white/10 dark:hover:shadow-[0_10px_30px_rgba(0,0,0,0.22)]">
                                    <div className="text-sm font-semibold text-gray-900 dark:text-zinc-100">Profile Information</div>
                                    {!user && profileLoading ? (
                                        <LoadingState title="Loading profile…" />
                                    ) : !user ? (
                                        // The profile read has finished without a profile: a failed read.
                                        <ErrorState requestId={failedReadRequestId(profileReadError)} onRetry={() => refreshUser()} />
                                    ) : (
                                        <div className="space-y-4">
                                            <div className="space-y-2">
                                                <Label htmlFor="profileName">Name</Label>
                                                <Input
                                                    id="profileName"
                                                    value={profileName}
                                                    onChange={(e) => setProfileName(e.target.value)}
                                                    maxLength={100}
                                                    placeholder="Your full name"
                                                />
                                            </div>
                                            <div className="space-y-2">
                                                <Label htmlFor="profileBusiness">Business name</Label>
                                                <Input
                                                    id="profileBusiness"
                                                    value={profileBusiness}
                                                    onChange={(e) => setProfileBusiness(e.target.value)}
                                                    maxLength={100}
                                                    readOnly={!canEditBusinessName}
                                                    disabled={!canEditBusinessName}
                                                    placeholder="Acme Inc."
                                                />
                                            </div>
                                            <div className="space-y-2">
                                                <Label htmlFor="profileTimezone">Timezone</Label>
                                                {canEditBusinessName ? (
                                                    <Select
                                                        id="profileTimezone"
                                                        ariaLabel="Timezone"
                                                        value={profileTimezone}
                                                        onChange={(next) => { setProfileTimezone(next); setTimezoneError(null); }}
                                                        ariaInvalid={timezoneError ? true : undefined}
                                                        ariaDescribedBy={timezoneError ? timezoneErrorId : undefined}
                                                    >
                                                        {!profileTimezone && <option value="" disabled>{FIELD_NOT_SET_TEXT}</option>}
                                                        {profileTimezone && !timeZones.includes(profileTimezone) && (
                                                            <option value={profileTimezone}>{profileTimezone}</option>
                                                        )}
                                                        {timeZones.map((zone) => (
                                                            <option key={zone} value={zone}>{zone}</option>
                                                        ))}
                                                    </Select>
                                                ) : (
                                                    <Input
                                                        id="profileTimezone"
                                                        value={user.account_timezone ?? FIELD_NOT_SET_TEXT}
                                                        readOnly
                                                        disabled
                                                    />
                                                )}
                                                {timezoneError ? (
                                                    <p id={timezoneErrorId} role="alert" className="text-sm text-red-600 dark:text-red-400">{timezoneError}</p>
                                                ) : null}
                                            </div>
                                            <div className="space-y-2">
                                                <Label htmlFor="profileEmail">Email</Label>
                                                <Input
                                                    id="profileEmail"
                                                    type="email"
                                                    value={user.email}
                                                    readOnly
                                                    disabled
                                                />
                                                <div className="text-xs text-muted-foreground">
                                                    Email is the identifier you signed in with — contact support to change it.
                                                </div>
                                            </div>
                                            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3 rounded-lg border border-border bg-muted/30 p-3 text-xs">
                                                <div>
                                                    <div className="font-semibold text-muted-foreground">Role</div>
                                                    <div className="mt-0.5 text-foreground">{user.role}</div>
                                                </div>
                                                <div>
                                                    <div className="font-semibold text-muted-foreground">AI minutes remaining</div>
                                                    <div className="mt-0.5 text-foreground tabular-nums">
                                                        {remainingMinutesLabel(user)}
                                                    </div>
                                                </div>
                                                <div>
                                                    <div className="font-semibold text-muted-foreground">Tenant</div>
                                                    <div className="mt-0.5 text-foreground font-mono truncate" title={user.tenant_id ?? ""}>
                                                        {user.tenant_id ? user.tenant_id.slice(0, 8) + "…" : "—"}
                                                    </div>
                                                </div>
                                            </div>
                                            <div className="flex justify-end">
                                                <Button onClick={handleSaveProfile} disabled={!profileDirty || savingProfile}>
                                                    {savingProfile ? (
                                                        <><Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden /> Saving…</>
                                                    ) : (
                                                        "Save changes"
                                                    )}
                                                </Button>
                                            </div>
                                        </div>
                                    )}
                                </div>
                            </TabsContent>

                            {/* Security Tab */}
                            {/* Security Tab — MOVED (goals.md §4).
                                The controls now live at /security, a main
                                sidebar destination. This tab stays as a pointer
                                so anyone whose muscle memory or bookmark lands
                                here is sent to the new place instead of finding
                                a gap — and so the same MFA/passkey controls do
                                not exist in two files, quietly drifting apart. */}
                            <TabsContent value="security" className="space-y-4">
                                <div className="rounded-2xl border border-gray-200 bg-white p-5 shadow-sm dark:border-white/10 dark:bg-white/5">
                                    <div className="flex items-start gap-3">
                                        <Lock className="mt-0.5 h-5 w-5 shrink-0 text-muted-foreground" aria-hidden />
                                        <div className="min-w-0">
                                            <div className="text-sm font-semibold text-gray-900 dark:text-zinc-100">
                                                Security has moved
                                            </div>
                                            <p className="mt-1 text-sm text-muted-foreground">
                                                Password, two-factor authentication, passkeys, active
                                                sessions and — for administrators — API keys and audit
                                                activity are now in one place, reachable from the sidebar.
                                            </p>
                                            <a
                                                href="/security"
                                                className="mt-3 inline-flex items-center gap-1.5 rounded-lg border border-border bg-background px-3 py-2 text-sm font-medium text-foreground transition-colors hover:bg-accent"
                                            >
                                                Go to Security
                                            </a>
                                        </div>
                                    </div>
                                </div>
                            </TabsContent>

                            {/* Devices Tab */}
                            <TabsContent value="devices" className="space-y-4">
                                <DeviceList token={token} />
                            </TabsContent>

                            {/* Telephony Tab */}
                            <TabsContent value="telephony" className="space-y-4">
                                {user && (
                                    <p className="text-sm leading-6 text-muted-foreground">
                                        Telephone (PSTN / SIP) usage is not included in AI minutes. Check rates with your carrier before making calls.{" "}
                                        <a
                                            href="/docs/settings-and-security/#telephony"
                                            target="_blank"
                                            rel="noopener noreferrer"
                                            className="font-medium text-foreground underline underline-offset-4"
                                        >
                                            Phone setup guide<span className="sr-only"> (opens in a new tab)</span>
                                        </a>
                                    </p>
                                )}
                                {/* The server refuses every /telephony/sip read unless the role is tenant_admin, partner_admin or platform_admin
                                    (legacy admin / owner / super_admin included): same list as canEditBusinessName. */}
                                {!user ? (
                                    profileLoading ? <LoadingState title="Loading telephony settings…" /> : null
                                ) : canEditBusinessName ? (
                                    // space-y-6: the same gap the Telephony cards keep between themselves.
                                    <div className="space-y-6">
                                        <TelephonyProvidersSection />
                                        <TelephonyBuyCard />
                                    </div>
                                ) : (
                                    <div className="space-y-6">
                                        <div className="rounded-2xl border border-gray-200 bg-white p-5 shadow-sm dark:border-white/10 dark:bg-white/5">
                                            <p className="text-sm text-muted-foreground">
                                                Phone lines are managed by your account admin. Ask an admin if a line needs to be added or changed.
                                            </p>
                                        </div>
                                        <TelephonyBuyCard />
                                    </div>
                                )}
                            </TabsContent>

                            <TabsContent value="recording" className="space-y-4">
                                <RecordingPolicySection canEdit={["tenant_admin", "platform_admin", "admin", "owner"].includes(String(user?.role ?? ""))} />
                            </TabsContent>
                        </Tabs>
                    </CardContent>
                </Card>
                <ProviderKeysSection tenantId={user?.tenant_id} userId={user?.id}
                    canEdit={["tenant_admin", "partner_admin", "platform_admin", "admin", "owner", "super_admin"].includes(String(user?.role ?? ""))} />
            </div>
        </DashboardLayout>
    );
}
