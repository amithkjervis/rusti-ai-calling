import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";

import { resolveBackendBaseUrl } from "../session/route";

const ADMIN_COOKIE_NAME = "rusti_admin_key";

async function proxyRequest(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  const { path } = await context.params;
  const cookieStore = await cookies();
  const apiKey =
    process.env.ADMIN_DASHBOARD_API_KEY?.trim() ||
    cookieStore.get(ADMIN_COOKIE_NAME)?.value?.trim();

  if (!apiKey) {
    return NextResponse.json(
      { detail: "Not signed in to Admin Dashboard." },
      { status: 401 }
    );
  }

  const joinedPath = path.map((segment) => encodeURIComponent(segment)).join("/");
  const search = request.nextUrl.search || "";
  const targetUrl = `${resolveBackendBaseUrl()}/api/admin/${joinedPath}${search}`;

  const init: RequestInit = {
    method: request.method,
    headers: {
      "x-admin-api-key": apiKey,
      "Content-Type": request.headers.get("content-type") || "application/json",
    },
    cache: "no-store",
  };

  if (request.method !== "GET" && request.method !== "HEAD") {
    const rawBody = await request.text();
    if (rawBody) {
      init.body = rawBody;
    }
  }

  try {
    const upstream = await fetch(targetUrl, init);
    const text = await upstream.text();
    return new NextResponse(text, {
      status: upstream.status,
      headers: {
        "Content-Type": upstream.headers.get("content-type") || "application/json",
      },
    });
  } catch (err) {
    return NextResponse.json(
      { detail: `Backend proxy error: ${err instanceof Error ? err.message : "unknown"}` },
      { status: 502 }
    );
  }
}

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyRequest(request, context);
}

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyRequest(request, context);
}

export async function DELETE(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyRequest(request, context);
}
