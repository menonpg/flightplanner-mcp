"""Local web server: chat UI + websocket to the Claude flight-planning agent."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import gfa
from .agent import Conversation
from .report import REPORTS_DIR
from .tools import PLANS_DIR

HERE = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await gfa.shutdown()


app = FastAPI(lifespan=lifespan)
app.mount("/shots", StaticFiles(directory=gfa.SHOTS_DIR), name="shots")
app.mount("/plans", StaticFiles(directory=PLANS_DIR), name="plans")
REPORTS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/reports", StaticFiles(directory=REPORTS_DIR, html=True), name="reports")


@app.get("/")
async def index():
    return FileResponse(HERE / "static" / "index.html")


@app.get("/api/plans")
async def plans():
    return sorted((p.name for p in PLANS_DIR.glob("*.md")), reverse=True)


@app.websocket("/ws")
async def ws(socket: WebSocket):
    await socket.accept()
    convo = Conversation()
    busy = asyncio.Lock()

    async def emit(event: dict):
        await socket.send_json(event)

    try:
        while True:
            msg = await socket.receive_json()
            text = (msg.get("text") or "").strip()
            if not text:
                continue
            if busy.locked():
                await emit({"type": "error", "text": "Still working on the previous request…"})
                continue
            async with busy:
                try:
                    await convo.send(text, emit)
                except WebSocketDisconnect:
                    raise
                except Exception as e:  # keep the session alive on unexpected failures
                    await emit({"type": "error", "text": f"Internal error: {type(e).__name__}: {e}"})
                    await emit({"type": "done"})
    except WebSocketDisconnect:
        pass
