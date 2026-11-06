"""Application services for turning a voice recording into an assistant reply."""

import array
import base64
import io
import json
import re
import sys
import wave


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
