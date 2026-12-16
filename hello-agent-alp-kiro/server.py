"""
ALP Hello Agent — server.py
Agent Load Protocol v0.9.0

Endpoints
---------
GET  /              → dashboard (HTML)
GET  /health        → {"status": "ok"}
GET  /agent         → Agent Card JSON
GET  /persona       → agent persona (v0.4.0 required)
GET  /agents        → all agent cards (v0.4.0 optional)
GET  /tools         → tool list (Claude Code / Claude Desktop)
POST /tools/{name}  → execute a tool
POST /mcp           → MCP Streamable HTTP, public read-only tools
POST /mcp/full      → MCP Streamable HTTP, all tools; private token or OAuth
GET  /mcp           → legacy MCP HTTP+SSE stream (existing Kiro config)
DELETE /mcp         → 405 (stateless: no session to terminate)
GET  /logs          → recent log entries

Kiro MCP config (.kiro/settings/mcp.json)
-----------------------------------------
{
  "mcpServers": {
    "hello-agent": {
      "url": "http://localhost:8000/mcp"
    }
  }
}

Claude custom connector / Claude Code
------------------------------------
Public, read-only tools (no auth):
  https://hello-agent-alp-kiro.onrender.com/mcp
All 13 tools, for the owner only (private token header or OAuth sign-in):
  https://hello-agent-alp-kiro.onrender.com/mcp/full
Locally: http://localhost:8000/mcp and http://localhost:8000/mcp/full

/mcp/full returns 401 until the request carries MCP_PRIVATE_TOKEN
(Authorization: Bearer, X-API-Key, X-Auth-Token or X-MCP-Token header) or a
valid OAuth access token from MCP_OAUTH_ISSUER. A valid credential sent to
the public /mcp URL also unlocks all 13 tools there. See README "Connect as
a Claude custom connector" for setup. MCP_EXPOSE_WRITE_TOOLS=true exposes
every tool unauthenticated — never enable that on a public deployment.
"""

import asyncio
import hmac
import json
import os
import logging
import re
import subprocess
import tempfile
import time
import uuid
from urllib.parse import urlsplit
from datetime import datetime
from pathlib import Path

import google.generativeai as genai
import groq
import httpx
import numpy as np
import pdfplumber
import supabase
from docx import Document as DocxDocument
from PIL import Image
import io
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

try:
    import jwt as _pyjwt
except ImportError:  # OAuth validation fails closed; token/public still work
    _pyjwt = None

# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("alp-server")

AGENT_CARD_PATH = Path(os.getenv("AGENT_CARD_PATH", "agent.alp.json"))
PORT = int(os.getenv("PORT", "8000"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "")

if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    _gemini = genai.GenerativeModel(GEMINI_MODEL)
else:
    _gemini = None

# ---------------------------------------------------------------------------
# Knowledge base — semantic search
# ---------------------------------------------------------------------------

KNOWLEDGE_PATH = Path("knowledge/alp-docs.json")
EMBEDDING_MODEL = "models/gemini-embedding-001"

_knowledge_entries: list[dict] = []
_knowledge_vectors: np.ndarray | None = None


def _load_knowledge() -> None:
    global _knowledge_entries, _knowledge_vectors
    if not KNOWLEDGE_PATH.exists():
        _log(
            "warning",
            f"Knowledge file not found at {KNOWLEDGE_PATH} — search_knowledge disabled",
        )
        return
    if not GEMINI_API_KEY:
        _log("warning", "GEMINI_API_KEY not set — search_knowledge disabled")
        return
    with open(KNOWLEDGE_PATH) as f:
        _knowledge_entries = json.load(f)
    _log(
        "info",
        f"Generating embeddings for {len(_knowledge_entries)} knowledge entries...",
    )
    vectors = []
    for entry in _knowledge_entries:
        text = f"{entry['question']} {entry['answer']}"
        result = genai.embed_content(
            model=EMBEDDING_MODEL, content=text, task_type="retrieval_document"
        )
        vectors.append(result["embedding"])
    _knowledge_vectors = np.array(vectors, dtype=np.float32)
    _log("info", f"Knowledge base ready — {len(_knowledge_entries)} entries embedded")


def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    a_norm = a / (np.linalg.norm(a) + 1e-10)
    b_norm = b / (np.linalg.norm(b, axis=1, keepdims=True) + 1e-10)
    return b_norm @ a_norm


def _search_knowledge(query: str, top_k: int = 3) -> list[dict]:
    if _knowledge_vectors is None or len(_knowledge_entries) == 0:
        raise RuntimeError("Knowledge base not loaded")
    result = genai.embed_content(
        model=EMBEDDING_MODEL, content=query, task_type="retrieval_query"
    )
    query_vector = np.array(result["embedding"], dtype=np.float32)
    scores = _cosine_similarity(query_vector, _knowledge_vectors)
    top_indices = np.argsort(scores)[::-1][:top_k]
    return [
        {
            "id": _knowledge_entries[i]["id"],
            "category": _knowledge_entries[i]["category"],
            "question": _knowledge_entries[i]["question"],
            "answer": _knowledge_entries[i]["answer"],
            "score": float(scores[i]),
        }
        for i in top_indices
    ]


app = FastAPI(title="ALP Hello Agent", version="0.9.0")

# CORS: browser-based MCP clients (e.g. MCP Inspector) and Claude's connector
# infrastructure call /mcp cross-origin. The public endpoint is authless and
# read-only by default. /mcp/full uses header credentials (no cookies), so
# credentialed CORS is not needed; WWW-Authenticate must be readable by
# browser-based clients starting the OAuth flow.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version", "WWW-Authenticate"],
)

_log_buffer: list[dict] = []
_sse_clients: dict[str, asyncio.Queue] = {}


def _log(level: str, message: str) -> None:
    entry = {"ts": datetime.utcnow().isoformat() + "Z", "level": level, "msg": message}
    _log_buffer.append(entry)
    if len(_log_buffer) > 50:
        _log_buffer.pop(0)
    getattr(logger, level.lower(), logger.info)(message)


# ---------------------------------------------------------------------------
# Load Agent Card
# ---------------------------------------------------------------------------


def load_card() -> dict:
    if not AGENT_CARD_PATH.exists():
        raise RuntimeError(f"Agent Card not found at {AGENT_CARD_PATH}")
    with open(AGENT_CARD_PATH) as f:
        return json.load(f)


CARD = load_card()
_log("info", f"Loaded Agent Card: {CARD['name']} (ALP {CARD['alp_version']})")
_load_knowledge()


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------


def _tool_greet(input_data: dict) -> dict:
    name = input_data.get("name", "stranger")
    return {"message": f"Hello, {name}! I'm {CARD['name']}, an ALP-powered agent."}


def _tool_echo(input_data: dict) -> dict:
    return {"echo": input_data.get("text", "")}


def _tool_get_agent_card(_input_data: dict) -> dict:
    return CARD


def _tool_chat(input_data: dict) -> dict:
    if not _gemini:
        raise RuntimeError("GEMINI_API_KEY not configured")
    message = input_data.get("message", "").strip()
    if not message:
        raise RuntimeError("message is required")
    response = _gemini.generate_content(message)
    return {"reply": response.text}


def _tool_search_knowledge(input_data: dict) -> dict:
    query = input_data.get("query", "").strip()
    top_k = int(input_data.get("top_k", 3))
    if not query:
        raise RuntimeError("query is required")
    results = _search_knowledge(query, top_k=top_k)
    return {"results": results, "count": len(results)}


def _tool_web_search(input_data: dict) -> dict:
    if not SERPER_API_KEY:
        raise RuntimeError("SERPER_API_KEY not configured")
    query = input_data.get("query", "").strip()
    count = int(input_data.get("count", 5))
    if not query:
        raise RuntimeError("query is required")
    import httpx

    response = httpx.post(
        "https://google.serper.dev/search",
        headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
        json={"q": query, "num": count},
        timeout=10.0,
    )
    response.raise_for_status()
    data = response.json()
    results = [
        {"title": r.get("title"), "url": r.get("link"), "description": r.get("snippet")}
        for r in data.get("organic", [])[:count]
    ]
    return {"results": results, "count": len(results), "query": query}


# ---------------------------------------------------------------------------
# Session Memory — in-process store, cleared on server restart
# ---------------------------------------------------------------------------
_session_store: dict[str, dict] = {}


def _tool_remember(input_data: dict) -> dict:
    session_id = input_data.get("session_id", "default")
    key = input_data.get("key", "").strip()
    value = input_data.get("value", "")
    if not key:
        raise RuntimeError("key is required")
    if session_id not in _session_store:
        _session_store[session_id] = {}
    _session_store[session_id][key] = {
        "value": value,
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }
    _log("info", f"remember: [{session_id}] {key} = {value}")
    return {"stored": True, "session_id": session_id, "key": key}


def _tool_recall(input_data: dict) -> dict:
    session_id = input_data.get("session_id", "default")
    key = input_data.get("key", "").strip()
    session = _session_store.get(session_id, {})
    if key:
        entry = session.get(key)
        return {
            "key": key,
            "value": entry["value"] if entry else None,
            "found": entry is not None,
        }
    return {"memories": session, "count": len(session), "session_id": session_id}


def _tool_forget(input_data: dict) -> dict:
    session_id = input_data.get("session_id", "default")
    key = input_data.get("key", "").strip()
    if session_id not in _session_store:
        return {"cleared": False, "reason": "session not found"}
    if key:
        removed = _session_store[session_id].pop(key, None)
        return {"cleared": removed is not None, "key": key}
    _session_store.pop(session_id, None)
    return {"cleared": True, "session_id": session_id}


# ---------------------------------------------------------------------------
# search_knowledge_db — Supabase pgvector semantic search
# ---------------------------------------------------------------------------


async def _embed_text(text: str, task_type: str = "RETRIEVAL_DOCUMENT") -> list:
    """Embed a single text string using Gemini gemini-embedding-001 (3072 dims)."""
    result = genai.embed_content(
        model=EMBEDDING_MODEL, content=text, task_type=task_type
    )
    return result["embedding"]


async def _search_knowledge_db(
    query: str, top_k: int = 3, filter_source: str | None = None
) -> list[dict]:
    """Run cosine similarity search against Supabase knowledge_chunks via match_knowledge RPC."""
    embedding = await _embed_text(query, task_type="RETRIEVAL_QUERY")
    url = f"{os.getenv('SUPABASE_URL')}/rest/v1/rpc/match_knowledge"
    headers = {
        "apikey": os.getenv("SUPABASE_KEY"),
        "Authorization": f"Bearer {os.getenv('SUPABASE_KEY')}",
        "Content-Type": "application/json",
    }
    payload = {"query_embedding": embedding, "match_count": top_k}
    if filter_source:
        payload["filter_source"] = filter_source
    async with httpx.AsyncClient() as client:
        resp = await client.post(url, headers=headers, json=payload, timeout=15.0)
        resp.raise_for_status()
    rows = resp.json()
    return [
        {
            "id": row["chunk_id"],
            "category": row.get("metadata", {}).get("category", row["source_type"]),
            "question": row.get("metadata", {}).get("question", row["source_name"]),
            "answer": row.get("metadata", {}).get("answer", row["text"]),
            "score": row["score"],
            "source": {
                "type": row["source_type"],
                "id": row["source_id"],
                "name": row["source_name"],
            },
        }
        for row in rows
    ]


