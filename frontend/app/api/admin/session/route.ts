import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";

const ADMIN_COOKIE_NAME = "rusti_admin_key";

export function resolveBackendBaseUrl(): string {
  const serverBase = process.env.API_BASE_URL?.trim();
  const publicBase = process.env.NEXT_PUBLIC_API_BASE_URL?.trim();
  return (serverBase || publicBase || "http://127.0.0.1:8001").replace(/\/+$/, "");
}

export async function GET() {
  const envKey = process.env.ADMIN_DASHBOARD_API_KEY?.trim();
  if (envKey) {
    return NextResponse.json({ authenticated: true, source: "env" });
  }
  const cookieStore = await cookies();
  const cookieKey = cookieStore.get(ADMIN_COOKIE_NAME)?.value?.trim();
  return NextResponse.json({
    authenticated: Boolean(cookieKey),
    source: cookieKey ? "cookie" : "none",
  });
}

export async function POST(request: NextRequest) {
  let apiKey = "";
  try {
    const body = (await request.json()) as { apiKey?: unknown };
    apiKey = typeof body.apiKey === "string" ? body.apiKey.trim() : "";
  } catch {
    return NextResponse.json({ detail: "Invalid JSON request body." }, { status: 400 });
  }

  if (!apiKey) {
    return NextResponse.json({ detail: "Admin API key is required." }, { status: 400 });
  }

  const backendUrl = `${resolveBackendBaseUrl()}/api/admin/overview`;
  try {
    const check = await fetch(backendUrl, {
      method: "GET",
      headers: { "x-admin-api-key": apiKey },
      cache: "no-store",
    });
    if (!check.ok) {
      const errBody = (await check.json().catch(() => ({}))) as { detail?: string };
      return NextResponse.json(
        { detail: errBody.detail || `Rejected by backend (HTTP ${check.status}).` },
        { status: check.status }
      );
    }
  } catch (err) {
    return NextResponse.json(
      { detail: `Unable to reach backend (${err instanceof Error ? err.message : "network error"}).` },
      { status: 502 }
    );
  }

  const response = NextResponse.json({ authenticated: true, source: "cookie" });
  response.cookies.set(ADMIN_COOKIE_NAME, apiKey, {
    httpOnly: true,
    sameSite: "lax",
    path: "/",
    maxAge: 60 * 60 * 8,
  });
  return response;
}

export async function DELETE() {
  const response = NextResponse.json({ authenticated: false });
  response.cookies.delete(ADMIN_COOKIE_NAME);
  return response;
}
