"""One approved artifact must create at most one GitHub issue, even when GitHub answers slowly or with a 5xx."""

import http.server
import json
import threading

import pytest
import requests

from src.adapters.GitHubIssueExporter import GitHubIssueExporter, MARKER_SCHEMA_VERSION

REVIEW_RECORD = {
    "decision": "approve",
    "artifact_type": "evil_user_story",
    "text": "As a malicious actor, I want to inject instructions, so that the model misbehaves.",
    "source_threat_id": "T1",
    "source_card_id": "LLM9",
    "source_milestone_number": 1,
    "timestamp": "2026-12-01T00:00:00+00:00",
}


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    post_mode = "ok"
    posts = 0
    gets = 0
    get_failures_remaining = 0
    release_slow = threading.Event()
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass

    def do_GET(self):
        with FakeGitHub.lock:
            FakeGitHub.gets += 1
            should_fail = FakeGitHub.get_failures_remaining > 0
            if should_fail:
                FakeGitHub.get_failures_remaining -= 1
        if should_fail:
            self.reply(502, {"message": "bad gateway"})
            return
        self.reply(
            200,
            {
                "total_count": 1,
                "items": [{"number": 1, "html_url": "https://github.com/a/b/issues/1"}],
            },
        )

    def do_POST(self):
        with FakeGitHub.lock:
            FakeGitHub.posts += 1
            mode = FakeGitHub.post_mode
        content_len = int(self.headers.get("Content-Length", 0))
        if content_len:
            self.rfile.read(content_len)
        if mode == "502":
            self.reply(502, {})
            return
        if mode == "slow":
            # Issue is created, but the response arrives after client read timeout.
            FakeGitHub.release_slow.wait(timeout=5)
            return
        self.reply(201, {"number": 1, "html_url": "https://github.com/a/b/issues/1"})


@pytest.fixture
def server():
    FakeGitHub.post_mode = "ok"
    FakeGitHub.posts = 0
    FakeGitHub.gets = 0
    FakeGitHub.get_failures_remaining = 0
    FakeGitHub.release_slow = threading.Event()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        FakeGitHub.release_slow.set()
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def make_local_session(base_url: str) -> requests.Session:
    """Real requests.Session rewriting only the GitHub API host to the local server."""

    class LocalSession(requests.Session):
        def request(self, method, url, *args, **kwargs):
            rewritten = url.replace("https://api.github.com", base_url)
            return super().request(method, rewritten, *args, **kwargs)

    return LocalSession()


@pytest.mark.parametrize("mode", ["502", "slow"])
def test_one_export_sends_at_most_one_post(server, tmp_path, mode):
    FakeGitHub.post_mode = mode
    FakeGitHub.posts = 0

    session = make_local_session(server)
    exporter = GitHubIssueExporter(
        repo="a/b",
        token="fake-token",
        dry_run=False,
        timeout=1,
        session=session,
        markers_dir=str(tmp_path),
    )
    # Reuse the exporter's own mounted HTTPS adapter for http://127.0.0.1
    https_adapter = exporter.session.get_adapter("https://")
    exporter.session.mount("http://", https_adapter)
    assert exporter.session.get_adapter("http://") is https_adapter

    with pytest.raises(RuntimeError):
        exporter.export(REVIEW_RECORD)
    assert FakeGitHub.posts == 1


def test_get_search_retries_through_transient_502(server, tmp_path):
    FakeGitHub.posts = 0
    FakeGitHub.gets = 0
    FakeGitHub.get_failures_remaining = 2

    session = make_local_session(server)
    exporter = GitHubIssueExporter(
        repo="a/b",
        token="fake-token",
        dry_run=False,
        timeout=2,
        session=session,
        markers_dir=str(tmp_path),
    )
    https_adapter = exporter.session.get_adapter("https://")
    exporter.session.mount("http://", https_adapter)
    assert exporter.session.get_adapter("http://") is https_adapter

    key = exporter._idempotency_key(REVIEW_RECORD)
    marker_path = exporter._marker_path(key)
    marker_path.write_text(
        json.dumps(
            {
                "status": "pending",
                "phase": "post_attempted",
                "created_at": "2026-12-01T00:00:00+00:00",
                "schema_version": MARKER_SCHEMA_VERSION,
            }
        ),
        encoding="utf-8",
    )

    result = exporter.export(REVIEW_RECORD)
    assert result["status"] == "already_exported"
    assert result["marker"]["github_issue_number"] == 1
    assert FakeGitHub.gets == 3
    assert FakeGitHub.posts == 0
