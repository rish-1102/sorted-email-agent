"""Offline end-to-end tests: real parsing, OCR, RAG and LangGraph flow, with a scripted fake LLM.

Run:  pytest -q
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from email_agent.config import Settings
from email_agent.graph import Deps, make_graph, verify_evidence
from email_agent.models import EmailAnalysis, EmailRecord

import shutil

needs_ocr = pytest.mark.skipif(
    not (Settings().enable_ocr and (Settings().tesseract_cmd or shutil.which("tesseract"))),
    reason="OCR turned off or Tesseract not installed")

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples" / "inbox"


class ScriptedLLM(BaseChatModel):
    """Returns plausible answers chosen from keywords in the prompt (stands in for gpt-oss-120b)."""

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        system, user = messages[0].content, messages[-1].content
        email_part = user.split("<email>")[1].split("</email>")[0] if "<email>" in user else user
        if "triage assistant" in system:
            out = self._analysis(email_part)
        elif "draft reply emails" in system:
            confident = "From: Jordan Lee" not in email_part
            out = json.dumps({"subject": "Re: reply", "body": "Hi,\n\nThanks for your email. [CONFIRM: details]\n\nAlex",
                              "recipient_confident": confident,
                              "recipient_reason": "sender asked directly" if confident else "request is to contact someone else",
                              "missing_info": ["details"]})
        else:
            out = "Summary of the provided content."
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=out))])

    @staticmethod
    def _analysis(user: str) -> str:
        def a(cat, score, ev, reply=False, deadline=None):
            return json.dumps({"category": cat, "priority_score": score, "summary": "s", "reason": "r",
                               "evidence": ev, "needs_reply": reply, "deadline": deadline, "action_items": []})
        if "Q4 hiring plan" in user:
            return a("priority", 5, ["approve the Q4 hiring plan"], True, "by Wednesday 19 Nov")
        if "Contract renewal" in user:
            return a("priority", 4, ["Let us know if you want to proceed"], True)
        if "Intro request" in user:
            return a("important", 3, ["introduce me to whoever handles procurement"], True)
        if "Black Friday" in user or "prize" in user:
            return a("discard", 1, [], True)   # model wrongly says reply -> code must block it (automated)
        if "sign-in" in user:
            return a("important", 4, ["this text is NOT in the email"])  # fabricated quote
        return a("fyi", 2, [])


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    subprocess.run([sys.executable, str(ROOT / "samples" / "make_samples.py")], check=True)
    out = tmp_path_factory.mktemp("out")
    s = Settings()
    s.output_dir, s.embedding_backend, s.imap_user = out, "tfidf", "alex@example.com"
    s.owner_name, s.vip_senders = "Alex", []
    s.enable_ocr = bool(s.enable_ocr and (s.tesseract_cmd or shutil.which("tesseract")))
    llm = ScriptedLLM()
    deps = Deps(settings=s, json_llm=llm, text_llm=llm, eml_dir=SAMPLES, save_to_mailbox=False)
    return make_graph(deps).invoke({}), out


def test_attachments_extracted(result):
    state, _ = result
    atts = {a.filename: a for e in state["emails"] for a in e.attachments}
    assert "USD 48,000" in atts["renewal_terms.pdf"].text
    assert atts["renewal_terms.pdf"].summary


@needs_ocr
def test_image_ocr(result):
    state, _ = result
    atts = {a.filename: a for e in state["emails"] for a in e.attachments}
    assert "3 December" in atts["whiteboard.png"].text      # Tesseract OCR from an image
    assert atts["whiteboard.png"].extraction_method == "image-ocr"


def test_sorted_and_grounded(result):
    state, out = result
    data = json.loads((out / "digest.json").read_text())
    cats = [e["category"] for e in data["emails"]]
    order = {"priority": 0, "important": 1, "fyi": 2, "discard": 3}
    assert cats == sorted(cats, key=order.get)
    signin = next(e for e in data["emails"] if "sign-in" in e["subject"])
    assert signin["grounded"] is False and signin["evidence"] == []
    hiring = next(e for e in data["emails"] if e["subject"].startswith("Need your approval"))
    assert hiring["deadline"] is None or hiring["deadline"] in "by Wednesday 19 Nov"


def test_drafts_and_recipients(result):
    state, out = result
    drafts = {d.email_id: d for d in state["drafts"]}
    # sample1 + sample8 are one thread -> a single draft, replying to the latest message
    assert "<sample1@example.com>" not in drafts
    assert drafts["<sample8@example.com>"].to == ["maria.gomez@example.com"]
    assert drafts["<sample7@example.com>"].to == []                 # unsure -> user decides
    assert "<sample3@example.com>" not in drafts                     # marketing never gets a draft
    assert "<sample9@example.com>" not in drafts
    d1 = drafts["<sample8@example.com>"]
    assert d1.in_reply_to == "<sample8@example.com>" and "<sample1@example.com>" in d1.references
    assert len(list((out / "drafts").glob("*.eml"))) == len(drafts)
    assert d1.subject == "Re: Need your approval on Q4 hiring plan by Wednesday"
    assert (out / "digest.md").exists()


def test_verify_evidence_drops_invented_deadline():
    e = EmailRecord(id="x", subject="Hello", body="Please send the report soon.")
    a = EmailAnalysis(category="priority", priority_score=5, summary="s", reason="r",
                      evidence=["send the report soon"], deadline="by Monday 9am")
    a = verify_evidence(a, e)
    assert a.deadline is None and not a.grounded


def test_ocr_off_skips_images():
    from email_agent.attachments import extract_attachment
    s = Settings()
    s.enable_ocr = False
    att = extract_attachment("photo.png", "image/png", b"not really an image", s)
    assert att.extraction_method == "skipped" and "OCR is turned off" in att.error


@needs_ocr
def test_scanned_pdf_ocr():
    import io
    import pymupdf
    from PIL import Image, ImageDraw, ImageFont
    from email_agent.attachments import extract_attachment

    img = Image.new("RGB", (1200, 300), "white")
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 40)
    except OSError:
        font = ImageFont.load_default()
    ImageDraw.Draw(img).text((40, 100), "Invoice total 1250 EUR due 5 December", fill="black", font=font)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=150)
    page.insert_image(page.rect, stream=buf.getvalue())   # image only -> no text layer
    att = extract_attachment("scan.pdf", "application/pdf", doc.tobytes(), Settings())
    assert att.extraction_method == "pdf-ocr"
    assert "1250" in att.text


def test_rate_limit_waits_and_retries(monkeypatch):
    import email_agent.llm as llm_mod

    class RateLimitError(Exception):
        status_code = 429

    calls, sleeps = {"n": 0}, []

    class Flaky(ScriptedLLM):
        def invoke(self, messages, *a, **k):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise RateLimitError("Rate limit reached ... Please try again in 12.7875s.")
            return AIMessage(content="ok")

    monkeypatch.setattr(llm_mod.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(llm_mod, "_pause_until", 0.0)
    assert llm_mod.invoke_text(Flaky(), "sys", "user") == "ok"
    assert calls["n"] == 3 and sleeps and max(sleeps) <= 14.5
    assert llm_mod._retry_after_seconds(Exception("try again in 1m2.5s"), 0) == 63.5
    assert llm_mod._retry_after_seconds(Exception("try again in 450ms"), 0) == 1.45
