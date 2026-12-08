import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  ArrowRight,
  Cloud,
  Download,
  FileArchive,
  FileCode2,
  FileText,
  FileType,
  FolderDown,
  HelpCircle,
  PanelRight,
  Pin,
  Puzzle,
  ShieldCheck,
  TriangleAlert,
  CheckCircle2,
} from "lucide-react";
import { PRIVACY_POLICY_URL } from "../ServerProcessingNotice";
import { openSidePanel, prepareSidePanel } from "./side-panel";

/**
 * First-run welcome page (opened by the install listener in background.js).
 *
 * The window id is resolved and the side panel enabled at page load, so the
 * click handler can call `chrome.sidePanel.open()` synchronously and keep the
 * user gesture. If the browser still refuses, an inline fallback explains the
 * pin-and-click route.
 */

type PanelStatus = "idle" | "opened" | "failed";

function getVersion(): string {
  try {
    return chrome.runtime.getManifest().version;
  } catch {
    return "";
  }
}

function SectionTitle({ id, children }: { id: string; children: string }) {
  return (
    <h2
      id={id}
      className="text-xs font-semibold uppercase tracking-wider text-slate-500"
    >
      {children}
    </h2>
  );
}

function Step({
  index,
  icon,
  title,
  description,
}: {
  index: number;
  icon: React.ReactNode;
  title: string;
  description: string;
}) {
  return (
    <li className="card p-5 flex flex-col gap-3">
      <div className="flex items-center gap-3">
        <span
          aria-hidden="true"
          className="size-8 rounded-full bg-brand text-white flex items-center justify-center text-sm font-bold"
        >
          {index}
        </span>
        <span aria-hidden="true" className="text-brand">
          {icon}
        </span>
      </div>
      <h3 className="text-lg leading-snug font-semibold text-slate-900">
        {title}
      </h3>
      <p className="text-sm text-slate-600 leading-relaxed">{description}</p>
    </li>
  );
}

function Format({ icon, label }: { icon: React.ReactNode; label: string }) {
  return (
    <li className="flex items-center gap-2 rounded-lg bg-white border border-slate-200 px-3 py-2 text-sm font-medium text-slate-700">
      <span aria-hidden="true" className="text-brand">
        {icon}
      </span>
      {label}
    </li>
  );
}

