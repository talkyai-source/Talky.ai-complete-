"use client";

import dynamic from "next/dynamic";
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Hero } from "@/components/ui/helix-hero";

const SecondaryHero = dynamic(() => import("@/components/home/secondary-hero").then((m) => m.SecondaryHero), {
  ssr: true,
  loading: () => <SectionPlaceholder minHeightClassName="min-h-[70vh]" />,
});

const StatsSection = dynamic(() => import("@/components/home/stats-section").then((m) => m.StatsSection), {
  ssr: true,
  loading: () => <SectionPlaceholder minHeightClassName="min-h-[260px]" />,
});

const ConnectorStatusSection = dynamic(
  () => import("@/components/home/connector-status-section").then((m) => m.ConnectorStatusSection),
  {
    ssr: true,
    loading: () => <SectionPlaceholder minHeightClassName="min-h-[420px]" />,
  },
);

const FeaturesSection = dynamic(() => import("@/components/home/features-section").then((m) => m.FeaturesSection), {
  ssr: true,
  loading: () => <SectionPlaceholder minHeightClassName="min-h-[420px]" />,
});

const PackagesSection = dynamic(() => import("@/components/home/packages-section").then((m) => m.PackagesSection), {
  ssr: true,
  loading: () => <SectionPlaceholder minHeightClassName="min-h-[520px]" />,
});

const CTASection = dynamic(() => import("@/components/home/cta-section").then((m) => m.CTASection), {
  ssr: true,
  loading: () => <SectionPlaceholder minHeightClassName="min-h-[320px]" />,
});

const Footer = dynamic(() => import("@/components/home/footer").then((m) => m.Footer), {
  ssr: true,
  loading: () => <SectionPlaceholder minHeightClassName="min-h-[240px]" />,
});

function SectionPlaceholder({ minHeightClassName }: { minHeightClassName: string }) {
  return (
    <section className={`bg-cyan-50 dark:bg-black ${minHeightClassName}`}>
      <div className="mx-auto h-full max-w-7xl px-4 md:px-6 lg:px-8" />
    </section>
  );
}

export function FAQSection() {
  const items = [
    {
      question: "What is Talk-Lee AI?",
      answer:
        "Talk-Lee AI provides voice agents for configured inbound and outbound calling workflows, with campaign settings and Call History.",
    },
    {
      question: "Do I need technical expertise to use Talk-Lee AI?",
      answer: "The campaign wizard lets you choose a persona, enter a greeting and select approved actions. Connecting a phone line may require help from your provider.",
    },
    {
      question: "Can Talk-Lee AI connect to my existing phone system or CRM?",
      answer: "Talk-Lee AI connects to your phone system through a SIP trunk and can log calls to HubSpot or Salesforce with the Business plan. Call logging requires a connected CRM and must be enabled for your account. See the Connectors section on this page for the status of each.",
    },
    {
      question: "How does Talk-Lee AI learn my company information?",
      answer: "Upload .md or .txt files to a campaign's Knowledge Base so your agent answers from your own information. Nothing is imported from websites.",
    },
    {
      question: "Can calls be transferred to human agents?",
      answer: "Only when it is set up, and a person answering is not guaranteed. On outgoing calls the campaign must list transfer among its approved actions and name the destination numbers. On incoming calls the campaign's transfer option must be on, the destination must be on your approved list, and the phone line must carry calls both ways. Otherwise the agent can note a request for your team to review. Callbacks are scheduled on outgoing campaigns only.",
    },
    {
      question: "Is Talk-Lee AI secure and compliant?",
      answer: "Access, consent and recording controls are available. Review the configuration, data handling and applicable requirements for your intended use before launch.",
    },
    {
      question: "Can I resell Talk-Lee AI under my own brand?",
      answer: "Not yet. A white‑label program is planned and is not available in this release. Contact us to register your interest.",
    },
    {
      question: "Do you provide phone numbers for campaigns?",
      answer: "On request. Under Settings, Telephony, Buy Now, upload the documents asked for; staff review each request and contact you about the next steps, so it is not instant. You can also connect your own SIP trunk and numbers. Telephone (PSTN / SIP) usage is not included in AI minutes.",
    },
  ];

  return (
    <section id="faq" className="bg-cyan-50 dark:bg-black py-20 px-4 md:px-6 lg:px-8 overflow-hidden">
      <div className="max-w-5xl mx-auto">
        <h2 className="text-center text-2xl md:text-3xl font-semibold text-primary dark:text-foreground">
          Frequently Asked Questions
        </h2>
        <div className="mt-10 space-y-3">
          {items.map((item) => (
            <details
              key={item.question}
              className="group rounded-2xl border border-gray-200 bg-transparent backdrop-blur-sm p-5 shadow-sm transition-[transform,filter,border-color,box-shadow] duration-200 ease-out hover:-translate-y-0.5 hover:after:absolute hover:after:inset-x-0 hover:after:top-full hover:after:box-content hover:after:h-[calc((2px-0.5%)/1.01)] hover:after:border-transparent hover:after:[border-bottom-width:inherit] hover:after:content-[''] hover:scale-[1.01] hover:brightness-[1.02] hover:border-gray-200 hover:shadow-md dark:border-border/70"
              style={{
                backgroundImage: "var(--home-card-gradient)",
                backgroundSize: "cover",
                backgroundRepeat: "no-repeat",
              }}
            >
              <summary className="cursor-pointer list-none font-semibold text-primary dark:text-foreground">
                {item.question}
              </summary>
              <p className="mt-3 text-sm sm:text-base text-gray-700 dark:text-muted-foreground leading-relaxed">
                {item.answer}
              </p>
            </details>
          ))}
        </div>
      </div>
    </section>
  );
}