async def tool_search_knowledge_db(input_data: dict) -> dict:
    query = input_data.get("query", "").strip()
    top_k = int(input_data.get("top_k", 3))
    filter_source = input_data.get("filter_source") or None
    if not query:
        raise RuntimeError("query is required")
    if not os.getenv("SUPABASE_URL") or not os.getenv("SUPABASE_KEY"):
        raise RuntimeError("SUPABASE_URL and SUPABASE_KEY are required")
    results = await _search_knowledge_db(
        query, top_k=top_k, filter_source=filter_source
    )
    return {"results": results, "count": len(results)}


# ---------------------------------------------------------------------------
# ingest_media — transcribe audio/video and store chunks in Supabase
# ---------------------------------------------------------------------------


def _split_into_chunks(
    text: str, chunk_words: int = 400, overlap_words: int = 50
) -> list[str]:
    """Split text into overlapping word-window chunks."""
    words = text.split()
    chunks = []
    step = chunk_words - overlap_words
    for i in range(0, len(words), step):
        chunk = " ".join(words[i : i + chunk_words])
        if chunk:
            chunks.append(chunk)
        if i + chunk_words >= len(words):
            break
    return chunks


def _extract_audio(video_path: str, out_path: str) -> None:
    """Extract audio track from video using ffmpeg. Output: mono MP3 at 16kHz."""
    subprocess.run(
        [
            "ffmpeg",
            "-i",
            video_path,
            "-vn",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-ab",
            "64k",
            out_path,
            "-y",
        ],
        check=True,
        capture_output=True,
    )


def _split_audio_into_segments(
    audio_path: str, segment_ms: int = 600_000, overlap_ms: int = 30_000
) -> list[str]:
    """Split audio file into overlapping segments using pydub. Returns list of /tmp file paths."""
    from pydub import AudioSegment

    audio = AudioSegment.from_file(audio_path)
    duration = len(audio)
    paths = []
    step = segment_ms - overlap_ms
    i = 0
    idx = 0
    while i < duration:
        segment = audio[i : i + segment_ms]
        seg_path = f"/tmp/{uuid.uuid4().hex}_seg_{idx}.mp3"
        segment.export(seg_path, format="mp3")
        paths.append(seg_path)
        i += step
        idx += 1
    return paths


async def _transcribe_audio_file(audio_path: str) -> str:
    """Transcribe a single audio file via Groq Whisper API. File must be under 25MB."""
    from groq import Groq

    client = Groq(api_key=os.getenv("GROQ_API_KEY"))
    with open(audio_path, "rb") as f:
        result = client.audio.transcriptions.create(
            model="whisper-large-v3", file=f, response_format="text"
        )
    return result if isinstance(result, str) else result.text


async def _transcribe_media(file_path: str) -> str:
    """
    Transcribe audio or video file.
    - Video: extract audio with ffmpeg first
    - Audio > 24MB: split with pydub, transcribe segments, join
    - Audio <= 24MB: transcribe directly
    All /tmp files cleaned up in finally block.
    """
    VIDEO_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
    AUDIO_EXT = {".mp3", ".wav", ".m4a", ".ogg", ".flac"}
    MAX_BYTES = 24 * 1024 * 1024

    ext = os.path.splitext(file_path)[1].lower()
    tmp_files: list[str] = []

    try:
        if ext in VIDEO_EXT:
            audio_path = f"/tmp/{uuid.uuid4().hex}_audio.mp3"
            tmp_files.append(audio_path)
            _extract_audio(file_path, audio_path)
        elif ext in AUDIO_EXT:
            audio_path = file_path
        else:
            raise ValueError(f"Unsupported file type: {ext}")

        file_size = os.path.getsize(audio_path)
        if file_size <= MAX_BYTES:
            return await _transcribe_audio_file(audio_path)

        segments = _split_audio_into_segments(audio_path)
        tmp_files.extend(segments)
        transcripts = []
        for seg_path in segments:
            text = await _transcribe_audio_file(seg_path)
            transcripts.append(text)
        return " ".join(transcripts)

    finally:
        for f in tmp_files:
            if f != file_path and os.path.exists(f):
                os.remove(f)


async def _upsert_chunks(rows: list[dict]) -> None:
    """Upsert a batch of chunk rows into Supabase knowledge_chunks."""
    url = f"{os.getenv('SUPABASE_URL')}/rest/v1/knowledge_chunks"
    headers = {
        "apikey": os.getenv("SUPABASE_KEY"),
        "Authorization": f"Bearer {os.getenv('SUPABASE_KEY')}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates",
    }
    async with httpx.AsyncClient() as client:
        resp = await client.post(url, headers=headers, json=rows, timeout=30.0)
        if not resp.is_success:
            _log("error", f"Supabase upsert error {resp.status_code}: {resp.text}")
        resp.raise_for_status()


async def _download_url_to_tempfile(url: str, source_name: str) -> tuple[str, str, str]:
    """
    Download a URL to a temp file. Handles Google Drive share links.
    Returns (tmp_path, ext, label).
    Raises on any download failure with a descriptive message.
    """
    gdrive_file_id = None
    if "drive.google.com" in url and "/file/d/" in url:
        gdrive_file_id = url.split("/file/d/")[1].split("/")[0]

    url_path = url.split("?")[0]
    original_filename = url_path.split("/")[-1] or "download"
    ext = os.path.splitext(original_filename)[1].lower() or ".mp4"
    label = source_name or os.path.splitext(original_filename)[0]

    async with httpx.AsyncClient(follow_redirects=True, timeout=120) as client:
        if gdrive_file_id:
            dl_url = f"https://drive.usercontent.google.com/download?id={gdrive_file_id}&export=download&authuser=0&confirm=t"
            _log("info", f"Downloading Google Drive file id={gdrive_file_id}")
            response = await client.get(dl_url, headers={"User-Agent": "Mozilla/5.0"})
            ct = response.headers.get("content-type", "")
            if "text/html" in ct:
                raise RuntimeError("Google Drive file is not publicly shared. Set sharing to 'Anyone with the link can view' and try again.")
            response.raise_for_status()
            file_bytes = response.content
            cd = response.headers.get("content-disposition", "")
            m = re.search(r"filename\*?=['\"]*(UTF-8'')?([^;\"]+)", cd, re.IGNORECASE)
            if m:
                cd_name = m.group(2).strip().strip('"')
                cd_ext = os.path.splitext(cd_name)[1].lower()
                if cd_ext:
                    ext = cd_ext
                if not source_name:
                    label = os.path.splitext(cd_name)[0]
        else:
            _log("info", f"Downloading URL: {url}")
            response = await client.get(url)
            response.raise_for_status()
            ct = response.headers.get("content-type", "")
            if "text/html" in ct:
                # e.g. tmpfiles.org viewer page instead of /dl/ direct link
                raise RuntimeError(
                    f"URL returned an HTML page instead of a media file. "
                    f"Use a direct download link (e.g. tmpfiles.org/dl/... instead of tmpfiles.org/...)"
                )
            file_bytes = response.content

    _log("info", f"Downloaded {len(file_bytes)} bytes, ext={ext}")
    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
        tmp.write(file_bytes)
        tmp_path = tmp.name
    return tmp_path, ext, label


# ---------------------------------------------------------------------------
# Ingestion exception hierarchy
# ---------------------------------------------------------------------------

class DownloadError(Exception):
    """Raised when a remote file cannot be downloaded."""

class ExtractionError(Exception):
    """Raised when the per-type extractor fails to produce text."""

class EmbeddingError(Exception):
    """Raised when Gemini fails to embed a chunk."""

class StorageError(Exception):
    """Raised when the Supabase upsert fails."""