export default function Welcome() {
  const { t } = useTranslation();
  const [status, setStatus] = useState<PanelStatus>("idle");
  const tabIdRef = useRef<number | null>(null);
  const version = getVersion();

  // Resolve this tab and enable the panel for it only BEFORE any click.
  useEffect(() => {
    let cancelled = false;
    prepareSidePanel().then((id) => {
      if (!cancelled) tabIdRef.current = id;
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const handleOpenPanel = () => {
    // No await before this call: open() needs the live user gesture.
    openSidePanel(tabIdRef.current).then((ok) =>
      setStatus(ok ? "opened" : "failed"),
    );
  };

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900">
      <div
        aria-hidden="true"
        className="absolute inset-x-0 top-0 h-80 bg-gradient-to-b from-brand-light/70 to-transparent pointer-events-none"
      />
      <main className="relative max-w-3xl mx-auto px-5 py-12 sm:py-16 space-y-12">
        {/* Hero */}
        <header className="flex flex-col items-center text-center gap-5">
          <img
            src="/icons/128x128.png"
            alt=""
            width={80}
            height={80}
            className="size-20 rounded-2xl shadow-lg shadow-indigo-500/20"
          />
          {version && (
            <span className="rounded-full bg-brand-light text-indigo-800 px-3 py-1 text-xs font-semibold">
              {t("welcome.badge", { version })}
            </span>
          )}
          <h1 className="text-3xl sm:text-4xl font-bold tracking-tight text-slate-900 text-balance">
            {t("welcome.title")}
          </h1>
          <p className="max-w-xl text-base sm:text-lg text-slate-600 leading-relaxed">
            {t("welcome.subtitle")}
          </p>
          <div className="flex flex-col items-center gap-2 w-full sm:w-auto">
            <button
              type="button"
              onClick={handleOpenPanel}
              className="btn-primary w-full sm:w-auto inline-flex items-center justify-center gap-2 text-base px-6 py-3 cursor-pointer focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand"
            >
              <PanelRight className="size-5" aria-hidden="true" />
              {t("welcome.cta")}
              <ArrowRight className="size-4" aria-hidden="true" />
            </button>
            <p className="text-xs text-slate-500">{t("welcome.ctaHint")}</p>
          </div>

          <div aria-live="polite" className="w-full max-w-xl text-left">
            {status === "opened" && (
              <p className="flex items-start gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-900">
                <CheckCircle2
                  className="size-5 shrink-0 text-emerald-600"
                  aria-hidden="true"
                />
                {t("welcome.opened")}
              </p>
            )}
            {status === "failed" && (
              <div
                role="alert"
                className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-950 space-y-2"
              >
                <p className="flex items-center gap-2 font-semibold">
                  <TriangleAlert
                    className="size-5 shrink-0 text-amber-600"
                    aria-hidden="true"
                  />
                  {t("welcome.fallbackTitle")}
                </p>
                <p>{t("welcome.fallbackIntro")}</p>
                <ol className="space-y-2">
                  <li className="flex items-start gap-2">
                    <Puzzle
                      className="size-4 mt-0.5 shrink-0"
                      aria-hidden="true"
                    />
                    {t("welcome.fallbackStep1")}
                  </li>
                  <li className="flex items-start gap-2">
                    <Pin
                      className="size-4 mt-0.5 shrink-0"
                      aria-hidden="true"
                    />
                    {t("welcome.fallbackStep2")}
                  </li>
                </ol>
              </div>
            )}
          </div>
        </header>

        {/* How it works */}
        <section aria-labelledby="how" className="space-y-4">
          <SectionTitle id="how">{t("welcome.stepsTitle")}</SectionTitle>
          <ol className="grid gap-4 sm:grid-cols-3">
            <Step
              index={1}
              icon={<Pin className="size-5" />}
              title={t("welcome.step1Title")}
              description={t("welcome.step1Description")}
            />
            <Step
              index={2}
              icon={<PanelRight className="size-5" />}
              title={t("welcome.step2Title")}
              description={t("welcome.step2Description")}
            />
            <Step
              index={3}
              icon={<Download className="size-5" />}
              title={t("welcome.step3Title")}
              description={t("welcome.step3Description")}
            />
          </ol>
        </section>

        {/* Formats */}
        <section aria-labelledby="formats" className="space-y-4">
          <SectionTitle id="formats">{t("welcome.formatsTitle")}</SectionTitle>
          <ul className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <Format
              icon={<FileArchive className="size-4" />}
              label={t("welcome.formatZip")}
            />
            <Format
              icon={<FileCode2 className="size-4" />}
              label={t("welcome.formatHtml")}
            />
            <Format
              icon={<FileType className="size-4" />}
              label={t("welcome.formatMarkdown")}
            />
            <Format
              icon={<FileText className="size-4" />}
              label={t("welcome.formatText")}
            />
          </ul>
          <p className="text-sm text-slate-600">{t("welcome.formatsNote")}</p>
        </section>

        {/* Privacy + cloud */}
        <section className="grid gap-4 sm:grid-cols-2">
          <div className="card p-5 space-y-2">
            <h2 className="flex items-center gap-2 text-lg leading-snug font-semibold text-slate-900">
              <ShieldCheck
                className="size-5 shrink-0 text-brand"
                aria-hidden="true"
              />
              {t("welcome.privacyTitle")}
            </h2>
            <p className="text-sm text-slate-600 leading-relaxed">
              {t("welcome.privacyBody")}
            </p>
            <a
              href={PRIVACY_POLICY_URL}
              target="_blank"
              rel="noreferrer"
              className="inline-block text-sm font-medium text-indigo-700 underline underline-offset-2 hover:text-indigo-900 rounded focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand"
            >
              {t("welcome.privacyLink")}
            </a>
          </div>
          <div className="card p-5 space-y-2">
            <h2 className="flex items-center gap-2 text-lg leading-snug font-semibold text-slate-900">
              <Cloud
                className="size-5 shrink-0 text-brand"
                aria-hidden="true"
              />
              {t("welcome.cloudTitle")}
            </h2>
            <p className="text-sm text-slate-600 leading-relaxed">
              {t("welcome.cloudBody")}
            </p>
          </div>
        </section>

        {/* FAQ */}
        <section aria-labelledby="faq" className="space-y-4">
          <SectionTitle id="faq">{t("welcome.faqTitle")}</SectionTitle>
          <dl className="card divide-y divide-slate-100">
            {[
              [FolderDown, "faq1Q", "faq1A"],
              [FileArchive, "faq2Q", "faq2A"],
              [HelpCircle, "faq3Q", "faq3A"],
            ].map(([Icon, q, a]) => {
              const I = Icon as typeof FolderDown;
              return (
                <div key={q as string} className="p-5 flex gap-3">
                  <I
                    className="size-5 mt-0.5 shrink-0 text-brand"
                    aria-hidden="true"
                  />
                  <div className="space-y-1">
                    <dt className="text-base font-semibold text-slate-900">
                      {t(`welcome.${q as string}`)}
                    </dt>
                    <dd className="text-sm text-slate-600 leading-relaxed">
                      {t(`welcome.${a as string}`)}
                    </dd>
                  </div>
                </div>
              );
            })}
          </dl>
        </section>
      </main>
    </div>
  );
}
