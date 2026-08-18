"""
AssemblyAI integration for Twilio user speech transcription
"""
import os
import threading
import asyncio
import importlib
from typing import Optional, Callable, Any
import assemblyai as aai
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# Twilio audio configuration
TWILIO_SAMPLE_RATE = 8000  # Hz
BUFFER_SIZE_MS = 100  # Buffer audio for 100ms before sending
BYTES_PER_MS = TWILIO_SAMPLE_RATE // 1000  # 8 bytes per ms at 8kHz


class TwilioUserTranscriber:
    """
    AssemblyAI-based transcriber for capturing user speech from Twilio audio streams.
    Integrates with existing transcript logging system.
    """
    
    def __init__(self, api_key: str, transcript_logger=None, auto_disconnect_callback=None,
                 min_confidence: float = 0.5, min_words: int = 1):
        """
        Initialize the transcriber

        Args:
            api_key: AssemblyAI API key
            transcript_logger: Existing TranscriptLogger instance to log user speech
            auto_disconnect_callback: Callback function for auto-disconnect logic
            min_confidence: reject turns below this confidence (0-1) — filters
                            background voices / phantom transcripts
            min_words: reject turns with fewer words than this
        """
        aai.settings.api_key = api_key
        self.transcript_logger = transcript_logger
        self.user_speech_callback = None
        self.auto_disconnect_callback = auto_disconnect_callback
        self.min_confidence = min_confidence
        self.min_words = min_words
        
        # Load streaming classes dynamically to avoid hard import errors
        streaming = self._load_streaming_api()
        if streaming is None:
            raise ImportError("AssemblyAI streaming classes not available; check assemblyai version")

        (BeginEvent, StreamingClient, StreamingClientOptions, StreamingError,
         StreamingEvents, StreamingParameters, TerminationEvent, TurnEvent) = streaming

        # Keep references for type/usage in methods
        self._BeginEvent = BeginEvent
        self._StreamingClient = StreamingClient
        self._StreamingClientOptions = StreamingClientOptions
        self._StreamingError = StreamingError
        self._StreamingEvents = StreamingEvents
        self._StreamingParameters = StreamingParameters
        self._TerminationEvent = TerminationEvent
        self._TurnEvent = TurnEvent

        # Create options for the StreamingClient
        options = StreamingClientOptions(
            api_key=api_key,
            api_host="streaming.assemblyai.com"
        )

        # Initialize the StreamingClient
        self.client = StreamingClient(options)

        # Register event handlers
        self.client.on(StreamingEvents.Begin, self._on_begin)
        self.client.on(StreamingEvents.Turn, self._on_turn)
        self.client.on(StreamingEvents.Termination, self._on_terminated)
        self.client.on(StreamingEvents.Error, self._on_error)
        
        # Audio buffering
        self.audio_buffer = bytearray()
        self.buffer_size_bytes = BUFFER_SIZE_MS * BYTES_PER_MS  # 100ms of audio (800 bytes)
        self.buffer_lock = threading.Lock()
        self.is_active = False
        
        # Track partial transcripts to avoid duplicates
        self.last_partial = ""
        self.current_turn_id = None
        
    def set_user_speech_callback(self, callback: Callable[[str], None]):
        """Set callback function to be called when user speech is detected"""
        self.user_speech_callback = callback

    def _load_streaming_api(self):
        """Load AssemblyAI streaming classes across version variants."""
        module_paths = [
            "assemblyai.streaming.v3",
            "assemblyai.streaming",
            "assemblyai",
        ]
        class_names = [
            "BeginEvent",
            "StreamingClient",
            "StreamingClientOptions",
            "StreamingError",
            "StreamingEvents",
            "StreamingParameters",
            "TerminationEvent",
            "TurnEvent",
        ]

        for module_path in module_paths:
            try:
                module = importlib.import_module(module_path)
                loaded = [getattr(module, name) for name in class_names]
                return loaded
            except Exception:
                continue

        return None
        
    def _on_begin(self, client: Any, event: Any):
        """Handle session begin"""
        logger.info(f"AssemblyAI session started: {event.id}")
        self.current_turn_id = event.id
        
    def _on_turn(self, client: Any, event: Any):
        """Handle turn events (user speech transcription)"""
        if not event.transcript.strip():
            return
            
        # Check if this is a formatted turn (final transcription)
        is_formatted = hasattr(event, 'turn_is_formatted') and event.turn_is_formatted
        
        if is_formatted or event.end_of_turn:
            # This is the final transcription - log it
            user_text = event.transcript.strip()

            # ── Background-voice / phantom rejection ──
            # Drop low-confidence turns (distant/background speech scores lower than
            # the close primary speaker) and turns that are too short to be real.
            conf = self._turn_confidence(event)
            n_words = len(user_text.split())
            if conf is not None and conf < self.min_confidence:
                logger.info(f"[AAI SKIP low-confidence {conf:.2f}] {user_text}")
                return
            if n_words < self.min_words:
                logger.info(f"[AAI SKIP too-short] {user_text}")
                return

            # Avoid logging very short or duplicate transcripts
            if len(user_text) > 2 and user_text != self.last_partial:
                logger.info(f"[USER SPEECH - ASSEMBLYAI] {user_text}")
                
                # Log to transcript if logger is available
                if self.transcript_logger:
                    # Check if we have a recent placeholder to replace
                    replace_placeholder = self.transcript_logger.has_recent_placeholder()
                    self.transcript_logger.log_user_message(
                        user_text, 
                        replace_placeholder=replace_placeholder
                    )
                
                # Call the callback if set
                if self.user_speech_callback:
                    self.user_speech_callback(user_text)
                
                # Call auto-disconnect callback if set
                if self.auto_disconnect_callback:
                    self.auto_disconnect_callback(user_text)
                    
                # Reset partial tracking
                self.last_partial = ""
        else:
            # This is a partial transcript - just track it
            self.last_partial = event.transcript.strip()
            logger.debug(f"[USER SPEECH - PARTIAL] {self.last_partial}")
            
    def _turn_confidence(self, event: Any) -> Optional[float]:
        """
        Best-effort confidence for a turn. Prefers the average per-word confidence,
        falls back to end_of_turn_confidence. Returns None if unavailable.
        """
        try:
            words = getattr(event, "words", None) or []
            confs = [w.confidence for w in words
                     if getattr(w, "confidence", None) is not None]
            if confs:
                return sum(confs) / len(confs)
        except Exception:
            pass
        eot = getattr(event, "end_of_turn_confidence", None)
        try:
            return float(eot) if eot is not None else None
        except (TypeError, ValueError):
            return None

    def _on_terminated(self, client: Any, event: Any):
        """Handle session termination"""
        logger.info(f"AssemblyAI session ended - {event.audio_duration_seconds} seconds processed")
        
    def _on_error(self, client: Any, error: Any):
        """Handle transcription errors"""
        logger.error(f"AssemblyAI transcription error: {error}")
        
    def start_transcription(self):
        """Start the transcription session"""
        try:
            params = self._StreamingParameters(
                sample_rate=TWILIO_SAMPLE_RATE,
                encoding=aai.AudioEncoding.pcm_mulaw,
                format_turns=True,  # Enable formatted transcripts
                enable_extra_session_information=True  # Get additional session info
            )
            self.is_active = True
            self.client.connect(params)
            logger.info("AssemblyAI transcription started")
        except Exception as e:
            logger.error(f"Failed to start AssemblyAI transcription: {e}")
            self.is_active = False
            
    def stream_audio(self, audio_data: bytes):
        """Buffer and stream audio data to AssemblyAI"""
        if not self.is_active:
            return
            
        try:
            with self.buffer_lock:
                self.audio_buffer.extend(audio_data)
                
                # If buffer is large enough, flush it
                if len(self.audio_buffer) >= self.buffer_size_bytes:
                    self._flush_buffer()
        except Exception as e:
            logger.error(f"Error processing audio data: {e}")
            
    def _flush_buffer(self):
        """Send buffered audio to AssemblyAI"""
        if len(self.audio_buffer) > 0:
            # Send the buffered audio
            buffered_audio = bytes(self.audio_buffer)
            try:
                self.client.stream(buffered_audio)
            except Exception as e:
                logger.error(f"Error sending audio to AssemblyAI: {e}")
            
            # Clear the buffer
            self.audio_buffer.clear()
            
    def stop_transcription(self):
        """Stop the transcription and clean up"""
        logger.info("Stopping AssemblyAI transcription")
        self.is_active = False
        
        try:
            # Flush any remaining audio
            with self.buffer_lock:
                if len(self.audio_buffer) > 0:
                    self._flush_buffer()
            
            # Disconnect from AssemblyAI
            self.client.disconnect(terminate=True)
        except Exception as e:
            logger.error(f"Error stopping transcription: {e}")
