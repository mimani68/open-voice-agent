class VoiceAssistant {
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
        
        marked.setOptions({
            breaks: true,
            gfm: true,
            headerIds: false,
            sanitize: true
        });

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
            this.responseText.innerHTML = marked.parse(data.response_text);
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