async def tool_ingest_media(input_data: dict) -> dict:
    """
    Ingest an audio or video file into the knowledge base.
    Accepts a local file path OR a public HTTPS URL (including Google Drive share links).
    Input:  { file_path, source_name (optional) }
    Output: { status, chunks_ingested, source_id }
    """
    file_path = input_data.get("file_path", "").strip()
    source_name = input_data.get("source_name", "").strip()

    if not file_path:
        return {"status": "error", "error": "Missing file_path argument"}

    # Handle remote URLs
    if file_path.startswith("http://") or file_path.startswith("https://"):
        tmp_path = None
        try:
            tmp_path, _, label = await _download_url_to_tempfile(file_path, source_name)
            return await run_ingestion_pipeline(tmp_path, label)
        except DownloadError as e:
            _log("error", f"ingest_media download error: {e}")
            return {"status": "error", "stage": "download", "error": str(e)}
        except ExtractionError as e:
            _log("error", f"ingest_media extraction error: {e}")
            return {"status": "error", "stage": "extraction", "error": str(e)}
        except EmbeddingError as e:
            _log("error", f"ingest_media embedding error: {e}")
            return {"status": "error", "stage": "embedding", "error": str(e)}
        except StorageError as e:
            _log("error", f"ingest_media storage error: {e}")
            return {"status": "error", "stage": "storage", "error": str(e)}
        except Exception as e:
            _log("error", f"ingest_media unexpected error: {type(e).__name__}: {e}")
            return {"status": "error", "stage": "unknown", "error": f"{type(e).__name__}: {e}"}
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.remove(tmp_path)

    # Handle local file path
    if not os.path.exists(file_path):
        _log("error", f"ingest_media: local file not found: {file_path}")
        return {"status": "error", "error": f"File not found: {file_path}"}

    try:
        label = source_name or os.path.basename(file_path)
        return await run_ingestion_pipeline(file_path, label)
    except ExtractionError as e:
        _log("error", f"ingest_media extraction error: {e}")
        return {"status": "error", "stage": "extraction", "error": str(e)}
    except EmbeddingError as e:
        _log("error", f"ingest_media embedding error: {e}")
        return {"status": "error", "stage": "embedding", "error": str(e)}
    except StorageError as e:
        _log("error", f"ingest_media storage error: {e}")
        return {"status": "error", "stage": "storage", "error": str(e)}
    except Exception as e:
        _log("error", f"ingest_media unexpected error: {type(e).__name__}: {e}")
        return {"status": "error", "stage": "unknown", "error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------------------
# Topic Research — Supabase helpers
# ---------------------------------------------------------------------------

def _sb_headers() -> dict:
    key = os.getenv("SUPABASE_KEY", "")
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


async def _sb_get(path: str, params: dict | None = None) -> list:
    url = f"{os.getenv('SUPABASE_URL')}/rest/v1/{path}"
    async with httpx.AsyncClient() as client:
        resp = await client.get(url, headers=_sb_headers(), params=params, timeout=15.0)
        resp.raise_for_status()
    return resp.json()


async def _sb_insert(table: str, rows: list[dict]) -> None:
    url = f"{os.getenv('SUPABASE_URL')}/rest/v1/{table}"
    async with httpx.AsyncClient() as client:
        resp = await client.post(url, headers=_sb_headers(), json=rows, timeout=15.0)
        if not resp.is_success:
            _log("error", f"Supabase insert error {resp.status_code}: {resp.text}")
        resp.raise_for_status()


# ---------------------------------------------------------------------------
# Topic config — per-topic search terms and watchlist entities
# ---------------------------------------------------------------------------

TOPIC_CONFIG: dict[str, dict] = {
    "brazil-rbc": {
        "search_terms": [
            "Renda Básica de Cidadania",
            "Renda Básica Universal",
            "Lei 10.835/2004",
            "PL 107/2023 São Paulo",
            "PL 991/2025 São Paulo estado",
            "modelo Maricá renda básica",
            "moeda social municipal",
            "Mumbuca",
            "banco comunitário renda básica",
            "renda básica municipal projeto de lei",
        ],
        "watchlist": [
            "sp-pl-107-2023",
            "sp-state-pl-991-2025",
            "marica-rbc",
            "cadunico-digital",
        ],
        "known_entities": {
            # Compound aliases: list-of-strings means ALL terms must appear (AND logic).
            # Prevents bare number matches across different bill types / legislative bodies.
            "sp-pl-107-2023": [
                ["PL 107/2023", "São Paulo"],
                ["PL 107/2023", "Câmara Municipal"],
                ["PL 107/2023", "Renda Básica"],
                ["PL 107/2023", "Suplicy"],
                "PL0107-2023",  # saopaulo.sp.leg.br canonical filename format
                "idProposicao=2346787",  # camara.leg.br canonical id for this bill
            ],
            "sp-state-pl-991-2025": [
                ["PL 991/2025", "São Paulo"],
                ["991/2025", "estado"],
                ["991/2025", "Renda Básica"],
                "idProposicao=2487038",  # camara.leg.br canonical id
                "id=1000629940",         # al.sp.gov.br canonical id
            ],
            "marica-rbc": ["Maricá", "Marica", "Mumbuca", "marica-rbc"],
            "santo-antonio-pinhal-rbc": ["Santo Antônio do Pinhal", "Santo Antonio do Pinhal"],
            "apiai-pl-018-2013": ["Apiaí", "Apiai", "PL 018/2013"],
            "cadunico-digital": ["CadÚnico", "Cadastro Único", "71003.035760/2026-01"],
            "federal-pl-290-2026": ["PL 290/2026", "RUC-IPD"],
        },
    }
}


def _match_entity(text: str, topic: str) -> str | None:
    """Match text against known entity aliases. Returns entity id or None.
    Alias formats:
      str          — single term, case-insensitive substring match
      list[str]    — ALL terms must appear (AND logic, prevents bare-number cross-matches)
    """
    config = TOPIC_CONFIG.get(topic, {})
    tl = text.lower()
    for entity_id, aliases in config.get("known_entities", {}).items():
        for alias in aliases:
            if isinstance(alias, list):
                if all(a.lower() in tl for a in alias):
                    return entity_id
            else:
                if alias.lower() in tl:
                    return entity_id
    return None


def _classify_result(title: str, description: str, topic: str) -> str:
    """Classify a search result into topic-defined categories."""
    if topic != "brazil-rbc":
        return "unknown"
    text = f"{title} {description}".lower()
    if any(kw in text for kw in [
        "renda básica de cidadania", "lei 10.835", "rbc", "renda básica universal",
        "pl 107/2023", "pl 991/2025", "suplicy",
    ]):
        return "A"
    if any(kw in text for kw in [
        "mumbuca", "moeda social", "banco comunitário", "modelo maricá",
        "inspirado em maricá", "moeda social digital",
    ]):
        return "B"
    if any(kw in text for kw in [
        "bolsa família", "auxílio", "benefício assistencial", "cras", "creas",
    ]):
        return "C"
    return "B"


_STATUS_VOCABULARY = """
Valid status labels (use exactly one, lowercase with underscores):
  introduced                   - bill/proposal formally submitted
  committee_review             - under committee analysis
  committee_opinion_issued     - committee issued a formal opinion
  urgency_requested            - urgency regime requested
  first_discussion_scheduled   - placed on Ordem do Dia for first vote
  first_discussion_approved    - passed first plenary discussion/vote
  second_discussion_scheduled  - placed on Ordem do Dia for second vote
  second_discussion_approved   - passed second plenary discussion/vote
  sanctioned                   - signed into law by executive
  vetoed                       - vetoed by executive
  archived                     - archived/shelved without approval
  regulated                    - implementing regulation published
  operational                  - program actively paying beneficiaries
  recadastramento              - active re-registration/update campaign
  amended                      - amendment submitted or approved
  hearing_scheduled            - public hearing scheduled
  no_recent_movement           - no new official movement found
  discovered                   - FALLBACK: use only if none of the above can be determined
"""


_STATUS_VALID = {
    "introduced", "committee_review", "committee_opinion_issued",
    "urgency_requested", "first_discussion_scheduled",
    "first_discussion_approved", "second_discussion_scheduled",
    "second_discussion_approved", "sanctioned", "vetoed", "archived",
    "regulated", "operational", "recadastramento", "amended",
    "hearing_scheduled", "no_recent_movement", "discovered",
}

# Domains where fetching page content is safe and useful
_FETCHABLE_DOMAINS = [
    "leg.br", "gov.br", "al.sp.gov.br", "saopaulo.sp.leg.br",
    "marica.rj.gov.br", "senado.leg.br", "camara.leg.br",
]
# KNOWN LIMITATION: camara.leg.br/proposicoesWeb/fichadetramitacao pages are
# JavaScript-rendered. _fetch_page_text receives only the JS scaffolding HTML,
# not the rendered tramitação table, so Gemini cannot extract a real legislative
# stage and falls back to status "discovered" for those rows.
# Future fix: add a Playwright/Splash fetch path for JS-heavy domains.
async def _fetch_page_text(url: str, max_chars: int = 3000) -> str | None:
    """
    Fetch a page and return its visible text content (stripped of HTML tags).
    Uses the existing httpx.AsyncClient pattern from the codebase.
    Returns None on any failure — callers must handle gracefully.
    """
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if not resp.is_success:
                return None
            ct = resp.headers.get("content-type", "")
            # Only process HTML and plain text; skip PDFs, binaries.
            # KNOWN LIMITATION: Bills whose full text lives only in a PDF (e.g.
            # saopaulo.sp.leg.br/iah/fulltext/projeto/PL0107-2023.pdf) will not
            # have their legislative stage extracted here. Gemini falls back to
            # the search snippet, which rarely contains a stage keyword, so the
            # stored status becomes "discovered". The diff logic will surface a
            # real CHANGED entry once a fetchable HTML page reflects movement.
            # Future fix: pipe PDF URLs through the existing pdfplumber extractor.
            if "pdf" in ct or "octet-stream" in ct:
                return None
            raw = resp.text
        # Strip HTML tags with a simple regex — no new dependency
        text = re.sub(r"<[^>]+>", " ", raw)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:max_chars]
    except Exception:
        return None


async def _extract_status_with_gemini(
    title: str, description: str, entity: str,
    url: str = "", source_type: str = "discovery"
) -> str:
    """
    Extract a precise legislative/program status label using Gemini.
    For official_primary URLs: fetches actual page content first.
    Falls back to snippet, then to 'discovered' only if content is genuinely uninformative.
    """
    if not _gemini:
        return "discovered"

    # For official sources, attempt to fetch real page content
    page_text = ""
    if source_type == "official_primary" and url and any(d in url for d in _FETCHABLE_DOMAINS):
        fetched = await _fetch_page_text(url)
        if fetched:
            page_text = fetched
            _log("info", f"Fetched {len(page_text)} chars from {url} for status extraction")
        else:
            _log("warning", f"Could not fetch page content from {url}, falling back to snippet")

    content = page_text if page_text else f"Title: {title}\nSnippet: {description}"

    prompt = f"""You are a Brazilian legislative research assistant.

Analyze the following content about the entity '{entity}' and extract its most precise
current status label from the vocabulary below.

Content:
{content[:2500]}

{_STATUS_VOCABULARY}

Respond with ONLY the single status label, nothing else. No explanation, no punctuation.
If the content genuinely contains no status information, respond with: discovered"""
    try:
        response = _gemini.generate_content(prompt)
        raw = response.text.strip().lower().replace(" ", "_").replace("-", "_")
        result = raw if raw in _STATUS_VALID else "discovered"
        _log("info", f"Status extracted for '{entity}': {result} (source_type={source_type}, page_fetched={bool(page_text)})")
        return result
    except Exception as e:
        _log("warning", f"Gemini status extraction failed for '{entity}': {e}")
        return "discovered"


# ---------------------------------------------------------------------------
# research_topic
# ---------------------------------------------------------------------------

