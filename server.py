import json
import os
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import List, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from models import ContentPiece, ReviewReport, Topic, TopicReport
from reviewer_agent import ReviewerAgent
from writer_agent import WriterAgent

load_dotenv()

app = FastAPI(title="AgentDesk — AI Agentic Content Studio")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

MODEL_ID = "gemini-3.5-flash-lite"
DB_PATH = os.getenv("AGENTDESK_DB", "agentdesk.db")
STUDIO_PASSCODE = os.getenv("STUDIO_PASSCODE", "").strip()
RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "15"))

client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

writer = WriterAgent()
writer.model_id = MODEL_ID
reviewer = ReviewerAgent()
reviewer.model_id = MODEL_ID

app.mount("/static", StaticFiles(directory="static"), name="static")

# --- In-memory Per-IP Rate Limiter ---
_request_log: dict[str, deque] = defaultdict(deque)


def check_access_and_rate_limit(
    request: Request,
    x_studio_passcode: Optional[str] = Header(default=None),
):
    # 1. Optional passcode protection (enabled when STUDIO_PASSCODE env var is set)
    if STUDIO_PASSCODE and x_studio_passcode != STUDIO_PASSCODE:
        raise HTTPException(status_code=401, detail="Invalid or missing studio passcode.")

    # 2. Sliding-window rate limit per IP
    forwarded = request.headers.get("x-forwarded-for")
    client_ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "unknown")
    now = time.time()
    bucket = _request_log[client_ip]

    while bucket and now - bucket[0] > 60:
        bucket.popleft()

    if len(bucket) >= RATE_LIMIT_PER_MIN:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({RATE_LIMIT_PER_MIN}/min). Please wait a moment and try again.",
        )
    bucket.append(now)


# --- SQLite Persistent Archive ---
@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                article_json TEXT NOT NULL,
                review_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )


init_db()


# --- Retry Helper for 503/429 Spikes ---
def run_with_retry(fn, retries: int = 4, delay: int = 3):
    for attempt in range(retries):
        try:
            return fn()
        except errors.APIError as e:
            if any(code in str(e) for code in ("503", "500", "429")) and attempt < retries - 1:
                time.sleep(delay * (attempt + 1))
                continue
            raise


# --- Schemas ---
class ResearchRequest(BaseModel):
    niche: str


class RefineRequest(BaseModel):
    article: ContentPiece
    review: ReviewReport


class ArchiveCreateRequest(BaseModel):
    article: ContentPiece
    review: ReviewReport
    time: Optional[str] = None


class ArchiveItem(BaseModel):
    id: int
    article: ContentPiece
    review: ReviewReport
    time: str


# --- Static & PWA Routes ---
@app.get("/")
def serve_dashboard():
    return FileResponse("static/index.html")


@app.get("/health")
def health_check():
    return {"status": "ok", "model": MODEL_ID, "passcode_required": bool(STUDIO_PASSCODE)}


@app.get("/manifest.json")
def serve_manifest():
    return FileResponse("static/manifest.json", media_type="application/manifest+json")


@app.get("/sw.js")
def serve_service_worker():
    return FileResponse("static/sw.js", media_type="application/javascript")


# --- AI Agent Endpoints (Protected + Rate Limited) ---
@app.post("/api/research", response_model=TopicReport, dependencies=[Depends(check_access_and_rate_limit)])
def api_research(req: ResearchRequest):
    niche = req.niche.strip()
    if not niche:
        raise HTTPException(status_code=400, detail="Niche cannot be empty.")

    try:
        # Step 1: Try live Google Search grounding to gather real, current trends
        raw_research = None
        try:
            search_res = run_with_retry(
                lambda: client.models.generate_content(
                    model=MODEL_ID,
                    contents=(
                        f"Search the web for 3 real, current trending topics or news stories in '{niche}'. "
                        "For each trend, note what it is and why it matters right now."
                    ),
                    config=types.GenerateContentConfig(
                        tools=[types.Tool(google_search=types.GoogleSearch())],
                    ),
                )
            )
            raw_research = search_res.text
        except Exception:
            # Graceful fallback if search grounding is unavailable/rate-limited on your tier
            raw_research = None

        # Step 2: Parse into strict Pydantic TopicReport schema
        prompt = (
            f"Extract 3 crisp, distinct trending topics for '{niche}' from these live search notes:\n\n{raw_research}"
            if raw_research
            else f"Find 3 trending, high-impact topics for '{niche}'."
        )

        response = run_with_retry(
            lambda: client.models.generate_content(
                model=MODEL_ID,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=TopicReport,
                    system_instruction="You are a trend analyst producing structured, specific, timely topics.",
                ),
            )
        )
        return response.parsed
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/write", response_model=ContentPiece, dependencies=[Depends(check_access_and_rate_limit)])
def api_write(topic: Topic):
    try:
        return run_with_retry(lambda: writer.write_article(topic))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/review", response_model=ReviewReport, dependencies=[Depends(check_access_and_rate_limit)])
def api_review(article: ContentPiece):
    try:
        return run_with_retry(lambda: reviewer.review_article(article))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/refine", response_model=ContentPiece, dependencies=[Depends(check_access_and_rate_limit)])
def api_refine(req: RefineRequest):
    try:
        return run_with_retry(lambda: writer.refine_article(req.article, req.review))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- Persistent Database Archive Endpoints ---
@app.get("/api/archive", response_model=List[ArchiveItem], dependencies=[Depends(check_access_and_rate_limit)])
def list_archive():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, article_json, review_json, created_at FROM archive ORDER BY id DESC"
        ).fetchall()
    return [
        ArchiveItem(
            id=r["id"],
            article=ContentPiece(**json.loads(r["article_json"])),
            review=ReviewReport(**json.loads(r["review_json"])),
            time=r["created_at"],
        )
        for r in rows
    ]


@app.post("/api/archive", response_model=ArchiveItem, dependencies=[Depends(check_access_and_rate_limit)])
def create_archive(req: ArchiveCreateRequest):
    created_at = req.time or time.strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO archive (title, article_json, review_json, created_at) VALUES (?, ?, ?, ?)",
            (
                req.article.title,
                req.article.model_dump_json(),
                req.review.model_dump_json(),
                created_at,
            ),
        )
        new_id = cur.lastrowid
    return ArchiveItem(id=new_id, article=req.article, review=req.review, time=created_at)


@app.delete("/api/archive/{item_id}", dependencies=[Depends(check_access_and_rate_limit)])
def delete_archive_item(item_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM archive WHERE id = ?", (item_id,))
    return {"deleted": item_id}


@app.delete("/api/archive", dependencies=[Depends(check_access_and_rate_limit)])
def clear_archive_db():
    with get_db() as conn:
        conn.execute("DELETE FROM archive")
    return {"cleared": True}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)