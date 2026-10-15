# AI Voice Agent

A Flask application for voice conversations in the browser. It uses OpenAI speech-to-text to transcribe recordings, a chat model to generate replies, and OpenAI text-to-speech to create audio playback.

## Features

- Browser-based voice recording, with transcription and conversational replies
- Markdown response rendering, with Markdown removed for speech
- Conversation context between requests
- Audio playback controls for pausing, seeking, and replaying responses
- Status and error notifications during recording and playback

Recordings are sent as compressed WebM audio and limited to 8 MB per request. The assistant keeps up to four recent conversation turns, with a combined 1,800-character history limit, to keep prompts and session cookies small.

## Requirements

- Python 3.9 or later
- An OpenAI API key
- Docker and Docker Compose for containerized deployment

## Run locally

1. Copy `.env.sample` to `.env` and set `OPENAI_API_KEY`.
2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Start the server:

   ```bash
   python app.py
   ```

The app listens on `http://127.0.0.1:5000` by default. Open it in a browser, allow microphone access, and select the microphone button to start a turn.

## Run with Docker Compose

Set the required values in `.env`, then run:

```bash
docker-compose up --build
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY` | — | API key used for transcription, chat, and speech generation |
| `OPENAI_BASE_URL` | SDK default | Optional OpenAI-compatible API endpoint |
| `OPENAI_STT_MODEL` | `whisper-1` | Speech-to-text model |
| `OPENAI_LLM_MODEL` | `gpt-4.1-nano` | Chat model |
| `OPENAI_TTS_MODEL` | `tts-1` | Text-to-speech model |
| `OPENAI_TTS_VOICE` | `onyx` | Voice used for speech generation |
| `OPENAI_TTS_FORMAT` | `mp3` | Generated audio format |
| `FLASK_SECRET_KEY` | Random per process | Flask session signing key; set a stable value for deployments |
| `FLASK_DEBUG` | `0` | Set to `1` to enable Flask debug mode when running `app.py` directly |

## License

MIT
