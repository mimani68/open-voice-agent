import io
import struct
import wave

from voice_service import strip_markdown, strip_trailing_noise

RATE = 24000


def write_wav(levels, width=2, channels=1, rate=RATE):
    """Build a wav where each level is the amplitude of one 10 ms window."""
    frames_per_window = rate // 100
    format_char = {2: "h", 4: "i"}[width]
    full_scale = 2 ** (8 * width - 1) - 1
    frames = bytearray()
    for level in levels:
        frames += struct.pack(
            f"<{frames_per_window * channels}{format_char}",
            *([int(level * full_scale)] * frames_per_window * channels),
        )
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(width)
        writer.setframerate(rate)
        writer.writeframes(bytes(frames))
    return buffer.getvalue()


def read_peaks(data, width=2, channels=1, rate=RATE):
    with wave.open(io.BytesIO(data), "rb") as reader:
        frames = reader.readframes(reader.getnframes())
    format_char = {2: "h", 4: "i"}[width]
    count = len(frames) // width
    samples = struct.unpack(f"<{count}{format_char}", frames[: count * width])
    full_scale = float(2 ** (8 * width - 1))
    step = rate // 100
    return [
        max(abs(s) for s in samples[i : i + step]) / full_scale
        for i in range(0, count - step + 1, step)
    ]


def burst_levels():
    speech = [0.1, 0.5, 0.8, 0.6, 0.3, 0.1]
    silence = [0.0] * 8
    burst = [0.95] + [1.0] * 9
    return speech + silence + burst


def test_trims_full_scale_burst():
    original = write_wav(burst_levels())
    trimmed = strip_trailing_noise(original)
    peaks = read_peaks(trimmed)
    assert max(peaks[:6]) > 0.7, "speech region must survive"
    assert max(peaks[-10:]) < 0.05, "burst must be silenced"
    assert len(trimmed) == len(original), "duration must be preserved"


def test_stereo_burst_trimmed():
    original = write_wav(burst_levels(), channels=2)
    trimmed = strip_trailing_noise(original)
    assert max(read_peaks(trimmed, channels=2)[-10:]) < 0.05


def test_32bit_burst_trimmed():
    original = write_wav(burst_levels(), width=4)
    trimmed = strip_trailing_noise(original)
    assert max(read_peaks(trimmed, width=4)[-10:]) < 0.05


def test_clean_clip_untouched():
    levels = [0.5, 0.7, 0.4, 0.2, 0.08, 0.03, 0.01, 0.0, 0.0, 0.0]
    original = write_wav(levels)
    assert strip_trailing_noise(original) == original


def test_short_transient_not_trimmed():
    levels = [0.5, 0.7, 0.4, 0.2, 0.1, 0.03, 0.0, 0.9, 0.0, 0.0]
    original = write_wav(levels)
    assert strip_trailing_noise(original) == original


def test_loud_ending_without_silence_gap_untouched():
    levels = [0.1, 0.5, 0.7, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9]
    original = write_wav(levels)
    assert strip_trailing_noise(original) == original


def test_short_clip_burst_trimmed():
    levels = [0.0] * 10 + [1.0] * 10
    original = write_wav(levels)
    trimmed = strip_trailing_noise(original)
    assert max(read_peaks(trimmed)) < 0.05


def test_invalid_audio_returned_unchanged():
    blob = b"this is not a wav file at all"
    assert strip_trailing_noise(blob) == blob


def test_strip_markdown_removes_inline_formatting():
    assert strip_markdown("**bold** and *italic* and `code`") == "bold and italic and code"


def test_strip_markdown_preserves_plain_text():
    assert strip_markdown("Just a normal sentence.") == "Just a normal sentence."


def test_strip_markdown_handles_links_and_lists():
    assert strip_markdown("See [docs](https://example.com)") == "See docs"
    assert strip_markdown("- first item") == "Bullet point: first item"
    assert strip_markdown("1. go") == "Point: go"
