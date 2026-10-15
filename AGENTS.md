# Repository Guidelines

## Project Overview

This repository implements a Flask-based browser voice assistant. Python code coordinates transcription, chat completion, text-to-speech, and session-backed conversation state; the HTML template and static assets provide the recording and playback interface.

## Working Rules

- Preserve the existing separation between Flask HTTP handling in `app.py` and voice-processing logic in `voice_service.py`.
- Keep provider-specific errors wrapped as `VoiceProcessingError` and expose safe, user-facing messages.
- Validate and normalize conversation history at the service boundary; do not trust client-supplied state.
- Do not commit API keys, secrets, or `.env`. Use environment variables and update `.env.sample` and the README configuration table when adding settings.
- Keep JavaScript unobtrusive, accessible, and compatible with the browser APIs already used in `templates/index.html` and `static/js`.
- Match existing Python, HTML, CSS, and JavaScript formatting; use concise docstrings and meaningful identifiers.

## Validation

- Run `pytest -q` for Python tests.
- Start the app with `python app.py` and manually verify audio capture, transcription, response playback, errors, and conversation continuation after changes to the user interface or voice pipeline.
- Build the container with `docker-compose up --build` when deployment-related files change.
