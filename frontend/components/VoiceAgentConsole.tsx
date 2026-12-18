"use client";

import { PipecatClient, RTVIEvent, type BotOutputData, type Participant, type TransportState, type UserInputData } from "@pipecat-ai/client-js";
import { SmallWebRTCTransport } from "@pipecat-ai/small-webrtc-transport";
import {
  AlertCircle,
  AudioLines,
  CheckCircle2,
  Globe,
  Mic,
  MicOff,
  Phone,
  PhoneOff,
  Radio,
  RefreshCw,
  ShieldCheck,
  Volume2,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { fetchVoiceConfig, getApiBaseUrl } from "@/lib/api";
import type {
  ConnectionState,
  LanguageOption,
  MicPermissionStatus,
  TranscriptEntry,
  VoiceConfig,
} from "@/lib/voice-types";

const FALLBACK_LANGUAGES: LanguageOption[] = [
  { code: "en-IN", label: "English", native_label: "English (India)" },
  { code: "hi-IN", label: "Hindi", native_label: "हिन्दी" },
  { code: "kn-IN", label: "Kannada", native_label: "ಕನ್ನಡ" },
  { code: "ml-IN", label: "Malayalam", native_label: "മലയാളം" },
  { code: "ta-IN", label: "Tamil", native_label: "தமிழ்" },
  { code: "te-IN", label: "Telugu", native_label: "తెలుగు" },
  { code: "pa-IN", label: "Punjabi", native_label: "ਪੰਜਾਬੀ" },
];

const CONNECTION_LABELS: Record<ConnectionState, string> = {
  disconnected: "Disconnected",
  initializing: "Initializing Mic",
  initialized: "Mic Ready",
  authenticating: "Starting Session",
  authenticated: "Session Ready",
  connecting: "Connecting WebRTC",
  connected: "WebRTC Connected",
  ready: "Live & Ready",
  disconnecting: "Disconnecting",
  error: "Connection Error",
};

function formatTime(isoOrDate?: string): string {
  const date = isoOrDate ? new Date(isoOrDate) : new Date();
  if (Number.isNaN(date.getTime())) {
    return new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

export function VoiceAgentConsole() {
  const [voiceConfig, setVoiceConfig] = useState<VoiceConfig | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [selectedLanguage, setSelectedLanguage] = useState<string>("en-IN");

  const [connectionState, setConnectionState] = useState<ConnectionState>("disconnected");
  const [micPermission, setMicPermission] = useState<MicPermissionStatus>("unknown");
  const [isMicMuted, setIsMicMuted] = useState<boolean>(false);
  const [isUserSpeaking, setIsUserSpeaking] = useState<boolean>(false);
  const [isBotSpeaking, setIsBotSpeaking] = useState<boolean>(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [transcripts, setTranscripts] = useState<TranscriptEntry[]>([]);
  const [interimUserText, setInterimUserText] = useState<string>("");

  const clientRef = useRef<PipecatClient | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const transcriptEndRef = useRef<HTMLDivElement | null>(null);

  const languages = useMemo(() => {
    const base = voiceConfig?.supported_languages ?? FALLBACK_LANGUAGES;
    if (base.some((lang) => lang.code === "auto")) {
      return base;
    }
    return [
      { code: "auto", label: "Auto Switch", native_label: "EN / KN / HI / ML / TA / TE / PA" },
      ...base,
    ];
  }, [voiceConfig]);

  const isSessionActive =
    connectionState === "authenticating" ||
    connectionState === "authenticated" ||
    connectionState === "connecting" ||
    connectionState === "connected" ||
    connectionState === "ready";

  const isBusy =
    connectionState === "initializing" ||
    connectionState === "authenticating" ||
    connectionState === "connecting" ||
    connectionState === "disconnecting";

  const loadBackendConfig = useCallback(async () => {
    setConfigError(null);
    try {
      const cfg = await fetchVoiceConfig();
      setVoiceConfig(cfg);
      if (cfg.default_language) {
        setSelectedLanguage((prev) =>
          cfg.supported_languages.some((l) => l.code === prev) ? prev : cfg.default_language
        );
      }
    } catch (err) {
      setConfigError(
        err instanceof Error
          ? `${err.message} Make sure the FastAPI backend is running at ${getApiBaseUrl()}.`
          : "Unable to reach the Rusti AI backend."
      );
    }
  }, []);

  useEffect(() => {
    void loadBackendConfig();
  }, [loadBackendConfig]);

  useEffect(() => {
    if (typeof navigator === "undefined" || !navigator.permissions?.query) {
      return;
    }
    let mounted = true;
    navigator.permissions
      .query({ name: "microphone" as PermissionName })
      .then((status) => {
        if (!mounted) return;
        if (status.state === "granted") setMicPermission("granted");
        else if (status.state === "denied") setMicPermission("denied");
        status.onchange = () => {
          if (!mounted) return;
          if (status.state === "granted") setMicPermission("granted");
          else if (status.state === "denied") setMicPermission("denied");
          else setMicPermission("unknown");
        };
      })
      .catch(() => {
        // Some browsers do not allow querying microphone permission status directly.
      });
    return () => {
      mounted = false;
    };
  }, []);

  useEffect(() => {
    transcriptEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [transcripts, interimUserText]);

  const clearRemoteAudio = useCallback(() => {
    if (audioRef.current) {
      audioRef.current.srcObject = null;
    }
  }, []);

  const cleanupClient = useCallback(async () => {
    const existing = clientRef.current;
    clientRef.current = null;
    if (existing) {
      try {
        await existing.disconnect();
      } catch {
        // Ignore errors while tearing down an already-closed client.
      }
    }
    clearRemoteAudio();
    setIsUserSpeaking(false);
    setIsBotSpeaking(false);
    setInterimUserText("");
    setIsMicMuted(false);
  }, [clearRemoteAudio]);

  useEffect(() => {
    return () => {
      void cleanupClient();
    };
  }, [cleanupClient]);

  const requestMicrophonePermission = useCallback(async (): Promise<boolean> => {
    if (typeof navigator === "undefined" || !navigator.mediaDevices?.getUserMedia) {
      setMicPermission("unsupported");
      setErrorMessage("This browser does not support WebRTC microphone capture.");
      return false;
    }

    setMicPermission("checking");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      stream.getTracks().forEach((track) => track.stop());
      setMicPermission("granted");
      return true;
    } catch (err) {
      setMicPermission("denied");
      const detail = err instanceof Error ? err.message : "Microphone permission denied.";
      setErrorMessage(
        `Microphone access is required for voice calls (${detail}). Allow microphone access in browser settings and retry.`
      );
      return false;
    }
  }, []);

  const appendOrUpdateBotTranscript = useCallback((data: BotOutputData) => {
    const text = (data.text || "").trim();
    if (!text) return;

    setTranscripts((prev) => {
      if (data.segment_id !== undefined) {
        const idx = prev.findIndex(
          (item) => item.role === "assistant" && item.segmentId === data.segment_id
        );
        if (idx !== -1) {
          const updated = [...prev];
          updated[idx] = {
            ...updated[idx],
            text,
            isFinal: data.spoken_status !== "in-progress",
          };
          return updated;
        }
      }

      return [
        ...prev,
        {
          id: `bot-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
          role: "assistant",
          text,
          timestamp: formatTime(),
          isFinal: data.spoken_status !== "in-progress",
          segmentId: data.segment_id,
        },
      ];
    });
  }, []);

  const handleUserInput = useCallback((data: UserInputData) => {
    const text = (data.text || "").trim();
    if (!text) return;

    if (!data.final) {
      setInterimUserText(text);
      return;
    }

    setInterimUserText("");
    setTranscripts((prev) => [
      ...prev,
      {
        id: `user-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
        role: "user",
        text,
        timestamp: formatTime(data.timestamp),
        isFinal: true,
      },
    ]);
  }, []);

  const handleStartConversation = useCallback(async () => {
    if (isBusy || isSessionActive) return;

    setErrorMessage(null);
    setInterimUserText("");

    if (voiceConfig && !voiceConfig.voice_ready) {
      setErrorMessage(
        `Backend voice credentials missing: ${voiceConfig.missing_configuration.join(", ")}. Update backend/.env and restart the backend.`
      );
      return;
    }

    const micGranted = await requestMicrophonePermission();
    if (!micGranted) return;

    await cleanupClient();
    setTranscripts([]);

    const apiBase = getApiBaseUrl();
    const transport = new SmallWebRTCTransport({
      offerUrlTemplate: `${apiBase}/sessions/:sessionId/api/offer`,
      iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
    });

    const client = new PipecatClient({
      transport,
      enableMic: true,
      enableCam: false,
      callbacks: {
        onTransportStateChanged: (state: TransportState) => {
          setConnectionState(state);
        },
        onConnected: () => {
          setErrorMessage(null);
        },
        onDisconnected: () => {
          setIsUserSpeaking(false);
          setIsBotSpeaking(false);
          setInterimUserText("");
          clearRemoteAudio();
        },
        onBotReady: () => {
          setConnectionState("ready");
        },
        onUserStartedSpeaking: () => {
          setIsUserSpeaking(true);
        },
        onUserStoppedSpeaking: () => {
          setIsUserSpeaking(false);
        },
        onBotStartedSpeaking: () => {
          setIsBotSpeaking(true);
        },
        onBotStoppedSpeaking: () => {
          setIsBotSpeaking(false);
        },
        onBotInterrupted: () => {
          setIsBotSpeaking(false);
          setTranscripts((prev) => {
            const lastAssistantIndex = [...prev]
              .reverse()
              .findIndex((entry) => entry.role === "assistant");
            if (lastAssistantIndex === -1) return prev;
            const targetIndex = prev.length - 1 - lastAssistantIndex;
            const updated = [...prev];
            updated[targetIndex] = { ...updated[targetIndex], interrupted: true };
            return updated;
          });
        },
        onUserInput: handleUserInput,
        onBotOutput: appendOrUpdateBotTranscript,
        onTrackStarted: (track: MediaStreamTrack, participant?: Participant) => {
          if (track.kind === "audio" && !participant?.local && audioRef.current) {
            audioRef.current.srcObject = new MediaStream([track]);
            void audioRef.current.play().catch((err) => {
              setErrorMessage(
                `Audio playback blocked by browser (${err instanceof Error ? err.message : "autoplay error"}).`
              );
            });
          }
        },
        onTrackStopped: (track: MediaStreamTrack, participant?: Participant) => {
          if (track.kind === "audio" && !participant?.local) {
            clearRemoteAudio();
          }
        },
        onDeviceError: (err) => {
          setErrorMessage(`Microphone error: ${err.message}`);
        },
        onError: (msg) => {
          const detail =
            typeof msg.data === "object" && msg.data && "error" in msg.data
              ? String((msg.data as { error: unknown }).error)
              : "Voice pipeline error occurred.";
          setErrorMessage(detail);
        },
      },
    });

    client.on(RTVIEvent.Disconnected, () => {
      setConnectionState("disconnected");
    });

    clientRef.current = client;

    try {
      await client.initDevices();
      await client.startBotAndConnect({
        endpoint: `${apiBase}/api/start`,
        requestData: {
          transport: "webrtc",
          language: selectedLanguage,
          enableDefaultIceServers: true,
          body: {
            language: selectedLanguage,
          },
        },
      });
    } catch (err) {
      const detail = err instanceof Error ? err.message : "Failed to start voice conversation.";
      setErrorMessage(detail);
      setConnectionState("error");
      await cleanupClient();
    }
  }, [
    appendOrUpdateBotTranscript,
    cleanupClient,
    clearRemoteAudio,
    handleUserInput,
    isBusy,
    isSessionActive,
    requestMicrophonePermission,
    selectedLanguage,
    voiceConfig,
  ]);

  const handleEndConversation = useCallback(async () => {
    setConnectionState("disconnecting");
    await cleanupClient();
    setConnectionState("disconnected");
  }, [cleanupClient]);

  const handleToggleMute = useCallback(() => {
    const client = clientRef.current;
    if (!client || !isSessionActive) return;
    const nextMuted = !isMicMuted;
    client.enableMic(!nextMuted);
    setIsMicMuted(nextMuted);
  }, [isMicMuted, isSessionActive]);

  const statusTone = useMemo(() => {
    if (connectionState === "ready") return "border-emerald-200 bg-emerald-50 text-emerald-800";
    if (connectionState === "connected" || connectionState === "connecting" || connectionState === "authenticating") {
      return "border-[#e4c8b6] bg-[#f9ece4] text-[#8b4c2b]";
    }
    if (connectionState === "error") return "border-rose-200 bg-rose-50 text-rose-800";
    return "border-[#e6dfd4] bg-white text-[#6b645c]";
  }, [connectionState]);

  return (
    <div className="min-h-screen bg-[#faf5ed] text-[#111111]">
      <audio ref={audioRef} autoPlay playsInline className="hidden" />

      {/* Top Navigation */}
      <header className="sticky top-0 z-30 border-b border-[#e6dfd4] bg-[#faf5ed]/95 backdrop-blur">
        <div className="mx-auto flex max-w-6xl items-center justify-between gap-4 px-4 py-3 sm:px-6 lg:px-8">
          <div className="flex items-center gap-4">
            <Link href="/" className="flex items-center gap-3" aria-label="RUSTI Voice Home">
              <img
                src="/rusti-wordmark.png"
                alt="RUSTI"
                className="h-8 w-[76px] object-contain"
              />
            </Link>
            <span className="hidden h-5 w-px bg-[#dfd6c9] sm:inline-block" />
            <div className="hidden sm:block">
              <p className="text-sm font-medium text-[#111111]">Voice Testing Lab</p>
              <p className="text-xs text-[#6b645c]">SmallWebRTC · Sarvam AI</p>
            </div>
          </div>

          <div className="flex items-center gap-2.5">
            <nav className="flex items-center rounded-lg border border-[#e6dfd4] bg-white p-0.5 text-xs font-medium">
              <Link
                href="/"
                className="rounded-md bg-[#111111] px-3 py-1.5 text-white"
              >
                Voice Lab
              </Link>
              <Link
                href="/dashboard"
                className="rounded-md px-3 py-1.5 text-[#6b645c] transition hover:text-[#111111]"
              >
                Operations
              </Link>
            </nav>

            <span className={`hidden items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium sm:inline-flex ${statusTone}`}>
              <Radio className={`h-3 w-3 ${isSessionActive ? "animate-pulse" : ""}`} />
              {CONNECTION_LABELS[connectionState]}
            </span>

            <button
              type="button"
              onClick={() => void loadBackendConfig()}
              title="Refresh backend status"
              className="inline-flex items-center gap-1.5 rounded-lg border border-[#e6dfd4] bg-white px-2.5 py-1.5 text-xs font-medium text-[#44403c] transition hover:border-[#cfc5b7] hover:bg-[#fcfaf6]"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">Sync</span>
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto flex max-w-6xl flex-col gap-5 px-4 py-6 sm:px-6 lg:px-8">
        {/* Error or Backend Config Warning */}
        {(configError || errorMessage || (voiceConfig && !voiceConfig.voice_ready)) && (
          <div
            role="alert"
            className="flex items-start gap-3 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-900"
          >
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-rose-600" />
            <div className="space-y-1">
              {errorMessage && <p className="font-medium">{errorMessage}</p>}
              {configError && <p>{configError}</p>}
              {voiceConfig && !voiceConfig.voice_ready && (
                <p>
                  Backend missing environment variable(s):{" "}
                  <code className="rounded bg-rose-100 px-1.5 py-0.5 font-mono text-xs text-rose-900">
                    {voiceConfig.missing_configuration.join(", ")}
                  </code>
                  . Configure them in <code className="font-mono text-xs">backend/.env</code> and restart Uvicorn.
                </p>
              )}
            </div>
          </div>
        )}

        {/* Main Workspace */}
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
          {/* Left Controls Card */}
          <section className="flex flex-col gap-5 rounded-xl border border-[#e6dfd4] bg-white p-6 shadow-xs lg:col-span-5">
            <div>
              <h1 className="text-base font-semibold tracking-tight text-[#111111]">
                Browser Voice Session
              </h1>
              <p className="mt-0.5 text-xs text-[#6b645c]">
                Test live speech recognition, interruption, and multilingual voice output.
              </p>
            </div>

            {/* Language Selection */}
            <div>
              <label
                htmlFor="language-select"
                className="mb-2 flex items-center gap-1.5 text-xs font-medium text-[#6b645c]"
              >
                <Globe className="h-3.5 w-3.5 text-[#a55f3a]" />
                Conversation Language
              </label>
              <div className="grid grid-cols-3 gap-2" id="language-select">
                {languages.map((lang) => {
                  const active = selectedLanguage === lang.code;
                  return (
                    <button
                      key={lang.code}
                      type="button"
                      disabled={isSessionActive || isBusy}
                      onClick={() => setSelectedLanguage(lang.code)}
                      className={`flex flex-col items-start rounded-lg border px-3 py-2 text-left transition ${
                        active
                          ? "border-[#a55f3a] bg-[#f9ece4]/70 text-[#111111]"
                          : "border-[#e6dfd4] bg-[#fcfaf6] text-[#44403c] hover:border-[#cfc5b7]"
                      } disabled:cursor-not-allowed disabled:opacity-60`}
                    >
                      <span className="text-sm font-medium">{lang.label}</span>
                      <span className="text-[11px] text-[#6b645c]">{lang.native_label}</span>
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Call Controls */}
            <div className="flex flex-col gap-2.5">
              <button
                type="button"
                onClick={() => void handleStartConversation()}
                disabled={isSessionActive || isBusy}
                className="inline-flex items-center justify-center gap-2 rounded-lg bg-[#111111] px-4 py-3 text-sm font-medium text-white transition hover:bg-[#2a2a2a] disabled:cursor-not-allowed disabled:opacity-45"
              >
                <Phone className="h-4 w-4" />
                {isBusy && !isSessionActive ? "Connecting..." : "Start Conversation"}
              </button>

              <div className="grid grid-cols-2 gap-2.5">
                <button
                  type="button"
                  onClick={() => void handleEndConversation()}
                  disabled={!isSessionActive}
                  className="inline-flex items-center justify-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-sm font-medium text-rose-800 transition hover:bg-rose-100 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  <PhoneOff className="h-4 w-4" />
                  End Call
                </button>

                <button
                  type="button"
                  onClick={handleToggleMute}
                  disabled={!isSessionActive}
                  className={`inline-flex items-center justify-center gap-2 rounded-lg border px-3.5 py-2.5 text-sm font-medium transition disabled:cursor-not-allowed disabled:opacity-40 ${
                    isMicMuted
                      ? "border-[#e4c8b6] bg-[#f9ece4] text-[#8b4c2b]"
                      : "border-[#e6dfd4] bg-white text-[#111111] hover:bg-[#fcfaf6]"
                  }`}
                >
                  {isMicMuted ? <MicOff className="h-4 w-4" /> : <Mic className="h-4 w-4" />}
                  {isMicMuted ? "Unmute Mic" : "Mute Mic"}
                </button>
              </div>
            </div>

            {/* Live Activity Indicators */}
            <div className="grid grid-cols-2 gap-2.5">
              <div
                className={`rounded-lg border p-3.5 transition ${
                  isUserSpeaking
                    ? "border-emerald-300 bg-emerald-50/70"
                    : "border-[#e6dfd4] bg-[#fcfaf6]"
                }`}
              >
                <div className="flex items-center justify-between">
                  <span className="text-xs text-[#6b645c]">Microphone</span>
                  <Mic
                    className={`h-3.5 w-3.5 ${
                      isUserSpeaking ? "animate-pulse text-emerald-700" : "text-[#8c847a]"
                    }`}
                  />
                </div>
                <p className="mt-1.5 text-sm font-medium text-[#111111]">
                  {isMicMuted
                    ? "Muted"
                    : isUserSpeaking
                    ? "Listening…"
                    : isSessionActive
                    ? "Active"
                    : "Standby"}
                </p>
              </div>

              <div
                className={`rounded-lg border p-3.5 transition ${
                  isBotSpeaking
                    ? "border-[#d8b49d] bg-[#f9ece4]/60"
                    : "border-[#e6dfd4] bg-[#fcfaf6]"
                }`}
              >
                <div className="flex items-center justify-between">
                  <span className="text-xs text-[#6b645c]">Rusti AI</span>
                  <Volume2
                    className={`h-3.5 w-3.5 ${
                      isBotSpeaking ? "animate-pulse text-[#a55f3a]" : "text-[#8c847a]"
                    }`}
                  />
                </div>
                <p className="mt-1.5 text-sm font-medium text-[#111111]">
                  {isBotSpeaking ? "Speaking…" : isSessionActive ? "Ready" : "Idle"}
                </p>
              </div>
            </div>

            {/* Technical Footer */}
            <div className="mt-auto space-y-2 rounded-lg border border-[#e6dfd4] bg-[#fcfaf6] p-3.5 text-xs text-[#6b645c]">
              <div className="flex items-center justify-between">
                <span className="flex items-center gap-1.5">
                  <Mic className="h-3.5 w-3.5" />
                  Microphone Access
                </span>
                <span
                  className={`font-medium ${
                    micPermission === "granted"
                      ? "text-emerald-700"
                      : micPermission === "denied"
                      ? "text-rose-700"
                      : "text-[#111111]"
                  }`}
                >
                  {micPermission === "granted"
                    ? "Granted"
                    : micPermission === "denied"
                    ? "Denied"
                    : micPermission === "checking"
                    ? "Requesting..."
                    : micPermission === "unsupported"
                    ? "Unsupported"
                    : "Prompt on Start"}
                </span>
              </div>

              <div className="flex items-center justify-between">
                <span className="flex items-center gap-1.5">
                  <ShieldCheck className="h-3.5 w-3.5" />
                  LLM Provider
                </span>
                <span className="font-mono text-[#111111]">
                  {voiceConfig?.llm_provider ?? "sarvam"}
                </span>
              </div>

              <div className="flex items-center justify-between">
                <span className="flex items-center gap-1.5">
                  <CheckCircle2 className="h-3.5 w-3.5" />
                  API Keys
                </span>
                <span className="text-[#111111]">Server-side only</span>
              </div>
            </div>
          </section>

          {/* Right Live Transcript Card */}
          <section className="flex h-[540px] flex-col rounded-xl border border-[#e6dfd4] bg-white p-6 shadow-xs lg:col-span-7">
            <div className="mb-4 flex items-center justify-between border-b border-[#efe9df] pb-3">
              <div className="flex items-center gap-2">
                <AudioLines className="h-4 w-4 text-[#a55f3a]" />
                <h2 className="text-sm font-semibold text-[#111111]">
                  Live Conversation Transcript
                </h2>
              </div>
              <span className="text-xs tabular-nums text-[#6b645c]">
                {transcripts.length} {transcripts.length === 1 ? "turn" : "turns"}
              </span>
            </div>

            <div className="flex-1 space-y-3 overflow-y-auto pr-1">
              {transcripts.length === 0 && !interimUserText && (
                <div className="flex h-full flex-col items-center justify-center text-center">
                  <div className="mb-3 flex h-10 w-10 items-center justify-center rounded-full border border-[#e6dfd4] bg-[#fcfaf6] text-[#8c847a]">
                    <Phone className="h-4 w-4" />
                  </div>
                  <p className="text-sm font-medium text-[#111111]">No active transcript</p>
                  <p className="mt-1 max-w-sm text-xs text-[#6b645c]">
                    Click <strong className="font-medium text-[#111111]">Start Conversation</strong>{" "}
                    to connect over WebRTC, hear the greeting, and test natural speech and barge-in.
                  </p>
                  <div className="mt-5 max-w-md rounded-lg border border-[#e6dfd4] bg-[#fcfaf6] p-3.5 text-left text-xs text-[#6b645c]">
                    <p className="mb-1.5 font-medium text-[#a55f3a]">Sample prompts</p>
                    <ul className="space-y-1">
                      <li>&bull; &ldquo;What categories are available on Rusti?&rdquo;</li>
                      <li>&bull; &ldquo;Search for HP laptops under 40,000 rupees.&rdquo;</li>
                      <li>&bull; &ldquo;Can you connect me to a human support agent?&rdquo;</li>
                    </ul>
                  </div>
                </div>
              )}

              {transcripts.map((entry) => {
                const isUser = entry.role === "user";
                return (
                  <div
                    key={entry.id}
                    className={`flex flex-col ${isUser ? "items-end" : "items-start"}`}
                  >
                    <div
                      className={`max-w-[85%] rounded-2xl px-4 py-2.5 text-sm leading-relaxed ${
                        isUser
                          ? "rounded-br-sm bg-[#111111] text-white"
                          : "rounded-bl-sm border border-[#e6dfd4] bg-[#faf5ed] text-[#111111]"
                      }`}
                    >
                      <p>{entry.text}</p>
                    </div>
                    <div className="mt-1 flex items-center gap-2 px-1 text-[11px] text-[#8c847a]">
                      <span>{isUser ? "You" : "Rusti AI"}</span>
                      <span>·</span>
                      <span>{entry.timestamp}</span>
                      {entry.interrupted && (
                        <span className="rounded bg-[#f9ece4] px-1.5 py-0.5 text-[10px] font-medium text-[#8b4c2b]">
                          Interrupted
                        </span>
                      )}
                    </div>
                  </div>
                );
              })}

              {interimUserText && (
                <div className="flex flex-col items-end">
                  <div className="max-w-[85%] rounded-2xl rounded-br-sm border border-dashed border-[#a55f3a]/50 bg-[#f9ece4]/60 px-4 py-2.5 text-sm italic text-[#111111]">
                    {interimUserText}
                  </div>
                  <span className="mt-1 px-1 text-[11px] text-[#a55f3a]">Listening...</span>
                </div>
              )}

              <div ref={transcriptEndRef} />
            </div>
          </section>
        </div>
      </main>
    </div>
  );
}
