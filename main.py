#!/usr/bin/env python3
"""
AI DJ System - Radio Free Luna
Main Application Entry Point with TTS Integration and Contextual Awareness
"""

import asyncio
import logging
import os
import signal
import sys
import threading
from pathlib import Path
from typing import List, Optional

# Windows: switch console streams to UTF-8 so emoji in log messages don't
# raise UnicodeEncodeError under the default cp1252 codepage. No-op on
# platforms whose stdout is already UTF-8.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from fastapi import FastAPI, HTTPException, WebSocket, Request, Body
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, Response
from sqlalchemy import text as sql_text
import uvicorn

# Import our modules
from src.core.config import settings
from src.core import database
from src.core.database import init_database
from src.core.file_monitor import FileMonitor
from src.core.listener_auth import listener_auth_middleware
from src.analysis.ai_analyzer import MusicAnalysisEngine
from src.analysis.lyrics_fetcher import LyricsFetcher
from src.dj.session_manager import SessionManager
from src.dj.commentary_generator import DJCommentaryGenerator
from src.dj import llm_backend
from src.dj import spend as dj_spend_ledger
from src.voice.tts_config import TTSConfig
from src.voice.tts_client import TTSWebUIClient
from src.voice.contextual_voice import ContextualVoiceAdapter
from src.context.context_manager import ContextManager
from src.context.temporal import TemporalAnalyzer
from src.context.weather import WeatherAnalyzer
from src.context.location import LocationAnalyzer
from src.streaming.broadcaster import Broadcaster
from src.models import (
    SessionRequest, TestVoiceRequest, CommentaryRequest, SongRequest,
    ValidationError, ValidationHelpers
)