const HERO_VIDEO_SRC = "/images/hero-navbar-video.mp4";

type HeroVideoWindow = Window & { __heroVideo?: Promise<Blob | null>; __heroVideoUrl?: string };

const REDUCED_MOTION_QUERY = "(prefers-reduced-motion: reduce)";

function subscribeReducedMotion(onChange: () => void) {
  const query = window.matchMedia?.(REDUCED_MOTION_QUERY);
  query?.addEventListener?.("change", onChange);
  return () => query?.removeEventListener?.("change", onChange);
}

function prefersReducedMotion() {
  return window.matchMedia?.(REDUCED_MOTION_QUERY)?.matches ?? false;
}

export function NavbarHeroBackgroundVideo() {
  const [videoSrc, setVideoSrc] = useState<string | undefined>(undefined);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const videoARef = useRef<HTMLVideoElement | null>(null);
  const videoBRef = useRef<HTMLVideoElement | null>(null);
  const [isInView, setIsInView] = useState(true);
  // QA F1-16: with "reduce motion" on, the hero stays on its poster. There is
  // no autoPlay attribute, so nothing plays before this is known.
  const reducedMotion = useSyncExternalStore(subscribeReducedMotion, prefersReducedMotion, () => false);
  const [opacityA, setOpacityA] = useState(1);
  const [opacityB, setOpacityB] = useState(0);
  const activeRef = useRef<"A" | "B">("A");
  const crossfading = useRef(false);
  const CROSSFADE_START = 0.6;
  const CROSSFADE_MS = 500;

  const fallbackPoster = `data:image/svg+xml;utf8,${encodeURIComponent(
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#001022"/>
      <stop offset="1" stop-color="#004d5e"/>
    </linearGradient>
    <filter id="blur" x="-20%" y="-20%" width="140%" height="140%">
      <feGaussianBlur stdDeviation="44"/>
    </filter>
  </defs>
  <rect width="1920" height="1080" fill="url(#bg)"/>
  <g filter="url(#blur)" opacity="0.9">
    <path d="M0 780 C 240 736 480 844 720 802 C 960 760 1200 700 1440 764 C 1680 828 1800 892 1920 868 L1920 1080 L0 1080 Z" fill="#00fff0" fill-opacity="0.22"/>
    <path d="M0 842 C 280 802 520 910 780 872 C 1040 834 1260 784 1500 836 C 1740 888 1840 936 1920 922 L1920 1080 L0 1080 Z" fill="#00bcd4" fill-opacity="0.18"/>
    <path d="M0 910 C 240 880 520 1002 780 960 C 1040 918 1240 886 1480 916 C 1720 946 1840 990 1920 980 L1920 1080 L0 1080 Z" fill="#3b82f6" fill-opacity="0.12"/>
  </g>
</svg>`
  )}`;

  const safePlay = (v: HTMLVideoElement) => {
    const p = v.play();
    if (p && typeof (p as Promise<void>).catch === "function") (p as Promise<void>).catch(() => {});
  };

  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    const io = new IntersectionObserver(
      (entries) => setIsInView(Boolean(entries[0]?.isIntersecting)),
      { threshold: 0.01 }
    );
    io.observe(el);
    return () => io.disconnect();
  }, []);

  // Both crossfade elements play the same file. Pointing each at the URL makes
  // the browser download it twice, so the file is fetched once (started by an
  // inline script in page.tsx, which also attaches the resulting blob URL to
  // both elements before hydration) and shared. This effect adopts that URL,
  // or fetches the file itself if the script did not run.
  useEffect(() => {
    const w = window as HeroVideoWindow;
    let cancelled = false;
    const resolveUrl = (): Promise<string> => {
      if (w.__heroVideoUrl) return Promise.resolve(w.__heroVideoUrl);
      return (
        w.__heroVideo ??
        fetch(HERO_VIDEO_SRC)
          .then((res) => (res.ok ? res.blob() : null))
          .catch(() => null)
      ).then((blob) => {
        if (!blob) return HERO_VIDEO_SRC;
        w.__heroVideoUrl ??= URL.createObjectURL(blob);
        return w.__heroVideoUrl;
      });
    };
    void resolveUrl().then((url) => {
      if (!cancelled) setVideoSrc(url);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const a = videoARef.current;
    const b = videoBRef.current;
    if (!a || !b || !videoSrc) return;
    if (!isInView || reducedMotion) {
      try { a.pause(); } catch {}
      try { b.pause(); } catch {}
      return;
    }
    if (activeRef.current === "A") safePlay(a);
    else safePlay(b);
  }, [isInView, videoSrc, reducedMotion]);

  useEffect(() => {
    const a = videoARef.current;
    const b = videoBRef.current;
    if (!a || !b) return;
    let rafId = 0;

    const startCrossfade = (from: HTMLVideoElement, to: HTMLVideoElement, fromId: "A" | "B") => {
      if (crossfading.current) return;
      crossfading.current = true;
      to.currentTime = 0;
      safePlay(to);
      const toId = fromId === "A" ? "B" : "A";
      const setFrom = fromId === "A" ? setOpacityA : setOpacityB;
      const setTo = toId === "A" ? setOpacityA : setOpacityB;
      setTo(1);
      setFrom(0);
      activeRef.current = toId;
      setTimeout(() => {
        try { from.pause(); } catch {}
        crossfading.current = false;
      }, CROSSFADE_MS + 100);
    };

    const poll = () => {
      if (activeRef.current === "A") {
        const d = a.duration;
        if (Number.isFinite(d) && d > 0 && d - a.currentTime <= CROSSFADE_START) {
          startCrossfade(a, b, "A");
        }
      } else {
        const d = b.duration;
        if (Number.isFinite(d) && d > 0 && d - b.currentTime <= CROSSFADE_START) {
          startCrossfade(b, a, "B");
        }
      }
      rafId = requestAnimationFrame(poll);
    };

    rafId = requestAnimationFrame(poll);
    return () => cancelAnimationFrame(rafId);
  }, []);

  const videoClass = "absolute inset-0 h-full w-full object-cover";
  const transitionStyle = `opacity ${CROSSFADE_MS}ms ease-in-out`;

  return (
    <div
      ref={wrapRef}
      // Spans the navbar strip plus the full hero at any height: the hero is
      // min-h since 8fd92e44 and can grow past one screen, where h-screen
      // left a flat band below the video.
      className="pointer-events-none absolute inset-x-0 bottom-0 top-[calc(-1*var(--home-navbar-height))] z-0 overflow-hidden"
      aria-hidden="true"
      style={{
        backgroundImage: `url("${fallbackPoster}")`,
        backgroundSize: "cover",
        backgroundRepeat: "no-repeat",
        backgroundPosition: "center",
        backgroundColor: "#001022",
      }}
    >
      <video
        ref={videoARef}
        className={videoClass}
        style={{ opacity: opacityA, transition: transitionStyle }}
        src={videoSrc}
        data-hero-video=""
        suppressHydrationWarning
        muted
        playsInline
        preload="metadata"
        poster={fallbackPoster}
        disablePictureInPicture
        disableRemotePlayback
      />
      <video
        ref={videoBRef}
        className={videoClass}
        style={{ opacity: opacityB, transition: transitionStyle }}
        src={videoSrc}
        data-hero-video=""
        suppressHydrationWarning
        muted
        playsInline
        preload="metadata"
        disablePictureInPicture
        disableRemotePlayback
      />
    </div>
  );
}

export function HomeLazySections() {
  return (
    <>
      {/* One positioning context for the video and the hero, so the video's
          bottom-0 tracks the hero's real height instead of one screen. */}
      <div className="relative">
        <NavbarHeroBackgroundVideo />
        <div className="relative z-10">
          <Hero
            title="AI Voice Agent Platform for Seamless Call Automation"
            description={[
              "Configure AI voice agents for inbound enquiries and outbound campaigns using your approved business information.",
              "Choose a supported model and voice, set calling rules, and review the effective configuration before starting a campaign.",
              "Review Call History and captured details to decide what needs a follow-up or a correction from your team.",
            ]}
            adjustForNavbar
            stats={[
              { label: "Inbound & outbound", value: "Calls" },
              { label: "Campaign settings", value: "Controls" },
              { label: "Review outcomes", value: "Records" },
            ]}
          />
        </div>
      </div>
      <div className="relative z-10">
        <SecondaryHero />
        <StatsSection />
        <PackagesSection />
        <ConnectorStatusSection />
        <FeaturesSection />
        <CTASection />
        <FAQSection />
        <Footer />
      </div>
    </>
  );
}
