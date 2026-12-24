import json
import re
import smtplib
from collections.abc import Callable
from typing import Any

import pytest
import requests
from fake_ynab import BUDGET, FakeResponse, FakeYnab

RULES = """\
settings: {since_days: 30, scope: unapproved}
rules:
  - name: Greenleaf groceries
    match: {payee_equals: Greenleaf, direction: outflow}
    set: {category: Groceries}
splits:
  - name: AppHub bundle
    match: {payee_equals: AppHub, amount: {equals: 27.98}, direction: outflow}
    parts:
      - {category: Comedy, amount: 4.99}
      - {category: Assistant, amount: 15.00}
      - {category: Sketches, amount: 7.99}
transfers:
  - name: Round Up
    from: {account: Acme Checking, payee_contains: round up}
    to: {account: Acme Savings, payee_contains: roundup}
"""


@pytest.fixture
def ynab(monkeypatch, tmp_path) -> FakeYnab:
    """A fake YNAB behind requests, a rules file, and a clean environment."""
    fake = FakeYnab()
    monkeypatch.setattr(
        requests.Session, "request", lambda self, method, url, **kw: fake.request(method, url, **kw)
    )
    monkeypatch.setattr(
        "tools4ynab.core.session.load_dotenv", lambda *a, **k: None
    )  # never read a real .env
    for var in (
        "SMTP_USER",
        "SMTP_PASSWORD",
        "SMTP_HOST",
        "SMTP_PORT",
        "NOTIFY_EMAIL_TO",
        "NOTIFY_EMAIL_FROM",
        "YNAB_DISABLED_RULES",
        "YNAB_DISABLE_AI",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "YNAB_AUDIT_DIR",
        "GITHUB_RUN_ID",
        "GITHUB_ACTIONS",
        "YNAB_VERBOSE",
        "GITHUB_STEP_SUMMARY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("YNAB_API_KEY", "test-key-123")
    monkeypatch.setenv("YNAB_BUDGET_ID", BUDGET)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rules.yaml").write_text(RULES)
    return fake


@pytest.fixture
def mailbox(monkeypatch) -> list:
    """Captures emails instead of sending; also turns notifications on."""
    sent: list = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            self.host, self.port = host, port

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, user, password):
            self.password = password

        def send_message(self, msg):
            sent.append(msg)

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setenv("SMTP_USER", "bot@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-password-xyz")
    monkeypatch.setenv("NOTIFY_EMAIL_TO", "me@example.com, partner@example.com")
    return sent


class FakeAnthropic:
    """In-memory stand-in for Anthropic's `/v1/models` and `/v1/messages` APIs."""

    def __init__(self) -> None:
        self.models: list[dict[str, Any]] = [
            {
                "id": "claude-haiku-5-5-20261021",
                "created_at": "2026-10-21T00:00:00Z",
                "lifecycle": "active",
            },
            {
                "id": "claude-haiku-5-5",
                "created_at": "2026-10-21T00:00:00Z",
                "lifecycle": "active",
            },
            {
                "id": "claude-haiku-4-5",
                "created_at": "2025-10-01T00:00:00Z",
                "lifecycle": "active",
            },
        ]
        self.calls: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]] = []
        self.headers: list[dict[str, Any]] = []
        self.fail_on: set[str] = set()
        self.by_payee: dict[str, tuple[str, str, str]] = {}
        self.handler: (
            Callable[[list[dict[str, Any]], dict[str, Any]], list[dict[str, Any]]] | None
        ) = None

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, Any],
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> FakeResponse:
        path = url.split("/v1", 1)[1]
        self.calls.append((method, path, params, json_body))
        self.headers.append(dict(headers))
        for rule in self.fail_on:
            m, pattern = rule.split(" ", 1)
            if m == method and re.search(pattern, path):
                return FakeResponse(
                    500, {"error": {"message": "overloaded for sk-ant-test-secret-999"}}
                )
        if method == "GET" and path == "/models":
            return FakeResponse(200, {"data": self.models, "has_more": False})
        if method == "POST" and path == "/messages":
            assert json_body is not None
            txns = json.loads(json_body["messages"][0]["content"])["transactions"]
            if self.handler is not None:
                decisions = self.handler(txns, json_body)
            else:
                decisions = []
                for t in txns:
                    cat, conf, reason = self.by_payee.get(
                        t["payee"], ("(abstain)", "low", "unknown merchant")
                    )
                    decisions.append(
                        {"id": t["id"], "category": cat, "confidence": conf, "reason": reason}
                    )
            return FakeResponse(
                200,
                {
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": json.dumps({"decisions": decisions})}],
                    "usage": {
                        "input_tokens": 500,
                        "output_tokens": 80,
                        "cache_read_input_tokens": 300,
                        "cache_creation_input_tokens": 0,
                    },
                },
            )
        raise AssertionError(f"unhandled fake anthropic request: {method} {path}")


@pytest.fixture
def anthropic(ynab, monkeypatch) -> FakeAnthropic:
    """Routes Anthropic API calls to `FakeAnthropic` while keeping YNAB routed to `FakeYnab`."""
    fake = FakeAnthropic()

    def dispatch(self, method, url, **kw):
        if url.startswith("https://api.anthropic.com/"):
            return fake.request(
                method,
                url,
                headers=self.headers,
                params=kw.get("params"),
                json_body=kw.get("json"),
            )
        return ynab.request(method, url, **kw)

    monkeypatch.setattr(requests.Session, "request", dispatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-secret-999")
    return fake


class FakeGemini:
    """In-memory stand-in for Google's `/v1beta/interactions` API."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.headers: list[dict[str, Any]] = []
        self.by_payee: dict[str, tuple[str, str, str]] = {}
        self.response: FakeResponse | None = None  # sent instead of an answer

    def request(self, method: str, url: str, headers: Any, body: dict[str, Any]) -> FakeResponse:
        assert (method, url) == (
            "POST",
            "https://generativelanguage.googleapis.com/v1beta/interactions",
        )
        self.bodies.append(body)
        self.headers.append(dict(headers))
        if self.response is not None:
            return self.response
        decisions = []
        for t in json.loads(body["input"])["transactions"]:
            cat, conf, reason = self.by_payee.get(t["payee"], ("(abstain)", "low", "unknown"))
            decisions.append({"id": t["id"], "category": cat, "confidence": conf, "reason": reason})
        answer = json.dumps({"decisions": decisions})
        return FakeResponse(
            200,
            {
                "status": "completed",
                "steps": [
                    {"type": "thought", "signature": "abc"},
                    {"type": "model_output", "content": [{"type": "text", "text": answer}]},
                ],
                "usage": {
                    "total_input_tokens": 5000,
                    "total_cached_tokens": 4000,
                    "total_output_tokens": 80,
                    "total_thought_tokens": 20,
                },
            },
        )


@pytest.fixture
def gemini(ynab, monkeypatch) -> FakeGemini:
    """Routes Google API calls to `FakeGemini` while keeping YNAB routed to `FakeYnab`."""
    fake = FakeGemini()

    def dispatch(self, method, url, **kw):
        if url.startswith("https://generativelanguage.googleapis.com/"):
            return fake.request(method, url, self.headers, kw.get("json"))
        return ynab.request(method, url, **kw)

    monkeypatch.setattr(requests.Session, "request", dispatch)
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-test-secret-777")
    return fake
