"""Settings loaded from environment variables / .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None or val == "":
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _list(name: str) -> list[str]:
    raw = os.getenv(name, "")
    return [x.strip().lower() for x in raw.split(",") if x.strip()]


@dataclass
class Settings:
    # ---- LLM (any OpenAI-compatible endpoint serving gpt-oss-120b) ----
    llm_base_url: str = field(default_factory=lambda: os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1"))
    llm_api_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "openai/gpt-oss-120b"))
    llm_reasoning_effort: str = field(default_factory=lambda: os.getenv("LLM_REASONING_EFFORT", ""))  # low|medium|high or empty
    llm_json_mode: bool = field(default_factory=lambda: _bool("LLM_JSON_MODE", True))
    llm_max_concurrency: int = field(default_factory=lambda: int(os.getenv("LLM_MAX_CONCURRENCY", "1")))

    # ---- Mailbox (IMAP works with Gmail, Outlook/Office365, Yahoo, Zoho, etc.) ----
    imap_host: str = field(default_factory=lambda: os.getenv("IMAP_HOST", "imap.gmail.com"))
    imap_port: int = field(default_factory=lambda: int(os.getenv("IMAP_PORT", "993")))
    imap_user: str = field(default_factory=lambda: os.getenv("IMAP_USER", ""))
    imap_password: str = field(default_factory=lambda: os.getenv("IMAP_PASSWORD", ""))  # use an app password
    imap_inbox: str = field(default_factory=lambda: os.getenv("IMAP_INBOX", "INBOX"))
    imap_drafts_folder: str = field(default_factory=lambda: os.getenv("IMAP_DRAFTS_FOLDER", ""))  # auto-detect if empty
    max_emails: int = field(default_factory=lambda: int(os.getenv("MAX_EMAILS", "500")))

    # ---- About the mailbox owner (helps the model judge importance) ----
    owner_name: str = field(default_factory=lambda: os.getenv("OWNER_NAME", ""))
    owner_role: str = field(default_factory=lambda: os.getenv("OWNER_ROLE", ""))
    vip_senders: list[str] = field(default_factory=lambda: _list("VIP_SENDERS"))  # emails or @domains

    # ---- Attachments / OCR ----
    enable_ocr: bool = field(default_factory=lambda: _bool("ENABLE_OCR", True))  # false = skip photos & scanned PDFs
    tesseract_cmd: str = field(default_factory=lambda: os.getenv("TESSERACT_CMD", ""))  # path if not on PATH
    ocr_languages: str = field(default_factory=lambda: os.getenv("OCR_LANGUAGES", "eng"))
    max_attachment_chars: int = field(default_factory=lambda: int(os.getenv("MAX_ATTACHMENT_CHARS", "200000")))
    max_pdf_pages_ocr: int = field(default_factory=lambda: int(os.getenv("MAX_PDF_PAGES_OCR", "30")))

    # ---- RAG ----
    embedding_backend: str = field(default_factory=lambda: os.getenv("EMBEDDING_BACKEND", "fastembed"))  # fastembed|tfidf
    embedding_model: str = field(default_factory=lambda: os.getenv("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5"))
    model_cache_dir: str = field(default_factory=lambda: os.getenv("MODEL_CACHE_DIR", "models_cache"))
    rag_top_k: int = field(default_factory=lambda: int(os.getenv("RAG_TOP_K", "4")))

    # ---- Output ----
    output_dir: Path = field(default_factory=lambda: Path(os.getenv("OUTPUT_DIR", "output")))
    save_drafts_to_mailbox: bool = field(default_factory=lambda: _bool("SAVE_DRAFTS_TO_MAILBOX", True))

    def validate_llm(self) -> None:
        if not self.llm_api_key:
            raise SystemExit("LLM_API_KEY is not set. Copy .env.example to .env and fill it in.")

    def validate_imap(self) -> None:
        if not (self.imap_user and self.imap_password):
            raise SystemExit("IMAP_USER / IMAP_PASSWORD are not set (or use --eml-dir for local files).")
