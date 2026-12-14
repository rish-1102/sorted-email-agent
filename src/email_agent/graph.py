"""LangGraph workflow:

fetch_emails -> summarize_attachments -> build_index -> analyze_emails --(any reply needed?)--> draft_replies -> save_drafts -> write_report
                                                                     \\----------------------------------------------------------> write_report
"""
from __future__ import annotations

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Optional, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.graph import END, START, StateGraph

from . import prompts
from .config import Settings
from .email_client import fetch_imap, load_eml_dir, save_drafts
from .llm import invoke_json, invoke_text
from .models import CATEGORY_ORDER, Draft, DraftReply, EmailAnalysis, EmailRecord
from .rag import EmailVectorStore, format_context
from .report import write_report

log = logging.getLogger(__name__)

NOREPLY_RE = re.compile(r"(no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer-daemon|notifications?@|bounce)", re.I)
SINGLE_CALL_CHARS = 12_000
MAP_CHUNK_CHARS = 8_000
MAX_MAP_CHUNKS = 15


class AgentState(TypedDict, total=False):
    emails: list[EmailRecord]
    analyses: dict[str, EmailAnalysis]
    drafts: list[Draft]
    overview: str
    report_path: str
    errors: list[str]


@dataclass
class Deps:
    settings: Settings
    json_llm: BaseChatModel
    text_llm: BaseChatModel
    since: Optional[date] = None
    eml_dir: Optional[Path] = None
    unread_only: bool = False
    save_to_mailbox: bool = True
    store: Optional[EmailVectorStore] = None
    progress: Optional[Callable[..., None]] = None   # progress(stage, done=None, total=None)


# ---------------- helpers ----------------

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def is_automated(e: EmailRecord) -> bool:
    h = e.headers
    return bool(NOREPLY_RE.search(e.from_addr) or "List-Unsubscribe" in h or "List-Id" in h
                or h.get("Precedence", "").lower() in {"bulk", "list", "junk"}
                or h.get("Auto-Submitted", "no").lower() != "no")


def is_vip(e: EmailRecord, vips: list[str]) -> bool:
    return any(e.from_addr == v or (v.startswith("@") and e.from_addr.endswith(v)) for v in vips)


def email_block(e: EmailRecord, max_body: int = 8000) -> str:
    return (f"<email>\nFrom: {e.from_name} <{e.from_addr}>\nReply-To: {', '.join(e.reply_to) or '-'}\n"
            f"To: {', '.join(e.to)}\nCc: {', '.join(e.cc) or '-'}\nDate: {e.date}\nSubject: {e.subject}\n"
            f"Automated/bulk headers: {'yes' if is_automated(e) else 'no'}\n\n{e.body[:max_body]}\n</email>")


def attachments_block(e: EmailRecord) -> str:
    if not e.attachments:
        return "<attachments>none</attachments>"
    lines = []
    for a in e.attachments:
        info = a.summary or ("(could not be read: " + (a.error or a.extraction_method) + ")")
        lines.append(f"- {a.filename} [{a.content_type}, {a.size_bytes // 1024} KB, {a.extraction_method}]: {info}")
    return "<attachments>\n" + "\n".join(lines) + "\n</attachments>"


def verify_evidence(analysis: EmailAnalysis, e: EmailRecord) -> EmailAnalysis:
    """Anti-hallucination check: every evidence quote must literally appear in the email or its attachments."""
    haystack = _norm(" ".join([e.subject, e.body] + [a.text for a in e.attachments]))
    verified, unverified = [], []
    for q in analysis.evidence:
        (verified if _norm(q.strip('"\'')) and _norm(q.strip('"\'')) in haystack else unverified).append(q)
    analysis.evidence, analysis.unverified_evidence = verified, unverified
    analysis.grounded = not unverified and (bool(verified) or analysis.category in ("fyi", "discard"))
    if analysis.deadline and _norm(analysis.deadline) not in haystack:
        # keep deadline only if its text is actually present
        analysis.unverified_evidence.append(f"deadline: {analysis.deadline}")
        analysis.deadline = None
        analysis.grounded = False
    return analysis


def _ts(e: EmailRecord) -> float:
    try:
        return parsedate_to_datetime(e.date).timestamp()
    except Exception:
        return 0.0


def _pmap(fn, items, workers: int, label: str = "", on_progress: Optional[Callable[[int, int], None]] = None):
    """Run fn over items in parallel threads, logging progress so long runs don't look stuck."""
    items = list(items)
    done = {"n": 0}
    lock = threading.Lock()

    def wrapped(item):
        result = fn(item)
        with lock:
            done["n"] += 1
            if label:
                log.info("%s: %d/%d done", label, done["n"], len(items))
            if on_progress:
                on_progress(done["n"], len(items))
        return result

    if label and items:
        log.info("%s: %d to do (this can take a while on free API tiers)", label, len(items))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        return list(ex.map(wrapped, items))


