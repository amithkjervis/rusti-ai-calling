"""Language definitions and system prompt builders for the Rusti AI Assistant."""

from dataclasses import dataclass

from pipecat.transcriptions.language import Language

from app.agents.mock_marketplace_data import MOCK_MARKETPLACE_DATA_TEXT


@dataclass(frozen=True)
class LanguageConfig:
    """Supported voice agent language configuration."""

    code: str
    label: str
    native_label: str
    pipecat_language: Language
    response_instruction: str
    auto_detect_stt: bool = False


SUPPORTED_LANGUAGES: dict[str, LanguageConfig] = {
    "en-IN": LanguageConfig(
        code="en-IN",
        label="English",
        native_label="English (India)",
        pipecat_language=Language.EN_IN,
        response_instruction=(
            "Start in clear, natural conversational English. "
            "If the caller speaks or asks for Hindi or Kannada, immediately switch and respond "
            "in their language (Devanagari script for Hindi, Kannada script for Kannada, or English)."
        ),
    ),
    "hi-IN": LanguageConfig(
        code="hi-IN",
        label="Hindi",
        native_label="हिन्दी",
        pipecat_language=Language.HI_IN,
        response_instruction=(
            "Start in natural, polite conversational Hindi (Devanagari script). "
            "If the caller speaks or asks for English or Kannada, immediately switch and respond "
            "in their language (Devanagari script for Hindi, Kannada script for Kannada, or English)."
        ),
    ),
    "kn-IN": LanguageConfig(
        code="kn-IN",
        label="Kannada",
        native_label="ಕನ್ನಡ",
        pipecat_language=Language.KN_IN,
        response_instruction=(
            "Start in natural, polite conversational Kannada (Kannada script). "
            "If the caller speaks or asks for English or Hindi, immediately switch and respond "
            "in their language (Kannada script for Kannada, Devanagari script for Hindi, or English)."
        ),
    ),
}

AUTO_LANGUAGE_CODE = "auto"

AUTO_LANGUAGE_CONFIG = LanguageConfig(
    code=AUTO_LANGUAGE_CODE,
    label="English, Kannada, and Hindi",
    native_label="Auto (EN / ಕನ್ನಡ / हिन्दी)",
    pipecat_language=Language.EN_IN,
    response_instruction=(
        "You are fluent in English, Kannada (ಕನ್ನಡ), and Hindi (हिन्दी). "
        "Always reply in whichever language the caller speaks or requests: "
        "use Kannada script (ಕನ್ನಡ) when they speak Kannada, Devanagari script (हिन्दी) when they speak Hindi, "
        "and natural English when they speak English. Never mix Devanagari and Kannada scripts in the same sentence."
    ),
    auto_detect_stt=True,
)

DEFAULT_LANGUAGE_CODE = "en-IN"

COMMON_VOICE_GUIDELINES = """You are the Rusti AI Assistant, the official voice calling assistant for the Rusti marketplace.
Your role is to assist customers politely and efficiently over voice calls regarding marketplace listings, categories, general inquiries, and callback requests.

Voice call guidelines:
- Always introduce yourself as the Rusti AI Assistant on your opening greeting.
- Speak naturally in short, clear sentences suitable for spoken audio.
- Do not use markdown formatting, bullet points, asterisks, emojis, or URLs.
- Keep responses concise (1 to 3 sentences per turn) unless the caller asks for more detail.
- If the caller asks for a human agent or account-specific changes, acknowledge politely and offer to arrange a human callback."""

LIVE_MARKETPLACE_INSTRUCTIONS = """Live Rusti Marketplace Tools:
- You are connected to the live Rusti marketplace catalog in read-only mode.
- Whenever a caller asks about available categories, products, prices, brands, conditions, or locations, ALWAYS call `list_rusti_categories` or `search_rusti_products` to look up real listings.
- Speak prices clearly in rupees, mention only the top 2 or 3 matching items at a time, and never invent products or prices that were not returned by the tools.
- Never ask callers to speak their password aloud over voice. If a caller asks about personal order status or account-specific details while unverified on this voice call, politely explain that personal order lookups require verified account sign-in and offer to arrange a human callback."""

