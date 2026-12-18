"use client";

import Link from "next/link";
import {
  Activity,
  AlertCircle,
  Ban,
  Bell,
  CalendarClock,
  CheckCircle2,
  Clock,
  KeyRound,
  LogOut,
  PhoneCall,
  PhoneOutgoing,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  XCircle,
} from "lucide-react";
import { FormEvent, useCallback, useEffect, useState } from "react";

import {
  addAdminOptOut,
  cancelAdminDealAlert,
  cancelAdminScheduledCall,
  createAdminDealAlert,
  createAdminScheduledCall,
  fetchAdminCalls,
  fetchAdminDealAlerts,
  fetchAdminEvents,
  fetchAdminOptOuts,
  fetchAdminOverview,
  fetchAdminScheduledCalls,
  getAdminSessionStatus,
  removeAdminOptOut,
  signInAdmin,
  signOutAdmin,
} from "@/lib/admin-api";
import type {
  AdminActivityEvent,
  AdminCallRecord,
  AdminDealAlert,
  AdminOptOutEntry,
  AdminOverview,
  AdminScheduledCall,
} from "@/lib/admin-types";

type DashboardTab = "calls" | "scheduled" | "alerts" | "events" | "optouts";

const LANGUAGE_CHOICES = [
  { code: "auto", label: "Auto (EN / KN / HI / ML / TA / TE / PA)" },
  { code: "en-IN", label: "English (India)" },
  { code: "kn-IN", label: "Kannada (ಕನ್ನಡ)" },
  { code: "hi-IN", label: "Hindi (हिन्दी)" },
  { code: "ml-IN", label: "Malayalam (മലയാളം)" },
  { code: "ta-IN", label: "Tamil (தமிழ்)" },
  { code: "te-IN", label: "Telugu (తెలుగు)" },
  { code: "pa-IN", label: "Punjabi (ਪੰਜਾਬੀ)" },
];

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleString([], {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function defaultScheduleInputValue(): string {
  const dt = new Date(Date.now() + 5 * 60_000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(
    dt.getHours()
  )}:${pad(dt.getMinutes())}`;
}

function statusBadgeClass(status: string): string {
  const norm = status.toLowerCase();
  if (norm.includes("completed") || norm === "dispatched" || norm === "triggered") {
    return "border-emerald-200 bg-emerald-50 text-emerald-800";
  }
  if (norm.includes("failed") || norm === "cancelled") {
    return "border-rose-200 bg-rose-50 text-rose-800";
  }
  if (
    norm === "scheduled" ||
    norm === "active" ||
    norm === "dispatching" ||
    norm === "streaming" ||
    norm.includes("answered") ||
    norm.includes("initiated") ||
    norm === "queued"
  ) {
    return "border-[#e4c8b6] bg-[#f9ece4] text-[#8b4c2b]";
  }
  return "border-[#e6dfd4] bg-[#fcfaf6] text-[#6b645c]";
}

export function AdminDashboard() {
  const [authChecked, setAuthChecked] = useState(false);
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [authSource, setAuthSource] = useState("none");
  const [loginKey, setLoginKey] = useState("");
  const [loginError, setLoginError] = useState<string | null>(null);
  const [loginPending, setLoginPending] = useState(false);

  const [overview, setOverview] = useState<AdminOverview | null>(null);
  const [calls, setCalls] = useState<AdminCallRecord[]>([]);
  const [scheduledCalls, setScheduledCalls] = useState<AdminScheduledCall[]>([]);
  const [dealAlerts, setDealAlerts] = useState<AdminDealAlert[]>([]);
  const [events, setEvents] = useState<AdminActivityEvent[]>([]);
  const [optOuts, setOptOuts] = useState<AdminOptOutEntry[]>([]);
  const [activeTab, setActiveTab] = useState<DashboardTab>("calls");

  const [loadingData, setLoadingData] = useState(false);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [bannerError, setBannerError] = useState<string | null>(null);
  const [bannerSuccess, setBannerSuccess] = useState<string | null>(null);

  const [phoneInput, setPhoneInput] = useState("");
  const [customerName, setCustomerName] = useState("");
  const [language, setLanguage] = useState("auto");
  const [contextNote, setContextNote] = useState("");
  const [callNow, setCallNow] = useState(false);
  const [scheduledLocal, setScheduledLocal] = useState(defaultScheduleInputValue);
  const [consentGranted, setConsentGranted] = useState(false);
  const [submittingCall, setSubmittingCall] = useState(false);

  const [dndPhone, setDndPhone] = useState("");
  const [dndReason, setDndReason] = useState("");
  const [submittingDnd, setSubmittingDnd] = useState(false);

  const [alertPhone, setAlertPhone] = useState("");
  const [alertQuery, setAlertQuery] = useState("");
  const [alertMaxPrice, setAlertMaxPrice] = useState("");
  const [alertCity, setAlertCity] = useState("");
  const [submittingAlert, setSubmittingAlert] = useState(false);

  const loadAll = useCallback(async () => {
    setLoadingData(true);
    try {
      const [ov, cl, sc, al, ev, dnd] = await Promise.all([
        fetchAdminOverview(),
        fetchAdminCalls(50),
        fetchAdminScheduledCalls(50),
        fetchAdminDealAlerts(50),
        fetchAdminEvents(50),
        fetchAdminOptOuts(),
      ]);
      setOverview(ov);
      setCalls(cl.calls);
      setScheduledCalls(sc.scheduled_calls);
      setDealAlerts(al.alerts);
      setEvents(ev.events);
      setOptOuts(dnd.opt_outs);
      setBannerError(null);
    } catch (err) {
      const status = (err as { status?: number }).status;
      if (status === 401) {
        setIsAuthenticated(false);
      }
      setBannerError(err instanceof Error ? err.message : "Failed to load dashboard data.");
    } finally {
      setLoadingData(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const session = await getAdminSessionStatus();
        if (!active) return;
        setIsAuthenticated(session.authenticated);
        setAuthSource(session.source);
        setAuthChecked(true);
        if (session.authenticated) {
          await loadAll();
        }
      } catch {
        if (active) setAuthChecked(true);
      }
    })();
    return () => {
      active = false;
    };
  }, [loadAll]);

  useEffect(() => {
    if (!isAuthenticated || !autoRefresh) return;
    const id = window.setInterval(() => {
      void loadAll();
    }, 10_000);
    return () => window.clearInterval(id);
  }, [isAuthenticated, autoRefresh, loadAll]);

  async function handleLogin(e: FormEvent) {
    e.preventDefault();
    setLoginError(null);
    setLoginPending(true);
    try {
      await signInAdmin(loginKey);
      setLoginKey("");
      setIsAuthenticated(true);
      setAuthSource("cookie");
      await loadAll();
    } catch (err) {
      setLoginError(err instanceof Error ? err.message : "Invalid admin key.");
    } finally {
      setLoginPending(false);
    }
  }

  async function handleSignOut() {
    await signOutAdmin();
    setIsAuthenticated(false);
    setAuthSource("none");
    setOverview(null);
  }

  async function handleSubmitCall(e: FormEvent) {
    e.preventDefault();
    setBannerError(null);
    setBannerSuccess(null);

    if (!consentGranted) {
      setBannerError("Confirm explicit customer consent before initiating or scheduling a call.");
      return;
    }

    let scheduledIso: string | undefined;
    if (!callNow) {
      const parsed = new Date(scheduledLocal);
      if (Number.isNaN(parsed.getTime())) {
        setBannerError("Choose a valid scheduled date and time.");
        return;
      }
      scheduledIso = parsed.toISOString();
    }

    setSubmittingCall(true);
    try {
      const res = await createAdminScheduledCall({
        to_number: phoneInput.trim(),
        customer_name: customerName.trim() || undefined,
        language,
        context_note: contextNote.trim() || undefined,
        consent_granted: consentGranted,
        call_now: callNow,
        scheduled_for: scheduledIso,
      });

      if (res.mode === "immediate" && res.dispatched_call) {
        setBannerSuccess(
          `Call initiated to ${res.dispatched_call.to_number_masked} (${res.dispatched_call.status}).`
        );
        setActiveTab("calls");
      } else if (res.scheduled_call) {
        setBannerSuccess(
          `Scheduled call to ${res.scheduled_call.to_number_masked} for ${formatDateTime(
            res.scheduled_call.scheduled_for
          )}.`
        );
        setActiveTab("scheduled");
      }

      setContextNote("");
      await loadAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed to submit call.");
    } finally {
      setSubmittingCall(false);
    }
  }

  async function handleCancelScheduled(jobId: string) {
    setBannerError(null);
    try {
      await cancelAdminScheduledCall(jobId);
      setBannerSuccess("Scheduled call cancelled.");
      await loadAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Unable to cancel scheduled call.");
    }
  }

  async function handleAddOptOut(e: FormEvent) {
    e.preventDefault();
    setBannerError(null);
    setSubmittingDnd(true);
    try {
      const entry = await addAdminOptOut(dndPhone.trim(), dndReason.trim());
      setDndPhone("");
      setDndReason("");
      setBannerSuccess(`Added ${entry.phone_masked} to Do-Not-Call list.`);
      await loadAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed to add Do-Not-Call entry.");
    } finally {
      setSubmittingDnd(false);
    }
  }

  async function handleRemoveOptOut(phoneSha256: string) {
    setBannerError(null);
    try {
      await removeAdminOptOut(phoneSha256);
      setBannerSuccess("Removed number from Do-Not-Call list.");
      await loadAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed to remove entry.");
    }
  }

  async function handleCreateDealAlert(e: FormEvent) {
    e.preventDefault();
    setBannerError(null);
    setBannerSuccess(null);
    setSubmittingAlert(true);
    try {
      const parsedBudget = alertMaxPrice.trim() ? Number(alertMaxPrice.trim()) : undefined;
      if (parsedBudget !== undefined && (!Number.isFinite(parsedBudget) || parsedBudget <= 0)) {
        setBannerError("Max budget must be a positive amount in INR.");
        setSubmittingAlert(false);
        return;
      }
      const created = await createAdminDealAlert({
        to_number: alertPhone.trim(),
        query: alertQuery.trim(),
        location: alertCity.trim() || undefined,
        max_price: parsedBudget,
        language,
      });
      setAlertQuery("");
      setAlertMaxPrice("");
      setBannerSuccess(
        `Saved Deal Alert for '${created.query}' (${created.to_number_masked}).`
      );
      await loadAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed to save Deal Alert.");
    } finally {
      setSubmittingAlert(false);
    }
  }

  async function handleCancelDealAlert(alertId: string) {
    setBannerError(null);
    try {
      await cancelAdminDealAlert(alertId);
      setBannerSuccess("Deal alert cancelled.");
      await loadAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Unable to cancel deal alert.");
    }
  }

  if (!authChecked) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#faf5ed] px-4">
        <div className="rounded-xl border border-[#e6dfd4] bg-white px-6 py-7 text-sm text-[#6b645c] shadow-xs">
          Checking session…
        </div>
      </div>
    );
  }

  if (!isAuthenticated) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center bg-[#faf5ed] px-4 py-12">
        <div className="w-full max-w-md rounded-xl border border-[#e6dfd4] bg-white p-7 shadow-sm">
          <div className="mb-6 flex items-center justify-between border-b border-[#efe9df] pb-4">
            <img
              src="/rusti-wordmark.png"
              alt="RUSTI"
              className="h-8 w-[76px] object-contain"
            />
            <span className="inline-flex items-center gap-1.5 text-xs font-medium text-[#6b645c]">
              <KeyRound className="h-3.5 w-3.5 text-[#a55f3a]" />
              Admin Sign In
            </span>
          </div>

          <h1 className="text-lg font-semibold text-[#111111]">Calling Operations Console</h1>
          <p className="mt-1 text-xs text-[#6b645c]">
            Enter your server-side <code className="font-mono">ADMIN_DASHBOARD_API_KEY</code> to
            monitor calls and manage scheduled callbacks.
          </p>

          {loginError && (
            <div className="mt-4 flex items-start gap-2 rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-800">
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-rose-600" />
              <span>{loginError}</span>
            </div>
          )}

          <form onSubmit={handleLogin} className="mt-5 space-y-4">
            <div>
              <label className="mb-1.5 block text-xs font-medium text-[#44403c]">
                Admin API Key
              </label>
              <input
                type="password"
                required
                value={loginKey}
                onChange={(e) => setLoginKey(e.target.value)}
                placeholder="Enter ADMIN_DASHBOARD_API_KEY"
                className="w-full rounded-lg border border-[#dfd6c9] bg-[#fcfaf6] px-3.5 py-2.5 text-sm text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:bg-white focus:outline-none"
              />
            </div>
            <button
              type="submit"
              disabled={loginPending}
              className="w-full rounded-lg bg-[#111111] px-4 py-2.5 text-sm font-medium text-white transition hover:bg-[#2a2a2a] disabled:opacity-60"
            >
              {loginPending ? "Verifying…" : "Sign In to Operations"}
            </button>
          </form>

          <div className="mt-5 border-t border-[#efe9df] pt-4 text-center">
            <Link href="/" className="text-xs font-medium text-[#6b645c] hover:text-[#111111]">
              ← Back to Browser Voice Lab
            </Link>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-[#faf5ed] text-[#111111]">
      {/* Top Navigation */}
      <header className="sticky top-0 z-30 border-b border-[#e6dfd4] bg-[#faf5ed]/95 backdrop-blur">
        <div className="mx-auto flex max-w-7xl items-center justify-between gap-4 px-4 py-3 sm:px-6 lg:px-8">
          <div className="flex items-center gap-4">
            <Link href="/dashboard" className="flex items-center gap-3" aria-label="RUSTI Operations">
              <img
                src="/rusti-wordmark.png"
                alt="RUSTI"
                className="h-8 w-[76px] object-contain"
              />
            </Link>
            <span className="hidden h-5 w-px bg-[#dfd6c9] sm:inline-block" />
            <div className="hidden sm:block">
              <p className="text-sm font-medium text-[#111111]">Calling Operations</p>
              <p className="text-xs text-[#6b645c]">
                {overview?.sandbox_only ? "Sandbox verified destination mode" : "Production outbound mode"}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <nav className="flex items-center rounded-lg border border-[#e6dfd4] bg-white p-0.5 text-xs font-medium">
              <Link
                href="/"
                className="rounded-md px-3 py-1.5 text-[#6b645c] transition hover:text-[#111111]"
              >
                Voice Lab
              </Link>
              <Link
                href="/dashboard"
                className="rounded-md bg-[#111111] px-3 py-1.5 text-white"
              >
                Operations
              </Link>
            </nav>

            <button
              type="button"
              onClick={() => setAutoRefresh((v) => !v)}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition ${
                autoRefresh
                  ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                  : "border-[#e6dfd4] bg-white text-[#6b645c]"
              }`}
            >
              <Activity className={`h-3.5 w-3.5 ${autoRefresh ? "animate-pulse" : ""}`} />
              <span className="hidden sm:inline">Live 10s</span>
            </button>

            <button
              type="button"
              onClick={() => void loadAll()}
              disabled={loadingData}
              className="inline-flex items-center gap-1.5 rounded-lg border border-[#e6dfd4] bg-white px-2.5 py-1.5 text-xs font-medium text-[#44403c] transition hover:bg-[#fcfaf6]"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loadingData ? "animate-spin" : ""}`} />
              <span className="hidden sm:inline">Refresh</span>
            </button>

            {authSource === "cookie" && (
              <button
                type="button"
                onClick={() => void handleSignOut()}
                className="inline-flex items-center gap-1.5 rounded-lg border border-[#e6dfd4] bg-white px-2.5 py-1.5 text-xs font-medium text-[#6b645c] transition hover:border-rose-200 hover:bg-rose-50 hover:text-rose-800"
              >
                <LogOut className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">Lock</span>
              </button>
            )}
          </div>
        </div>
      </header>

      <main className="mx-auto flex max-w-7xl flex-col gap-5 px-4 py-6 sm:px-6 lg:px-8">
        {/* Feedback Banners */}
        {bannerError && (
          <div className="flex items-start gap-2.5 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-900">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-rose-600" />
            <span>{bannerError}</span>
          </div>
        )}
        {bannerSuccess && (
          <div className="flex items-start gap-2.5 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-900">
            <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600" />
            <span>{bannerSuccess}</span>
          </div>
        )}

        {/* KPI Cards */}
        <section className="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-7">
          {[
            { label: "Total Calls", value: overview?.total_calls ?? 0, tone: "text-[#111111]" },
            { label: "Active Now", value: overview?.active_calls ?? 0, tone: "text-[#a55f3a]" },
            { label: "Completed", value: overview?.completed_calls ?? 0, tone: "text-emerald-700" },
            { label: "Scheduled Queue", value: overview?.scheduled_pending ?? 0, tone: "text-[#111111]" },
            { label: "Deal Alerts", value: overview?.active_alerts ?? 0, tone: "text-[#a55f3a]" },
            { label: "App Events", value: overview?.total_events ?? 0, tone: "text-[#111111]" },
            { label: "Do-Not-Call", value: overview?.opt_outs ?? 0, tone: "text-rose-700" },
          ].map((card) => (
            <div
              key={card.label}
              className="rounded-xl border border-[#e6dfd4] bg-white p-4 shadow-xs"
            >
              <p className="text-xs font-medium text-[#6b645c]">{card.label}</p>
              <p className={`mt-1 text-2xl font-semibold tabular-nums ${card.tone}`}>
                {card.value}
              </p>
            </div>
          ))}
        </section>

        {/* Main Workspace */}
        <section className="grid grid-cols-1 gap-6 lg:grid-cols-12">
          {/* Left: Manual Call & Schedule Form */}
          <div className="rounded-xl border border-[#e6dfd4] bg-white p-6 shadow-xs lg:col-span-4">
            <div className="mb-4 border-b border-[#efe9df] pb-3">
              <h2 className="flex items-center gap-2 text-base font-semibold text-[#111111]">
                <PhoneOutgoing className="h-4 w-4 text-[#a55f3a]" />
                Add Number &amp; Schedule Call
              </h2>
              <p className="mt-0.5 text-xs text-[#6b645c]">
                Place an immediate call or queue one for a specific date and time.
              </p>
            </div>

            <form onSubmit={handleSubmitCall} className="space-y-4">
              <div>
                <label className="mb-1 block text-xs font-medium text-[#44403c]">
                  Customer Name <span className="text-[#8c847a]">(optional)</span>
                </label>
                <input
                  type="text"
                  maxLength={80}
                  value={customerName}
                  onChange={(e) => setCustomerName(e.target.value)}
                  placeholder="e.g. Karthik"
                  className="w-full rounded-lg border border-[#dfd6c9] bg-[#fcfaf6] px-3 py-2 text-sm text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:bg-white focus:outline-none"
                />
              </div>

              <div>
                <label className="mb-1 block text-xs font-medium text-[#44403c]">
                  Phone Number (E.164)
                </label>
                <input
                  type="tel"
                  required
                  value={phoneInput}
                  onChange={(e) => setPhoneInput(e.target.value)}
                  placeholder="+919876543210"
                  className="w-full rounded-lg border border-[#dfd6c9] bg-[#fcfaf6] px-3 py-2 font-mono text-sm text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:bg-white focus:outline-none"
                />
                {overview?.sandbox_only && (
                  <p className="mt-1 text-[11px] text-[#8b4c2b]">
                    Sandbox guard active: restricted to your verified test number until{" "}
                    <code>TELER_SANDBOX_ONLY=false</code>.
                  </p>
                )}
              </div>

              <div>
                <label className="mb-1 block text-xs font-medium text-[#44403c]">
                  Language Mode
                </label>
                <select
                  value={language}
                  onChange={(e) => setLanguage(e.target.value)}
                  className="w-full rounded-lg border border-[#dfd6c9] bg-[#fcfaf6] px-3 py-2 text-sm text-[#111111] focus:border-[#a55f3a] focus:bg-white focus:outline-none"
                >
                  {LANGUAGE_CHOICES.map((opt) => (
                    <option key={opt.code} value={opt.code}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label className="mb-1 block text-xs font-medium text-[#44403c]">
                  Call Purpose / AI Context <span className="text-[#8c847a]">(optional)</span>
                </label>
                <textarea
                  rows={3}
                  maxLength={500}
                  value={contextNote}
                  onChange={(e) => setContextNote(e.target.value)}
                  placeholder="e.g. Customer registered today and searched for HP laptops under ₹35,000."
                  className="w-full rounded-lg border border-[#dfd6c9] bg-[#fcfaf6] px-3 py-2 text-sm text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:bg-white focus:outline-none"
                />
              </div>

              <div className="grid grid-cols-2 gap-2">
                <button
                  type="button"
                  onClick={() => setCallNow(false)}
                  className={`flex items-center justify-center gap-1.5 rounded-lg border px-3 py-2 text-xs font-medium transition ${
                    !callNow
                      ? "border-[#a55f3a] bg-[#f9ece4]/70 text-[#111111]"
                      : "border-[#e6dfd4] bg-[#fcfaf6] text-[#6b645c]"
                  }`}
                >
                  <CalendarClock className="h-3.5 w-3.5" />
                  Schedule Time
                </button>
                <button
                  type="button"
                  onClick={() => setCallNow(true)}
                  className={`flex items-center justify-center gap-1.5 rounded-lg border px-3 py-2 text-xs font-medium transition ${
                    callNow
                      ? "border-[#a55f3a] bg-[#f9ece4]/70 text-[#111111]"
                      : "border-[#e6dfd4] bg-[#fcfaf6] text-[#6b645c]"
                  }`}
                >
                  <PhoneCall className="h-3.5 w-3.5" />
                  Call Now
                </button>
              </div>

              {!callNow && (
                <div>
                  <label className="mb-1 block text-xs font-medium text-[#44403c]">
                    Date &amp; Time (Local)
                  </label>
                  <input
                    type="datetime-local"
                    required
                    value={scheduledLocal}
                    onChange={(e) => setScheduledLocal(e.target.value)}
                    className="w-full rounded-lg border border-[#dfd6c9] bg-[#fcfaf6] px-3 py-2 text-sm text-[#111111] focus:border-[#a55f3a] focus:bg-white focus:outline-none"
                  />
                </div>
              )}

              <label className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-[#e6dfd4] bg-[#fcfaf6] p-3 text-xs text-[#44403c]">
                <input
                  type="checkbox"
                  checked={consentGranted}
                  onChange={(e) => setConsentGranted(e.target.checked)}
                  className="mt-0.5 h-4 w-4 accent-[#111111]"
                />
                <span>Customer has given explicit consent to receive an AI call on this number.</span>
              </label>

              <button
                type="submit"
                disabled={submittingCall}
                className="flex w-full items-center justify-center gap-2 rounded-lg bg-[#111111] px-4 py-2.5 text-sm font-medium text-white transition hover:bg-[#2a2a2a] disabled:opacity-60"
              >
                {callNow ? <PhoneCall className="h-4 w-4" /> : <Clock className="h-4 w-4" />}
                {submittingCall
                  ? "Submitting…"
                  : callNow
                  ? "Place Call Now"
                  : "Schedule Outbound Call"}
              </button>
            </form>

            {/* System Readiness */}
            <div className="mt-6 space-y-2 border-t border-[#efe9df] pt-4 text-xs text-[#6b645c]">
              <div className="flex items-center justify-between">
                <span>FreJun Teler</span>
                <span className={overview?.teler_ready ? "font-medium text-emerald-700" : "text-rose-700"}>
                  {overview?.teler_ready ? "Configured" : "Not configured"}
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span>Background Scheduler</span>
                <span className={overview?.scheduler_enabled ? "font-medium text-emerald-700" : "text-[#8b4c2b]"}>
                  {overview?.scheduler_enabled ? "Running" : "Paused"}
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span>Rusti Marketplace API</span>
                <span className={overview?.marketplace_ready ? "font-medium text-[#111111]" : "text-[#8c847a]"}>
                  {overview?.marketplace_ready ? "Configured" : "Mock fallback"}
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span>Auto-Call Hours</span>
                <span className="font-mono text-[#111111]">
                  {overview?.allowed_calling_hours_ist ?? "09:00-21:00 IST"}
                </span>
              </div>
            </div>
          </div>

          {/* Right: Monitoring Tables */}
          <div className="rounded-xl border border-[#e6dfd4] bg-white p-6 shadow-xs lg:col-span-8">
            <div className="mb-5 flex flex-wrap gap-1.5 border-b border-[#efe9df] pb-4">
              {[
                { id: "calls" as const, label: `Call History (${calls.length})`, icon: PhoneCall },
                {
                  id: "scheduled" as const,
                  label: `Scheduled Queue (${scheduledCalls.length})`,
                  icon: CalendarClock,
                },
                {
                  id: "alerts" as const,
                  label: `Deal Alerts (${dealAlerts.length})`,
                  icon: Bell,
                },
                { id: "events" as const, label: `App Events (${events.length})`, icon: Activity },
                { id: "optouts" as const, label: `Do-Not-Call (${optOuts.length})`, icon: Ban },
              ].map((tab) => {
                const Icon = tab.icon;
                const selected = activeTab === tab.id;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    onClick={() => setActiveTab(tab.id)}
                    className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
                      selected
                        ? "border-[#111111] bg-[#111111] text-white"
                        : "border-[#e6dfd4] bg-[#fcfaf6] text-[#6b645c] hover:border-[#cfc5b7] hover:text-[#111111]"
                    }`}
                  >
                    <Icon className="h-3.5 w-3.5" />
                    {tab.label}
                  </button>
                );
              })}
            </div>

            {activeTab === "calls" && (
              <div className="overflow-x-auto">
                {calls.length === 0 ? (
                  <p className="py-12 text-center text-sm text-[#8c847a]">No calls recorded yet.</p>
                ) : (
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-[#efe9df] text-[#6b645c]">
                      <tr>
                        <th className="pb-3 pr-3 font-medium">Number</th>
                        <th className="pb-3 pr-3 font-medium">Status</th>
                        <th className="pb-3 pr-3 font-medium">Lang / Source</th>
                        <th className="pb-3 pr-3 font-medium">Context &amp; Summary</th>
                        <th className="pb-3 font-medium">Created</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#f2ede5]">
                      {calls.map((c) => (
                        <tr key={c.internal_call_id} className="align-top">
                          <td className="py-3 pr-3 font-mono text-[#111111]">
                            <div>{c.to_number_masked}</div>
                            {c.duration_secs !== null && (
                              <div className="mt-0.5 text-[11px] text-[#8c847a]">
                                {c.duration_secs}s
                              </div>
                            )}
                          </td>
                          <td className="py-3 pr-3">
                            <span
                              className={`inline-block rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${statusBadgeClass(
                                c.status
                              )}`}
                            >
                              {c.status}
                            </span>
                            {c.error_message && (
                              <p className="mt-1 max-w-[200px] text-[11px] text-rose-700">
                                {c.error_message}
                              </p>
                            )}
                          </td>
                          <td className="py-3 pr-3 text-[#44403c]">
                            <div className="font-medium">{c.language}</div>
                            <div className="text-[11px] text-[#8c847a]">{c.trigger_source}</div>
                          </td>
                          <td className="max-w-xs py-3 pr-3 text-[#44403c]">
                            {c.context_note && (
                              <p className="text-[11px] font-medium text-[#8b4c2b]">
                                Note: {c.context_note}
                              </p>
                            )}
                            {c.summary_text ? (
                              <p className="mt-1 text-[11px] text-[#6b645c]">{c.summary_text}</p>
                            ) : (
                              !c.context_note && <span className="text-[#b5ada2]">—</span>
                            )}
                          </td>
                          <td className="whitespace-nowrap py-3 text-[#6b645c]">
                            {formatDateTime(c.created_at)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            )}

            {activeTab === "scheduled" && (
              <div className="overflow-x-auto">
                {scheduledCalls.length === 0 ? (
                  <p className="py-12 text-center text-sm text-[#8c847a]">
                    No scheduled calls in queue yet. Use the form on the left to add one.
                  </p>
                ) : (
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-[#efe9df] text-[#6b645c]">
                      <tr>
                        <th className="pb-3 pr-3 font-medium">Customer</th>
                        <th className="pb-3 pr-3 font-medium">Scheduled Time</th>
                        <th className="pb-3 pr-3 font-medium">Status</th>
                        <th className="pb-3 pr-3 font-medium">Lang / Context</th>
                        <th className="pb-3 font-medium">Action</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#f2ede5]">
                      {scheduledCalls.map((job) => (
                        <tr key={job.job_id} className="align-top">
                          <td className="py-3 pr-3">
                            <div className="font-mono text-[#111111]">{job.to_number_masked}</div>
                            {job.customer_name && (
                              <div className="text-[11px] text-[#6b645c]">{job.customer_name}</div>
                            )}
                          </td>
                          <td className="whitespace-nowrap py-3 pr-3 text-[#111111]">
                            {formatDateTime(job.scheduled_for)}
                          </td>
                          <td className="py-3 pr-3">
                            <span
                              className={`inline-block rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${statusBadgeClass(
                                job.status
                              )}`}
                            >
                              {job.status}
                            </span>
                            {job.error_message && (
                              <p className="mt-1 max-w-[180px] text-[11px] text-rose-700">
                                {job.error_message}
                              </p>
                            )}
                          </td>
                          <td className="max-w-xs py-3 pr-3 text-[#44403c]">
                            <div className="font-medium">{job.language}</div>
                            {job.context_note && (
                              <p className="mt-0.5 text-[11px] text-[#6b645c]">{job.context_note}</p>
                            )}
                          </td>
                          <td className="py-3">
                            {job.status === "scheduled" ? (
                              <button
                                type="button"
                                onClick={() => void handleCancelScheduled(job.job_id)}
                                className="inline-flex items-center gap-1 rounded-md border border-rose-200 bg-rose-50 px-2.5 py-1 text-[11px] font-medium text-rose-800 hover:bg-rose-100"
                              >
                                <XCircle className="h-3 w-3" />
                                Cancel
                              </button>
                            ) : (
                              <span className="text-[#b5ada2]">—</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            )}

            {activeTab === "alerts" && (
              <div className="space-y-5">
                <form
                  onSubmit={handleCreateDealAlert}
                  className="grid grid-cols-1 gap-2.5 rounded-lg border border-[#efe9df] bg-[#fcfaf6] p-3.5 sm:grid-cols-12"
                >
                  <input
                    type="tel"
                    required
                    value={alertPhone}
                    onChange={(e) => setAlertPhone(e.target.value)}
                    placeholder="+919876543210"
                    className="rounded-lg border border-[#dfd6c9] bg-white px-3 py-2 font-mono text-xs text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:outline-none sm:col-span-3"
                  />
                  <input
                    type="text"
                    required
                    value={alertQuery}
                    onChange={(e) => setAlertQuery(e.target.value)}
                    placeholder="Watch item (e.g. iPhone 13, Enfield)"
                    className="rounded-lg border border-[#dfd6c9] bg-white px-3 py-2 text-xs text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:outline-none sm:col-span-4"
                  />
                  <input
                    type="number"
                    min={1}
                    value={alertMaxPrice}
                    onChange={(e) => setAlertMaxPrice(e.target.value)}
                    placeholder="Max Rs"
                    className="rounded-lg border border-[#dfd6c9] bg-white px-3 py-2 text-xs text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:outline-none sm:col-span-2"
                  />
                  <input
                    type="text"
                    value={alertCity}
                    onChange={(e) => setAlertCity(e.target.value)}
                    placeholder="City"
                    className="rounded-lg border border-[#dfd6c9] bg-white px-3 py-2 text-xs text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:outline-none sm:col-span-1"
                  />
                  <button
                    type="submit"
                    disabled={submittingAlert}
                    className="rounded-lg bg-[#111111] px-3 py-2 text-xs font-medium text-white hover:bg-[#2a2a2a] disabled:opacity-60 sm:col-span-2"
                  >
                    {submittingAlert ? "Saving…" : "Add Alert"}
                  </button>
                </form>

                <div className="overflow-x-auto">
                  {dealAlerts.length === 0 ? (
                    <p className="py-10 text-center text-sm text-[#8c847a]">
                      No Deal Alerts saved yet. Buyers can create alerts by asking during a call or from above.
                    </p>
                  ) : (
                    <table className="w-full text-left text-xs">
                      <thead>
                        <tr className="border-b border-[#efe9df] text-[#6b645c]">
                          <th className="pb-2.5 pr-3 font-medium">Buyer</th>
                          <th className="pb-2.5 pr-3 font-medium">Watching For</th>
                          <th className="pb-2.5 pr-3 font-medium">Max Price / City</th>
                          <th className="pb-2.5 pr-3 font-medium">Status</th>
                          <th className="pb-2.5 pr-3 font-medium">Matched Listing</th>
                          <th className="pb-2.5 font-medium">Action</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[#f2ece3]">
                        {dealAlerts.map((alert) => (
                          <tr key={alert.alert_id} className="align-top">
                            <td className="py-3 pr-3 font-mono font-medium text-[#111111]">
                              {alert.to_number_masked}
                              <div className="text-[11px] font-normal text-[#8c847a]">
                                {alert.source === "voice_call" ? "Voice Call" : "Dashboard"}
                              </div>
                            </td>
                            <td className="py-3 pr-3 font-medium text-[#111111]">
                              {alert.query}
                              {alert.category_slug && (
                                <div className="text-[11px] font-normal text-[#6b645c]">
                                  Category: {alert.category_slug}
                                </div>
                              )}
                            </td>
                            <td className="py-3 pr-3 text-[#44403c]">
                              {alert.max_price !== null ? `Up to Rs ${alert.max_price.toLocaleString("en-IN")}` : "Any price"}
                              <div className="text-[11px] text-[#6b645c]">
                                {alert.location || "All cities"}
                              </div>
                            </td>
                            <td className="py-3 pr-3">
                              <span
                                className={`inline-block rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${statusBadgeClass(
                                  alert.status
                                )}`}
                              >
                                {alert.status}
                              </span>
                            </td>
                            <td className="max-w-xs py-3 pr-3 text-[#44403c]">
                              {alert.matched_product_title ? (
                                <div>
                                  <span className="font-medium text-[#111111]">
                                    {alert.matched_product_title}
                                  </span>
                                  {alert.matched_price !== null && (
                                    <span className="ml-1.5 text-emerald-700">
                                      (Rs {alert.matched_price.toLocaleString("en-IN")})
                                    </span>
                                  )}
                                  {alert.last_triggered_at && (
                                    <div className="text-[11px] text-[#6b645c]">
                                      Matched {formatDateTime(alert.last_triggered_at)}
                                    </div>
                                  )}
                                </div>
                              ) : (
                                <span className="text-[#8c847a]">Waiting for match…</span>
                              )}
                            </td>
                            <td className="py-3">
                              {alert.status === "active" ? (
                                <button
                                  type="button"
                                  onClick={() => void handleCancelDealAlert(alert.alert_id)}
                                  className="inline-flex items-center gap-1 rounded-md border border-[#dfd6c9] bg-white px-2.5 py-1 text-[11px] font-medium text-[#44403c] hover:border-rose-200 hover:bg-rose-50 hover:text-rose-800"
                                >
                                  <XCircle className="h-3 w-3" />
                                  Cancel
                                </button>
                              ) : (
                                <span className="text-[#9c9489]">—</span>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              </div>
            )}

            {activeTab === "events" && (
              <div className="overflow-x-auto">
                {events.length === 0 ? (
                  <p className="py-12 text-center text-sm text-[#8c847a]">
                    No Rusti app activity events received yet.
                  </p>
                ) : (
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-[#efe9df] text-[#6b645c]">
                      <tr>
                        <th className="pb-3 pr-3 font-medium">Event Type</th>
                        <th className="pb-3 pr-3 font-medium">Customer ID</th>
                        <th className="pb-3 pr-3 font-medium">Consent</th>
                        <th className="pb-3 pr-3 font-medium">Metadata</th>
                        <th className="pb-3 font-medium">Received</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#f2ede5]">
                      {events.map((ev) => (
                        <tr key={ev.event_id} className="align-top">
                          <td className="py-3 pr-3 font-medium text-[#8b4c2b]">{ev.event_type}</td>
                          <td className="py-3 pr-3 font-mono text-[#111111]">{ev.customer_id}</td>
                          <td className="py-3 pr-3">
                            {ev.opted_out ? (
                              <span className="inline-flex items-center gap-1 text-rose-700">
                                <ShieldAlert className="h-3.5 w-3.5" /> Opted Out
                              </span>
                            ) : ev.consent_granted ? (
                              <span className="inline-flex items-center gap-1 text-emerald-700">
                                <ShieldCheck className="h-3.5 w-3.5" /> Granted
                              </span>
                            ) : (
                              <span className="text-[#8c847a]">Unknown</span>
                            )}
                          </td>
                          <td className="max-w-xs break-all py-3 pr-3 font-mono text-[11px] text-[#6b645c]">
                            {ev.metadata_json}
                          </td>
                          <td className="whitespace-nowrap py-3 text-[#6b645c]">
                            {formatDateTime(ev.received_at)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            )}

            {activeTab === "optouts" && (
              <div className="space-y-5">
                <form onSubmit={handleAddOptOut} className="grid grid-cols-1 gap-3 sm:grid-cols-12">
                  <input
                    type="tel"
                    required
                    value={dndPhone}
                    onChange={(e) => setDndPhone(e.target.value)}
                    placeholder="+919876543210"
                    className="rounded-lg border border-[#dfd6c9] bg-[#fcfaf6] px-3 py-2 font-mono text-xs text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:bg-white focus:outline-none sm:col-span-4"
                  />
                  <input
                    type="text"
                    maxLength={200}
                    value={dndReason}
                    onChange={(e) => setDndReason(e.target.value)}
                    placeholder="Reason (e.g. Customer requested no calls)"
                    className="rounded-lg border border-[#dfd6c9] bg-[#fcfaf6] px-3 py-2 text-xs text-[#111111] placeholder:text-[#9c9489] focus:border-[#a55f3a] focus:bg-white focus:outline-none sm:col-span-5"
                  />
                  <button
                    type="submit"
                    disabled={submittingDnd}
                    className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-medium text-rose-800 hover:bg-rose-100 disabled:opacity-60 sm:col-span-3"
                  >
                    {submittingDnd ? "Blocking…" : "Block Number"}
                  </button>
                </form>

                {optOuts.length === 0 ? (
                  <p className="py-8 text-center text-sm text-[#8c847a]">
                    No numbers in Do-Not-Call list.
                  </p>
                ) : (
                  <div className="divide-y divide-[#efe9df] rounded-lg border border-[#e6dfd4]">
                    {optOuts.map((entry) => (
                      <div
                        key={entry.phone_sha256}
                        className="flex items-center justify-between px-4 py-3 text-xs"
                      >
                        <div>
                          <span className="font-mono font-medium text-[#111111]">
                            {entry.phone_masked}
                          </span>
                          {entry.reason && (
                            <span className="ml-3 text-[#6b645c]">{entry.reason}</span>
                          )}
                        </div>
                        <button
                          type="button"
                          onClick={() => void handleRemoveOptOut(entry.phone_sha256)}
                          className="inline-flex items-center gap-1 rounded-md border border-[#e6dfd4] bg-white px-2.5 py-1 text-[11px] text-[#44403c] hover:border-rose-200 hover:bg-rose-50 hover:text-rose-800"
                        >
                          <Trash2 className="h-3 w-3" />
                          Remove
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>
        </section>
      </main>
    </div>
  );
}
