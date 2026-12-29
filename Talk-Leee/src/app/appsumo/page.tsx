import type { Metadata } from "next";
import Link from "next/link";
import { AudioLines, CircleHelp } from "lucide-react";

import { Activation } from "./activation";
import { Landing } from "./landing";

export const metadata: Metadata = {
  title: "AppSumo activation | Talk-Lee",
  robots: { index: false, follow: false },
  referrer: "no-referrer",
};

type Props = { searchParams: Promise<{ result?: string | string[] }> };

export default async function ActivationPage({ searchParams }: Props) {
  const raw = (await searchParams).result;
  const result = typeof raw === "string" ? raw : "";
  return (
    <main className="min-h-dvh bg-muted/50 text-foreground">
      <header className="border-b bg-background">
        <div className="mx-auto flex max-w-5xl items-center justify-between gap-4 px-5 py-4 sm:px-8">
          <Link href="/" className="inline-flex items-center gap-2 text-xl font-bold tracking-tight">
            <AudioLines aria-hidden className="size-6" /> Talk-Lee
          </Link>
          <Link href="/contact" className="inline-flex items-center gap-1.5 text-sm font-medium underline-offset-4 hover:underline">
            <CircleHelp aria-hidden className="size-4" /> Get help
          </Link>
        </div>
      </header>
      <div className="mx-auto max-w-2xl px-4 py-8 sm:px-7 sm:py-12">
        <div className="mb-6">
          <h1 className="text-3xl font-semibold tracking-tight text-balance">Activate your Talk-Lee deal</h1>
          <p className="mt-2 text-base leading-7 text-muted-foreground">
            Link your AppSumo purchase to a workspace, then create your first calling campaign.
          </p>
        </div>
        <section aria-label="AppSumo activation" className="overflow-hidden rounded-2xl border bg-card text-card-foreground shadow-sm">
          <div className="border-b px-5 py-4 sm:px-8">
            <span className="text-sm font-medium text-muted-foreground">AppSumo license</span>
          </div>
          <div className="space-y-6 p-5 sm:p-8">
            <Activation result={result} />
          </div>
        </section>
        <p className="mx-auto mt-5 max-w-lg text-center text-xs leading-5 text-muted-foreground">
          Keep your license details private. Support will never need your password or sign-in code.
        </p>
        <Landing result={result} />
      </div>
    </main>
  );
}