# Anchor file references to the project root so behavior doesn't depend on
# the working directory (services, schedulers, docker all differ).
PROJECT_ROOT = Path(__file__).resolve().parent

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(PROJECT_ROOT / 'ai_dj.log', encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger(__name__)

def _fail(status_code: int, body: dict) -> JSONResponse:
    """An error body ({"error": ...}) with a real HTTP status (#5848)."""
    return JSONResponse(jsonable_encoder(body), status_code=status_code)


def _database_ok() -> bool:
    try:
        with database.db_manager.engine.connect() as conn:
            conn.execute(sql_text("SELECT 1"))
        return True
    except Exception as e:
        logger.warning(f"Database probe failed: {e}")
        return False


class RadioFreeLuna:
    def __init__(self):
        self.app = FastAPI(
            title="Radio Free Luna - AI DJ System",
            description="Intelligent music streaming with AI-powered contextual DJ commentary and voice synthesis",
            version="1.0.0"
        )
        # LAN-bound station: non-loopback listeners need an invited token (#6914/#6918)
        self.app.middleware("http")(listener_auth_middleware)

        # Initialize TTS configuration
        self.tts_config = TTSConfig(
            api_url=settings.tts_webui_url,
            voice_model=settings.tts_voice_model,
            speed=settings.tts_speed,
            quality=settings.tts_quality
        )
        
        # Initialize context analyzers
        self.temporal_analyzer = TemporalAnalyzer()
        self.weather_analyzer = WeatherAnalyzer(
            api_key=settings.weather_api_key,
            location=settings.location
        )
        self.location_analyzer = LocationAnalyzer(
            location=settings.location,
            default_timezone=settings.timezone
        )
        
        # Initialize context manager
        self.context_manager = ContextManager(
            self.weather_analyzer,
            self.location_analyzer,
            self.temporal_analyzer
        )
        
        # Initialize core systems
        self.music_analyzer = None
        self.session_manager = None
        self.commentary_generator = None
        self.tts_client = None
        self.voice_adapter = None
        self.file_monitor = None
        self.broadcaster: Optional[Broadcaster] = None

        # Track background tasks for proper cleanup
        self.background_tasks: List[asyncio.Task] = []

        self.setup_routes()
        self.setup_static_files()
        
    def degraded_reasons(self, database_ok: bool) -> List[str]:
        """What is not working right now. No paid API calls (#5848)."""
        reasons = []
        if not database_ok:
            reasons.append("database_down")
        if not self.tts_client:
            reasons.append("tts_disconnected")
        if settings.music_directories and not (self.file_monitor and self.file_monitor.is_running):
            reasons.append("file_monitor_down")
        if not self.broadcaster:
            reasons.append("broadcaster_unavailable")
        if llm_backend.backend() == "anthropic" and not llm_backend.anthropic_key_available():
            reasons.append("dj_llm_no_key")
        return reasons

    def setup_routes(self):
        """Setup API routes and WebSocket endpoints"""
        
        # Health check
        @self.app.get("/health")
        async def health_check():
            database_ok = await asyncio.to_thread(_database_ok)
            reasons = self.degraded_reasons(database_ok)
            body = {
                "status": "healthy" if database_ok else "unhealthy",
                "degraded": bool(reasons),
                "degraded_reasons": reasons,
                "version": "1.0.0",
                "system": "Radio Free Luna",
                "components": {
                    "database": "connected" if database_ok else "disconnected",
                    "context_manager": "active" if self.context_manager else "inactive",
                    "tts_system": "connected" if self.tts_client else "disconnected",
                    "file_monitor": "active" if self.file_monitor and self.file_monitor.is_running else "inactive",
                    "broadcaster": "active" if self.broadcaster and self.broadcaster.is_active else ("idle" if self.broadcaster else "inactive")
                }
            }
            return body if database_ok else _fail(503, body)
        
        # System status
        @self.app.get("/status")
        async def system_status():
            reasons = self.degraded_reasons(await asyncio.to_thread(_database_ok))
            context = self.context_manager.get_current_context()
            
            return {
                "system": "Radio Free Luna",
                "status": "operational",
                "degraded": bool(reasons),
                "degraded_reasons": reasons,
                "context": {
                    "description": self.context_manager.generate_context_description(),
                    "themes": self.context_manager.get_contextual_themes(),
                    "last_update": context.get("updated_at").isoformat() if context and context.get("updated_at") else None
                },
                "music_library": {
                    "monitoring": self.file_monitor.is_running if self.file_monitor else False,
                    "directories": settings.music_directories
                },
                "ai_systems": {
                    "analysis_engine": bool(self.music_analyzer),
                    "commentary_generator": bool(self.commentary_generator),
                    "voice_synthesis": bool(self.tts_client)
                },
                "streaming": (
                    self.broadcaster.current_status() if self.broadcaster else {"active": False}
                )
            }
        
        # Test TTS voice
        @self.app.post("/api/test-voice")
        async def test_voice(text: str = Body(..., embed=True, description="Text to synthesize (max 1000 chars)")):
            """Test TTS voice generation

            Request body should be the text string to synthesize.

            Returns:
                JSON with synthesis status and audio length
            """
            try:
                # Validate request
                request = TestVoiceRequest(text=text)

                if self.tts_client:
                    audio_data = await self.tts_client.synthesize_speech(request.text)
                    if audio_data:
                        return {
                            "status": "success",
                            "message": "Voice synthesis working",
                            "audio_length": len(audio_data)
                        }
                message = "TTS system not available"
                return _fail(503, {"status": "error", "message": message, "error": message})
            except ValidationError as e:
                return _fail(422, {"error": "Validation Failed", "detail": str(e), "status_code": 422})
            except Exception as e:
                logger.error(f"Voice synthesis error: {e}")
                return _fail(500, {"status": "error", "message": str(e), "error": str(e)})
        
        @self.app.post("/api/private/speak")
        async def private_speak(request: Request,
                                text: str = Body(..., max_length=1000),
                                voice: Optional[str] = Body(None)):
            """Speak a line, in a clone voice if you may hear one (#6918).

            The audio comes back only to this caller, so the audience is this request's
            tier: loopback = private-local, an invited token = private-shared. The clone is
            granted per request by voice_policy; anyone else gets the fallback voice.
            """
            if not self.tts_client:
                raise HTTPException(status_code=503, detail="TTS system not available")
            tier = (getattr(request.state, "listener", None) or {}).get("tier", "public")
            settings_ = {"voice": voice} if voice else None
            audio = await self.tts_client.synthesize_speech(
                text, settings_, output="private_speak", audience=[tier])
            if not audio:
                raise HTTPException(status_code=502, detail="TTS returned no audio")
            return Response(content=audio, media_type="audio/mpeg",
                            headers={"Cache-Control": "no-store"})

        # Create a themed session
        @self.app.post("/api/sessions")
        async def create_session(
            theme: str = Body(..., description="Music theme (e.g., 'rainy_day', 'upbeat', 'jazz')"),
            duration_minutes: int = Body(60, description="Session length in minutes (5-480)"),
            start_streaming: bool = Body(False, description="Whether to start audio streaming")
        ):
            """Create a new themed DJ session with optional streaming

            Returns:
                JSON with session details and track list
            """
            try:
                # Validate request
                request = SessionRequest(theme=theme, duration_minutes=duration_minutes)

                if not self.session_manager:
                    return _fail(503, {"error": "Session manager not initialized"})

                context = self.context_manager.get_current_context()
                if not context:
                    return _fail(503, {"error": "Context not available"})

                session = await self.session_manager.create_session(
                    theme=request.theme,
                    duration_minutes=request.duration_minutes,
                    context=context
                )
                
                result = {
                    "session_id": session.session_id,
                    "theme": session.theme,
                    "status": session.status,
                    "track_count": len(session.tracks),
                    "estimated_duration": sum(track.track["duration"] for track in session.tracks),
                    "context": self.context_manager.generate_context_description()
                }
                
                # The dedicated /api/streaming/start endpoint is the way to
                # actually broadcast a session. This endpoint is now dry-run
                # session creation only (no audio output). The start_streaming
                # parameter is accepted for backwards compatibility but ignored.
                if start_streaming and self.broadcaster:
                    result["streaming_hint"] = "Use POST /api/streaming/start to broadcast"

                return result

            except ValidationError as e:
                logger.warning(f"Session creation validation error: {e}")
                return _fail(422, {"error": "Validation Failed", "detail": str(e), "status_code": 422})
            except Exception as e:
                logger.error(f"Failed to create session: {e}")
                return _fail(500, {"error": str(e)})
        
        # Generate contextual commentary
        @self.app.post("/api/commentary")
        async def generate_commentary(text_type: str = Body("contextual", embed=True, description="Type of commentary (contextual, opening, transition, closing)")):
            """Generate contextual DJ commentary

            Returns:
                JSON with generated commentary and duration estimate
            """
            try:
                # Validate request
                request = CommentaryRequest(text_type=text_type)

                if not self.commentary_generator:
                    return _fail(503, {"error": "Commentary generator not initialized"})

                context = self.context_manager.get_current_context()
                if not context:
                    return _fail(503, {"error": "Context not available"})

                if request.text_type == "contextual":
                    commentary = await self.commentary_generator.generate_contextual_interlude(
                        context, "time_transition"
                    )
                else:
                    # Opening commentary
                    commentary = await self.commentary_generator.generate_opening_commentary(
                        "ambient", None, context
                    )

                if commentary:
                    return {
                        "content": commentary.content,
                        "type": commentary.type,
                        "duration_estimate": commentary.duration_estimate,
                        "context": self.context_manager.generate_context_description()
                    }

                return _fail(503, {"error": "Could not generate commentary"})

            except ValidationError as e:
                logger.warning(f"Commentary validation error: {e}")
                return _fail(422, {"error": "Validation Failed", "detail": str(e), "status_code": 422})
            except Exception as e:
                logger.error(f"Failed to generate commentary: {e}")
                return _fail(500, {"error": str(e)})
        
        # Listener request line
        @self.app.post("/api/requests")
        async def request_song(
            query: str = Body(..., description="Song title or artist to search for"),
            requested_by: Optional[str] = Body(None, description="Listener's name, spoken on air"),
            message: Optional[str] = Body(None, description="Caller's note to the DJ, answered on air (max 280)")
        ):
            """Request a song: search the library, queue the best match into the
            live broadcast, and have the DJ acknowledge the requester on air.

            Returns:
                JSON with the matched track, queue position, and the DJ's
                acknowledgment text (also spoken before the track when TTS
                is available).
            """
            try:
                request = SongRequest(query=query, requested_by=requested_by, message=message)

                if not self.session_manager:
                    return _fail(503, {"error": "Session manager not initialized"})

                matches = await self.session_manager.search_tracks(request.query, limit=5)
                if not matches:
                    return _fail(404, {
                        "queued": False,
                        "error": f"Nothing in the library matches '{request.query}'",
                        "matches": []
                    })

                track = matches[0]

                if not self.broadcaster or not self.broadcaster.is_active:
                    return _fail(409, {
                        "queued": False,
                        "error": "No active broadcast — start one with POST /api/streaming/start",
                        "matches": matches
                    })

                context = self.context_manager.get_current_context() or {}
                acknowledgment = None
                if self.commentary_generator:
                    acknowledgment = await self.commentary_generator.generate_request_acknowledgment(
                        track, request.requested_by, context, message=request.message
                    )

                result = await self.broadcaster.queue_request(
                    track,
                    commentary_segment=acknowledgment,
                    requested_by=request.requested_by,
                    context=context,
                )
                result["track"] = {
                    "title": track["title"],
                    "artist": track["artist"],
                    "duration": track["duration"],
                }
                if acknowledgment:
                    result["acknowledgment"] = acknowledgment.content
                return result

            except ValidationError as e:
                return _fail(422, {"error": "Validation Failed", "detail": str(e), "status_code": 422})
            except Exception as e:
                logger.error(f"Failed to queue request: {e}", exc_info=True)
                return _fail(500, {"error": str(e)})

        # Get current context
        @self.app.get("/api/context")
        async def get_context():
            """Get current contextual information"""
            context = self.context_manager.get_current_context()
            
            if not context:
                return _fail(503, {"error": "Context not available"})
            
            return {
                "description": self.context_manager.generate_context_description(),
                "themes": self.context_manager.get_contextual_themes(),
                "music_guidance": self.context_manager.get_contextual_music_guidance(),
                "updated_at": context.get("updated_at").isoformat() if context.get("updated_at") else None
            }
        
        # Sourced per-track DJ notes (#6006); fail-open, empty facts when unknown
        @self.app.get("/api/track-notes")
        async def get_track_notes(title: str, artist: str = "", limit: int = 6):
            from src.notes.store import lookup
            return lookup(artist, title, limit=limit)

        # Themed sets picked by meaning (#949); fail-open, empty list when unknown
        @self.app.get("/api/themes/{theme}")
        async def get_theme_set(theme: str, min_score: int = 2):
            from src.notes.themes import songs
            rows = songs(theme, min_score=min_score)
            return {"theme": theme, "count": len(rows), "songs": rows}

        # Listener thumbs up/down on the playing track and the DJ line before it (#4164)
        @self.app.post("/api/feedback")
        async def post_feedback(payload: dict = Body(...)):
            from src.dj import spoken_store
            rating = {"up": 1, "down": -1}.get(str(payload.get("rating", "")).lower())
            ids = {}
            for name in ("track_id", "line_id"):
                value = payload.get(name)
                if value is not None:
                    try:
                        ids[name] = int(value)
                    except (TypeError, ValueError):
                        raise HTTPException(status_code=400, detail=f"{name} must be an integer")
            if rating is None or not ids:
                raise HTTPException(status_code=400,
                                    detail="need rating up|down and a track_id or line_id")
            await asyncio.to_thread(spoken_store.rate, rating, **ids)
            return {"ok": True, "rating": rating, **ids}

        # Root endpoint - serve web interface
        @self.app.get("/")
        async def read_root():
            """Serve the main web interface"""
            index_file = PROJECT_ROOT / "src" / "web" / "static" / "index.html"
            if index_file.exists():
                return FileResponse(str(index_file))
            else:
                # Fallback to JSON response if HTML file doesn't exist
                return {
                    "message": "Radio Free Luna - AI DJ System",
                    "tagline": "Where every song tells a story, and context creates the perfect moment",
                    "docs": "/docs",
                    "api": "/api",
                    "voice_enabled": bool(self.tts_client),
                    "context_aware": bool(self.context_manager),
                    "note": "Web interface not available - HTML files missing"
                }
        
        # API info endpoint for programmatic access
        @self.app.get("/api")
        async def api_info():
            return {
                "message": "Radio Free Luna - AI DJ System API",
                "tagline": "Where every song tells a story, and context creates the perfect moment",
                "docs": "/docs",
                "voice_enabled": bool(self.tts_client),
                "context_aware": bool(self.context_manager),
                "endpoints": {
                    "health": "/health",
                    "status": "/status",
                    "context": "/api/context",
                    "track_notes": "/api/track-notes?artist=&title=",
                    "sessions": "/api/sessions",
                    "commentary": "/api/commentary",
                    "test_voice": "/api/test-voice",
                    "requests": "/api/requests",
                    "stream": "/stream.mp3",
                    "streaming_start": "/api/streaming/start",
                    "streaming_stop": "/api/streaming/stop",
                    "streaming_skip": "/api/streaming/skip",
                    "streaming_status": "/api/streaming/status"
                }
            }

        # ---- streaming endpoints ----

        @self.app.get("/stream.mp3")
        async def stream_mp3(request: Request):
            """Live MP3 broadcast. Returns 503 when no session is active.

            Supports SHOUTcast-style ICY metadata: clients sending
            `Icy-MetaData: 1` (VLC, foobar2000, most hardware players) get
            now-playing titles interleaved into the stream.
            """
            if not self.broadcaster or not self.broadcaster.is_active:
                raise HTTPException(status_code=503, detail="No active session — POST /api/streaming/start first")

            listener = getattr(request.state, "listener", None) or {}
            queue = await self.broadcaster.register_listener(tier=listener.get("tier", "public"))
            wants_icy = request.headers.get("icy-metadata", "").strip() == "1"
            icy_metaint = 16384  # audio bytes between metadata blocks

            headers = {
                "Cache-Control": "no-cache, no-store",
                "Pragma": "no-cache",
                "icy-name": "Radio Free Luna",
                "icy-description": "AI DJ with contextual awareness",
            }
            if wants_icy:
                headers["icy-metaint"] = str(icy_metaint)

            def icy_metadata_block(last_title: list) -> bytes:
                """ICY block: length byte (×16) + StreamTitle, or 0x00 if unchanged."""
                status = self.broadcaster.current_status() if self.broadcaster else {}
                track = (status.get("current_track") or {}) if status.get("active") else {}
                title = " - ".join(
                    p for p in (track.get("artist"), track.get("title")) if p
                )
                if title == last_title[0]:
                    return b"\x00"
                last_title[0] = title
                safe = title.replace("'", "’")
                meta = f"StreamTitle='{safe}';".encode("utf-8", errors="replace")
                if len(meta) % 16:
                    meta += b"\x00" * (16 - len(meta) % 16)
                return bytes([min(255, len(meta) // 16)]) + meta[:255 * 16]

            async def generator():
                try:
                    if not wants_icy:
                        while True:
                            chunk = await queue.get()
                            if chunk is None:
                                break
                            yield chunk
                    else:
                        pending = bytearray()
                        last_title = [None]
                        while True:
                            chunk = await queue.get()
                            if chunk is None:
                                break
                            pending.extend(chunk)
                            while len(pending) >= icy_metaint:
                                yield bytes(pending[:icy_metaint])
                                del pending[:icy_metaint]
                                yield icy_metadata_block(last_title)
                finally:
                    if self.broadcaster:
                        await self.broadcaster.unregister_listener(queue)

            return StreamingResponse(
                generator(),
                media_type="audio/mpeg",
                headers=headers,
            )

        @self.app.post("/api/streaming/start")
        async def streaming_start(
            theme: str = Body(..., description="Music theme"),
            duration_minutes: int = Body(60, description="Session length in minutes (5-480)")
        ):
            """Create a themed session and start broadcasting it on /stream.mp3."""
            try:
                request = SessionRequest(theme=theme, duration_minutes=duration_minutes)

                if not self.broadcaster:
                    return _fail(503, {"error": "Broadcaster not initialized", "status_code": 503})

                context = self.context_manager.get_current_context()
                if not context:
                    return _fail(503, {"error": "Context not available"})

                info = await self.broadcaster.start_session(
                    theme=request.theme,
                    duration_minutes=request.duration_minutes,
                    context=context,
                )
                info["stream_url"] = "/stream.mp3"
                return info

            except ValidationError as e:
                logger.warning(f"Streaming start validation error: {e}")
                return _fail(422, {"error": "Validation Failed", "detail": str(e), "status_code": 422})
            except Exception as e:
                logger.error(f"Failed to start broadcast: {e}", exc_info=True)
                return _fail(500, {"error": str(e)})

        @self.app.post("/api/streaming/stop")
        async def streaming_stop():
            """Stop the active broadcast (if any)."""
            if not self.broadcaster:
                return _fail(503, {"error": "Broadcaster not initialized"})
            return await self.broadcaster.stop_session()

        @self.app.post("/api/streaming/skip")
        async def streaming_skip():
            """Skip immediately to the next track in the active session."""
            if not self.broadcaster:
                return _fail(503, {"error": "Broadcaster not initialized"})
            ok = await self.broadcaster.skip_track()
            return {"skipped": ok}

        @self.app.get("/api/streaming/status")
        async def streaming_status():
            """Detailed broadcaster state."""
            if not self.broadcaster:
                return _fail(503, {"active": False, "error": "Broadcaster not initialized"})
            return self.broadcaster.current_status()

        @self.app.get("/api/dj/spend")
        async def dj_spend():
            """Anthropic DJ spend: rolling hour/day vs caps, by model and purpose (#4154)."""
            return await asyncio.to_thread(dj_spend_ledger.summary)
    
    def setup_static_files(self):
        """Setup static file serving"""
        static_dir = PROJECT_ROOT / "src" / "web" / "static"
        if static_dir.exists():
            self.app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    
    async def startup(self):
        """Initialize all system components"""
        logger.info("Starting Radio Free Luna - AI DJ System...")

        # Initialize database
        logger.info("Initializing database...")
        await init_database(settings.database_url)

        # Initialize AI systems
        logger.info("Initializing AI analysis systems...")
        self.music_analyzer = MusicAnalysisEngine(settings.openai_api_key, base_url=settings.openai_base_url)
        self.session_manager = SessionManager(
            settings.database_url, settings.openai_api_key, base_url=settings.openai_base_url
        )
        self.commentary_generator = DJCommentaryGenerator(settings.openai_api_key, base_url=settings.openai_base_url)
        
        # Initialize context monitoring
        logger.info("Starting contextual awareness monitoring...")
        await self.context_manager.update_context()  # Initial context update

        # Create monitoring task with proper exception handling
        context_task = asyncio.create_task(self.context_manager.start_monitoring())
        self.background_tasks.append(context_task)

        def _handle_context_task_exception(task: asyncio.Task):
            """Handle exceptions from background context monitoring task"""
            try:
                task.result()
            except asyncio.CancelledError:
                logger.info("Context monitoring task cancelled")
            except Exception as e:
                logger.error(f"Context monitoring task failed: {e}", exc_info=True)

        context_task.add_done_callback(_handle_context_task_exception)
        
        # Initialize TTS voice system
        logger.info("Initializing voice synthesis system...")
        try:
            self.tts_client = TTSWebUIClient(self.tts_config)
            await self.tts_client.initialize()

            # Test TTS connection
            if await self.tts_client.test_connection():
                logger.info("TTS voice system ready")
                self.voice_adapter = ContextualVoiceAdapter(self.tts_client)
            else:
                logger.warning("TTS-WebUI not available, continuing without voice synthesis")
                await self.tts_client.shutdown()
                self.tts_client = None
        except Exception as e:
            logger.error(f"Failed to initialize TTS system: {e}")
            logger.info("Continuing without voice synthesis...")
            self.tts_client = None

        # Start file monitoring
        if settings.music_directories:
            logger.info(f"Starting file monitoring for: {settings.music_directories}")
            self.file_monitor = FileMonitor(
                settings.music_directories,
                settings.database_url
            )
            
            # Initial scan in the background (disk + DB heavy, minutes on the full
            # library): the station serves /health and plays from the existing DB
            # meanwhile, so the supervisor sees it come up (#6914)
            logger.info("Starting initial library scan in the background...")
            self.background_tasks.append(
                asyncio.create_task(asyncio.to_thread(self.file_monitor.initial_scan)))

            # Start monitoring
            self.file_monitor.start()
        else:
            logger.warning("No music directories configured")

        # Initialize broadcaster
        logger.info("Initializing audio broadcaster...")
        try:
            self.broadcaster = Broadcaster(
                session_manager=self.session_manager,
                bitrate_kbps=settings.stream_bitrate_kbps,
                tts_client=self.tts_client,
                archive_dir=settings.archive_directory if settings.archive_broadcasts else None,
            )
            await self.broadcaster.start()
            logger.info("Audio broadcaster ready" + (" (with voice commentary)" if self.tts_client else ""))
        except Exception as e:
            logger.error(f"Failed to initialize broadcaster: {e}", exc_info=True)
            logger.info("Continuing without broadcasting capabilities...")
            self.broadcaster = None

        # Background AI analysis: works through unanalyzed tracks and persists
        # results to track_analysis so themed sequencing has real data.
        if settings.auto_analyze_tracks:
            analysis_task = asyncio.create_task(self._analysis_worker())
            self.background_tasks.append(analysis_task)
            logger.info("Background track analysis worker started")

        logger.info("Radio Free Luna startup complete")
        logger.info("The AI DJ is now aware of context and ready to create perfect musical moments")

        if self.broadcaster:
            logger.info("Broadcaster idle. Start a session via POST /api/streaming/start, listen at /stream.mp3")
        else:
            logger.info("Broadcaster unavailable - audio streaming disabled")
    
    async def _analysis_worker(self):
        """Analyze unanalyzed tracks in the background, persisting to the DB.

        Idles when the library is fully analyzed; paces API calls gently.
        """
        from src.analysis.ai_analyzer import QuotaExhausted, next_quota_backoff  # #3886
        quota_backoff = 0  # #3886
        while True:
            try:
                track_ids = await asyncio.to_thread(
                    self.music_analyzer.get_unanalyzed_track_ids, 10
                )
                if not track_ids:
                    await asyncio.sleep(300)  # fully analyzed — check back later
                    continue

                for track_id in track_ids:
                    await self.music_analyzer.analyze_and_store_track(track_id)
                    quota_backoff = 0  # #3886
                    await asyncio.sleep(1)  # pace API usage

            except asyncio.CancelledError:
                raise
            except QuotaExhausted as e:  # #3886 one line per pause, not three per track
                quota_backoff = next_quota_backoff(quota_backoff)
                logger.warning(f"OpenAI credits exhausted; track analysis paused "
                               f"{quota_backoff // 60} min ({e})")
                await asyncio.sleep(quota_backoff)
            except Exception as e:
                logger.error(f"Analysis worker error (retrying in 60s): {e}")
                await asyncio.sleep(60)

    async def shutdown(self):
        """Cleanup system components"""
        logger.info("Shutting down Radio Free Luna...")

        # Cancel all background tasks gracefully
        if self.background_tasks:
            logger.info(f"Cancelling {len(self.background_tasks)} background tasks...")
            for task in self.background_tasks:
                if not task.done():
                    task.cancel()

            # Wait for cancellation with timeout
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self.background_tasks, return_exceptions=True),
                    timeout=5.0
                )
                logger.info("All background tasks cancelled")
            except asyncio.TimeoutError:
                logger.warning("Some background tasks did not complete within timeout")

        if self.file_monitor:
            logger.info("Stopping file monitor...")
            self.file_monitor.stop()

        if self.context_manager:
            logger.info("Stopping context monitoring...")
            await self.context_manager.stop_monitoring()

        if self.weather_analyzer:
            await self.weather_analyzer.close()

        if self.location_analyzer:
            await self.location_analyzer.close()

        if self.tts_client:
            logger.info("Stopping TTS client...")
            await self.tts_client.shutdown()

        if self.broadcaster:
            logger.info("Stopping broadcaster...")
            await self.broadcaster.stop()

        logger.info("Radio Free Luna shutdown complete")

# Global application instance with thread-safe access
_app_lock = threading.Lock()
app_instance = None


def create_app():
    """Factory function to create the FastAPI application (thread-safe)"""
    global app_instance
    with _app_lock:
        if app_instance is None:
            app_instance = RadioFreeLuna()
        return app_instance.app


def handle_shutdown(signum, frame):
    """Handle shutdown signals gracefully (thread-safe)"""
    logger.info(f"Received signal {signum}, initiating graceful shutdown...")
    global app_instance

    with _app_lock:
        if app_instance:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(app_instance.shutdown())
            except RuntimeError:
                # No event loop running - this is in signal handler context
                logger.warning("Could not schedule async shutdown (no event loop)")
        else:
            logger.warning("App instance not initialized")

    # Don't exit immediately - let the app finish gracefully
    # The uvicorn server will handle the actual shutdown

async def main():
    """Main application entry point"""
    global app_instance
    
    # Setup signal handlers (must be before creating app_instance so shutdown handler can access it)
    signal.signal(signal.SIGINT, handle_shutdown)
    if sys.platform != 'win32':
        signal.signal(signal.SIGTERM, handle_shutdown)

    # Create application (thread-safe)
    with _app_lock:
        app_instance = RadioFreeLuna()
        app_ref = app_instance

    # Startup
    await app_ref.startup()
    
    # Run server
    config = uvicorn.Config(
        app_ref.app,
        host=settings.host,
        port=settings.port,
        reload=False,
        log_level="info"
    )

    server = uvicorn.Server(config)

    try:
        await server.serve()
    except KeyboardInterrupt:
        logger.info("Received keyboard interrupt")
    finally:
        await app_ref.shutdown()

if __name__ == "__main__":
    # #3840: one station per machine. A second copy (wake tool, a bat, a twin
    # supervisor launch) exits 3 here, before it touches the port or the stream.
    from src.single_instance import ensure_single_instance  # #3840
    ensure_single_instance(logger)  # #3840
    asyncio.run(main())