# ---------------- nodes ----------------

def make_graph(deps: Deps):
    s = deps.settings

    def report(stage: str, done: Optional[int] = None, total: Optional[int] = None) -> None:
        if deps.progress:
            try:
                deps.progress(stage, done, total)
            except Exception:  # progress reporting must never break the run
                pass

    def tick(stage: str):
        return lambda d, t: report(stage, d, t)

    def fetch_emails(state: AgentState) -> AgentState:
        report("fetch")
        if deps.eml_dir:
            emails = load_eml_dir(deps.eml_dir, s)
        else:
            emails = fetch_imap(s, since=deps.since or date.today(), unread_only=deps.unread_only)
        log.info("Loaded %d emails", len(emails))
        return {"emails": emails, "errors": []}

    def summarize_attachments(state: AgentState) -> AgentState:
        jobs = [a for e in state["emails"] for a in e.attachments if a.text]
        report("attachments", 0, len(jobs))

        def summarize(att):
            try:
                text = att.text
                if len(text) > SINGLE_CALL_CHARS:  # map-reduce for large files
                    parts = [text[i:i + MAP_CHUNK_CHARS] for i in range(0, len(text), MAP_CHUNK_CHARS)][:MAX_MAP_CHUNKS]
                    notes = [invoke_text(deps.text_llm, prompts.ATTACHMENT_CHUNK_SYSTEM,
                                         f"Document: {att.filename} (part {i + 1}/{len(parts)})\n<document>\n{p}\n</document>")
                             for i, p in enumerate(parts)]
                    text = "\n".join(notes)
                att.summary = invoke_text(deps.text_llm, prompts.ATTACHMENT_SYSTEM,
                                          f"Document: {att.filename}\n<attachments>\n{text}\n</attachments>")
            except Exception as ex:
                att.summary, att.error = "", f"summary failed: {ex}"

        _pmap(summarize, jobs, s.llm_max_concurrency, "Summarizing attachments", tick("attachments"))
        return {"emails": state["emails"]}

    def build_index(state: AgentState) -> AgentState:
        report("index")
        deps.store = EmailVectorStore.build(state["emails"], s)
        deps.store.save(s.output_dir / "index")
        return {}

    def analyze_emails(state: AgentState) -> AgentState:
        report("analyze", 0, len(state["emails"]))
        owner = f"Mailbox owner: {s.owner_name or 'not stated'}; role: {s.owner_role or 'not stated'}; address: {s.imap_user or 'not stated'}"

        def analyze(e: EmailRecord):
            related = deps.store.thread_chunks(e.thread_key, e.id)[:3] if deps.store else []
            if deps.store:
                related += [c for c, _ in deps.store.search(f"{e.subject}\n{e.body[:500]}", k=s.rag_top_k, exclude_email=e.id)
                            if c not in related]
            hints = []
            if is_vip(e, s.vip_senders):
                hints.append("Sender is on the owner's VIP list.")
            if is_automated(e):
                hints.append("Headers indicate an automated or bulk message.")
            user = (f"{owner}\n{' '.join(hints)}\n\n{email_block(e)}\n\n{attachments_block(e)}\n\n"
                    f"<related_context>\n{format_context(related, 4000)}\n</related_context>")
            try:
                a = invoke_json(deps.json_llm, prompts.ANALYZE_SYSTEM, user, EmailAnalysis)
            except Exception as ex:
                log.error("Analysis failed for %s: %s", e.subject, ex)
                a = EmailAnalysis(category="important", priority_score=3, summary="(automatic analysis failed - please read)",
                                  reason=f"analysis error: {ex}", grounded=False)
                return e.id, a
            a = verify_evidence(a, e)
            if is_automated(e):
                a.needs_reply = False
            if is_vip(e, s.vip_senders) and CATEGORY_ORDER[a.category] > CATEGORY_ORDER["important"]:
                a.category, a.priority_score = "important", max(a.priority_score, 3)
            return e.id, a

        return {"analyses": dict(_pmap(analyze, state["emails"], s.llm_max_concurrency, "Analyzing emails", tick("analyze")))}

    def route_after_analysis(state: AgentState) -> str:
        return "draft_replies" if any(a.needs_reply for a in state["analyses"].values()) else "write_report"

    def draft_replies(state: AgentState) -> AgentState:
        by_id = {e.id: e for e in state["emails"]}
        candidates_ = [by_id[i] for i, a in state["analyses"].items() if a.needs_reply and a.category != "discard"]
        # One draft per thread: reply to the most recent message (it carries the whole thread in References)
        latest: dict[str, EmailRecord] = {}
        for e in candidates_:
            cur = latest.get(e.thread_key)
            if cur is None or _ts(e) >= _ts(cur):
                latest[e.thread_key] = e
        targets = list(latest.values())
        report("draft", 0, len(targets))
        signer = s.owner_name or "[Your name]"

        def draft(e: EmailRecord) -> Draft:
            related = deps.store.thread_chunks(e.thread_key, e.id)[:3] if deps.store else []
            if deps.store:
                related += [c for c, _ in deps.store.search(e.body[:800], k=s.rag_top_k, exclude_email=e.id) if c not in related]
            user = (f"Owner name for sign-off: {signer}\nOwner role: {s.owner_role or 'not stated'}\n"
                    f"Triage summary: {state['analyses'][e.id].summary}\n\n{email_block(e)}\n\n{attachments_block(e)}\n\n"
                    f"<related_context>\n{format_context(related, 4000)}\n</related_context>")
            subject = e.subject if e.subject.lower().startswith("re:") else f"Re: {e.subject}"
            try:
                r = invoke_json(deps.json_llm, prompts.DRAFT_SYSTEM, user, DraftReply)
            except Exception as ex:
                r = DraftReply(subject=subject, body=f"[Draft generation failed: {ex}]", recipient_confident=False,
                               recipient_reason="draft failed")
            # Recipients come ONLY from the message headers - the model can never invent an address.
            candidates = e.reply_to or ([e.from_addr] if e.from_addr else [])
            own = (s.imap_user or "").lower()
            candidates = [c for c in candidates if c and c != own and not NOREPLY_RE.search(c)]
            if r.recipient_confident and candidates and not is_automated(e):
                to, note = candidates, f"Replying to sender ({r.recipient_reason or 'sender expects a reply'})"
            else:
                to, note = [], f"Recipient left empty - please choose. Reason: {r.recipient_reason or 'not sure who should receive this'}"
            return Draft(email_id=e.id, to=to, subject=subject, body=r.body,  # subject fixed by code
                         in_reply_to=e.message_id, references=e.references,
                         recipient_note=note, missing_info=r.missing_info)

        return {"drafts": _pmap(draft, targets, s.llm_max_concurrency, "Drafting replies", tick("draft"))}

    def save_drafts_node(state: AgentState) -> AgentState:
        report("save")
        try:
            drafts = save_drafts(s, state.get("drafts", []), to_mailbox=deps.save_to_mailbox)
            return {"drafts": drafts}
        except Exception as ex:
            log.error("Saving drafts to mailbox failed: %s", ex)
            drafts = save_drafts(s, state.get("drafts", []), to_mailbox=False)
            return {"drafts": drafts, "errors": state.get("errors", []) + [f"IMAP draft save failed: {ex}"]}

    def write_report_node(state: AgentState) -> AgentState:
        report("report")
        emails, analyses = state["emails"], state.get("analyses", {})
        ordered = sorted(emails, key=lambda e: (CATEGORY_ORDER[analyses[e.id].category], -analyses[e.id].priority_score))
        lines = [f"[#{i}] {analyses[e.id].category.upper()} p{analyses[e.id].priority_score} | {e.from_addr} | "
                 f"{e.subject} | {analyses[e.id].summary} | deadline: {analyses[e.id].deadline or 'none'}"
                 for i, e in enumerate(ordered, 1)]
        overview = ""
        if lines:
            try:
                overview = invoke_text(deps.text_llm, prompts.DIGEST_SYSTEM, "<triage_results>\n" + "\n".join(lines[:150]) + "\n</triage_results>")
            except Exception as ex:
                overview = f"(overview unavailable: {ex})"
        path = write_report(s.output_dir, ordered, analyses, state.get("drafts", []), overview, state.get("errors", []))
        return {"overview": overview, "report_path": str(path)}

    g = StateGraph(AgentState)
    g.add_node("fetch_emails", fetch_emails)
    g.add_node("summarize_attachments", summarize_attachments)
    g.add_node("build_index", build_index)
    g.add_node("analyze_emails", analyze_emails)
    g.add_node("draft_replies", draft_replies)
    g.add_node("save_drafts", save_drafts_node)
    g.add_node("write_report", write_report_node)

    g.add_edge(START, "fetch_emails")
    g.add_edge("fetch_emails", "summarize_attachments")
    g.add_edge("summarize_attachments", "build_index")
    g.add_edge("build_index", "analyze_emails")
    g.add_conditional_edges("analyze_emails", route_after_analysis, ["draft_replies", "write_report"])
    g.add_edge("draft_replies", "save_drafts")
    g.add_edge("save_drafts", "write_report")
    g.add_edge("write_report", END)
    return g.compile()
