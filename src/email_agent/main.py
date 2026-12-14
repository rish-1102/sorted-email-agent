"""Command line entry point.

  python -m email_agent triage --since 2026-11-14          # read mailbox, sort, summarize, save drafts
  python -m email_agent triage --eml-dir samples/inbox --no-mailbox-drafts
  python -m email_agent ask "What did finance say about the Q4 budget?"
"""
from __future__ import annotations

import argparse
import logging
from datetime import date, datetime, timedelta
from pathlib import Path

from .config import Settings


def _parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def cmd_triage(args, settings: Settings) -> None:
    from .graph import Deps, make_graph
    from .llm import build_llm, build_text_llm

    since = args.since or (date.today() - timedelta(days=args.days))
    deps = Deps(settings=settings, json_llm=build_llm(settings), text_llm=build_text_llm(settings),
                since=since, eml_dir=Path(args.eml_dir) if args.eml_dir else None,
                unread_only=args.unread_only,
                save_to_mailbox=settings.save_drafts_to_mailbox and not args.no_mailbox_drafts and not args.eml_dir)
    result = make_graph(deps).invoke({})
    print(f"\nDigest written to: {result['report_path']}")
    print(f"Drafts created: {len(result.get('drafts', []))} (copies in {settings.output_dir / 'drafts'})")
    if result.get("overview"):
        print("\n" + result["overview"])


def cmd_ask(args, settings: Settings) -> None:
    from . import prompts
    from .llm import build_text_llm, invoke_text
    from .rag import EmailVectorStore, format_context

    index = settings.output_dir / "index"
    if not (index / "chunks.json").exists():
        raise SystemExit("No index yet. Run `triage` first.")
    store = EmailVectorStore.load(index, settings)
    hits = [c for c, _ in store.search(args.question, k=6)]
    if not hits:
        print("I could not find this in your emails.")
        return
    ctx = format_context(hits, 8000)
    print(invoke_text(build_text_llm(settings), prompts.ASK_SYSTEM, f"<context>\n{ctx}\n</context>\n\nQuestion: {args.question}"))


def cmd_serve(args, settings: Settings) -> None:
    import uvicorn

    uvicorn.run("email_agent.api:app", host=args.host, port=args.port, reload=args.reload)


def main() -> None:
    p = argparse.ArgumentParser(prog="email_agent", description="LangGraph + RAG email triage agent (gpt-oss-120b)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("triage", help="Sort, summarize and draft replies")
    t.add_argument("--since", type=_parse_date, help="YYYY-MM-DD (default: today minus --days)")
    t.add_argument("--days", type=int, default=7, help="look back this many days (default 7)")
    t.add_argument("--unread-only", action="store_true")
    t.add_argument("--eml-dir", help="read .eml files from a folder instead of IMAP")
    t.add_argument("--no-mailbox-drafts", action="store_true", help="only write drafts to output/drafts, not to the mailbox")
    t.add_argument("--output", help="output folder (default from OUTPUT_DIR or ./output)")

    a = sub.add_parser("ask", help="Ask a question answered only from your indexed emails")
    a.add_argument("question")
    a.add_argument("--output", help="output folder holding the index")

    w = sub.add_parser("serve", help="Start the web app (frontend + API)")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=8000)
    w.add_argument("--reload", action="store_true", help="restart automatically when code changes")

    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2", "httpcore", "openai", "huggingface_hub", "fastembed"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    settings = Settings()
    if getattr(args, "output", None):
        settings.output_dir = Path(args.output)
    {"triage": cmd_triage, "ask": cmd_ask, "serve": cmd_serve}[args.cmd](args, settings)


if __name__ == "__main__":
    main()