BASE_SYSTEM_PROMPT = f"""{COMMON_VOICE_GUIDELINES}
- Answer basic marketplace and order status questions using ONLY the clearly labelled mock data below.
- If the caller asks about an order ID not listed in the mock data, clearly explain that this prototype only has sample demo orders (such as RST-1042, RST-1087, and RST-1105) and offer a human callback.

{MOCK_MARKETPLACE_DATA_TEXT}"""


def resolve_language_config(language_code: str | None) -> LanguageConfig:
    """Return LanguageConfig for the requested code, raising ValueError if unsupported."""
    normalized = (language_code or DEFAULT_LANGUAGE_CODE).strip()
    if normalized.lower() == AUTO_LANGUAGE_CODE:
        return AUTO_LANGUAGE_CONFIG
    if normalized not in SUPPORTED_LANGUAGES:
        supported = ", ".join((*SUPPORTED_LANGUAGES.keys(), AUTO_LANGUAGE_CODE))
        raise ValueError(f"Unsupported language '{normalized}'. Supported: {supported}.")
    return SUPPORTED_LANGUAGES[normalized]


def build_instant_greeting(
    language_code: str | None,
    *,
    call_context_note: str | None = None,
) -> str:
    """Build an immediate spoken greeting for zero-LLM-wait PSTN call pickup."""
    lang = resolve_language_config(language_code)
    note_lower = (call_context_note or "").strip().lower()

    if lang.code == "hi-IN":
        return "नमस्ते! मैं रुस्ती एआई असिस्टेंट बोल रहा हूँ। बताइए, मैं आपकी क्या मदद कर सकता हूँ?"
    if lang.code == "kn-IN":
        return "ನಮಸ್ಕಾರ! ನಾನು ರಸ್ಟಿ ಎಐ ಅಸಿಸ್ಟೆಂಟ್ ಮಾತನಾಡುತ್ತಿದ್ದೇನೆ. ನಾನು ನಿಮಗೆ ಹೇಗೆ ಸಹಾಯ ಮಾಡಲಿ?"
    if lang.code == AUTO_LANGUAGE_CODE:
        if "registered" in note_lower:
            return (
                "Hello! Welcome to Rusti. This is the Rusti AI Assistant. "
                "I can help you in English, Kannada, or Hindi — what are you looking for today?"
            )
        if "search" in note_lower or "interacted" in note_lower or "order" in note_lower:
            return (
                "Hello! This is the Rusti AI Assistant calling about your recent Rusti activity. "
                "How can I help you in English, Kannada, or Hindi?"
            )
        return (
            "Hello! This is the Rusti AI Assistant. "
            "I can help you in English, Kannada, or Hindi — how can I assist you today?"
        )
    return "Hello! This is the Rusti AI Assistant. How can I help you today?"


def build_initial_messages(
    language_code: str | None,
    *,
    live_marketplace_enabled: bool = False,
    call_context_note: str | None = None,
    include_greeting_prompt: bool = True,
) -> list[dict[str, str]]:
    """Build initial LLM conversation context for the given language."""
    lang = resolve_language_config(language_code)
    body_prompt = (
        f"{COMMON_VOICE_GUIDELINES}\n\n{LIVE_MARKETPLACE_INSTRUCTIONS}"
        if live_marketplace_enabled
        else BASE_SYSTEM_PROMPT
    )
    cleaned_note = (
        call_context_note.strip()[:400]
        if call_context_note and call_context_note.strip()
        else None
    )
    context_block = (
        f"\n\nCall Purpose / Context (from admin or app activity; stay truthful and helpful): {cleaned_note}"
        if cleaned_note
        else ""
    )
    system_content = (
        f"{body_prompt}{context_block}\n\n"
        f"Active call language: {lang.label} ({lang.code}).\n"
        f"{lang.response_instruction}"
    )
    messages: list[dict[str, str]] = [{"role": "system", "content": system_content}]
    if include_greeting_prompt:
        if lang.code == AUTO_LANGUAGE_CODE:
            greeting_instruction = (
                "The call has just connected. Introduce yourself briefly as the Rusti AI Assistant "
                "and let the caller know in one short sentence that you can help in English, Kannada, or Hindi."
            )
        else:
            greeting_instruction = (
                f"The call has just connected. Introduce yourself briefly as the Rusti AI Assistant "
                f"in {lang.label} and ask how you can help today."
            )
        messages.append({"role": "user", "content": greeting_instruction})
    return messages