async def tool_research_topic(input_data: dict) -> dict:
    """
    Longitudinal topic research tool.
    Steps: A) load existing knowledge -> B) web search -> C) entity match
           -> D) classify -> E) ingest new/changed evidence.
    Input:  { topic, since (optional), scope (optional), force_full_scan (optional) }
    Output: { topic, existing_entities, new_findings, ingested, errors, status }
    """
    topic = input_data.get("topic", "").strip()
    since = input_data.get("since")
    force_full_scan = bool(input_data.get("force_full_scan", False))

    if not topic:
        raise RuntimeError("topic is required")
    if not os.getenv("SUPABASE_URL") or not os.getenv("SUPABASE_KEY"):
        raise RuntimeError("SUPABASE_URL and SUPABASE_KEY are required")
    if not SERPER_API_KEY:
        raise RuntimeError("SERPER_API_KEY is required for research_topic")

    errors: list[str] = []

    # Step A: load existing entity states
    try:
        existing_rows = await _sb_get(
            "topic_events",
            {
                "topic": f"eq.{topic}",
                "select": "entity,status,event_date,source_url,created_at",
                "order": "entity.asc,created_at.desc",
            }
        )
    except Exception as e:
        raise RuntimeError(f"[PARTIAL] Failed to load existing knowledge: {e}")

    existing_entities: dict[str, dict] = {}
    for row in existing_rows:
        eid = row["entity"]
        if eid not in existing_entities:
            existing_entities[eid] = row

    known_urls: set[str] = {r["source_url"] for r in existing_rows if r.get("source_url")}
    _log("info", f"research_topic [{topic}]: {len(existing_entities)} known entities")

    # Step B: web search
    config = TOPIC_CONFIG.get(topic, {})
    search_terms = config.get("search_terms", [topic])
    if not force_full_scan and since:
        search_terms = search_terms[:5]

    raw_results: list[dict] = []
    for term in search_terms:
        try:
            resp = httpx.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
                json={"q": term, "num": 5},
                timeout=10.0,
            )
            resp.raise_for_status()
            for r in resp.json().get("organic", []):
                raw_results.append({
                    "title": r.get("title", ""),
                    "url": r.get("link", ""),
                    "description": r.get("snippet", ""),
                })
        except Exception as e:
            errors.append(f"Search failed for '{term}': {e}")

    # Deduplicate by URL
    seen_urls: set[str] = set()
    deduped: list[dict] = []
    for r in raw_results:
        if r["url"] and r["url"] not in seen_urls:
            seen_urls.add(r["url"])
            deduped.append(r)

    # Steps C/D/E: match, classify, ingest
    new_findings: list[dict] = []
    ingested: list[dict] = []
    now = datetime.utcnow().isoformat() + "Z"

    official_domains = [
        "leg.br", "gov.br", "sp.gov.br", "camara.leg.br", "senado.leg.br",
        "al.sp.gov.br", "saopaulo.sp.leg.br", "marica.rj.gov.br",
    ]

    for result in deduped:
        url = result["url"]
        title = result["title"]
        description = result["description"]
        combined_text = f"{title}. {description}"

        # Always skip URLs already in the DB for discovery candidates.
        # force_full_scan only re-processes known aliased entities, not already-seen URLs.
        entity_candidate = _match_entity(combined_text, topic)
        if not entity_candidate and url in known_urls:
            continue
        if not force_full_scan and url in known_urls:
            continue

        entity = entity_candidate or "discovery-" + uuid.uuid4().hex[:8]
        is_new_entity = entity.startswith("discovery-")
        category = _classify_result(title, description, topic)

        source_type = "discovery"
        if any(d in url for d in official_domains):
            source_type = "official_primary"
        elif any(d in url for d in ["wikipedia", "agencia", "folha", "estadao", "globo"]):
            source_type = "secondary"

        # Extract precise status via Gemini.
        # For official_primary URLs: fetches actual page content before calling Gemini.
        # Falls back to snippet, then to 'discovered' only if genuinely uninformative.
        status = await _extract_status_with_gemini(title, description, entity, url=url, source_type=source_type)

        finding = {
            "topic": topic,
            "entity": entity,
            "status": status,
            "category": category,
            "event_date": None,
            "source_url": url,
            "source_title": title,
            "source_type": source_type,
            "official_source": source_type == "official_primary",
            "summary": description[:500],
            "raw_text": combined_text[:1000],
            "last_verified_at": now,
        }
        new_findings.append(finding)

        existing = existing_entities.get(entity)
        # For discovery entities: url already in known_urls means it was ingested before under a different discovery id.
        is_changed = existing is None or existing.get("source_url") != url
        if is_new_entity and url in known_urls:
            is_changed = False
        if is_changed:
            try:
                await _sb_insert("topic_events", [{
                    k: v for k, v in finding.items()
                    if k in {
                        "topic", "entity", "status", "category", "event_date",
                        "source_url", "source_title", "source_type", "official_source",
                        "summary", "raw_text", "last_verified_at",
                    }
                }])
                ingested.append({"entity": entity, "url": url, "category": category})
            except Exception as e:
                errors.append(f"Ingest failed for {url}: {e}")

    status = "ok" if not errors else ("partial" if ingested or new_findings else "error")
    return {
        "status": status,
        "topic": topic,
        "existing_entities": list(existing_entities.keys()),
        "new_findings": len(new_findings),
        "ingested": len(ingested),
        "ingested_detail": ingested,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# summarize_topic_updates
# ---------------------------------------------------------------------------

async def tool_summarize_topic_updates(input_data: dict) -> dict:
    """
    Reads topic_events for the given topic/window, compares entity statuses,
    and produces a structured weekly report.
    Input:  { topic, since (optional ISO date) }
    Output: { topic, period, report (text), sections (structured) }
    """
    topic = input_data.get("topic", "").strip()
    since = input_data.get("since")

    if not topic:
        raise RuntimeError("topic is required")
    if not os.getenv("SUPABASE_URL") or not os.getenv("SUPABASE_KEY"):
        raise RuntimeError("SUPABASE_URL and SUPABASE_KEY are required")

    if not since:
        from datetime import timedelta
        since = (datetime.utcnow() - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

    period_end = datetime.utcnow().strftime("%Y-%m-%d")
    period_start = since[:10]

    try:
        all_events = await _sb_get(
            "topic_events",
            {"topic": f"eq.{topic}", "select": "*", "order": "entity.asc,created_at.asc"}
        )
    except Exception as e:
        raise RuntimeError(f"Failed to fetch topic events: {e}")

    try:
        recent_events = await _sb_get(
            "topic_events",
            {
                "topic": f"eq.{topic}",
                "last_verified_at": f"gte.{since}",
                "select": "*",
                "order": "entity.asc,created_at.desc",
            }
        )
    except Exception as e:
        raise RuntimeError(f"Failed to fetch recent events: {e}")

    entity_history: dict[str, list[dict]] = {}
    for ev in all_events:
        entity_history.setdefault(ev["entity"], []).append(ev)

    # Aggregate all recent rows per entity, picking the most official representative.
    # Source priority: official_primary > official_secondary > secondary > discovery
    _SOURCE_RANK = {"official_primary": 0, "official_secondary": 1, "secondary": 2, "discovery": 3}

    recent_by_entity: dict[str, dict] = {}
    for ev in recent_events:
        eid = ev["entity"]
        if eid not in recent_by_entity:
            recent_by_entity[eid] = ev
        else:
            # Replace if this row has a higher-priority source type
            existing_rank = _SOURCE_RANK.get(recent_by_entity[eid].get("source_type", "discovery"), 3)
            new_rank = _SOURCE_RANK.get(ev.get("source_type", "discovery"), 3)
            if new_rank < existing_rank:
                recent_by_entity[eid] = ev

    # For each entity, also determine the canonical category from its most official row
    # (fixes per-row category inconsistency: e.g. sp-pl-107-2023 getting B from one URL)
    entity_best_category: dict[str, str] = {}
    for eid, rep_ev in recent_by_entity.items():
        entity_best_category[eid] = rep_ev.get("category", "?")

    config = TOPIC_CONFIG.get(topic, {})
    watchlist = config.get("watchlist", [])

    developments: list[dict] = []
    baselines: list[dict] = []
    no_change: list[str] = []
    unverified: list[dict] = []

    # Entities whose oldest row is within the current window have no prior history.
    # Detect this by checking whether ALL rows for the entity fall within the window.
    since_dt = since  # ISO string, comparable lexicographically with created_at strings

    for entity, recent_ev in recent_by_entity.items():
        history = entity_history.get(entity, [])
        # prev = latest event strictly before the representative recent row
        prev_events = [e for e in history if e["created_at"] < recent_ev["created_at"]]
        # A true prior state only exists if there are rows older than the current window
        has_prior_history = any(e["created_at"] < since_dt for e in history)
        prev_status = prev_events[-1]["status"] if (prev_events and has_prior_history) else None
        new_status = recent_ev["status"]
        source_type = recent_ev.get("source_type", "discovery")
        is_official = recent_ev.get("official_source", False)

        has_any_official = any(
            ev.get("official_source", False)
            for ev in recent_events
            if ev["entity"] == entity
        )

        if not has_any_official:
            unverified.append({
                "entity": entity,
                "summary": recent_ev.get("summary", ""),
                "source_url": recent_ev.get("source_url", ""),
            })
            continue

        if not has_prior_history:
            # First-ever observation: report as BASELINE, not as a change
            baselines.append({
                "entity": entity,
                "category": entity_best_category[entity],
                "status": new_status,
                "source_url": recent_ev.get("source_url", ""),
                "source_type": source_type,
                "summary": recent_ev.get("summary", ""),
                "official_source": is_official,
            })
        elif new_status != prev_status:
            developments.append({
                "change_type": "CHANGED",
                "entity": entity,
                "category": entity_best_category[entity],
                "previous_status": prev_status,
                "new_status": new_status,
                "event_date": recent_ev.get("event_date"),
                "source_url": recent_ev.get("source_url", ""),
                "source_type": source_type,
                "summary": recent_ev.get("summary", ""),
                "official_source": is_official,
            })
        # else: UNCHANGED — falls to no_change below

    for wl_entity in watchlist:
        if wl_entity not in recent_by_entity:
            no_change.append(wl_entity)
        elif wl_entity in {b["entity"] for b in baselines}:
            pass  # baseline section covers it
        elif all(
            e["created_at"] >= since_dt
            for e in entity_history.get(wl_entity, [])
        ):
            pass  # also baseline, already captured
        else:
            rep = recent_by_entity[wl_entity]
            if rep["status"] == (entity_history.get(wl_entity, [{}])[-1] or {}).get("status"):
                no_change.append(wl_entity)

    lines = [
        "BRAZILIAN RBC WEEKLY UPDATE" if topic == "brazil-rbc" else f"{topic.upper()} WEEKLY UPDATE",
        f"Period: {period_start} -> {period_end}",
        "",
    ]

    if baselines:
        lines.append("BASELINE ESTABLISHED")
        lines.append("")
        for i, b in enumerate(baselines, 1):
            lines.append(f"{i}. [{b['entity']}] — baseline status recorded: {b['status']}")
            lines.append(f"   Category: {b['category']}")
            lines.append(f"   Source: {b['source_url']}")
            lines.append(f"   Official source: {'YES' if b['official_source'] else 'NO — requires verification'}")
            lines.append(f"   Summary: {b['summary'][:300]}")
            lines.append("")

    if developments:
        lines.append("STATUS CHANGES")
        lines.append("")
        for i, d in enumerate(developments, 1):
            lines.append(f"{i}. [{d['entity']}]")
            lines.append(f"   Category: {d['category']}")
            lines.append(f"   Previous status: {d['previous_status']}")
            lines.append(f"   New status: {d['new_status']}")
            if d.get("event_date"):
                lines.append(f"   Event date: {d['event_date']}")
            lines.append(f"   Source: {d['source_url']}")
            lines.append(f"   Official source: {'YES' if d['official_source'] else 'NO — requires verification'}")
            lines.append(f"   Summary: {d['summary'][:300]}")
            lines.append("")
    elif not baselines:
        lines += ["STATUS CHANGES", "", "No status changes found in this period.", ""]

    lines.append("NO SIGNIFICANT CHANGE")
    lines.append("")
    if no_change:
        for eid in no_change:
            lines.append(f"- {eid} — no new official movement found in the sources checked during this cycle.")
    else:
        lines.append("- All watchlist entities had activity this period.")
    lines.append("")

    lines.append("WATCHLIST")
    lines.append("")
    for eid in watchlist:
        lines.append(f"- {eid}")
    lines.append("")

    if unverified:
        lines.append("UNVERIFIED LEADS")
        lines.append("")
        for u in unverified:
            lines.append(f"- {u['entity']}: {u['summary'][:200]}")
            lines.append(f"  Source: {u['source_url']}")
            lines.append("  Status: Unverified lead — official confirmation not yet located.")
        lines.append("")

    return {
        "status": "ok",
        "topic": topic,
        "period": {"start": period_start, "end": period_end},
        "report": "\n".join(lines),
        "sections": {
            "baselines": baselines,
            "developments": developments,
            "no_change": no_change,
            "watchlist": watchlist,
            "unverified": unverified,
        },
    }


TOOLS: dict[str, dict] = {
    tool["name"]: {
        "meta": tool,
        "fn": {
            "greet": _tool_greet,
            "echo": _tool_echo,
            "get_agent_card": _tool_get_agent_card,
            "chat": _tool_chat,
            "search_knowledge": _tool_search_knowledge,
            "web_search": _tool_web_search,
            "remember": _tool_remember,
            "recall": _tool_recall,
            "forget": _tool_forget,
            "search_knowledge_db": tool_search_knowledge_db,
            "ingest_media": tool_ingest_media,
            "research_topic": tool_research_topic,
            "summarize_topic_updates": tool_summarize_topic_updates,
        }[tool["name"]],
    }
    for tool in CARD["tools"]
}


# ---------------------------------------------------------------------------
# Analyzer Router — classify + extract (v2.0.0)
# ---------------------------------------------------------------------------

def classify_file(file_path: str) -> str:
    """
    Classify step: maps a file extension to an analyzer category.
    Returns one of: 'audio_video', 'pdf', 'docx', 'image', 'text', 'unsupported'
    """
    ext = os.path.splitext(file_path)[1].lower()
    AUDIO_VIDEO = {".mp3", ".wav", ".m4a", ".ogg", ".flac",
                   ".mp4", ".mov", ".avi", ".mkv", ".webm"}
    IMAGE = {".jpg", ".jpeg", ".png", ".webp"}
    if ext in AUDIO_VIDEO:
        return "audio_video"
    elif ext == ".pdf":
        return "pdf"
    elif ext == ".docx":
        return "docx"
    elif ext in IMAGE:
        return "image"
    elif ext in {".txt", ".md"}:
        return "text"
    else:
        return "unsupported"


async def extract_audio_video(file_path: str) -> str:
    """Route audio/video through the existing Whisper transcription pipeline."""
    return await _transcribe_media(file_path)


def extract_pdf(file_path: str) -> str:
    """Extract text page by page from a PDF using pdfplumber."""
    text_parts = []
    with pdfplumber.open(file_path) as pdf:
        for page_num, page in enumerate(pdf.pages, start=1):
            page_text = page.extract_text() or ""
            if page_text.strip():
                text_parts.append(f"[Page {page_num}]\n{page_text}")
    return "\n\n".join(text_parts)


def extract_docx(file_path: str) -> str:
    """Extract paragraphs and table cells from a Word document."""
    doc = DocxDocument(file_path)
    text_parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            row_text = " | ".join(cell.text.strip() for cell in row.cells)
            if row_text.strip(" |"):
                text_parts.append(row_text)
    return "\n".join(text_parts)


async def extract_image(file_path: str) -> str:
    """
    Use Gemini Vision to OCR + describe an image.
    Returns text combining any readable text with a short description.
    """
    with Image.open(file_path) as img:
        img.load()
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG")
        image_bytes = buf.getvalue()

    model = genai.GenerativeModel(GEMINI_MODEL)
    response = model.generate_content([
        {"mime_type": "image/jpeg", "data": image_bytes},
        "Transcribe any visible text verbatim under a line labeled 'OCR:'. "
        "Then on a new line labeled 'Description:' write a concise factual "
        "description of the image content."
    ])
    return response.text


def extract_text_file(file_path: str) -> str:
    """Plain .txt / .md files — read directly."""
    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


async def run_ingestion_pipeline(file_path: str, source_name: str) -> dict:
    """
    Analyzer pipeline: Input -> classify_file -> extract_* -> chunk -> embed -> store.
    1. classify_file() picks the analyzer category from the file extension
    2. matching extract_* function returns plain text
    3. chunk the text (400 words, 50 word overlap)
    4. embed each chunk with Gemini
    5. upsert into Supabase knowledge_chunks, tagged with source_type
    """
    category = classify_file(file_path)

    EXTRACTORS = {
        "audio_video": extract_audio_video,
        "pdf":         extract_pdf,
        "docx":        extract_docx,
        "image":       extract_image,
        "text":        extract_text_file,
    }

    if category == "unsupported":
        return {"status": "error", "error": f"Unsupported file type: {file_path}"}

    extractor = EXTRACTORS[category]
    # image and audio_video extractors are async; pdf/docx/text are sync
    try:
        if asyncio.iscoroutinefunction(extractor):
            transcript_text = await extractor(file_path)
        else:
            transcript_text = extractor(file_path)
    except Exception as e:
        raise ExtractionError(f"{category} extraction failed: {type(e).__name__}: {e}") from e

    if not transcript_text or not transcript_text.strip():
        raise ExtractionError(f"{category} extractor returned empty text")

    # --- Chunk (400 words, 50 word overlap) ---
    text_chunks = _split_into_chunks(transcript_text, chunk_words=400, overlap_words=50)

    source_id = os.path.basename(file_path)

    SOURCE_TYPE_LABELS = {
        "audio_video": "video",
        "pdf":         "pdf",
        "docx":        "docx",
        "image":       "image",
        "text":        "text",
    }
    # Refine audio_video to audio if it's a pure audio file
    if category == "audio_video":
        ext = os.path.splitext(file_path)[1].lower()
        source_type = "audio" if ext in {".mp3", ".wav", ".m4a", ".ogg", ".flac"} else "video"
    else:
        source_type = SOURCE_TYPE_LABELS[category]

    # --- Embed and upsert in batches of 10 ---
    BATCH = 10
    total = 0
    for batch_start in range(0, len(text_chunks), BATCH):
        batch = text_chunks[batch_start: batch_start + BATCH]
        rows = []
        for i, chunk_text in enumerate(batch):
            global_idx = batch_start + i
            try:
                embedding = await _embed_text(chunk_text, task_type="RETRIEVAL_DOCUMENT")
            except Exception as e:
                raise EmbeddingError(
                    f"Gemini embedding failed at chunk {global_idx}: {type(e).__name__}: {e}"
                ) from e
            rows.append({
                "chunk_id":    f"{source_id}_{global_idx}",
                "source_type": source_type,
                "source_id":   source_id,
                "source_name": source_name,
                "chunk_index": global_idx,
                "text":        chunk_text,
                "metadata":    {"chunk_index": global_idx, "total_chunks": len(text_chunks)},
                "embedding":   embedding,
            })
        try:
            await _upsert_chunks(rows)
        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code
            if status_code in (401, 403):
                raise StorageError(
                    f"Supabase upsert failed (auth error {status_code} — check SUPABASE_KEY): {e}"
                ) from e
            else:
                raise StorageError(
                    f"Supabase upsert failed (HTTP {status_code}): {e}"
                ) from e
        except httpx.ConnectError as e:
            raise StorageError(
                f"Supabase upsert failed (connection error — project may be paused): {type(e).__name__}: {e}"
            ) from e
        except Exception as e:
            raise StorageError(
                f"Supabase upsert failed: {type(e).__name__}: {e}"
            ) from e
        total += len(rows)

    return {
        "status": "ok",
        "source_name": source_name,
        "source_type": source_type,
        "chunks_ingested": total,
        "source_id": source_id,
        "transcript_preview": transcript_text[:300] + ("..." if len(transcript_text) > 300 else ""),
    }


@app.post("/upload")
async def upload_and_ingest(
    file: UploadFile = File(...),
    source_name: str = Form(default=None)
):
    """
    Accepts a file upload (audio or video) via multipart/form-data.
    Transcribes with Groq Whisper, embeds with Gemini, stores in Supabase.
    Called by Claude when a user uploads a file directly in the chat.
    """
    ALLOWED_EXTENSIONS = {
        # audio / video
        ".mp3", ".wav", ".m4a", ".ogg", ".flac",
        ".mp4", ".mov", ".avi", ".mkv", ".webm",
        # documents
        ".pdf", ".docx", ".txt", ".md",
        # images
        ".jpg", ".jpeg", ".png", ".webp",
    }

    # Validate file extension
    original_filename = file.filename or "upload"
    ext = os.path.splitext(original_filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "error": f"Unsupported file type: {ext}"}
        )

    label = source_name or os.path.splitext(original_filename)[0]

    # Save uploaded file to a temp location on Render
    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
        content = await file.read()
        tmp.write(content)
        tmp_path = tmp.name

    try:
        result = await run_ingestion_pipeline(tmp_path, label)
        return JSONResponse(content=result)
    finally:
        # Always clean up the temp file
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.post("/ingest-url")
async def ingest_from_url(request: Request):
    """
    Accepts a JSON body: { "url": "https://...", "source_name": "optional-label" }
    Downloads the file from the URL, then transcribes + embeds + stores in Supabase.
    """
    body = await request.json()
    url = body.get("url", "").strip()
    source_name = body.get("source_name", "")

    if not url:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "error": "Missing 'url' in request body"}
        )

    try:
        tmp_path, ext, label = await _download_url_to_tempfile(url, source_name)
    except Exception as e:
        _log("error", f"ingest-url download error: {type(e).__name__}: {e}")
        return JSONResponse(
            status_code=400,
            content={"status": "error", "error": f"Failed to download file: {type(e).__name__}: {e}"}
        )

    try:
        result = await run_ingestion_pipeline(tmp_path, label)
        return JSONResponse(content=result)
    except Exception as e:
        _log("error", f"ingest-url pipeline error: {type(e).__name__}: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "error": str(e)})
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


# ---------------------------------------------------------------------------
# MCP — Streamable HTTP transport (stateless) + legacy HTTP+SSE for Kiro
# ---------------------------------------------------------------------------
#
# POST /mcp   Streamable HTTP: one JSON-RPC message per POST. The server is
#             stateless and issues no Mcp-Session-Id (the spec permits this),
#             so clients simply POST each message. Requests get a JSON
#             response (or a single SSE `message` event if the client only
#             accepts text/event-stream); notifications/responses get
#             202 Accepted with no body.
# GET /mcp    Legacy HTTP+SSE stream for the existing Kiro config (plain
#             `url`, no `type`): sends an `endpoint` event with the POST URL
#             derived from the request itself. A Streamable HTTP client that
#             sends an MCP-Protocol-Version header gets 405 instead — this
#             server has no server-initiated stream.
# DELETE /mcp 405: there is no session to terminate (stateless).
#
# Public exposure: by default /mcp exposes only the read-only tools listed in
# _MCP_PUBLIC_TOOLS. The write tools (remember, forget, research_topic,
# ingest_media) and recall (which reads session memory) require one of:
#   * a private token (MCP_PRIVATE_TOKEN) sent as Authorization: Bearer,
#     X-API-Key, X-Auth-Token or X-MCP-Token (Claude static_headers), or
#   * an OAuth access token (JWT) from MCP_OAUTH_ISSUER, validated as an
#     OAuth resource server (RFC 9728 metadata + 401 challenge on /mcp/full),
#   * or MCP_EXPOSE_WRITE_TOOLS=true (unauthenticated; never on a public
#     deployment).
# A separate /mcp/full endpoint exists because Claude only starts OAuth
# sign-in on a real 401 — a 200 from the public /mcp would never trigger it.
# /mcp/full therefore answers 401 to unauthenticated requests and exposes
# all 13 tools once authenticated by either method. A valid credential sent
# to the public /mcp URL unlocks all 13 there too; an invalid or missing
# credential there simply gets the public 8. The REST endpoints (/tools,
# /tools/{name}) are unchanged and still expose every tool, as before.

_MCP_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

# Read-only tools exposed on the public /mcp endpoint by default (issue #1).
# `recall` is readonly in the card but deliberately not public: it reads
# session memory written by `remember`, which is gated.
_MCP_PUBLIC_TOOLS = (
    "greet",
    "echo",
    "get_agent_card",
    "chat",
    "search_knowledge",
    "web_search",
    "search_knowledge_db",
    "summarize_topic_updates",
)

_MCP_TOOL_TITLES = {
    "greet": "Greet",
    "echo": "Echo",
    "get_agent_card": "Get Agent Card",
    "chat": "Chat",
    "search_knowledge": "Search Knowledge",
    "web_search": "Web Search",
    "remember": "Remember",
    "recall": "Recall",
    "forget": "Forget",
    "search_knowledge_db": "Search Knowledge DB",
    "ingest_media": "Ingest Media",
    "research_topic": "Research Topic",
    "summarize_topic_updates": "Summarize Topic Updates",
}

# Tools that interact with the outside world (openWorldHint).
_MCP_OPEN_WORLD_TOOLS = {
    "chat",
    "web_search",
    "search_knowledge_db",
    "ingest_media",
    "research_topic",
    "summarize_topic_updates",
}


def _mcp_expose_write_tools() -> bool:
    return os.getenv("MCP_EXPOSE_WRITE_TOOLS", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _mcp_exposed_tool_names(authorized: bool = False) -> list[str]:
    if authorized or _mcp_expose_write_tools():
        return list(TOOLS)
    return [name for name in _MCP_PUBLIC_TOOLS if name in TOOLS]


# ---------------------------------------------------------------------------
# MCP authentication: private token + OAuth resource server
# ---------------------------------------------------------------------------
#
# Env configuration (all optional; unset = that method disabled):
#   MCP_PRIVATE_TOKEN          shared secret for header auth
#   MCP_OAUTH_ISSUER           authorization server issuer URL, e.g.
#                              https://your-domain.authkit.app (WorkOS)
#   MCP_OAUTH_AUDIENCE         expected JWT `aud`; default is the /mcp/full
#                              resource URL (the RFC 8707 resource indicator
#                              registered at the authorization server)
#   MCP_OAUTH_JWKS_URL         JWKS endpoint; default is discovered from the
#                              issuer's RFC 8414 / OIDC metadata
#   MCP_OAUTH_ALLOWED_SUBJECTS comma-separated JWT `sub` allowlist
#   MCP_OAUTH_ALLOWED_EMAILS   comma-separated JWT `email` allowlist
#   MCP_PUBLIC_BASE_URL        public origin, e.g.
#                              https://hello-agent-alp-kiro.onrender.com;
#                              default derives it from the request (proxy
#                              forwarded headers). Set it in production so
#                              the metadata `resource` value is stable.

_MCP_OAUTH_SCOPES = ("openid", "profile", "email")
_MCP_JWT_ALGORITHMS = ("RS256", "RS384", "RS512", "ES256", "ES384", "EdDSA")
_MCP_JWKS_CACHE_TTL = 3600.0
_mcp_jwks_cache: dict = {"url": None, "keys": {}, "fetched_at": 0.0}
_mcp_discovery_cache: dict = {"issuer": None, "jwks_url": None, "fetched_at": 0.0}


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def _csv_env(name: str) -> list[str]:
    return [part.strip() for part in _env(name).split(",") if part.strip()]


def _mcp_public_base_url(request: Request) -> str:
    configured = _env("MCP_PUBLIC_BASE_URL").rstrip("/")
    if configured:
        return configured
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get(
        "x-forwarded-host", request.headers.get("host", request.url.netloc)
    )
    return f"{proto}://{host}"


def _mcp_full_resource_url(request: Request) -> str:
    return f"{_mcp_public_base_url(request)}/mcp/full"


def _oauth_issuer() -> str:
    return _env("MCP_OAUTH_ISSUER").rstrip("/")


def _oauth_configured() -> bool:
    return bool(_oauth_issuer())


def _bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization", "").strip()
    scheme, _, value = auth.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return ""


def _credential_candidates(request: Request) -> list[str]:
    candidates = []
    bearer = _bearer_token(request)
    if bearer:
        candidates.append(bearer)
    for header in ("x-api-key", "x-auth-token", "x-mcp-token"):
        value = request.headers.get(header, "").strip()
        if value.lower().startswith("bearer "):
            value = value[7:].strip()
        if value:
            candidates.append(value)
    return candidates


def _private_token_ok(request: Request) -> bool:
    configured = _env("MCP_PRIVATE_TOKEN")
    if not configured:
        return False
    return any(
        hmac.compare_digest(candidate.encode(), configured.encode())
        for candidate in _credential_candidates(request)
    )


async def _fetch_json(url: str) -> dict:
    async with httpx.AsyncClient(timeout=5.0) as http:
        resp = await http.get(url, headers={"Accept": "application/json"})
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object from {url}")
    return data


async def _oauth_jwks_url() -> str:
    configured = _env("MCP_OAUTH_JWKS_URL")
    if configured:
        return configured
    issuer = _oauth_issuer()
    cache = _mcp_discovery_cache
    if (
        cache["issuer"] == issuer
        and cache["jwks_url"]
        and time.monotonic() - cache["fetched_at"] < _MCP_JWKS_CACHE_TTL
    ):
        return cache["jwks_url"]
    parts = urlsplit(issuer)
    origin = f"{parts.scheme}://{parts.netloc}"
    candidates = []
    for url in (
        f"{origin}/.well-known/oauth-authorization-server{parts.path}",
        f"{issuer}/.well-known/oauth-authorization-server",
        f"{issuer}/.well-known/openid-configuration",
    ):
        if url not in candidates:
            candidates.append(url)
    last_error: Exception | None = None
    for url in candidates:
        try:
            metadata = await _fetch_json(url)
        except Exception as exc:  # try the next discovery form
            last_error = exc
            continue
        advertised_issuer = str(metadata.get("issuer", "")).rstrip("/")
        if advertised_issuer and advertised_issuer != issuer:
            last_error = ValueError(
                f"Discovery issuer {advertised_issuer!r} != configured {issuer!r}"
            )
            continue
        jwks_url = str(metadata.get("jwks_uri", "")).strip()
        if jwks_url:
            cache.update(
                {"issuer": issuer, "jwks_url": jwks_url, "fetched_at": time.monotonic()}
            )
            return jwks_url
        last_error = ValueError(f"No jwks_uri in metadata from {url}")
    raise RuntimeError(f"OAuth discovery failed for {issuer}: {last_error}")


async def _oauth_signing_key(kid: str | None):
    """Return the PyJWT key for `kid`, caching the JWKS and refetching once
    on a kid miss (key rotation)."""
    jwks_url = await _oauth_jwks_url()
    cache = _mcp_jwks_cache
    fresh = (
        cache["url"] == jwks_url
        and cache["keys"]
        and time.monotonic() - cache["fetched_at"] < _MCP_JWKS_CACHE_TTL
    )
    if not fresh or (kid and kid not in cache["keys"]):
        for attempt in range(2):
            document = await _fetch_json(jwks_url)
            keys = {}
            for jwk in document.get("keys", []):
                if isinstance(jwk, dict) and jwk.get("kty"):
                    keys[jwk.get("kid")] = jwk
            if not keys:
                raise RuntimeError(f"No usable keys in JWKS from {jwks_url}")
            cache.update(
                {"url": jwks_url, "keys": keys, "fetched_at": time.monotonic()}
            )
            if not kid or kid in keys:
                break
            # Kid miss may mean the authorization server rotated keys
            # between our cache fill and this request: refetch once.
    jwk = cache["keys"].get(kid)
    if jwk is None and kid is None and len(cache["keys"]) == 1:
        jwk = next(iter(cache["keys"].values()))
    if jwk is None:
        raise RuntimeError(f"No JWKS key for kid={kid!r}")
    return _pyjwt.PyJWK(jwk).key


async def _oauth_token_ok(request: Request) -> bool:
    issuer = _oauth_issuer()
    token = _bearer_token(request)
    if not issuer or not token or _pyjwt is None:
        return False
    try:
        header = _pyjwt.get_unverified_header(token)
        algorithm = header.get("alg", "")
        if algorithm not in _MCP_JWT_ALGORITHMS:
            return False
        key = await _oauth_signing_key(header.get("kid"))
        audience = _env("MCP_OAUTH_AUDIENCE") or _mcp_full_resource_url(request)
        claims = _pyjwt.decode(
            token,
            key,
            algorithms=[algorithm],
            audience=audience,
            issuer=issuer,
            leeway=10,
            options={"require": ["exp", "iss", "aud"]},
        )
    except Exception as exc:
        _log("warning", f"MCP OAuth token rejected: {type(exc).__name__}: {exc}")
        return False
    if claims.get("sub_profile") == "ai_agent":
        return False
    allowed_subjects = _csv_env("MCP_OAUTH_ALLOWED_SUBJECTS")
    if allowed_subjects and str(claims.get("sub", "")) not in allowed_subjects:
        return False
    allowed_emails = [email.lower() for email in _csv_env("MCP_OAUTH_ALLOWED_EMAILS")]
    if allowed_emails and str(claims.get("email", "")).lower() not in allowed_emails:
        return False
    return True


async def _mcp_authorized(request: Request) -> bool:
    """True when the request carries the private token or a valid OAuth
    access token. Either unlocks all 13 tools."""
    if _private_token_ok(request):
        return True
    return await _oauth_token_ok(request)


def _mcp_unauthorized(request: Request) -> JSONResponse:
    """401 challenge for /mcp/full. Claude starts OAuth sign-in only on a
    real 401, and reads the Protected Resource Metadata URL from here."""
    if _oauth_configured():
        metadata_url = (
            f"{_mcp_public_base_url(request)}"
            "/.well-known/oauth-protected-resource/mcp/full"
        )
        challenge = (
            f'Bearer resource_metadata="{metadata_url}", '
            f'scope="{" ".join(_MCP_OAUTH_SCOPES)}"'
        )
        if _credential_candidates(request):
            challenge = f'Bearer error="invalid_token", ' + challenge[len("Bearer ") :]
    else:
        challenge = 'Bearer realm="mcp-full"'
    return JSONResponse(
        {
            "error": "unauthorized",
            "error_description": (
                "This endpoint exposes all tools and requires the private "
                "token header or OAuth sign-in. The public read-only "
                "endpoint is /mcp."
            ),
        },
        status_code=401,
        headers={"WWW-Authenticate": challenge},
    )


def _protected_resource_metadata(request: Request):
    """RFC 9728 Protected Resource Metadata for /mcp/full. Served at the
    root well-known path and the path-inserted variant; 404 when OAuth is
    not configured."""
    if not _oauth_configured():
        return JSONResponse({"error": "OAuth is not configured"}, status_code=404)
    return JSONResponse(
        {
            "resource": _mcp_full_resource_url(request),
            "authorization_servers": [_oauth_issuer()],
            "bearer_methods_supported": ["header"],
            "scopes_supported": list(_MCP_OAUTH_SCOPES),
            "resource_name": "ALP Hello Agent (all tools)",
        }
    )


@app.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource_root(request: Request):
    return _protected_resource_metadata(request)


@app.get("/.well-known/oauth-protected-resource/mcp/full")
async def oauth_protected_resource_full(request: Request):
    return _protected_resource_metadata(request)


def _mcp_tools_list(include_all: bool = False, authorized: bool = False) -> list[dict]:
    names = list(TOOLS) if include_all else _mcp_exposed_tool_names(authorized)
    tools = []
    for name in names:
        meta = TOOLS[name]["meta"]
        readonly = bool(meta.get("readonly", False))
        tools.append(
            {
                "name": meta["name"],
                "title": _MCP_TOOL_TITLES.get(
                    meta["name"], meta["name"].replace("_", " ").title()
                ),
                "description": meta["description"],
                "inputSchema": meta.get(
                    "input_schema", {"type": "object", "properties": {}}
                ),
                "annotations": {
                    "title": _MCP_TOOL_TITLES.get(
                        meta["name"], meta["name"].replace("_", " ").title()
                    ),
                    "readOnlyHint": readonly,
                    "destructiveHint": not readonly,
                    "idempotentHint": readonly,
                    "openWorldHint": meta["name"] in _MCP_OPEN_WORLD_TOOLS,
                },
            }
        )
    return tools


def _jsonrpc_error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


async def _handle_mcp_message(msg: dict, authorized: bool = False):
    """Handle one JSON-RPC message. Returns a response dict, or None for
    notifications and client responses (which get HTTP 202, no body)."""
    if not isinstance(msg, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: expected an object")

    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # A message without a method is a client response to a server request;
    # this server sends none, but accept it per spec (202, no body).
    if method is None:
        return None
    # Notifications have no id and never get a JSON-RPC response.
    if "id" not in msg:
        return None

    if method == "initialize":
        requested = params.get("protocolVersion")
        negotiated = (
            requested
            if requested in _MCP_PROTOCOL_VERSIONS
            else _MCP_PROTOCOL_VERSIONS[0]
        )
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": CARD.get("id", "hello-agent"),
                    "title": CARD.get("name", "Hello Agent"),
                    "version": CARD.get("metadata", {}).get(
                        "version", CARD.get("alp_version", "0.9.0")
                    ),
                },
                "instructions": (
                    "ALP Hello Agent. All tools are available on this "
                    "authenticated endpoint."
                    if authorized or _mcp_expose_write_tools()
                    else "ALP Hello Agent. This public endpoint exposes "
                    "read-only tools only; the owner endpoint is /mcp/full."
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": _mcp_tools_list(authorized=authorized)},
        }

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_input = params.get("arguments", params.get("input", {}))
        if not isinstance(tool_input, dict):
            return _jsonrpc_error(msg_id, -32602, "Invalid params: arguments must be an object")
        if tool_name not in _mcp_exposed_tool_names(authorized):
            return _jsonrpc_error(
                msg_id, -32602, f"Tool '{tool_name}' not found or not exposed on this endpoint"
            )
        # Defense in depth: never read server-local files via an
        # unauthenticated request.
        if (
            tool_name == "ingest_media"
            and not authorized
            and not _mcp_expose_write_tools()
        ):
            file_path = str(tool_input.get("file_path", ""))
            if not file_path.startswith(("http://", "https://")):
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": "Local file paths are not accepted on the public MCP endpoint; pass a public https URL.",
                            }
                        ],
                        "isError": True,
                    },
                }
        try:
            fn = TOOLS[tool_name]["fn"]
            result = (
                await fn(tool_input)
                if asyncio.iscoroutinefunction(fn)
                else fn(tool_input)
            )
            _log("info", f"MCP tool '{tool_name}' succeeded")
            response_result = {
                "content": [{"type": "text", "text": json.dumps(result)}],
                "isError": False,
            }
            if isinstance(result, dict):
                response_result["structuredContent"] = result
            return {"jsonrpc": "2.0", "id": msg_id, "result": response_result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }

    return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}")


