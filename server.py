"""
FastAPI + WebSocket bridge for SlumlordWatch
Proxies audio/video frames between the PWA and Gemini Live via ADK.
Used in hours 6-7 after the PWA frontend is built.

Architecture:
    Browser (PWA) <--WS--> FastAPI (this file) <--WS--> Gemini Live API
                                                    (via ADK session)

Usage:
    uvicorn backend.server:app --reload --port 8080
"""

import asyncio
import base64
import json
import logging
import os
from typing import Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

app = FastAPI(title="SlumlordWatch API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten for production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok", "service": "slumlordwatch"}


# ---------------------------------------------------------------------------
# WebSocket session manager
# ---------------------------------------------------------------------------

class SessionManager:
    """
    Manages a single inspector session:
    - Holds the ADK/Gemini Live WebSocket
    - Forwards audio chunks and video frames from the PWA
    - Forwards audio + transcript responses back to the PWA
    """

    def __init__(self, client_ws: WebSocket):
        self.client_ws = client_ws
        self.gemini_session = None
        self.active = False

    async def start(self):
        """Initialize the ADK agent session with Gemini Live."""
        try:
            # Import here to avoid loading ADK at module level
            # (ADK init validates API key)
            from google.adk.runners import Runner
            from google.adk.sessions import InMemorySessionService
            from google.genai import types as genai_types
            from backend.agent import root_agent

            session_service = InMemorySessionService()
            self.runner = Runner(
                agent=root_agent,
                app_name="slumlordwatch",
                session_service=session_service,
            )

            # Create a session for this inspector
            self.session = await session_service.create_session(
                app_name="slumlordwatch",
                user_id="inspector",
                session_id="field-session",
            )
            self.active = True
            logger.info("ADK session started")

        except Exception as e:
            logger.error(f"Failed to start ADK session: {e}")
            await self.client_ws.send_json({
                "type": "error",
                "message": f"Failed to initialize agent: {e}"
            })
            raise

    async def send_audio(self, audio_bytes: bytes):
        """Forward raw PCM audio from the PWA to Gemini Live."""
        if not self.active or not self.runner:
            return
        try:
            from google.genai import types as genai_types
            content = genai_types.Content(
                parts=[genai_types.Part(
                    inline_data=genai_types.Blob(
                        mime_type="audio/pcm;rate=16000",
                        data=audio_bytes,
                    )
                )],
                role="user",
            )
            async for event in self.runner.run_async(
                user_id="inspector",
                session_id="field-session",
                new_message=content,
            ):
                await self._handle_event(event)
        except Exception as e:
            logger.error(f"Audio send error: {e}")

    async def send_frame(self, frame_bytes: bytes):
        """Forward a camera frame (JPEG) to Gemini Live."""
        if not self.active or not self.runner:
            return
        try:
            from google.genai import types as genai_types
            content = genai_types.Content(
                parts=[genai_types.Part(
                    inline_data=genai_types.Blob(
                        mime_type="image/jpeg",
                        data=frame_bytes,
                    )
                )],
                role="user",
            )
            async for event in self.runner.run_async(
                user_id="inspector",
                session_id="field-session",
                new_message=content,
            ):
                await self._handle_event(event)
        except Exception as e:
            logger.error(f"Frame send error: {e}")

    async def _handle_event(self, event):
        """Process ADK events and forward relevant data to the PWA."""
        try:
            if hasattr(event, "content") and event.content:
                for part in event.content.parts:
                    # Audio response → forward to PWA
                    if hasattr(part, "inline_data") and part.inline_data:
                        if "audio" in part.inline_data.mime_type:
                            await self.client_ws.send_bytes(part.inline_data.data)

                    # Text/transcript → forward for overlay
                    if hasattr(part, "text") and part.text:
                        await self.client_ws.send_json({
                            "type": "transcript",
                            "text": part.text,
                            "role": event.content.role,
                        })

            # Tool call results → extract structured data for UI overlay
            if hasattr(event, "actions") and event.actions:
                for action in event.actions:
                    if hasattr(action, "tool_use") and action.tool_use:
                        tool_name = action.tool_use.name
                        if tool_name in ("_tool_get_building_violations", "_tool_get_building_owner"):
                            await self.client_ws.send_json({
                                "type": "tool_result",
                                "tool": tool_name,
                            })

        except WebSocketDisconnect:
            self.active = False
        except Exception as e:
            logger.error(f"Event handling error: {e}")

    async def close(self):
        self.active = False


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    session = SessionManager(websocket)

    try:
        await session.start()
        await websocket.send_json({"type": "ready"})

        while True:
            # Receive from PWA — can be bytes (audio/video) or JSON (control)
            try:
                data = await asyncio.wait_for(websocket.receive(), timeout=30.0)
            except asyncio.TimeoutError:
                # Send keepalive
                await websocket.send_json({"type": "ping"})
                continue

            if "bytes" in data and data["bytes"]:
                raw = data["bytes"]
                # First byte is a type tag: 0x01 = audio, 0x02 = video frame
                if len(raw) > 1:
                    msg_type = raw[0]
                    payload = raw[1:]
                    if msg_type == 0x01:
                        await session.send_audio(payload)
                    elif msg_type == 0x02:
                        await session.send_frame(payload)

            elif "text" in data and data["text"]:
                try:
                    msg = json.loads(data["text"])
                    if msg.get("type") == "pong":
                        pass  # keepalive response
                except json.JSONDecodeError:
                    pass

    except WebSocketDisconnect:
        logger.info("Client disconnected")
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        await session.close()
