import type { VoiceConfig } from "./voice-types";

export function getApiBaseUrl(): string {
  const configured = process.env.NEXT_PUBLIC_API_BASE_URL?.trim();
  return (configured || "http://localhost:8000").replace(/\/+$/, "");
}

export async function fetchVoiceConfig(): Promise<VoiceConfig> {
  const response = await fetch(`${getApiBaseUrl()}/api/voice/config`, {
    cache: "no-store",
  });
  if (!response.ok) {
    throw new Error(`Failed to load voice config (HTTP ${response.status}).`);
  }
  return (await response.json()) as VoiceConfig;
}
