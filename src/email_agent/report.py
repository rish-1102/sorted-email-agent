"""Write the inbox digest (Markdown for reading, JSON for other tools)."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .models import Draft, EmailAnalysis, EmailRecord

ICON = {"priority": "🔴 PRIORITY", "important": "🟠 IMPORTANT", "fyi": "🔵 FYI", "discard": "⚪ CAN DISCARD"}


def write_report(out_dir: Path, ordered: list[EmailRecord], analyses: dict[str, EmailAnalysis],
                 drafts: list[Draft], overview: str, errors: list[str]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    drafts_by_email = {d.email_id: d for d in drafts}
    counts = {c: sum(1 for a in analyses.values() if a.category == c) for c in ICON}
    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    md = [f"# Inbox digest ({now})", "",
          f"**{len(ordered)} emails** — {counts['priority']} priority · {counts['important']} important · "
          f"{counts['fyi']} FYI · {counts['discard']} can discard · {len(drafts)} reply drafts created", ""]
    if overview:
        md += ["## Overview", "", overview, ""]
    if errors:
        md += ["## Problems during the run", ""] + [f"- {e}" for e in errors] + [""]

    current = None
    for i, e in enumerate(ordered, 1):
        a = analyses[e.id]
        if a.category != current:
            current = a.category
            md += [f"## {ICON[current]}", ""]
        md += [f"### [#{i}] {e.subject or '(no subject)'}",
               f"- **From:** {e.from_name} <{e.from_addr}> · **Date:** {e.date}",
               f"- **Priority score:** {a.priority_score}/5" + (f" · **Deadline:** {a.deadline}" if a.deadline else ""),
               f"- **Summary:** {a.summary}",
               f"- **Why:** {a.reason}"]
        if a.evidence:
            md.append("- **Evidence:** " + " · ".join(f"“{q}”" for q in a.evidence))
        if not a.grounded:
            md.append("- ⚠️ **Check manually:** the model's reasoning could not be fully verified against the email text"
                      + (f" (unverified: {'; '.join(a.unverified_evidence)})" if a.unverified_evidence else ""))
        if a.action_items:
            md.append("- **Action items:** " + "; ".join(a.action_items))
        for att in e.attachments:
            md.append(f"- 📎 **{att.filename}** ({att.size_bytes // 1024} KB, {att.extraction_method}): "
                      f"{att.summary or att.error or 'no readable text'}")
        d = drafts_by_email.get(e.id)
        if d:
            md += [f"- ✉️ **Draft reply saved** → To: {', '.join(d.to) or '(empty — you choose)'} · {d.recipient_note}"]
            if d.missing_info:
                md.append("  - Fill in before sending: " + "; ".join(d.missing_info))
            md += ["", "  ```text", *("  " + ln for ln in f"Subject: {d.subject}\n\n{d.body}".splitlines()), "  ```"]
        md.append("")

    md_path = out_dir / "digest.md"
    md_path.write_text("\n".join(md), encoding="utf-8")

    data = {
        "generated_at": now, "counts": counts, "overview": overview, "errors": errors,
        "emails": [{
            "rank": i, "id": e.id, "subject": e.subject, "from": e.from_addr, "from_name": e.from_name, "date": e.date,
            **analyses[e.id].model_dump(),
            "attachments": [{"filename": a.filename, "method": a.extraction_method, "summary": a.summary, "error": a.error}
                            for a in e.attachments],
            "draft": drafts_by_email[e.id].model_dump() if e.id in drafts_by_email else None,
        } for i, e in enumerate(ordered, 1)],
    }
    (out_dir / "digest.json").write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return md_path
