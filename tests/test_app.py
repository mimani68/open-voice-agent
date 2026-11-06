import io
import wave
from types import SimpleNamespace

import pytest

from app import create_app

RATE = 24000


def make_wav_bytes(frames_per_second=2400):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(RATE)
        writer.writeframes(b"\x00\x00" * frames_per_second)
    return buffer.getvalue()


def make_fake_client():
    transcript = SimpleNamespace(text="hello there", model_extra={})
    completion = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Hi! How can I help?"))],
        model_extra={},
    )
    return SimpleNamespace(
        audio=SimpleNamespace(
            transcriptions=SimpleNamespace(create=lambda **kwargs: transcript),
            speech=SimpleNamespace(
                create=lambda **kwargs: SimpleNamespace(content=make_wav_bytes())
            ),
        ),
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **kwargs: completion)
        ),
    )


@pytest.fixture()
def test_client():
    app = create_app(client=make_fake_client())
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield client


def test_missing_audio_rejected(test_client):
    response = test_client.post("/process-audio")
    assert response.status_code == 400
    assert response.get_json()["success"] is False


def test_non_audio_file_rejected(test_client):
    data = {"audio": (io.BytesIO(b"not audio"), "note.txt", "text/plain")}
    response = test_client.post("/process-audio", data=data)
    assert response.status_code == 400
    assert response.get_json()["success"] is False


def test_successful_turn_returns_reply_and_saves_history(test_client):
    data = {"audio": (io.BytesIO(make_wav_bytes()), "recording.wav", "audio/wav")}
    response = test_client.post("/process-audio", data=data)
    assert response.status_code == 200
    body = response.get_json()
    assert body["success"] is True
    assert body["transcribed_text"] == "hello there"
    assert body["audio"].startswith("data:audio/wav;base64,")
    with test_client.session_transaction() as session:
        roles = [message["role"] for message in session["conversation_history"]]
        assert roles == ["user", "assistant"]


def test_history_persists_across_turns(test_client):
    for _ in range(2):
        data = {"audio": (io.BytesIO(make_wav_bytes()), "recording.wav", "audio/wav")}
        response = test_client.post("/process-audio", data=data)
        assert response.status_code == 200
    with test_client.session_transaction() as session:
        roles = [message["role"] for message in session["conversation_history"]]
        assert roles == ["user", "assistant", "user", "assistant"]
