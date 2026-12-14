"""Web API + frontend server.

    uvicorn email_agent.api:app --reload          (local)
    python -m email_agent serve                    (same thing)

A triage run takes minutes, so it runs as a background job:
    POST /api/jobs            -> {"job_id"}
    GET  /api/jobs/{id}       -> status, current stage, progress, result when done
    POST /api/jobs/{id}/ask   -> answer a question from the indexed emails
Credentials sent by the browser live only in memory for the job and are never written to disk or logs.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import imaplib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import llm as llm_mod
from . import prompts
from .config import Settings
from .email_client import build_mime
from .models import Draft

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = Path(__file__).resolve().parent / "web"
SAMPLES_DIR = ROOT / "samples" / "inbox"

PUBLIC_MAX_EMAILS = int(os.getenv("PUBLIC_MAX_EMAILS", "50"))
MAX_PARALLEL_JOBS = int(os.getenv("MAX_PARALLEL_JOBS", "1"))
MAX_QUEUED_JOBS = int(os.getenv("MAX_QUEUED_JOBS", "5"))
JOB_TTL_SECONDS = int(os.getenv("JOB_TTL_SECONDS", "3600"))
# Which modes may use the server's own LLM_API_KEY when the visitor gives none ("demo", "gmail").
SERVER_KEY_MODES = {m.strip() for m in os.getenv("SERVER_KEY_MODES", "demo").split(",") if m.strip()}
GITHUB_URL = os.getenv("GITHUB_URL", "")

STAGES = ["fetch", "attachments", "index", "analyze", "draft", "save", "report"]


# ---------------- request / job models ----------------

class JobRequest(BaseModel):
    mode: Literal["demo", "gmail"] = "demo"
    llm_api_key: str = ""
    imap_user: str = ""
    imap_password: str = ""
    imap_host: str = "imap.gmail.com"
    days: int = Field(default=7, ge=1, le=30)
    unread_only: bool = False
    save_to_gmail: bool = False
    owner_name: str = ""
    owner_role: str = ""


class AskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=500)


@dataclass
class Job:
    id: str
    mode: str
    created: float = field(default_factory=time.time)
    status: str = "queued"          # queued | running | done | error
    stage: str = ""
    done: Optional[int] = None
    total: Optional[int] = None
    note: str = ""
    error: str = ""
    result: Optional[dict] = None
    out_dir: Optional[Path] = None
    llm_key: str = ""               # kept only for the "ask" feature, dropped when the job expires
    settings: Optional[Settings] = None
    store: object = None

    def public(self, position: int) -> dict:
        return {"job_id": self.id, "mode": self.mode, "status": self.status, "stage": self.stage,
                "stages": STAGES, "done": self.done, "total": self.total, "note": self.note,
                "queue_position": position, "error": self.error, "result": self.result}


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()
EXECUTOR = ThreadPoolExecutor(max_workers=MAX_PARALLEL_JOBS)


def _running_jobs() -> list[Job]:
    with JOBS_LOCK:
        return [j for j in JOBS.values() if j.status == "running"]


def _on_rate_limit(delay: float) -> None:
    for j in _running_jobs():
        j.note = f"Waiting {delay:.0f}s for the model's free-tier limit"


llm_mod.rate_limit_listeners.append(_on_rate_limit)


def _cleanup() -> None:
    now = time.time()
    with JOBS_LOCK:
        expired = [k for k, j in JOBS.items() if now - j.created > JOB_TTL_SECONDS and j.status in ("done", "error")]
        for k in expired:
            j = JOBS.pop(k)
            if j.out_dir:
                shutil.rmtree(j.out_dir, ignore_errors=True)


def _queue_position(job: Job) -> int:
    with JOBS_LOCK:
        queued = sorted((j for j in JOBS.values() if j.status == "queued"), key=lambda j: j.created)
    return next((i + 1 for i, j in enumerate(queued) if j.id == job.id), 0)


def _ensure_samples() -> None:
    if not any(SAMPLES_DIR.glob("*.eml")):
        import runpy
        runpy.run_path(str(ROOT / "samples" / "make_samples.py"), run_name="__main__")


def _friendly_error(e: Exception) -> str:
    text = str(e)
    low = text.lower()
    if isinstance(e, imaplib.IMAP4.error) or "authenticationfailed" in low or "invalid credentials" in low:
        return ("Gmail rejected the sign-in. Use your full Gmail address and a 16-letter App Password "
                "(myaccount.google.com/apppasswords), not your normal password.")
    if "401" in text or "invalid api key" in low or "invalid_api_key" in low:
        return "The model provider rejected the API key. Check the key and try again."
    if "getaddrinfo" in low or "timed out" in low or "unreachable" in low:
        return "The server could not reach the mail or model service. Try again in a minute."
    return f"The run stopped: {text[:300]}"


# ---------------- the job itself ----------------

def _build_settings(req: JobRequest, out_dir: Path, key: str) -> Settings:
    s = Settings()
    s.llm_api_key = key
    s.output_dir = out_dir
    s.max_emails = min(s.max_emails, PUBLIC_MAX_EMAILS)
    if req.mode == "demo":
        s.imap_user, s.imap_password = "alex@example.com", ""
        s.owner_name, s.owner_role, s.vip_senders = "Alex", "Engineering manager", []
    else:
        s.imap_host = req.imap_host or "imap.gmail.com"
        s.imap_user, s.imap_password = req.imap_user.strip(), req.imap_password
        s.owner_name = req.owner_name.strip() or s.owner_name
        s.owner_role = req.owner_role.strip() or s.owner_role
    return s


def _run_job(job: Job, req: JobRequest) -> None:
    from .graph import Deps, make_graph

    job.status, job.stage = "running", "fetch"
    try:
        settings = job.settings
        deps = Deps(
            settings=settings,
            json_llm=llm_mod.build_llm(settings),
            text_llm=llm_mod.build_text_llm(settings),
            since=date.today() - timedelta(days=req.days),
            eml_dir=SAMPLES_DIR if req.mode == "demo" else None,
            unread_only=req.unread_only,
            save_to_mailbox=req.mode == "gmail" and req.save_to_gmail,
        )

        def progress(stage, done=None, total=None):
            if stage != job.stage:
                job.note = ""
            job.stage, job.done, job.total = stage, done, total

        deps.progress = progress
        final = make_graph(deps).invoke({})
        import json
        job.result = json.loads((job.out_dir / "digest.json").read_text(encoding="utf-8"))
        job.result["errors"] = final.get("errors", [])
        job.result["saved_to_gmail"] = deps.save_to_mailbox
        job.store = deps.store
        job.status, job.stage, job.note = "done", "report", ""
    except Exception as e:  # report a readable message to the browser
        log.exception("Job %s failed", job.id)
        job.status, job.error = "error", _friendly_error(e)
    finally:
        if job.settings:
            job.settings.imap_password = ""   # never keep the mailbox password after the run


# ---------------- app ----------------

app = FastAPI(title="Email Triage Agent", docs_url="/api/docs", openapi_url="/api/openapi.json")


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/config")
def config():
    server_key = bool(Settings().llm_api_key)
    return {
        "server_key_modes": sorted(SERVER_KEY_MODES) if server_key else [],
        "max_emails": PUBLIC_MAX_EMAILS,
        "model": Settings().llm_model,
        "github_url": GITHUB_URL,
    }


@app.post("/api/jobs")
def create_job(req: JobRequest):
    _cleanup()
    key = req.llm_api_key.strip() or (Settings().llm_api_key if req.mode in SERVER_KEY_MODES else "")
    if not key:
        raise HTTPException(400, "Add a Groq API key to run this. Get a free one at console.groq.com/keys.")
    if req.mode == "gmail" and not (req.imap_user.strip() and req.imap_password.strip()):
        raise HTTPException(400, "Enter your Gmail address and an App Password.")
    if req.mode == "gmail" and not re.fullmatch(r"[A-Za-z0-9.-]+", req.imap_host or ""):
        raise HTTPException(400, "The mail server name is not valid.")
    with JOBS_LOCK:
        waiting = sum(1 for j in JOBS.values() if j.status in ("queued", "running"))
    if waiting >= MAX_PARALLEL_JOBS + MAX_QUEUED_JOBS:
        raise HTTPException(429, "The server is busy with other runs. Try again in a few minutes.")
    if req.mode == "demo":
        _ensure_samples()

    job = Job(id=secrets.token_urlsafe(12), mode=req.mode)
    job.out_dir = Path(tempfile.mkdtemp(prefix="triage_"))
    job.llm_key = key
    job.settings = _build_settings(req, job.out_dir, key)
    with JOBS_LOCK:
        JOBS[job.id] = job
    EXECUTOR.submit(_run_job, job, req)
    return {"job_id": job.id}


def _get(job_id: str) -> Job:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "This run has expired or does not exist. Start a new one.")
    return job


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    job = _get(job_id)
    return job.public(_queue_position(job))


@app.get("/api/jobs/{job_id}/digest.md")
def digest_md(job_id: str):
    job = _get(job_id)
    path = job.out_dir / "digest.md" if job.out_dir else None
    if job.status != "done" or not path or not path.exists():
        raise HTTPException(409, "The digest is not ready yet.")
    return FileResponse(path, media_type="text/markdown", filename="inbox-digest.md")


@app.get("/api/jobs/{job_id}/drafts/{rank}.eml")
def draft_eml(job_id: str, rank: int):
    job = _get(job_id)
    email = next((e for e in (job.result or {}).get("emails", []) if e["rank"] == rank and e.get("draft")), None)
    if not email:
        raise HTTPException(404, "No draft for this email.")
    d = Draft(**email["draft"])
    sender = job.settings.imap_user if job.settings else ""
    data = build_mime(d, sender).as_bytes()
    return Response(data, media_type="message/rfc822",
                    headers={"Content-Disposition": f'attachment; filename="reply-{rank}.eml"'})


@app.post("/api/jobs/{job_id}/ask")
def ask(job_id: str, body: AskRequest):
    from .rag import format_context

    job = _get(job_id)
    if job.status != "done" or job.store is None:
        raise HTTPException(409, "Ask questions after the run has finished.")
    hits = [c for c, _ in job.store.search(body.question, k=6)]
    if not hits:
        return {"answer": "I could not find this in your emails.", "sources": []}
    ctx = format_context(hits, 8000)
    answer = llm_mod.invoke_text(llm_mod.build_text_llm(job.settings), prompts.ASK_SYSTEM,
                                 f"<context>\n{ctx}\n</context>\n\nQuestion: {body.question}")
    sources = [{"ref": f"C{i}", "subject": c.subject, "from": c.sender, "source": c.source}
               for i, c in enumerate(hits, 1)]
    return {"answer": answer, "sources": sources}


@app.get("/robots.txt", include_in_schema=False)
def robots():
    return PlainTextResponse("User-agent: *\nAllow: /\n")


# The frontend (index.html, app.js, styles.css) is served from the same origin as the API.
app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
