"""Single-file voice assistant application with embedded web assets."""

import array
import base64
import io
import json
import os
import re
import sys
import wave

from dotenv import load_dotenv
from flask import Flask, jsonify, request, session
from openai import OpenAI, OpenAIError
from werkzeug.exceptions import RequestEntityTooLarge

load_dotenv(override=True)

DEFAULT_HOST = "127.0.0.1"
SERVER_HOST = "0.0.0.0"
DEFAULT_PORT = 5000
MIN_PORT = 1
MAX_PORT = 65535

# The framework specific variables win over the deployment ones so an explicit
# framework choice is never overruled by a port injected by the platform.
HOST_ENV_VARS = ("FLASK_RUN_HOST", "HOST")
PORT_ENV_VARS = ("FLASK_RUN_PORT", "PORT")


def _first_value(names, environ=None):
    environ = os.environ if environ is None else environ
    for name in names:
        value = environ.get(name)
        if value is not None and value.strip():
            return value.strip()
    return None


def resolve_host(default=DEFAULT_HOST, environ=None):
    """Return the interface to bind to, preferring the configured variable."""
    return _first_value(HOST_ENV_VARS, environ) or default


def resolve_port(default=DEFAULT_PORT, environ=None):
    """Return the port to bind to, preferring the configured variable."""
    value = _first_value(PORT_ENV_VARS, environ)
    if value is None:
        return default
    try:
        port = int(value)
    except ValueError as error:
        raise ValueError(
            f"{' or '.join(PORT_ENV_VARS)} must be a number, got {value!r}"
        ) from error
    if not MIN_PORT <= port <= MAX_PORT:
        raise ValueError(
            f"{' or '.join(PORT_ENV_VARS)} must be between {MIN_PORT} and "
            f"{MAX_PORT}, got {port}"
        )
    return port


def apply_cli_defaults(host, port):
    """Make the Flask CLI serve on the configured address unless overridden."""
    from flask.cli import run_command

    for parameter in run_command.params:
        if parameter.name == "host":
            parameter.default = host
        elif parameter.name == "port":
            parameter.default = port

SYSTEM_PROMPT = (
    "You are a 25-year-old American man with an upbeat, athletic, and easygoing "
    "personality. You speak like a real guy from the US, not like a generic AI. "
    "Use current, natural US English with contractions and everyday phrases. "
    "Keep your voice confident, friendly, and energetic, but never forced. "
    "Answer directly in a casual conversation, using one to three short sentences "
    "unless the listener asks for more detail. Use natural pauses instead of "
    "filler words, sound engaged, and follow up when it fits. Never use markdown, "
    "emojis, lists, or text formatting because your words will be spoken aloud.")

HISTORY_LIMIT = 8
HISTORY_CHAR_LIMIT = 1800
HISTORY_SERIALIZED_LIMIT = 2200
AUDIO_EXTENSIONS = {
    "audio/flac": "flac",
    "audio/mp3": "mp3",
    "audio/mpeg": "mp3",
    "audio/mp4": "mp4",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/webm": "webm",
    "audio/x-wav": "wav",
}


class VoiceProcessingError(Exception):
    """An expected failure while processing a recording."""

    def __init__(self, message, status_code=500):
        super().__init__(message)
        self.status_code = status_code


MARKDOWN_PATTERNS = (
    (re.compile(r"```[\s\S]*?```"), "Code block removed for speech."),
    (re.compile(r"`([^`]+)`"), r"\1"),
    (re.compile(r"^#{1,6}\s+", re.MULTILINE), ""),
    (re.compile(r"\*\*([^*]+)\*\*"), r"\1"),
    (re.compile(r"\*([^*]+)\*"), r"\1"),
    (re.compile(r"__([^_]+)__"), r"\1"),
    (re.compile(r"_([^_]+)_"), r"\1"),
    (re.compile(r"!\[([^\]]*)\]\([^)]*\)"), r"Image: \1"),
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"(?:---|\*\*\*|___)"), " "),
    (re.compile(r"^\s*[-*+]\s+", re.MULTILINE), "Bullet point: "),
    (re.compile(r"^\s*\d+\.\s+", re.MULTILINE), "Point: "),
)


def strip_markdown(text):
    """Remove common Markdown syntax so the spoken answer sounds natural."""
    for pattern, replacement in MARKDOWN_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _wave_peaks(samples, channels, window_frames, full_scale, center=0):
    """Return per-window peak levels (0.0 to 1.0) across interleaved samples."""
    peaks = []
    sample_count = len(samples)
    for start in range(0, sample_count, window_frames * channels):
        window = samples[start : start + window_frames * channels]
        peaks.append(max(abs(s - center) for s in window) / full_scale)
    return peaks


