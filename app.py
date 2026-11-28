"""Flask application setup and HTTP endpoints for the voice assistant."""

import os

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, session
from openai import OpenAI, OpenAIError
from werkzeug.exceptions import RequestEntityTooLarge

from voice_service import VoiceAssistantService, VoiceProcessingError

load_dotenv(override=True)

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
        return render_template("index.html")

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
    app.run(debug=os.environ.get("FLASK_DEBUG", "0") == "1")