def _mcp_origin_allowed(request: Request) -> bool:
    """DNS-rebinding guard: when this server is reached via a loopback host,
    only loopback Origins may talk to /mcp. Public deployments are authless
    and read-only by default, so any Origin is allowed there (CORS)."""
    origin = request.headers.get("origin")
    if not origin:
        return True
    host = (request.url.hostname or "").lower()
    if host not in {"localhost", "127.0.0.1", "::1"}:
        return True
    origin_host = httpx.URL(origin).host.lower() if "://" in origin else ""
    return origin_host in {"localhost", "127.0.0.1", "::1"}


@app.get("/mcp")
async def mcp_get(request: Request):
    """Legacy HTTP+SSE stream (Kiro), or 405 for Streamable HTTP clients."""
    if not _mcp_origin_allowed(request):
        return JSONResponse(
            _jsonrpc_error(None, -32600, "Origin not allowed"), status_code=403
        )
    # A Streamable HTTP client identifies itself with MCP-Protocol-Version;
    # this stateless server offers no server-initiated stream.
    if request.headers.get("mcp-protocol-version"):
        return JSONResponse(
            _jsonrpc_error(None, -32601, "No server-initiated stream; use POST /mcp"),
            status_code=405,
            headers={"Allow": "POST"},
        )
    accept = request.headers.get("accept", "")
    if accept and "text/event-stream" not in accept and "*/*" not in accept:
        return JSONResponse(
            _jsonrpc_error(None, -32600, "Not Acceptable: GET /mcp requires text/event-stream"),
            status_code=406,
        )
    session_id = str(uuid.uuid4())
    queue: asyncio.Queue = asyncio.Queue()
    _sse_clients[session_id] = queue
    _log("info", f"MCP SSE client connected: {session_id}")
    # Derive the endpoint from the request so remote clients are told to POST
    # to this server, not to their own localhost. Behind Render's proxy the
    # forwarded proto/host headers carry the public origin.
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
    endpoint_url = f"{proto}://{host}/mcp?session_id={session_id}"

    async def event_stream():
        try:
            yield f"event: endpoint\ndata: {endpoint_url}\n\n"
            while True:
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: message\ndata: {json.dumps(message)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            _sse_clients.pop(session_id, None)
            _log("info", f"MCP SSE client disconnected: {session_id}")

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.delete("/mcp")
async def mcp_delete():
    """Stateless transport: no session exists to terminate."""
    return JSONResponse(
        _jsonrpc_error(None, -32601, "No session to terminate; this server is stateless"),
        status_code=405,
        headers={"Allow": "POST, GET"},
    )


@app.get("/mcp/full")
async def mcp_full_get(request: Request):
    """Authenticated endpoint: 401 challenge first (starts OAuth in Claude),
    then 405 — this stateless server offers no server-initiated stream."""
    if not _mcp_origin_allowed(request):
        return JSONResponse(
            _jsonrpc_error(None, -32600, "Origin not allowed"), status_code=403
        )
    if not await _mcp_authorized(request):
        return _mcp_unauthorized(request)
    return JSONResponse(
        _jsonrpc_error(None, -32601, "No server-initiated stream; use POST /mcp/full"),
        status_code=405,
        headers={"Allow": "POST"},
    )


@app.delete("/mcp/full")
async def mcp_full_delete(request: Request):
    if not await _mcp_authorized(request):
        return _mcp_unauthorized(request)
    return JSONResponse(
        _jsonrpc_error(None, -32601, "No session to terminate; this server is stateless"),
        status_code=405,
        headers={"Allow": "POST"},
    )


async def _mcp_post(request: Request, require_auth: bool):
    """Streamable HTTP message endpoint; also accepts legacy SSE-session
    POSTs on the public endpoint. With require_auth (/mcp/full) an
    unauthenticated request gets the 401 challenge before anything else, so
    OAuth clients start sign-in; authenticated requests see all 13 tools.
    On the public endpoint a valid credential also unlocks all 13, while a
    missing/invalid one simply gets the public read-only set."""
    if not _mcp_origin_allowed(request):
        return JSONResponse(
            _jsonrpc_error(None, -32600, "Origin not allowed"), status_code=403
        )
    authorized = await _mcp_authorized(request)
    if require_auth and not authorized:
        return _mcp_unauthorized(request)
    protocol_version = request.headers.get("mcp-protocol-version")
    if protocol_version and protocol_version not in _MCP_PROTOCOL_VERSIONS:
        return JSONResponse(
            _jsonrpc_error(
                None,
                -32600,
                f"Unsupported MCP-Protocol-Version: {protocol_version}. "
                f"Supported: {', '.join(_MCP_PROTOCOL_VERSIONS)}",
            ),
            status_code=400,
        )
    accept = request.headers.get("accept", "")
    accepts_json = (
        not accept or "application/json" in accept or "*/*" in accept
    )
    accepts_sse = "text/event-stream" in accept or "*/*" in accept
    if not accepts_json and not accepts_sse:
        return JSONResponse(
            _jsonrpc_error(
                None,
                -32600,
                "Not Acceptable: Accept must include application/json and/or text/event-stream",
            ),
            status_code=406,
        )
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            _jsonrpc_error(None, -32700, "Parse error: invalid JSON"), status_code=400
        )

    session_id = request.query_params.get("session_id") if not require_auth else None
    _log(
        "info",
        f"MCP POST {'/mcp/full' if require_auth else '/mcp'} "
        f"authorized={authorized} session={session_id}",
    )
    messages = body if isinstance(body, list) else [body]
    responses = []
    for msg in messages:
        response = await _handle_mcp_message(msg, authorized=authorized)
        if response is not None:
            responses.append(response)

    # Legacy HTTP+SSE: deliver responses on the client's SSE stream and
    # answer the POST with 202 Accepted, as that transport requires.
    if session_id and session_id in _sse_clients:
        for response in responses:
            await _sse_clients[session_id].put(response)
        return Response(status_code=202)

    if not responses:
        return Response(status_code=202)

    payload = responses if isinstance(body, list) else responses[0]
    if accepts_json:
        return JSONResponse(payload)
    # Client only accepts SSE: return the response as one `message` event.
    events = "".join(
        f"event: message\ndata: {json.dumps(response)}\n\n" for response in responses
    )
    return Response(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/mcp")
async def mcp_post(request: Request):
    """Public Streamable HTTP endpoint (8 read-only tools; a valid private
    token or OAuth token unlocks all 13)."""
    return await _mcp_post(request, require_auth=False)


@app.post("/mcp/full")
async def mcp_full_post(request: Request):
    """Authenticated Streamable HTTP endpoint (all 13 tools)."""
    return await _mcp_post(request, require_auth=True)


# ---------------------------------------------------------------------------
# Standard REST endpoints (Claude Code / Claude Desktop)
# ---------------------------------------------------------------------------


@app.get("/health")
async def health():
    _log("info", "GET /health")
    return {"status": "ok", "alp_version": CARD.get("alp_version", "0.9.0")}


@app.get("/agent")
async def get_agent():
    _log("info", "GET /agent")
    return JSONResponse(content=CARD)


@app.get("/persona")
async def get_persona():
    """v0.4.0 REQUIRED — system prompt for any runtime to inject before tools."""
    _log("info", "GET /persona")
    return {
        "persona": CARD.get("persona", ""),
        "id": CARD.get("id", ""),
        "name": CARD.get("name", ""),
    }


@app.get("/agents")
async def list_agents():
    """v0.4.0 OPTIONAL — catalog of all cards hosted by this server."""
    _log("info", "GET /agents")
    agents_dir = os.getenv("AGENTS_DIR")
    if agents_dir:
        agents = []
        for card_path in Path(agents_dir).rglob("agent.alp.json"):
            try:
                with open(card_path) as f:
                    agents.append(json.load(f))
            except Exception as exc:
                _log("error", f"Failed to load card at {card_path}: {exc}")
        return {"agents": agents}
    return {"agents": [CARD]}


@app.get("/tools")
async def list_tools():
    """REST tool list — Claude Code / Claude Desktop."""
    _log("info", "GET /tools")
    return {"tools": _mcp_tools_list(include_all=True)}


@app.post("/tools/{tool_name}")
async def call_tool(tool_name: str, request: Request):
    """REST tool execution — Claude Code / Claude Desktop."""
    _log("info", f"POST /tools/{tool_name}")
    if tool_name not in TOOLS:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_name}' not found")
    try:
        body = await request.json()
    except Exception:
        body = {}
    input_data = body.get("input", body)
    try:
        fn = TOOLS[tool_name]["fn"]
        result = (
            await fn(input_data) if asyncio.iscoroutinefunction(fn) else fn(input_data)
        )
        _log("info", f"Tool '{tool_name}' succeeded")
        return {"result": result, "error": None}
    except Exception as exc:
        return JSONResponse(
            status_code=500, content={"result": None, "error": str(exc)}
        )