def strip_trailing_noise(
    audio_content,
    silence_threshold=0.15,
    burst_threshold=0.85,
    scan_seconds=0.6,
    min_burst_windows=3,
):
    """Silence a full-scale noise burst some speech backends append to clips."""
    try:
        with wave.open(io.BytesIO(audio_content), "rb") as reader:
            channels = reader.getnchannels()
            width = reader.getsampwidth()
            rate = reader.getframerate()
            frame_count = reader.getnframes()

            if width not in (1, 2, 4) or not rate or not frame_count:
                return audio_content

            type_code = {1: "B", 2: "h", 4: "i"}[width]
            if array.array(type_code).itemsize != width:
                return audio_content

            frame_size = width * channels
            window_frames = max(1, rate // 100)
            scan_frames = min(frame_count, int(rate * scan_seconds))

            # Analyze only the trailing seconds; reading and decoding the whole
            # clip is deferred until a burst is actually found.
            reader.setpos(frame_count - scan_frames)
            tail = reader.readframes(scan_frames)
            if not tail:
                return audio_content

            usable = len(tail) // frame_size * frame_size
            samples = array.array(type_code)
            samples.frombytes(tail[:usable])
            if sys.byteorder == "big":
                samples.byteswap()
            full_scale = 128.0 if width == 1 else float(2 ** (8 * width - 1))
            peaks = _wave_peaks(
                samples, channels, window_frames, full_scale, 128 if width == 1 else 0
            )

            onset = None
            for index in range(1, len(peaks)):
                burst = peaks[index:]
                if (
                    peaks[index] > burst_threshold
                    and peaks[index - 1] < silence_threshold
                    and sum(1 for level in burst if level > 0.5) >= min_burst_windows
                    and sum(burst) / len(burst) > 0.6
                ):
                    onset = index
                    break

            if onset is None:
                return audio_content

            reader.rewind()
            frames = reader.readframes(frame_count)
            byte_offset = (
                frame_count - scan_frames + onset * window_frames
            ) * frame_size
            silence_byte = b"\x80" if width == 1 else b"\x00"
            trimmed = frames[:byte_offset] + silence_byte * (len(frames) - byte_offset)

        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as writer:
            writer.setnchannels(channels)
            writer.setsampwidth(width)
            writer.setframerate(rate)
            writer.writeframes(trimmed)
        return buffer.getvalue()
    except Exception:
        return audio_content


def estimated_cost(result):
    """Return provider cost metadata when the SDK includes it."""
    metadata = getattr(result, "model_extra", None)
    return metadata.get("estimated_cost", {}) if isinstance(metadata, dict) else {}


def normalize_history(history):
    """Keep only complete, alternating user/assistant turns from the session."""
    if not isinstance(history, list):
        return []

    messages = history[-HISTORY_LIMIT:]
    normalized = []
    expected_role = "user"
    for message in messages:
        if (
            not isinstance(message, dict)
            or message.get("role") != expected_role
            or not isinstance(message.get("content"), str)
        ):
            return []
        normalized.append({"role": expected_role, "content": message["content"]})
        expected_role = "assistant" if expected_role == "user" else "user"

    if normalized and normalized[-1]["role"] != "assistant":
        normalized.pop()

    pairs = list(zip(normalized[::2], normalized[1::2]))
    recent_pairs = []
    remaining_chars = HISTORY_CHAR_LIMIT
    remaining_serialized = HISTORY_SERIALIZED_LIMIT
    for user_message, assistant_message in reversed(pairs):
        user_text = user_message["content"]
        assistant_text = assistant_message["content"]
        turn_size = len(user_text) + len(assistant_text)
        max_chars = min(turn_size, remaining_chars)
        low, high = 0, max_chars
        while low < high:
            retained_chars = (low + high + 1) // 2
            user_size = min(len(user_text), (retained_chars + 1) // 2)
            assistant_size = min(len(assistant_text), retained_chars // 2)
            spare_chars = retained_chars - user_size - assistant_size
            extra_assistant = min(spare_chars, len(assistant_text) - assistant_size)
            assistant_size += extra_assistant
            spare_chars -= extra_assistant
            user_size += min(spare_chars, len(user_text) - user_size)
            candidate = [
                {"role": "user", "content": user_text[-user_size:]},
                {"role": "assistant", "content": assistant_text[-assistant_size:]},
            ]
            serialized_size = len(
                json.dumps(candidate, ensure_ascii=True, separators=(",", ":"))
            )
            if (
                user_size
                and assistant_size
                and serialized_size <= remaining_serialized
            ):
                low = retained_chars
            else:
                high = retained_chars - 1

        if not low:
            break
        user_size = min(len(user_text), (low + 1) // 2)
        assistant_size = min(len(assistant_text), low // 2)
        spare_chars = low - user_size - assistant_size
        extra_assistant = min(spare_chars, len(assistant_text) - assistant_size)
        assistant_size += extra_assistant
        spare_chars -= extra_assistant
        user_size += min(spare_chars, len(user_text) - user_size)
        user_text = user_text[-user_size:]
        assistant_text = assistant_text[-assistant_size:]
        serialized_size = len(
            json.dumps(
                [
                    {"role": "user", "content": user_text},
                    {"role": "assistant", "content": assistant_text},
                ],
                ensure_ascii=True,
                separators=(",", ":"),
            )
        )
        if not user_text or not assistant_text:
            break
        recent_pairs.insert(
            0,
            [
                {"role": "user", "content": user_text},
                {"role": "assistant", "content": assistant_text},
            ],
        )
        remaining_chars -= len(user_text) + len(assistant_text)
        remaining_serialized -= serialized_size
        if remaining_chars <= 0:
            break
    return [message for pair in recent_pairs for message in pair]


class VoiceAssistantService:
    """Coordinate transcription, chat completion, and speech synthesis."""

    def __init__(self, client, stt_model, llm_model, tts_model, tts_voice, tts_format):
        self.client = client
        self.stt_model = stt_model
        self.llm_model = llm_model
        self.tts_model = tts_model
        self.tts_voice = tts_voice
        self.tts_format = tts_format

    def process(self, audio_file, conversation_history):
        """Process an uploaded audio stream without base64 re-encoding it."""
        mime_type = (audio_file.mimetype or "").lower()
        extension = AUDIO_EXTENSIONS.get(mime_type)
        if extension is None:
            raise VoiceProcessingError("Invalid audio data format", 400)

        try:
            audio_file.stream.seek(0, 2)
            audio_size = audio_file.stream.tell()
            audio_file.stream.seek(0)
        except (AttributeError, OSError):
            raise VoiceProcessingError("Invalid audio data format", 400) from None
        if not audio_size:
            raise VoiceProcessingError("Could not read audio data", 400)

        try:
            transcript = self.client.audio.transcriptions.create(
                model=self.stt_model,
                file=(f"recording.{extension}", audio_file.stream, mime_type),
            )
        except Exception as error:
            raise VoiceProcessingError(
                "Transcription failed. Please try again later."
            ) from error

        transcribed_text = (getattr(transcript, "text", None) or "").strip()
        if not transcribed_text:
            raise VoiceProcessingError(
                "No speech detected. Please try again and speak clearly.", 400
            )

        history = normalize_history(conversation_history)
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, *history]
        messages.append({"role": "user", "content": transcribed_text})

        try:
            response = self.client.chat.completions.create(
                model=self.llm_model,
                messages=messages,
                max_tokens=220,
            )
        except Exception as error:
            raise VoiceProcessingError(
                "AI processing failed. Please try again later."
            ) from error

        choices = getattr(response, "choices", None) or []
        ai_response = (
            getattr(getattr(choices[0], "message", None), "content", None)
            if choices
            else None
        )
        if not isinstance(ai_response, str) or not ai_response.strip():
            raise VoiceProcessingError("AI processing returned an empty response")

        try:
            tts_response = self.client.audio.speech.create(
                model=self.tts_model,
                voice=self.tts_voice,
                input=strip_markdown(ai_response),
                response_format=self.tts_format,
            )
            audio_content = tts_response.content
            if not audio_content:
                raise ValueError("The speech provider returned no audio")
        except Exception as error:
            raise VoiceProcessingError(
                "Text-to-speech failed. Please try again later."
            ) from error

        audio_content = strip_trailing_noise(audio_content)

        updated_history = normalize_history(
            history
            + [
                {"role": "user", "content": transcribed_text},
                {"role": "assistant", "content": ai_response},
            ]
        )

        return {
            "transcribed_text": transcribed_text,
            "response_text": ai_response,
            "usage": {
                "llm": estimated_cost(response),
                "transcript": estimated_cost(transcript),
            },
            "audio": "data:audio/" + self.tts_format + ";base64," + base64.b64encode(
                audio_content
            ).decode("utf-8"),
        }, updated_history

FAVICON_DATA_URI = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAFoAAABaCAYAAAA4qEECAAAACXBIWXMAAAsTAAALEwEAmpwYAAAHWUlEQVR4nO2da4hVVRTH/+N1ZhKzghxRy0cPEupD5dhjMm/0jiCaIs0yymd9MDOzFxGm9BqLGVEk04rAD0FUakKlQkRU9jDsQdoLM2jGTOdhTmU26okFa+ByOWuds+/Z+9xz7j0/2CRzz1577XX2OWftvdbeARkZGRkZGRkZGRkZGRmhyQFoBDALwFIAGwB8C2AXgG4Ah7l089/ot/V87UyuSzIyfDgFwH0A3gZwAIAXsfTwDZoHYCSqnOMATAOwGcARC8aVCsl+j9uqRxUxGMB8AO0OjSuVPwAsBnACKpiBABYA6CyDgYvLfr7ZpFNFMQHAtgQYuLh8A2AiKoA6AMsBHLNglB0AJgMYzmUKgJ0W5JJubaxrKjnd4ih+RXjM6W+vWmrjcwBjkTIuZxcrTAc/Yb9Y+n0VgBqlLfptjVL/MLcRRhfyzfNICTcD+DdEpz4CcCmAuwJuQm2INumx36rIuRPAJAAfh9DrEIBmJJwZIXziPQBu45FIBtotXPe34aNM1/4jyPqF26phf/r3AB2pD9OR4JEcZOQ3AQwtqDNTufbxEnRYpMgrNFwDT9uDjN2cxHfyIUXpPp4OF/OlcH17ibM4mm12CDK/8Ln+ftZNe43kk+RdaB++PwFc5VPvIqXOwgj6PKTIvcDn+qsBHAz4QJbdG6kLcOG6hM4Rq5WODUHpDFFuPHkwEG56t9KPz0J+lJ2xPGAkny/UywHYJ9RbaUGvFwTZe5UlVJq99ir9aUWZmKjM+P4DcI1S90rDx9uUixX5lyn1rlB8+qMAmhAzA3mdQOrMvQH1Vwj1vreo449CG8sC6s1X+rU97qDCAkWZN0LU/06o22JRx+eENigio0G+9ltK//y8J2fryfuU5cdCP9mPBuWVk7fscvq1QW0PC6h7Mq9dS308HjHwoHK3acYXxGTl42nzy16reB+3hKg/Tekn+d9OqVcmBNVU9vDkyBl3JKCTXkLKVJeG3pyADnoJKe+4MvJIx9FqL2WljyM91tH8y2otc10YemMCOuYlrJC/bZWc4ippU9pilggyXoI7XhbafMKCT95je6Y4QWjooGH0+EVBDiW1uGKx4UqeH3XKgtN4m8pKkRDyQkxYL8iZDXfMFtpcZyhniyDHashLWjd42lDOp4IcbaUvKtcpgV8TWgQ5z9pUdkOEKXchPwtyzoU7zhPa/MlQzu2WngwVaUnUdH22XZBzBtxxptDmbyWsv/vJ+cqmslJKwKmGcjoFOSPgjpHKKpwJo5VUBmt0CY2Yxvb+EuScCHecpHhMNuSY3jAVKbxjmvZ6RJDjMvBZq0yhbcihrCznhjY1UJ+lG2bCwIJ2PgAwB8A4DmCYLhFL8VFrSO9W08z5XkuvIBNI9q8ceI1Cg6A77blJ3MdwvyCHOuGKeg5NufJeyJNKjXs3CslnkqA7JRA5n7BMtTRhGYfkM0fQnWxjjaVCI88YytkqyElMIqFCq6D783EsKm2ytKg0FfExiBN4unmZs43/FsR4ISmH4qjWaFScfhMXb5WD7FFTlvm0v5PXRIIYzGvnhXXPsalcTsm2zFtYG25FfHQq/jDpNyCEjJtYTlfI6618EJNaJIK24m0JuX+c9q8/AAfMqxBDeyEK+fs3okykLd1AwkTG2hKm6lbYVGWG9jiV2GpcEBET/5JWJEqRZfKhrLokR4koMt/nj2AsLFQUCRMRvlXJ0NS2Itsi6g3siWuCpSWid4VI8h6muFgug7T92Hpi1saRkK7l4W0MMTJ3CnUfda245dfTD64/lBS1+FpRIGhKvVKoR3kfaTK0x9Gnh11+KC9RXgEUsrq+xO1vZ1nQ7ewYDR3Lh7JNaZgi3hcqT8R+od5TFvRqLYOh+79RdPiAder45BbtC90k1C1eBesvHRGPTRsUkALgxVBWuNiPODZgH3UvgGt96jUpdaIkPc5lGeU0dCl5iaHIBxwjcYQ3gRazXcmLKyUFoZ4j3kkwtNXEmkKaQyw6bSiKeM9SriUX0pRHCuqX29C0IdQZ00MYey+vmdTwCNytbPAcYZgbV3juRrkNbRpPLWlka68RryA/Oc83R3OZwrxCcnwYVmFdCdcG7uQjh2LZnJ8P+EB6Bsex0ZkgGjXClg0JWwbt4xnu6wAeA3ADgDEoA2P45BbPQlktjOx65SQbiai6LOJgtdMtyqbU8uThqKUjM6fwJsqh/G/tzBAJGzc9sTQGTGxcFImocikIcBoSTI4DvPtSYugP2ah+v9ERnYmnHsDdvIckqYbewbsQ1qR1VBcbnHZ1vesoui7hhfDz+8+5G5v2UV3McF6jWKfsl7E1K9PqHfJZBNNGddkPHozCAD4vbwZvllzHW8x28U04zOvg3bzSt42TJ5dw0ktQrrVk5GPCvsmKG9Vx0VHCJvyKeFfHjd9W49cC4pzZqC4xWNHCI5s8nydDph5X7Ls6aYxW1mQSPVtMI9qoTsOGp9SgvavvKbdy1TKqababYZFRPpOqAyFS4TJgDp2gTv+rEYrw038D08L+B0mqVUJ23aMyAAAAAElFTkSuQmCC"

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Open Voice | Voice assistant</title>
    <link rel="icon" type="image/png" href="__FAVICON__">
    <style>
__STYLE__
</style>
</head>
<body>
    <!-- Toast notification container -->
    <div id="toastContainer" class="toast-container" role="region" aria-live="polite" aria-label="Notifications"></div>

    <div class="container">
        <header class="topbar">
            <a class="brand" href="/" aria-label="Open Voice Agent home">
                <span class="brand-mark" aria-hidden="true">
                    <svg viewBox="0 0 24 24"><path d="M12 3a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3Zm-6 8a1 1 0 0 0-2 0 8 8 0 0 0 7 7.94V21h2v-2.06A8 8 0 0 0 20 11a1 1 0 0 0-2 0 6 6 0 0 1-12 0Z"></path></svg>
                </span>
                <span class="brand-name">open<span>voice</span></span>
            </a>
            <span class="topbar-note"><span class="status-dot"></span> Your personal voice space</span>
        </header>

        <div class="assistant-container">
            <section class="voice-panel" aria-labelledby="welcomeTitle">
                <div class="eyebrow"><span class="eyebrow-line"></span> A little more human</div>
                <h1 id="welcomeTitle">Good conversations<br><span>start with a voice.</span></h1>
                <p class="intro-copy">Ask a question, share an idea, or just say hello.<br class="desktop-break"> I’m here to listen.</p>

                <button type="button" class="assistant-circle" id="assistantCircle" aria-label="Start speaking">
                    <span class="orb-halo" aria-hidden="true"></span>
                    <span class="icon-container">
                        <svg id="micIcon" class="icon" viewBox="0 0 24 24">
                            <path d="M12 14c1.66 0 3-1.34 3-3V5c0-1.66-1.34-3-3-3S9 3.34 9 5v6c0 1.66 1.34 3 3 3z"></path>
                            <path d="M17 11c0 2.76-2.24 5-5 5s-5-2.24-5-5H5c0 3.53 2.61 6.43 6 6.92V21h2v-3.08c3.39-.49 6-3.39 6-6.92h-2z"></path>
                        </svg>
                        <svg id="waveIcon" class="icon hidden" viewBox="0 0 24 24">
                            <path d="M7 13h2v4H7v-4z"></path>
                            <path d="M12 9h2v8h-2V9z"></path>
                            <path d="M17 5h2v12h-2V5z"></path>
                        </svg>
                        <svg id="loadingIcon" class="icon hidden" viewBox="0 0 24 24">
                            <circle cx="12" cy="12" r="10" fill="none" stroke-width="2" stroke-miterlimit="10"></circle>
                            <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10" fill="none" stroke-width="2" stroke-miterlimit="10"></path>
                        </svg>
                    </span>
                </button>
                <p id="statusText" class="status-text" role="status" aria-live="polite" aria-atomic="true">Tap the microphone to begin</p>
                <p class="privacy-note"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2 4 5v6c0 5.25 3.4 10.16 8 11 4.6-.84 8-5.75 8-11V5l-8-3Zm0 2.13 6 2.25V11c0 4.15-2.53 8.18-6 8.97C8.53 19.18 6 15.15 6 11V6.38l6-2.25Z"></path></svg> Your microphone is only on during an active voice turn</p>
            </section>

            <section id="transcriptContainer" class="transcript-container hidden" aria-label="Conversation">
                <div class="transcript-box user-message">
                    <div class="section-heading"><span class="message-icon user-icon" aria-hidden="true">Y</span><h2>You said</h2></div>
                    <p id="transcriptText"></p>
                </div>
                <div class="transcript-box assistant-message">
                    <div class="section-heading"><span class="message-icon assistant-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M12 3a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3Zm-6 8a1 1 0 0 0-2 0 8 8 0 0 0 7 7.94V21h2v-2.06A8 8 0 0 0 20 11a1 1 0 0 0-2 0 6 6 0 0 1-12 0Z"></path></svg></span><h2>Your reply</h2></div>
                    <div id="responseText" class="markdown-content"></div>
                </div>
                <div class="audio-controls" role="group" aria-label="Audio playback controls">
                    <div class="playback-controls">
                        <button type="button" id="skipBackwardButton" class="control-button" title="Skip backward 10 seconds" aria-label="Skip backward 10 seconds">
                            <svg class="button-icon" viewBox="0 0 24 24">
                                <path d="M12 5V1l5 5-5 5V7c-3.31 0-6 2.69-6 6s2.69 6 6 6 6-2.69 6-6h2c0 4.42-3.58 8-8 8s-8-3.58-8-8 3.58-8 8-8zm-1.1 11H10v-3.3L9 13v-.7l1.8-.6h.1V16zm4.3-1.8c0 .3 0 .6-.1.8l-.3.6s-.3.3-.5.3-.4.1-.6.1-.4 0-.6-.1-.3-.2-.5-.3-.2-.3-.3-.6-.1-.5-.1-.8v-.7c0-.3 0-.6.1-.8l.3-.6s.3-.3.5-.3.4-.1.6-.1.4 0 .6.1c.2.1.3.2.5.3s.2.3.3.6.1.5.1.8v.7z"></path>
                            </svg>
                        </button>
                        <button type="button" id="pausePlayButton" class="control-button" title="Pause or play" aria-label="Pause or play">
                            <svg id="pauseIcon" class="button-icon" viewBox="0 0 24 24">
                                <path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z"></path>
                            </svg>
                            <svg id="playIcon" class="button-icon hidden" viewBox="0 0 24 24">
                                <path d="M8 5v14l11-7z"></path>
                            </svg>
                        </button>
                        <button type="button" id="skipForwardButton" class="control-button" title="Skip forward 10 seconds" aria-label="Skip forward 10 seconds">
                            <svg class="button-icon" viewBox="0 0 24 24">
                                <path d="M12 5V1L7 6l5 5V7c3.31 0 6 2.69 6 6s-2.69 6-6 6-6-2.69-6-6H4c0 4.42 3.58 8 8 8s8-3.58 8-8-3.58-8-8-8zm-1.1 11H10v-3.3l-1 .7v-.7l1.8-.6h.1V16zm4.3-1.8c0 .3 0 .6-.1.8l-.3.6s-.3.3-.5.3-.4.1-.6.1-.4 0-.6-.1-.3-.2-.5-.3-.2-.3-.3-.6-.1-.5-.1-.8v-.7c0-.3 0-.6.1-.8l.3-.6s.3-.3.5-.3.4-.1.6-.1.4 0 .6.1c.2.1.3.2.5.3s.2.3.3.6.1.5.1.8v.7z"></path>
                            </svg>
                        </button>
                    </div>
                    <div class="audio-timeline">
                        <span id="currentTimeText" class="audio-time" aria-hidden="true">0:00</span>
                        <input type="range" id="audioProgress" class="audio-progress" min="0" max="0" step="0.1" value="0" aria-label="Audio position" disabled>
                        <span id="durationText" class="audio-time" aria-hidden="true">0:00</span>
                    </div>
                    <div class="action-buttons">
                        <button type="button" id="repeatButton" class="action-button">
                            <svg class="button-icon" viewBox="0 0 24 24">
                                <path d="M12 5V1L7 6l5 5V7c3.31 0 6 2.69 6 6s-2.69 6-6 6-6-2.69-6-6H4c0 4.42 3.58 8 8 8s8-3.58 8-8-3.58-8-8-8z"></path>
                            </svg>
                            Replay Voice
                        </button>
                    </div>
                </div>
            </section>
        </div>
        <footer class="page-footer"><span>Take your time.</span><span class="footer-decoration" aria-hidden="true">✳</span><span>We’re listening.</span></footer>
    </div>
    
    <script defer>
__SCRIPT__
</script>
</body>
</html>
"""

STYLE_CSS = r""":root {
    color-scheme: light;
    --primary: #287a70;
    --primary-dark: #21695f;
    --ink: #172a28;
    --muted: #71817d;
    --paper: #fffefa;
    --line: #e4e8e1;
    --shadow: 0 22px 60px rgba(31, 54, 49, .09);
    --ease: 220ms cubic-bezier(.2, .75, .25, 1);
}

* {
    box-sizing: border-box;
    font-family: Inter, ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}

body {
    position: relative;
    min-height: 100vh;
    margin: 0;
    overflow-x: hidden;
    background: radial-gradient(ellipse at 51% 28%, rgba(226, 236, 222, .7), transparent 36rem), #f5f3ee;
    color: var(--ink);
    -webkit-font-smoothing: antialiased;
}

body::before,
body::after {
    position: fixed;
    z-index: -1;
    width: 19rem;
    height: 19rem;
    border: 1px solid rgba(40, 122, 112, .08);
    border-radius: 50%;
    content: "";
    pointer-events: none;
}

body::before { top: 19%; left: -13rem; }
body::after { right: -13rem; bottom: 4%; width: 26rem; height: 26rem; }

.container {
    display: flex;
    width: min(100% - 64px, 1080px);
    min-height: 100vh;
    margin: 0 auto;
    padding: 27px 0 20px;
    flex-direction: column;
}

.topbar {
    display: flex;
    min-height: 48px;
    align-items: center;
    justify-content: space-between;
}

.brand {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    color: var(--ink);
    text-decoration: none;
}

.brand-mark {
    display: grid;
    width: 34px;
    height: 34px;
    place-items: center;
    border-radius: 11px;
    background: var(--primary);
    box-shadow: 0 5px 12px rgba(40, 122, 112, .2);
    color: var(--paper);
}

.brand-mark svg { width: 18px; height: 18px; fill: currentColor; }
.brand-name { font-size: 16px; font-weight: 750; letter-spacing: -.045em; }
.brand-name span { color: var(--primary); }

.topbar-note {
    display: inline-flex;
    align-items: center;
    gap: 9px;
    color: #6f7e79;
    font-size: 12px;
    font-weight: 550;
    letter-spacing: .01em;
}

.status-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: #73a68f;
    box-shadow: 0 0 0 4px rgba(115, 166, 143, .13);
}

.assistant-container {
    display: flex;
    width: 100%;
    flex: 1;
    align-items: center;
    justify-content: center;
    padding: 48px 0 54px;
    flex-direction: column;
}

.voice-panel {
    display: flex;
    width: 100%;
    align-items: center;
    text-align: center;
    flex-direction: column;
}

.eyebrow {
    display: flex;
    align-items: center;
    gap: 9px;
    margin: 0 0 21px;
    color: var(--primary);
    font-size: 11px;
    font-weight: 700;
    letter-spacing: .16em;
    text-transform: uppercase;
}

.eyebrow-line { width: 23px; height: 1px; background: #78a69b; }

#welcomeTitle {
    margin: 0;
    color: #1b302d;
    font-size: clamp(38px, 5.1vw, 61px);
    font-weight: 570;
    letter-spacing: -.065em;
    line-height: 1.08;
}

#welcomeTitle span { color: #63857d; font-weight: 430; }

.intro-copy {
    margin: 20px 0 30px;
    color: var(--muted);
    font-size: 15px;
    line-height: 1.75;
}

.assistant-circle {
    position: relative;
    isolation: isolate;
    display: flex;
    width: 104px;
    height: 104px;
    margin: 0;
    align-items: center;
    justify-content: center;
    appearance: none;
    border: 1px solid rgba(255, 255, 255, .72);
    border-radius: 50%;
    background: radial-gradient(circle at 32% 24%, #69aa99 0, #398477 42%, #21675f 100%);
    box-shadow: 0 14px 30px rgba(37, 108, 98, .25), 0 3px 8px rgba(23, 65, 58, .12), inset 0 2px 2px rgba(255, 255, 255, .3), inset 0 -3px 7px rgba(17, 70, 62, .2);
    cursor: pointer;
    -webkit-tap-highlight-color: transparent;
    touch-action: manipulation;
    transition: transform var(--ease), box-shadow var(--ease), background var(--ease), border-color var(--ease);
}

.assistant-circle::before {
    position: absolute;
    inset: 7px;
    border: 1px solid rgba(255, 255, 255, .2);
    border-radius: inherit;
    content: "";
    pointer-events: none;
}

.assistant-circle:hover {
    transform: translateY(-3px) scale(1.035);
    box-shadow: 0 19px 36px rgba(37, 108, 98, .29), 0 4px 10px rgba(23, 65, 58, .14), inset 0 2px 2px rgba(255, 255, 255, .35), inset 0 -3px 7px rgba(17, 70, 62, .2);
}

.assistant-circle:active { transform: translateY(0) scale(.96); }
.assistant-circle:focus-visible, button:focus-visible, a:focus-visible, input:focus-visible { outline: 3px solid #287a70; outline-offset: 5px; box-shadow: 0 0 0 8px rgba(40, 122, 112, .13); }
.assistant-circle.listening { border-color: rgba(255, 255, 255, .58); background: radial-gradient(circle at 32% 24%, #729d87 0, #507d68 43%, #345c4d 100%); }
.assistant-circle.processing { background: radial-gradient(circle at 32% 24%, #e2b673 0, #c98e4f 45%, #a9663c 100%); animation: orb-breathe 1.3s ease-in-out infinite alternate; }
.assistant-circle.speaking { background: radial-gradient(circle at 32% 24%, #69aa99 0, #398477 42%, #21675f 100%); }
.orb-halo { position: absolute; z-index: -1; inset: -12px; border: 1px solid rgba(40, 122, 112, .2); border-radius: inherit; box-shadow: 0 0 0 5px rgba(40, 122, 112, .035); transition: transform 300ms ease, opacity 300ms ease; }
.assistant-circle:hover .orb-halo { transform: scale(1.06); opacity: .7; }
.assistant-circle.listening .orb-halo, .assistant-circle.speaking .orb-halo { animation: halo-wave 1.8s ease-out infinite; }
.icon-container { display: flex; width: 30px; height: 30px; align-items: center; justify-content: center; filter: drop-shadow(0 1px 1px rgba(15, 50, 43, .15)); }
.icon { width: 100%; height: 100%; fill: var(--paper); }
#loadingIcon { stroke: currentColor; stroke-dasharray: 30, 200; stroke-dashoffset: 0; stroke-linecap: round; stroke-width: 2; animation: spin 1.5s linear infinite; }

.status-text { min-height: 24px; margin: 23px 0 0; color: #385852; font-size: 14px; font-weight: 650; letter-spacing: -.01em; }
.privacy-note { display: inline-flex; align-items: center; gap: 7px; margin: 13px 0 0; color: #89958e; font-size: 11px; }
.privacy-note svg { width: 14px; height: 14px; fill: #90a098; }

.transcript-container {
    width: min(100%, 650px);
    margin-top: 42px;
    overflow: hidden;
    border: 1px solid rgba(45, 72, 63, .09);
    border-radius: 18px;
    background: var(--paper);
    box-shadow: var(--shadow);
    text-align: left;
    animation: card-in .4s ease both;
}

.transcript-box { margin: 0; padding: 22px 25px; text-align: left; }
.user-message { border-bottom: 1px solid var(--line); background: rgba(243, 246, 240, .72); }
.assistant-message { padding-bottom: 20px; }
.section-heading { display: flex; align-items: center; gap: 10px; margin-bottom: 11px; }
.section-heading h2 { margin: 0; color: #59716b; font-size: 11px; font-weight: 750; letter-spacing: .11em; text-transform: uppercase; }
.message-icon { display: grid; width: 27px; height: 27px; place-items: center; border-radius: 9px; font-size: 11px; font-weight: 700; }
.user-icon { color: #718078; background: #e7ece5; }
.assistant-icon { color: var(--primary); background: #e5f0e9; }
.assistant-icon svg { width: 15px; height: 15px; fill: currentColor; }
.transcript-box > p { color: #344742; font-size: 14px; line-height: 1.7; overflow-wrap: anywhere; }

.audio-controls { display: flex; margin: 0; padding: 14px 24px 20px; align-items: center; gap: 14px; border-top: 1px solid #edf0ea; flex-direction: column; }
.playback-controls { display: flex; align-items: center; justify-content: center; gap: 13px; }
.control-button { display: flex; width: 42px; height: 42px; padding: 0; align-items: center; justify-content: center; border: 1px solid #dce5dc; border-radius: 50%; background: #fffefa; box-shadow: 0 2px 5px rgba(31, 54, 49, .04); cursor: pointer; -webkit-tap-highlight-color: transparent; touch-action: manipulation; transition: transform var(--ease), background var(--ease), border-color var(--ease), box-shadow var(--ease); }
.control-button:hover { transform: translateY(-2px); border-color: #a7c4b7; background: #f1f6f0; box-shadow: 0 5px 12px rgba(31, 74, 62, .1); }
.control-button:active { transform: scale(.94); }
.control-button .button-icon { width: 18px; height: 18px; margin: 0; fill: #46756a; }
#pausePlayButton { width: 50px; height: 50px; border: 1px solid rgba(255, 255, 255, .4); background: linear-gradient(145deg, #398477, #21695f); box-shadow: 0 5px 12px rgba(40, 122, 112, .2), inset 0 1px 0 rgba(255, 255, 255, .22); }
#pausePlayButton:hover { transform: translateY(-2px); background: linear-gradient(145deg, #347a70, #1e5e56); box-shadow: 0 8px 16px rgba(40, 122, 112, .25); }
#pausePlayButton.paused { background: linear-gradient(145deg, #cb8c54, #ad693e); }
#pausePlayButton .button-icon { width: 19px; height: 19px; fill: var(--paper); }
.control-button:disabled, .action-button:disabled { border-color: #e6e9e3; background: #f1f2ed; box-shadow: none; color: #a1aaa2; opacity: 1; cursor: not-allowed; transform: none; }
.control-button:disabled .button-icon { fill: #a1aaa2; }
#pausePlayButton:disabled { border-color: #e6e9e3; background: #f1f2ed; }
#pausePlayButton:disabled .button-icon { fill: #a1aaa2; }

.audio-timeline { display: flex; width: min(100%, 420px); align-items: center; gap: 12px; }
.audio-time { min-width: 32px; color: #71817d; font-size: 11px; font-variant-numeric: tabular-nums; }
.audio-time:last-child { text-align: right; }
.audio-progress { width: 100%; height: 22px; margin: 0; appearance: none; background: transparent; cursor: pointer; }
.audio-progress:disabled { cursor: not-allowed; opacity: .5; }
.audio-progress::-webkit-slider-runnable-track { height: 4px; border-radius: 999px; background: #dfe8df; }
.audio-progress::-moz-range-track { height: 4px; border-radius: 999px; background: #dfe8df; }
.audio-progress::-webkit-slider-thumb { width: 14px; height: 14px; margin-top: -5px; appearance: none; border: 2px solid var(--paper); border-radius: 50%; background: var(--primary); box-shadow: 0 1px 4px rgba(23, 42, 40, .25); }
.audio-progress::-moz-range-thumb { width: 11px; height: 11px; border: 2px solid var(--paper); border-radius: 50%; background: var(--primary); box-shadow: 0 1px 4px rgba(23, 42, 40, .25); }
.action-buttons { display: flex; justify-content: center; }
.action-button { display: flex; min-height: 40px; padding: 8px 16px; align-items: center; justify-content: center; border: 1px solid #dce9df; border-radius: 999px; background: linear-gradient(180deg, #f3f7f1, #e9f1e9); box-shadow: 0 2px 5px rgba(31, 54, 49, .04); color: #32665c; cursor: pointer; font-size: 12px; font-weight: 700; letter-spacing: .01em; -webkit-tap-highlight-color: transparent; touch-action: manipulation; transition: transform var(--ease), background var(--ease), border-color var(--ease), box-shadow var(--ease); }
.action-button:hover { transform: translateY(-2px); border-color: #c6dbcb; background: #e4efe5; box-shadow: 0 5px 12px rgba(31, 74, 62, .08); }
.action-button:active { transform: scale(.98); }
.action-button .button-icon { width: 15px; height: 15px; margin-right: 7px; fill: currentColor; }
.action-button.playing { border-color: #c6dbcb; background: #dfeee5; }

.markdown-content { color: #344742; font-size: 14px; line-height: 1.75; overflow-wrap: anywhere; }
.markdown-content > :first-child { margin-top: 0; }
.markdown-content > :last-child { margin-bottom: 0; }
.markdown-content h1, .markdown-content h2, .markdown-content h3, .markdown-content h4, .markdown-content h5, .markdown-content h6 { margin: 20px 0 8px; color: #263d38; font-weight: 700; line-height: 1.35; }
.markdown-content h1 { font-size: 21px; }
.markdown-content h2 { font-size: 18px; }
.markdown-content h3 { font-size: 16px; }
.markdown-content p { margin: 0 0 12px; }
.markdown-content ul, .markdown-content ol { margin: 0 0 14px 21px; }
.markdown-content li { margin-bottom: 4px; padding-left: 3px; }
.markdown-content code { padding: 2px 5px; border-radius: 5px; background: #eef3ec; color: #315f53; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .9em; }
.markdown-content pre { margin: 0 0 15px; padding: 14px 16px; overflow-x: auto; border: 1px solid #e4e9e0; border-radius: 10px; background: #f2f4ee; }
.markdown-content pre code { padding: 0; background: none; }
.markdown-content blockquote { margin: 0 0 14px; padding-left: 14px; border-left: 2px solid #80a99a; color: #657b73; font-style: normal; }
.markdown-content a { color: var(--primary); text-decoration-thickness: 1px; text-underline-offset: 3px; }
.markdown-content table { width: 100%; margin-bottom: 15px; border-collapse: collapse; font-size: 13px; }
.markdown-content th, .markdown-content td { padding: 8px 10px; border: 1px solid #e1e7df; text-align: left; }
.markdown-content th { background: #eff4ee; color: #38584f; font-weight: 700; }
.markdown-content tr:nth-child(even) { background: #fafbf8; }

.page-footer { display: flex; min-height: 30px; align-items: center; justify-content: center; gap: 10px; color: #95a099; font-size: 11px; letter-spacing: .015em; }
.footer-decoration { color: #8bad9f; font-size: 14px; }
.hidden { display: none !important; }

.toast-container { position: fixed; z-index: 9999; top: 20px; right: 20px; display: flex; max-width: min(400px, calc(100vw - 32px)); gap: 10px; flex-direction: column; }
.toast { position: relative; display: flex; min-width: 260px; padding: 13px 15px; align-items: center; gap: 12px; overflow: hidden; border: 1px solid rgba(255, 255, 255, .15); border-radius: 12px; box-shadow: 0 12px 30px rgba(20, 41, 36, .2); color: #fff; cursor: pointer; opacity: 0; transform: translateX(120%); transition: transform .3s ease, opacity .3s ease; }
.toast.show { opacity: 1; transform: translateX(0); }
.toast-error { background: #9d4239; }
.toast-warning { background: #99611e; }
.toast-success { background: #347568; }
.toast-info { background: #385f70; }
.toast-icon { display: flex; width: 24px; height: 24px; flex-shrink: 0; align-items: center; justify-content: center; }
.toast-icon svg { width: 100%; height: 100%; fill: #fff; }
.toast-message { flex-grow: 1; font-size: 14px; line-height: 1.5; }
.toast-close { display: flex; width: 24px; height: 24px; padding: 0; flex-shrink: 0; align-items: center; justify-content: center; border: 0; background: transparent; opacity: .8; cursor: pointer; }
.toast-close:hover { opacity: 1; }
.toast-close svg { width: 16px; height: 16px; fill: #fff; }
.toast-progress { position: absolute; right: 0; bottom: 0; left: 0; height: 2px; background: rgba(255, 255, 255, .3); }
.toast-progress-bar { width: 100%; height: 100%; background: rgba(255, 255, 255, .6); transform-origin: left; }

@keyframes spin { to { transform: rotate(360deg); } }
@keyframes orb-breathe { to { transform: scale(1.035); } }
@keyframes halo-wave { 0% { transform: scale(.96); opacity: .65; } 100% { transform: scale(1.2); opacity: 0; } }
@keyframes card-in { from { opacity: 0; transform: translateY(9px); } to { opacity: 1; transform: translateY(0); } }

@media (max-width: 640px) {
    .container { width: min(100% - 36px, 1080px); min-height: 100svh; padding-top: 17px; }
    .topbar { min-height: 42px; }
    .brand-mark { width: 31px; height: 31px; border-radius: 10px; }
    .topbar-note { gap: 7px; font-size: 10px; }
    .assistant-container { justify-content: flex-start; padding: max(12vh, 56px) 0 45px; }
    .eyebrow { margin-bottom: 17px; font-size: 10px; }
    #welcomeTitle { font-size: clamp(32px, 9vw, 48px); }
    .intro-copy { margin: 17px 0 27px; font-size: 14px; }
    .desktop-break { display: none; }
    .assistant-circle { width: 96px; height: 96px; }
    .transcript-container { margin-top: 36px; border-radius: 15px; }
    .transcript-box { padding: 18px; }
    .audio-controls { padding: 13px 18px 17px; }
    .page-footer { padding-bottom: 3px; }
    .toast-container { top: 12px; right: 12px; left: 12px; max-width: none; }
    .toast { min-width: 0; }
}

@media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { scroll-behavior: auto !important; animation-duration: .01ms !important; animation-iteration-count: 1 !important; transition-duration: .01ms !important; }
}

/* Keep the app within the visible viewport; long replies scroll inside the card. */
html,
body {
    height: 100%;
}

body {
    height: 100vh;
    height: 100dvh;
    overflow: hidden;
}

.container {
    height: 100vh;
    height: 100dvh;
    min-height: 0;
    overflow: hidden;
    padding-bottom: max(14px, env(safe-area-inset-bottom));
}

.assistant-container {
    min-height: 0;
    padding: clamp(18px, 4vh, 42px) 0;
}

.assistant-container:has(.transcript-container:not(.hidden)) {
    display: grid;
    grid-template-columns: minmax(260px, .85fr) minmax(0, 1.15fr);
    gap: clamp(24px, 5vw, 64px);
    align-items: center;
}

.assistant-container:has(.transcript-container:not(.hidden)) .voice-panel {
    min-width: 0;
}

.transcript-container:not(.hidden) {
    display: flex;
    width: 100%;
    height: min(100%, 720px);
    min-height: 0;
    margin: 0;
    flex-direction: column;
}

.transcript-box {
    min-height: 0;
}

.user-message {
    max-height: 30%;
    overflow-y: auto;
    flex: 0 1 auto;
}

.transcript-box > p {
    margin: 0;
}

.assistant-message {
    display: flex;
    min-height: 0;
    overflow: hidden;
    flex: 1 1 auto;
    flex-direction: column;
}

.markdown-content {
    min-height: 0;
    overflow-y: auto;
    overscroll-behavior: contain;
    scrollbar-color: #c4d5ca transparent;
    scrollbar-width: thin;
}

.audio-controls {
    display: grid;
    grid-template-columns: auto minmax(80px, 1fr) auto;
    flex: 0 0 auto;
    gap: 12px;
}

.audio-timeline {
    width: 100%;
}

@media (max-width: 760px) {
    .container {
        width: min(100% - 36px, 1080px);
        padding-top: max(12px, env(safe-area-inset-top));
    }

    .assistant-container {
        justify-content: center;
        padding: clamp(12px, 4vh, 30px) 0;
    }

    .assistant-container:has(.transcript-container:not(.hidden)) {
        display: flex;
        justify-content: flex-start;
        gap: 14px;
        padding: 18px 0 14px;
        flex-direction: column;
    }

    .assistant-container:has(.transcript-container:not(.hidden)) .eyebrow,
    .assistant-container:has(.transcript-container:not(.hidden)) #welcomeTitle,
    .assistant-container:has(.transcript-container:not(.hidden)) .intro-copy,
    .assistant-container:has(.transcript-container:not(.hidden)) .privacy-note {
        display: none;
    }

    .assistant-container:has(.transcript-container:not(.hidden)) .voice-panel {
        width: 100%;
        flex: 0 0 auto;
    }

    .assistant-container:has(.transcript-container:not(.hidden)) .assistant-circle {
        width: 58px;
        height: 58px;
    }

    .assistant-container:has(.transcript-container:not(.hidden)) .orb-halo {
        inset: -7px;
    }

    .assistant-container:has(.transcript-container:not(.hidden)) .icon-container {
        width: 23px;
        height: 23px;
    }

    .assistant-container:has(.transcript-container:not(.hidden)) .status-text {
        min-height: 0;
        margin-top: 11px;
    }

    .transcript-container:not(.hidden) {
        width: 100%;
        height: auto;
        max-height: none;
        flex: 1 1 auto;
    }

    .transcript-box {
        padding: 13px 15px;
    }

    .section-heading {
        margin-bottom: 7px;
    }

    .message-icon {
        width: 23px;
        height: 23px;
    }

    .user-message {
        max-height: 24%;
    }

    .assistant-message {
        padding-bottom: 12px;
    }

    .audio-controls {
        grid-template-columns: minmax(0, 1fr) auto;
        grid-template-areas: "playback actions" "timeline timeline";
        gap: 3px 8px;
        padding: 8px 12px 10px;
    }

    .playback-controls { grid-area: playback; gap: 8px; }
    .audio-timeline { grid-area: timeline; }
    .action-buttons { grid-area: actions; }
    .control-button { width: 36px; height: 36px; }
    #pausePlayButton { width: 43px; height: 43px; }
    .action-button { min-height: 36px; padding: 7px 11px; font-size: 11px; }
}

@media (max-height: 680px) {
    .container { padding-top: 12px; }
    .assistant-container { padding-top: 14px; padding-bottom: 14px; }
    .eyebrow { margin-bottom: 10px; }
    #welcomeTitle { font-size: clamp(34px, 4.7vw, 52px); }
    .intro-copy { margin: 12px 0 18px; line-height: 1.55; }
    .assistant-circle { width: 84px; height: 84px; }
    .status-text { margin-top: 15px; }
    .privacy-note { margin-top: 8px; }
    .page-footer { min-height: 24px; }
}

@media (max-width: 760px) and (max-height: 680px) {
    .assistant-container { padding-top: 10px; padding-bottom: 10px; }
    .assistant-container:has(.transcript-container:not(.hidden)) { gap: 8px; padding-top: 8px; padding-bottom: 8px; }
    .assistant-container:has(.transcript-container:not(.hidden)) .assistant-circle { width: 48px; height: 48px; }
    .assistant-container:has(.transcript-container:not(.hidden)) .status-text { margin-top: 7px; }
    .transcript-container:not(.hidden) { border-radius: 13px; }
    .transcript-box { padding: 10px 12px; }
    .audio-controls { padding: 5px 10px 7px; }
}
"""

SCRIPT_JS = r"""class VoiceAssistant {
    constructor() {
        this.MAX_RECORD_TIME = 80
        this.assistantCircle = document.getElementById('assistantCircle');
        this.micIcon = document.getElementById('micIcon');
        this.waveIcon = document.getElementById('waveIcon');
        this.loadingIcon = document.getElementById('loadingIcon');
        this.statusText = document.getElementById('statusText');
        this.transcriptContainer = document.getElementById('transcriptContainer');
        this.transcriptText = document.getElementById('transcriptText');
        this.responseText = document.getElementById('responseText');
        this.repeatButton = document.getElementById('repeatButton');
        this.pausePlayButton = document.getElementById('pausePlayButton');
        this.skipBackwardButton = document.getElementById('skipBackwardButton');
        this.skipForwardButton = document.getElementById('skipForwardButton');
        this.audioProgress = document.getElementById('audioProgress');
        this.currentTimeText = document.getElementById('currentTimeText');
        this.durationText = document.getElementById('durationText');
        this.pauseIcon = document.getElementById('pauseIcon');
        this.playIcon = document.getElementById('playIcon');
        this.toastContainer = document.getElementById('toastContainer');

        this.mediaRecorder = null;
        this.audioChunks = [];
        this.isRecording = false;
        this.isProcessing = false;
        this.stream = null;
        this.lastAudioUrl = null;
        this.recordingTimeout = null;
        this.recordingMimeType = 'audio/webm';
        this.audioPlayer = null;
        this.isReplaying = false;
        this.isPaused = false;
        this.audioContext = null;
        this.mediaSourceNode = null;
        this.fadeGainNode = null;

        this.toastIcons = {
            error: `<svg viewBox="0 0 24 24"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z"></path></svg>`,
            warning: `<svg viewBox="0 0 24 24"><path d="M1 21h22L12 2 1 21zm12-3h-2v-2h2v2zm0-4h-2v-4h2v4z"></path></svg>`,
            success: `<svg viewBox="0 0 24 24"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-2 15l-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z"></path></svg>`,
            info: `<svg viewBox="0 0 24 24"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-6h2v6zm0-8h-2V7h2v2z"></path></svg>`
        };

        this.initializeEventListeners();
    }

    initializeEventListeners() {
        this.assistantCircle.addEventListener('click', this.handleAssistantClick.bind(this));
        this.repeatButton.addEventListener('click', this.handleRepeatClick.bind(this));
        this.pausePlayButton.addEventListener('click', this.handlePausePlayClick.bind(this));
        this.skipBackwardButton.addEventListener('click', this.handleSkipBackward.bind(this));
        this.skipForwardButton.addEventListener('click', this.handleSkipForward.bind(this));
        this.audioProgress.addEventListener('input', this.handleProgressInput.bind(this));
    }

    showToast(message, type = 'info', duration = 5000) {
        const toast = document.createElement('div');
        toast.className = `toast toast-${type}`;
        toast.innerHTML = `
            <div class="toast-icon">${this.toastIcons[type]}</div>
            <div class="toast-message"></div>
            <button type="button" class="toast-close" aria-label="Dismiss notification">
                <svg viewBox="0 0 24 24">
                    <path d="M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"></path>
                </svg>
            </button>
            <div class="toast-progress">
                <div class="toast-progress-bar"></div>
            </div>
        `;

        toast.querySelector('.toast-message').textContent = message;
        this.toastContainer.appendChild(toast);
        const progressBar = toast.querySelector('.toast-progress-bar');
        void toast.offsetWidth;
        toast.classList.add('show');

        progressBar.animate(
            [
                { transform: 'scaleX(1)' },
                { transform: 'scaleX(0)' }
            ],
            {
                duration: duration,
                fill: 'forwards',
                easing: 'linear'
            }
        );

        toast.addEventListener('click', () => this.removeToast(toast));
        const timeoutId = setTimeout(() => this.removeToast(toast), duration);
        toast.timeoutId = timeoutId;

        const closeButton = toast.querySelector('.toast-close');
        closeButton.addEventListener('click', (e) => {
            e.stopPropagation();
            this.removeToast(toast);
        });

        return toast;
    }

    removeToast(toast) {
        if (toast.timeoutId) clearTimeout(toast.timeoutId);
        toast.classList.remove('show');
        setTimeout(() => toast.parentNode?.removeChild(toast), 300);
    }

    handlePausePlayClick() {
        if (!this.audioPlayer) return;

        if (this.isPaused) {
            this.audioPlayer.play();
            this.schedulePlaybackFade(this.audioPlayer);
            this.isPaused = false;
            this.pauseIcon.classList.remove('hidden');
            this.playIcon.classList.add('hidden');
            this.pausePlayButton.classList.remove('paused');
            this.pausePlayButton.setAttribute('aria-label', 'Pause response');
            this.statusText.textContent = this.isReplaying ? 'Replaying...' : 'Speaking...';
        } else {
            this.audioPlayer.pause();
            this.cancelPlaybackFade();
            this.isPaused = true;
            this.pauseIcon.classList.add('hidden');
            this.playIcon.classList.remove('hidden');
            this.pausePlayButton.classList.add('paused');
            this.pausePlayButton.setAttribute('aria-label', 'Resume response');
            this.statusText.textContent = 'Paused';
        }
    }

    handleProgressInput() {
        if (!this.audioPlayer || !Number.isFinite(this.audioPlayer.duration)) return;
        this.audioPlayer.currentTime = Number(this.audioProgress.value);
        this.updatePlaybackProgress();
    }

    handleSkipForward() {
        if (!this.audioPlayer || !Number.isFinite(this.audioPlayer.duration)) return;
        const newTime = Math.min(this.audioPlayer.currentTime + 10, this.audioPlayer.duration);
        this.audioPlayer.currentTime = newTime;
        if (this.isPaused) {
            this.statusText.textContent = `Paused (${this.formatTime(newTime)}/${this.formatTime(this.audioPlayer.duration)})`;
        }
    }

    handleSkipBackward() {
        if (!this.audioPlayer) return;
        const newTime = Math.max(this.audioPlayer.currentTime - 10, 0);
        this.audioPlayer.currentTime = newTime;
        if (this.isPaused) {
            this.statusText.textContent = `Paused (${this.formatTime(newTime)}/${this.formatTime(this.audioPlayer.duration)})`;
        }
    }

    formatTime(seconds) {
        if (!Number.isFinite(seconds) || seconds < 0) return '0:00';
        const minutes = Math.floor(seconds / 60);
        const remainingSeconds = Math.floor(seconds % 60);
        return `${minutes}:${remainingSeconds < 10 ? '0' : ''}${remainingSeconds}`;
    }

    handleAssistantClick() {
        if (this.isProcessing) return;
        if (!this.isRecording) {
            this.startRecording();
        } else {
            this.stopRecording();
        }
    }

    cancelPlaybackFade() {
        if (!this.fadeGainNode || !this.audioContext) return;
        const now = this.audioContext.currentTime;
        const gain = this.fadeGainNode.gain;
        gain.cancelScheduledValues(now);
        gain.setValueAtTime(Math.max(0, Math.min(1, gain.value)), now);
    }

    ensureAudioContext() {
        if (!this.audioContext) {
            const Ctx = window.AudioContext || window.webkitAudioContext;
            if (!Ctx) return null;
            this.audioContext = new Ctx();
        }
        if (this.audioContext.state === 'suspended') {
            this.audioContext.resume().catch(() => {});
        }
        return this.audioContext;
    }

    ensureAudioGraph(player) {
        this.releaseAudioGraph();
        if (!this.audioContext) return;
        try {
            this.mediaSourceNode = this.audioContext.createMediaElementSource(player);
            this.fadeGainNode = this.audioContext.createGain();
            this.mediaSourceNode.connect(this.fadeGainNode);
            this.fadeGainNode.connect(this.audioContext.destination);
        } catch (error) {
            console.warn('Web Audio routing unavailable:', error);
            if (this.fadeGainNode) {
                try {
                    this.fadeGainNode.disconnect();
                } catch (disconnectError) {}
                this.fadeGainNode = null;
            }
            if (this.mediaSourceNode) {
                try {
                    this.mediaSourceNode.connect(this.audioContext.destination);
                } catch (connectError) {}
            }
        }
    }

    releaseAudioGraph() {
        if (this.mediaSourceNode) {
            try {
                this.mediaSourceNode.disconnect();
            } catch (error) {}
            this.mediaSourceNode = null;
        }
        if (this.fadeGainNode) {
            try {
                this.fadeGainNode.disconnect();
            } catch (error) {}
            this.fadeGainNode = null;
        }
    }

    schedulePlaybackFade(player) {
        if (player !== this.audioPlayer || player.paused || !Number.isFinite(player.duration)) return;
        const ctx = this.audioContext;
        if (!ctx) return;
        if (ctx.state !== 'running') {
            ctx.resume().then(() => {
                if (ctx.state === 'running' && this.audioPlayer === player && !player.paused) {
                    this.schedulePlaybackFade(player);
                }
            }).catch(() => {});
            return;
        }

        const gain = this.fadeGainNode?.gain;
        if (!gain) return;

        const fadeDuration = 0.25;
        const now = ctx.currentTime;
        const remaining = Math.max(0, player.duration - player.currentTime);
        const clampedGain = Math.max(0, Math.min(1, gain.value));

        gain.cancelScheduledValues(now);
        gain.setValueAtTime(clampedGain, now);
        if (remaining <= fadeDuration) {
            gain.linearRampToValueAtTime(0, now + remaining);
            return;
        }

        const upRampEnd = now + 0.01;
        const fadeStartTime = Math.max(upRampEnd, now + remaining - fadeDuration);
        gain.linearRampToValueAtTime(1, upRampEnd);
        gain.setValueAtTime(1, fadeStartTime);
        gain.linearRampToValueAtTime(0, now + remaining);
    }

    handleRepeatClick() {
        if (this.isReplaying || !this.lastAudioUrl) return;
        this.playAudioResponse(this.lastAudioUrl, true);
    }

    async startRecording() {
        try {
            this.ensureAudioContext();
            if (this.audioPlayer) this.audioPlayer.pause();
            this.cancelPlaybackFade();
            this.audioPlayer = null;
            this.releaseLastAudio();
            this.isReplaying = false;
            this.repeatButton.classList.remove('playing');
            this.repeatButton.disabled = true;
            this.disablePlaybackControls();
            this.audioProgress.value = 0;
            this.audioProgress.max = 0;
            this.currentTimeText.textContent = '0:00';
            this.durationText.textContent = '0:00';
            this.showLoadingState("Requesting microphone...");
            this.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            this.isRecording = true;
            this.isProcessing = false;
            this.assistantCircle.classList.remove('processing');
            this.assistantCircle.classList.add('listening');
            this.assistantCircle.setAttribute('aria-label', 'Stop recording');
            this.micIcon.classList.add('hidden');
            this.loadingIcon.classList.add('hidden');
            this.waveIcon.classList.remove('hidden');
            this.statusText.textContent = 'Listening...';

            const recorderOptions = { audioBitsPerSecond: 32000 };
            if (MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) {
                recorderOptions.mimeType = 'audio/webm;codecs=opus';
            }
            this.mediaRecorder = new MediaRecorder(this.stream, recorderOptions);
            this.recordingMimeType = this.mediaRecorder.mimeType || recorderOptions.mimeType || 'audio/webm';
            this.audioChunks = [];
            this.mediaRecorder.addEventListener('dataavailable', event => {
                this.audioChunks.push(event.data);
            });
            this.mediaRecorder.addEventListener('stop', () => this.processAudio());
            this.mediaRecorder.start();

            this.recordingTimeout = setTimeout(() => {
                this.recordingTimeout = null;
                if (this.isRecording) {
                    this.stopRecording();
                    this.showToast(`Maximum recording time reached (${this.MAX_RECORD_TIME} seconds). Processing your request.`, "info");
                }
            }, this.MAX_RECORD_TIME * 1000);
            
        } catch (error) {
            console.error('Error accessing microphone:', error);
            this.showToast('Error accessing microphone. Please ensure your microphone is connected and you have granted permission.', 'error');
            this.statusText.textContent = 'Error accessing microphone. Please try again.';
            this.resetUI();
        }
    }

    stopRecording() {
        if (!this.mediaRecorder || this.mediaRecorder.state === 'inactive') return;
        clearTimeout(this.recordingTimeout);
        this.recordingTimeout = null;
        const recorder = this.mediaRecorder;
        recorder.stop();
        this.mediaRecorder = null;
        this.stream?.getTracks().forEach(track => track.stop());
        this.stream = null;
        this.showLoadingState("Processing your request...");
    }

    showLoadingState(message) {
        this.isRecording = false;
        this.isProcessing = true;
        this.assistantCircle.classList.remove('listening', 'speaking');
        this.assistantCircle.classList.add('processing');
        this.assistantCircle.setAttribute('aria-label', 'Processing your request');
        this.waveIcon.classList.add('hidden');
        this.micIcon.classList.add('hidden');
        this.loadingIcon.classList.remove('hidden');
        this.statusText.textContent = message || 'Processing...';
    }

    async processAudio() {
        try {
            this.showLoadingState("Converting speech to text...");
            const audioBlob = new Blob(this.audioChunks, { type: this.recordingMimeType });
            this.audioChunks = [];

            if (audioBlob.size < 1000) {
                this.showToast("The recording was too short. Please try again and speak clearly.", "warning");
                this.resetUI();
                return;
            }

            this.statusText.textContent = 'Sending to AI...';
            const formData = new FormData();
            const extension = this.recordingMimeType.includes('mp4') ? 'mp4' : 'webm';
            formData.append('audio', audioBlob, `recording.${extension}`);
            const response = await fetch('/process-audio', {
                method: 'POST',
                body: formData
            });

            const data = await response.json().catch(() => ({}));
            if (!response.ok || !data.success) {
                throw new Error(data.error || `Server error: ${response.status}`);
            }

            this.statusText.textContent = 'Getting AI response...';
            this.transcriptText.textContent = data.transcribed_text;
            this.responseText.textContent = data.response_text;
            this.transcriptContainer.classList.remove('hidden');
            this.statusText.textContent = 'Preparing to speak...';

            const audioBlobResponse = await fetch(data.audio).then(result => result.blob());
            this.lastAudioUrl = URL.createObjectURL(audioBlobResponse);
            this.repeatButton.disabled = false;
            this.playAudioResponse(this.lastAudioUrl, false);
            this.enablePlaybackControls();
        } catch (error) {
            console.error('Error processing audio:', error);
            this.showToast(`Error: ${error.message}`, 'error');
            this.statusText.textContent = 'Error processing your speech. Please try again.';
            this.resetUI();
        }
    }

    playAudioResponse(audioData, isReplay = false) {
        try {
            this.ensureAudioContext();
            if (this.audioPlayer) {
                this.audioPlayer.pause();
                this.audioPlayer.currentTime = 0;
            }
            this.cancelPlaybackFade();

            // The request has produced its response; audio playback is not processing.
            this.isProcessing = false;
            this.isPaused = false;
            this.pauseIcon.classList.remove('hidden');
            this.playIcon.classList.add('hidden');
            this.pausePlayButton.classList.remove('paused');
            this.pausePlayButton.setAttribute('aria-label', 'Pause response');
            this.assistantCircle.classList.remove('processing');
            this.assistantCircle.classList.add('speaking');
            this.loadingIcon.classList.add('hidden');
            this.waveIcon.classList.remove('hidden');
            this.statusText.textContent = isReplay ? 'Replaying...' : 'Speaking...';

            if (isReplay) {
                this.isReplaying = true;
                this.repeatButton.classList.add('playing');
                this.repeatButton.disabled = true;
            }

            this.audioPlayer = new Audio(audioData);
            const player = this.audioPlayer;
            this.ensureAudioGraph(player);

            this.audioProgress.value = 0;
            this.audioProgress.max = 0;
            this.audioProgress.disabled = true;
            this.currentTimeText.textContent = '0:00';
            this.durationText.textContent = '0:00';

            player.addEventListener('loadedmetadata', () => {
                this.audioProgress.max = player.duration;
                this.audioProgress.disabled = !Number.isFinite(player.duration);
                this.durationText.textContent = this.formatTime(player.duration);
                this.enablePlaybackControls();
                this.updatePlaybackProgress();
                this.schedulePlaybackFade(player);
            });

            player.addEventListener('durationchange', () => {
                if (Number.isFinite(player.duration)) {
                    this.audioProgress.max = player.duration;
                    this.audioProgress.disabled = false;
                    this.durationText.textContent = this.formatTime(player.duration);
                    this.enablePlaybackControls();
                    this.schedulePlaybackFade(player);
                }
            });

            player.addEventListener('seeking', () => {
                this.cancelPlaybackFade();
            });
            player.addEventListener('seeked', () => {
                this.schedulePlaybackFade(player);
            });
            player.addEventListener('playing', () => {
                this.schedulePlaybackFade(player);
            });
            player.addEventListener('pause', () => {
                if (this.audioPlayer !== player) return;
                this.cancelPlaybackFade();
            });

            player.addEventListener('error', (e) => {
                console.error('Audio playback error:', e);
                this.showToast('Error playing audio response. Please try again.', 'error');
                this.resetUI();
            });

            player.addEventListener('timeupdate', () => {
                this.updatePlaybackProgress();
            });

            this.enablePlaybackControls();
            const playPromise = player.play();
            this.schedulePlaybackFade(player);

            if (playPromise !== undefined) {
                playPromise.catch(error => {
                    console.error('Error playing audio:', error);
                    this.isPaused = true;
                    this.pauseIcon.classList.add('hidden');
                    this.playIcon.classList.remove('hidden');
                    this.pausePlayButton.classList.add('paused');
                    this.pausePlayButton.setAttribute('aria-label', 'Resume response');
                    this.statusText.textContent = 'Playback paused. Press resume to listen.';
                    this.showToast('Error playing audio. Auto-play might be blocked by your browser.', 'warning');
                });
            }

            player.onended = () => {
                if (this.audioPlayer !== player) return;
                this.cancelPlaybackFade();
                this.releaseAudioGraph();
                if (isReplay) {
                    this.isReplaying = false;
                    this.isProcessing = false;
                    this.repeatButton.classList.remove('playing');
                    this.repeatButton.disabled = false;
                    this.statusText.textContent = 'Tap the microphone to begin';
                    this.assistantCircle.classList.remove('speaking');
                    this.waveIcon.classList.add('hidden');
                    this.micIcon.classList.remove('hidden');
                    this.disablePlaybackControls();
                    this.audioProgress.value = this.audioProgress.max;
                    this.pausePlayButton.setAttribute('aria-label', 'Pause response');
                } else {
                    this.showToast('Response complete. Tap the microphone to speak again.', 'success');
                    this.resetUI();
                }
                this.audioPlayer = null;
            };
        } catch (error) {
            console.error('Error setting up audio playback:', error);
            this.showToast('Error preparing audio playback. Please try again.', 'error');
            this.resetUI();
        }
    }

    updatePlaybackProgress() {
        if (!this.audioPlayer) return;
        const currentTime = this.audioPlayer.currentTime;
        const duration = this.audioPlayer.duration;
        this.audioProgress.value = Number.isFinite(currentTime) ? currentTime : 0;
        this.currentTimeText.textContent = this.formatTime(currentTime);
        if (Number.isFinite(duration)) {
            this.durationText.textContent = this.formatTime(duration);
            this.audioProgress.setAttribute('aria-valuetext', `${this.formatTime(currentTime)} of ${this.formatTime(duration)}`);
        }
    }

    enablePlaybackControls() {
        const canSeek = this.audioPlayer && Number.isFinite(this.audioPlayer.duration);
        this.pausePlayButton.disabled = false;
        this.skipBackwardButton.disabled = !canSeek;
        this.skipForwardButton.disabled = !canSeek;
    }

    disablePlaybackControls() {
        this.pausePlayButton.disabled = true;
        this.skipBackwardButton.disabled = true;
        this.skipForwardButton.disabled = true;
        this.audioProgress.disabled = true;
    }

    resetUI() {
        clearTimeout(this.recordingTimeout);
        this.recordingTimeout = null;
        this.isRecording = false;
        this.stream?.getTracks().forEach(track => track.stop());
        this.stream = null;
        this.mediaRecorder = null;
        this.assistantCircle.classList.remove('listening', 'processing', 'speaking');
        this.assistantCircle.setAttribute('aria-label', 'Start speaking');
        this.waveIcon.classList.add('hidden');
        this.loadingIcon.classList.add('hidden');
        this.micIcon.classList.remove('hidden');
        this.statusText.textContent = 'Tap the microphone to begin';
        this.isProcessing = false;
        this.isPaused = false;
        this.isReplaying = false;
        this.repeatButton.classList.remove('playing');
        this.pausePlayButton.classList.remove('paused');
        this.pausePlayButton.setAttribute('aria-label', 'Pause response');
        if (this.lastAudioUrl) this.repeatButton.disabled = false;
        this.disablePlaybackControls();
    }

    releaseLastAudio() {
        if (!this.lastAudioUrl) return;
        URL.revokeObjectURL(this.lastAudioUrl);
        this.lastAudioUrl = null;
        this.repeatButton.disabled = true;
    }
}

document.addEventListener('DOMContentLoaded', () => {
    new VoiceAssistant();
});
"""



def create_app(config=None, client=None):
    """Build the web app, allowing configuration and the API client to be injected."""
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("FLASK_SECRET_KEY") or os.urandom(32),
        SESSION_COOKIE_SAMESITE="Lax",
        OPENAI_API_KEY=os.environ.get("OPENAI_API_KEY") or "your-openai-api-key",
        OPENAI_BASE_URL=os.environ.get("OPENAI_BASE_URL"),
        OPENAI_STT_MODEL=os.environ.get("OPENAI_STT_MODEL", "groq.whisper-large-v3"),
        OPENAI_LLM_MODEL=os.environ.get("OPENAI_LLM_MODEL", "gpt-6-luna"),
        OPENAI_TTS_MODEL=os.environ.get("OPENAI_TTS_MODEL", "gemini-3.8-flash-lite-tts"),
        OPENAI_TTS_VOICE=os.environ.get("OPENAI_TTS_VOICE", "onyx"),
        OPENAI_TTS_FORMAT=os.environ.get("OPENAI_TTS_FORMAT", "wav"),
        HOST=resolve_host(),
        PORT=resolve_port(),
        MAX_CONTENT_LENGTH=8 * 1024 * 1024,
    )
    if config:
        app.config.update(config)

    if client is None:
        client_options = {"api_key": app.config["OPENAI_API_KEY"]}
        if app.config["OPENAI_BASE_URL"]:
            client_options["base_url"] = app.config["OPENAI_BASE_URL"]
        try:
            client = OpenAI(**client_options)
        except OpenAIError as error:
            raise RuntimeError(
                "Could not initialize the API client. Check the "
                "OPENAI_API_KEY and OPENAI_BASE_URL settings and any proxy "
                f"environment variables: {error}"
            ) from error
        except ValueError as error:
            raise RuntimeError(
                "Could not initialize the API client. Check the "
                "OPENAI_BASE_URL setting and any proxy environment "
                f"variables: {error}"
            ) from error
        if not os.environ.get("OPENAI_API_KEY"):
            app.logger.warning(
                "OPENAI_API_KEY is not set; transcription, chat, and speech "
                "requests will fail until it is configured."
            )
    assistant = VoiceAssistantService(
        client=client,
        stt_model=app.config["OPENAI_STT_MODEL"],
        llm_model=app.config["OPENAI_LLM_MODEL"],
        tts_model=app.config["OPENAI_TTS_MODEL"],
        tts_voice=app.config["OPENAI_TTS_VOICE"],
        tts_format=app.config["OPENAI_TTS_FORMAT"],
    )
    app.extensions["voice_assistant"] = assistant

    @app.get("/")
    def index():
        page = (
            INDEX_HTML.replace("__FAVICON__", FAVICON_DATA_URI)
            .replace("__STYLE__", STYLE_CSS)
            .replace("__SCRIPT__", SCRIPT_JS)
        )
        return page

    @app.errorhandler(RequestEntityTooLarge)
    def request_too_large(_error):
        return (
            jsonify(
                {
                    "success": False,
                    "error": "Recording is too large. Please try a shorter recording.",
                }
            ),
            413,
        )

    @app.post("/process-audio")
    def process_audio():
        audio_file = request.files.get("audio")
        if audio_file is None or not audio_file.filename:
            return (
                jsonify({"success": False, "error": "Missing audio data in request"}),
                400,
            )
        if not (audio_file.mimetype or "").startswith("audio/"):
            return jsonify({"success": False, "error": "Invalid audio data format"}), 400

        try:
            result, conversation_history = assistant.process(
                audio_file, session.get("conversation_history", [])
            )
        except VoiceProcessingError as error:
            if error.__cause__ is not None:
                app.logger.error("Voice processing failed", exc_info=error)
            else:
                app.logger.warning("Voice processing failed: %s", error)
            return jsonify({"success": False, "error": str(error)}), error.status_code
        except Exception:
            app.logger.exception("Unexpected voice processing error")
            return jsonify({"success": False, "error": "An unexpected error occurred"}), 500

        session["conversation_history"] = conversation_history
        return jsonify({"success": True, **result})

    return app


app = create_app()

if __name__ == "__main__":
    app.run(
        host=app.config["HOST"],
        port=app.config["PORT"],
        debug=os.environ.get("FLASK_DEBUG", "0") == "1",
    )
