import type { TransportState } from "@pipecat-ai/client-js";

export interface LanguageOption {
  code: string;
  label: string;
  native_label: string;
}

export interface VoiceConfig {
  supported_languages: LanguageOption[];
  default_language: string;
  llm_provider: string;
  voice_ready: boolean;
  missing_configuration: string[];
}

export type MicPermissionStatus = "unknown" | "checking" | "granted" | "denied" | "unsupported";

export interface TranscriptEntry {
  id: string;
  role: "user" | "assistant";
  text: string;
  timestamp: string;
  isFinal: boolean;
  interrupted?: boolean;
  segmentId?: number;
}

export type ConnectionState = TransportState;
