# AI Voice Agent

A single-file Flask application for voice conversations in the browser. Everything, including the HTML template, CSS, JavaScript, and favicon, lives in `single_app.py`. It uses OpenAI speech-to-text to transcribe recordings, a chat model to generate replies, and OpenAI text-to-speech to create audio playback. Any OpenAI-compatible endpoint can be used by setting `OPENAI_BASE_URL`.

## Features

- Browser-based voice recording, with transcription and conversational replies
- Replies displayed as plain text, with Markdown removed before speech synthesis
- Conversation context between requests
- Audio playback controls for pausing, seeking, and replaying responses, with a smooth fade-out at the end of each response
- Trailing noise burst silencing for `wav` responses
- Status and error notifications during recording and playback

Recordings are sent as compressed WebM audio, stop automatically after 80 seconds, and are limited to 8 MB per request. The assistant keeps up to four recent conversation turns, with a combined 1,800-character history limit, to keep prompts and session cookies small.

## Requirements

- Python 3.9 or later
- An OpenAI API key

## Run locally

1. Copy `.env.sample` to `.env` and set `OPENAI_API_KEY`.
2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Start the server:

   ```bash
   python single_app.py
   ```

The app listens on `http://127.0.0.1:5000` by default. Open it in a browser, allow microphone access, and select the microphone button to start a turn.

For production-style serving, run `gunicorn single_app:app` after installing the dependencies.

## Tests

Install `pytest`, then run the test suite:

```bash
pytest -q
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY` | — | API key used for transcription, chat, and speech generation |
| `OPENAI_BASE_URL` | SDK default | Optional OpenAI-compatible API endpoint |
| `OPENAI_STT_MODEL` | `groq.whisper-large-v3` | Speech-to-text model |
| `OPENAI_LLM_MODEL` | `gpt-6-luna` | Chat model |
| `OPENAI_TTS_MODEL` | `gemini-3.8-flash-lite-tts` | Text-to-speech model |
| `OPENAI_TTS_VOICE` | `onyx` | Voice used for speech generation |
| `OPENAI_TTS_FORMAT` | `wav` | Generated audio format; `wav` clips get a trailing noise burst trimmed |
| `FLASK_SECRET_KEY` | Random per process | Flask session signing key; set a stable value for deployments |
| `FLASK_DEBUG` | `0` | Set to `1` to enable Flask debug mode when running `app.py` directly |

## License

MIT
