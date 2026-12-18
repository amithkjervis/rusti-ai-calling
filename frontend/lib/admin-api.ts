import type {
  AdminActivityEvent,
  AdminCallRecord,
  AdminDealAlert,
  AdminDealAlertCreatePayload,
  AdminOptOutEntry,
  AdminOverview,
  AdminScheduleCreatePayload,
  AdminScheduledCall,
} from "./admin-types";

async function adminFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api/admin/${path}`, {
    ...init,
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  const text = await response.text();
  let parsed: Record<string, unknown> = {};
  try {
    parsed = text ? (JSON.parse(text) as Record<string, unknown>) : {};
  } catch {
    parsed = {};
  }
  if (!response.ok) {
    const detail =
      typeof parsed.detail === "string"
        ? parsed.detail
        : Array.isArray(parsed.detail)
        ? JSON.stringify(parsed.detail)
        : `Request failed (HTTP ${response.status})`;
    const err = new Error(detail) as Error & { status?: number };
    err.status = response.status;
    throw err;
  }
  return parsed as T;
}

export async function getAdminSessionStatus(): Promise<{ authenticated: boolean; source: string }> {
  const res = await fetch("/api/admin/session", { cache: "no-store" });
  return (await res.json()) as { authenticated: boolean; source: string };
}

export async function signInAdmin(apiKey: string): Promise<void> {
  const res = await fetch("/api/admin/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ apiKey }),
  });
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(body.detail || `Authentication failed (HTTP ${res.status})`);
  }
}

export async function signOutAdmin(): Promise<void> {
  await fetch("/api/admin/session", { method: "DELETE" });
}

export function fetchAdminOverview(): Promise<AdminOverview> {
  return adminFetch<AdminOverview>("overview");
}

export function fetchAdminCalls(limit = 50): Promise<{ calls: AdminCallRecord[]; total: number }> {
  return adminFetch(`calls?limit=${limit}`);
}

export function fetchAdminScheduledCalls(
  limit = 50
): Promise<{ scheduled_calls: AdminScheduledCall[]; total: number }> {
  return adminFetch(`scheduled-calls?limit=${limit}`);
}

export function fetchAdminEvents(
  limit = 50
): Promise<{ events: AdminActivityEvent[]; total: number }> {
  return adminFetch(`events?limit=${limit}`);
}

export function fetchAdminOptOuts(): Promise<{ opt_outs: AdminOptOutEntry[]; total: number }> {
  return adminFetch("opt-outs");
}

export function createAdminScheduledCall(payload: AdminScheduleCreatePayload): Promise<{
  mode: "immediate" | "scheduled";
  scheduled_call: AdminScheduledCall | null;
  dispatched_call: AdminCallRecord | null;
}> {
  return adminFetch("scheduled-calls", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function cancelAdminScheduledCall(jobId: string): Promise<AdminScheduledCall> {
  return adminFetch(`scheduled-calls/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
  });
}

export function addAdminOptOut(phoneNumber: string, reason?: string): Promise<AdminOptOutEntry> {
  return adminFetch("opt-outs", {
    method: "POST",
    body: JSON.stringify({
      phone_number: phoneNumber,
      reason: reason?.trim() || undefined,
    }),
  });
}

export function removeAdminOptOut(phoneSha256: string): Promise<{ removed: boolean }> {
  return adminFetch(`opt-outs/${encodeURIComponent(phoneSha256)}`, {
    method: "DELETE",
  });
}

export function fetchAdminDealAlerts(
  limit = 50
): Promise<{ alerts: AdminDealAlert[]; total: number }> {
  return adminFetch(`alerts?limit=${limit}`);
}

export function createAdminDealAlert(
  payload: AdminDealAlertCreatePayload
): Promise<AdminDealAlert> {
  return adminFetch("alerts", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function cancelAdminDealAlert(alertId: string): Promise<AdminDealAlert> {
  return adminFetch(`alerts/${encodeURIComponent(alertId)}/cancel`, {
    method: "POST",
  });
}
