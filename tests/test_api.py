"""Web API test: runs the demo inbox through the real graph with the scripted fake LLM."""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import email_agent.api as api_mod
import email_agent.llm as llm_mod
from test_offline import ScriptedLLM


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_mod, "build_llm", lambda s: ScriptedLLM())
    monkeypatch.setattr(llm_mod, "build_text_llm", lambda s: ScriptedLLM())
    monkeypatch.setenv("EMBEDDING_BACKEND", "tfidf")
    monkeypatch.setenv("LLM_API_KEY", "")
    return TestClient(api_mod.app)


def wait_for(client, job_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "error"):
            return job
        time.sleep(0.2)
    raise AssertionError("job did not finish")


def test_frontend_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Sorted" in r.text
    assert client.get("/app.js").status_code == 200


def test_key_required_without_server_key(client):
    r = client.post("/api/jobs", json={"mode": "demo"})
    assert r.status_code == 400 and "Groq API key" in r.json()["detail"]


def test_gmail_needs_credentials(client):
    r = client.post("/api/jobs", json={"mode": "gmail", "llm_api_key": "k"})
    assert r.status_code == 400


def test_demo_run_end_to_end(client):
    job_id = client.post("/api/jobs", json={"mode": "demo", "llm_api_key": "fake"}).json()["job_id"]
    job = wait_for(client, job_id)
    assert job["status"] == "done", job["error"]
    res = job["result"]
    assert len(res["emails"]) == 9 and sum(res["counts"].values()) == 9
    drafted = [e for e in res["emails"] if e["draft"]]
    assert drafted
    eml = client.get(f"/api/jobs/{job_id}/drafts/{drafted[0]['rank']}.eml")
    assert eml.status_code == 200 and b"Subject: Re:" in eml.content
    assert client.get(f"/api/jobs/{job_id}/digest.md").status_code == 200
    answer = client.post(f"/api/jobs/{job_id}/ask", json={"question": "Acme contract renewal fee"}).json()
    assert answer["sources"]


def test_unknown_job(client):
    assert client.get("/api/jobs/nope").status_code == 404