@app.get("/logs")
async def get_logs():
    return {"logs": _log_buffer}


@app.post("/chat")
async def chat(request: Request):
    if not _gemini:
        raise HTTPException(status_code=503, detail="GEMINI_API_KEY not configured")
    body = await request.json()
    message = body.get("message", "").strip()
    history = body.get("history", [])  # [{"role": "user"|"model", "parts": "..."}]
    if not message:
        raise HTTPException(status_code=400, detail="message is required")
    try:
        convo = _gemini.start_chat(history=history)
        response = convo.send_message(message)
        _log("info", f"Chat message processed")
        return {"reply": response.text}
    except Exception as exc:
        _log("error", f"Chat error: {exc}")
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Dashboard (HTML)
# ---------------------------------------------------------------------------

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>ALP Hello Agent</title>
  <style>
    :root {
      --bg:#0d1117;--surface:#161b22;--border:#30363d;
      --accent:#58a6ff;--green:#3fb950;--orange:#d29922;
      --text:#c9d1d9;--muted:#8b949e;--font:'Segoe UI',system-ui,sans-serif;
    }
    *{box-sizing:border-box;margin:0;padding:0}
    body{background:var(--bg);color:var(--text);font-family:var(--font);padding:2rem}
    header{border-bottom:1px solid var(--border);padding-bottom:1.25rem;margin-bottom:2rem}
    header h1{font-size:1.6rem;color:var(--accent)}
    header p{color:var(--muted);margin-top:.35rem;font-size:.95rem}
    .badge{display:inline-block;font-size:.75rem;padding:.15rem .5rem;border-radius:999px;
           background:var(--green);color:#000;font-weight:600;margin-left:.5rem;vertical-align:middle}
    .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:1rem;margin-bottom:1rem}
    .card{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:1.25rem}
    .card.highlight{border-color:var(--orange)}
    .card h2{font-size:1rem;color:var(--accent);margin-bottom:.5rem}
    .card p{font-size:.875rem;color:var(--muted);margin-bottom:.85rem}
    .card a{display:inline-block;font-size:.8rem;padding:.3rem .75rem;background:var(--accent);
            color:#000;border-radius:5px;text-decoration:none;font-weight:600}
    .card a:hover{opacity:.85}
    .mono{font-family:monospace;font-size:.82rem;color:var(--green);background:#0d1117;
          border:1px solid var(--border);border-radius:5px;padding:.6rem .9rem;
          margin-top:1.25rem;white-space:pre-wrap;word-break:break-all}
    footer{margin-top:2.5rem;font-size:.8rem;color:var(--muted)}
    footer a{color:var(--accent);text-decoration:none}
  </style>
</head>
<body>
  <header>
    <h1>ALP Hello Agent <span class="badge">v0.9.0</span></h1>
    <p>Agent Load Protocol · HTTP MCP Server · Connect from Kiro or Claude Code</p>
  </header>
  <div class="grid">
    <div class="card highlight">
      <h2>⚡ MCP</h2>
      <p>Streamable HTTP endpoint — Claude custom connector / Kiro (POST). GET opens the legacy SSE stream.</p>
      <a href="/mcp" target="_blank">/mcp</a>
    </div>
    <div class="card">
      <h2>🟢 Health</h2>
      <p>Server status check.</p>
      <a href="/health" target="_blank">GET /health</a>
    </div>
    <div class="card">
      <h2>🤖 Agent Card</h2>
      <p>Full ALP Agent Card JSON.</p>
      <a href="/agent" target="_blank">GET /agent</a>
    </div>
    <div class="card">
      <h2>🧠 Persona</h2>
      <p>v0.4.0 — system prompt for any runtime.</p>
      <a href="/persona" target="_blank">GET /persona</a>
    </div>
    <div class="card">
      <h2>📦 All Agents</h2>
      <p>v0.4.0 — catalog of all hosted cards.</p>
      <a href="/agents" target="_blank">GET /agents</a>
    </div>
    <div class="card">
      <h2>🔧 Tools (REST)</h2>
      <p>Claude Code / Claude Desktop.</p>
      <a href="/tools" target="_blank">GET /tools</a>
    </div>
    <div class="card">
      <h2>📋 Logs</h2>
      <p>Last 50 server log entries.</p>
      <a href="/logs" target="_blank">GET /logs</a>
    </div>
    <div class="card highlight">
      <h2>💬 Chat</h2>
      <p>Chat with the agent powered by Gemini.</p>
      <a href="/chat-ui">Open Chat</a>
    </div>
  </div>
  <div class="mono">Kiro MCP config (.kiro/settings/mcp.json):

{
  "mcpServers": {
    "hello-agent": {
      "url": "http://localhost:8000/mcp"
    }
  }
}</div>
  <div class="mono">Claude custom connector / Claude Code (remote MCP):
public read-only tools, no auth:
https://hello-agent-alp-kiro.onrender.com/mcp
all 13 tools, owner only (private token or OAuth):
https://hello-agent-alp-kiro.onrender.com/mcp/full</div>
  <footer>
    Built with <a href="https://github.com/RodrigoMvs123/agent-load-protocol" target="_blank">Agent Load Protocol</a>
    by <a href="https://github.com/RodrigoMvs123" target="_blank">@RodrigoMvs123</a>
  </footer>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    _log("info", "GET /")
    return HTMLResponse(content=DASHBOARD_HTML)


CHAT_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>ALP Chat</title>
  <style>
    :root{--bg:#0d1117;--surface:#161b22;--border:#30363d;--accent:#58a6ff;
          --green:#3fb950;--text:#c9d1d9;--muted:#8b949e;--font:'Segoe UI',system-ui,sans-serif}
    *{box-sizing:border-box;margin:0;padding:0}
    body{background:var(--bg);color:var(--text);font-family:var(--font);
         display:flex;flex-direction:column;height:100vh}
    header{padding:1rem 1.5rem;border-bottom:1px solid var(--border);
           display:flex;align-items:center;gap:.75rem}
    header h1{font-size:1.1rem;color:var(--accent)}
    header a{margin-left:auto;font-size:.8rem;color:var(--muted);text-decoration:none}
    header a:hover{color:var(--accent)}
    #messages{flex:1;overflow-y:auto;padding:1.25rem 1.5rem;display:flex;flex-direction:column;gap:.75rem}
    .msg{max-width:72%;padding:.65rem 1rem;border-radius:10px;font-size:.9rem;line-height:1.5;white-space:pre-wrap;word-break:break-word}
    .msg.user{align-self:flex-end;background:var(--accent);color:#000}
    .msg.model{align-self:flex-start;background:var(--surface);border:1px solid var(--border)}
    .msg.error{align-self:flex-start;background:#3d1a1a;border:1px solid #8b2020;color:#ff7b7b}
    #form{display:flex;gap:.5rem;padding:1rem 1.5rem;border-top:1px solid var(--border)}
    #input{flex:1;background:var(--surface);border:1px solid var(--border);border-radius:8px;
           color:var(--text);padding:.65rem 1rem;font-size:.9rem;font-family:var(--font);resize:none;height:44px}
    #input:focus{outline:none;border-color:var(--accent)}
    button{background:var(--accent);color:#000;border:none;border-radius:8px;
           padding:.65rem 1.25rem;font-weight:600;cursor:pointer;font-size:.9rem}
    button:disabled{opacity:.5;cursor:not-allowed}
    .typing{color:var(--muted);font-size:.82rem;padding:0 1.5rem .5rem}
  </style>
</head>
<body>
  <header>
    <h1>💬 ALP Chat</h1>
    <span style="font-size:.8rem;color:var(--muted)">gemini-2.5-flash</span>
    <a href="/">← Dashboard</a>
  </header>
  <div id="messages"></div>
  <div class="typing" id="typing" style="display:none">Agent is typing…</div>
  <form id="form">
    <textarea id="input" placeholder="Type a message… (Enter to send, Shift+Enter for newline)"></textarea>
    <button type="submit" id="btn">Send</button>
  </form>
  <script>
    const messages = document.getElementById('messages');
    const form = document.getElementById('form');
    const input = document.getElementById('input');
    const btn = document.getElementById('btn');
    const typing = document.getElementById('typing');
    let history = [];

    function addMsg(role, text) {
      const div = document.createElement('div');
      div.className = 'msg ' + role;
      div.textContent = text;
      messages.appendChild(div);
      messages.scrollTop = messages.scrollHeight;
      return div;
    }

    input.addEventListener('keydown', e => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); }
    });

    form.addEventListener('submit', async e => {
      e.preventDefault();
      const text = input.value.trim();
      if (!text) return;
      input.value = '';
      addMsg('user', text);
      btn.disabled = true;
      typing.style.display = 'block';
      try {
        const res = await fetch('/chat', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ message: text, history })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Error');
        history.push({ role: 'user', parts: text });
        history.push({ role: 'model', parts: data.reply });
        addMsg('model', data.reply);
      } catch (err) {
        addMsg('error', '⚠ ' + err.message);
      } finally {
        btn.disabled = false;
        typing.style.display = 'none';
        input.focus();
      }
    });
  </script>
</body>
</html>
"""


@app.get("/chat-ui", response_class=HTMLResponse)
async def chat_ui():
    _log("info", "GET /chat-ui")
    return HTMLResponse(content=CHAT_HTML)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    _log("info", f"Starting ALP server on port {PORT}")
    uvicorn.run("server:app", host="0.0.0.0", port=PORT, reload=True)
