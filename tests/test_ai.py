"""Tests for fallback Haiku categorization (`ai:`), model resolution, and `ai-backtest`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cli_helpers import rules_main
from fake_ynab import FakeResponse

from tools4ynab.rules.ai import API_VERSION, AiError, AnthropicClient
from tools4ynab.rules.rules import RuleError, disable, load_rules

BASE_AI_RULES = """\
settings: {since_days: 30, scope: unapproved}
ai:
  enabled: true
  model: claude-haiku-5-*
  min_confidence: high
  flag_color: purple
  abstain_flag_color: orange
  exclude_groups: [completed]
  hints:
    - "Bistro Nova is always Restaurants"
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


# --- YAML config parsing & validation -----------------------------------------


def test_ai_config_parses_and_preserves_through_disable(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text(BASE_AI_RULES)
    rs = load_rules(p)
    assert rs.ai is not None
    assert rs.ai.enabled is True
    assert rs.ai.model == "claude-haiku-5-*"
    assert rs.ai.flag_color == "purple"
    assert rs.ai.abstain_flag_color == "orange"
    assert rs.ai.hints == ["Bistro Nova is always Restaurants"]

    rs2 = disable(rs, ["Greenleaf groceries"])
    assert rs2.ai == rs.ai


@pytest.mark.parametrize(
    "ai_block, expected",
    [
        ("ai: 123", "mapping"),
        ("ai: {bogus: 1}", "unknown keys"),
        ("ai: {enabled: yes_please}", "ai.enabled"),
        ("ai: {model: ''}", "ai.model"),
        ("ai: {min_confidence: low}", "min_confidence"),
        ("ai: {flag_color: none}", "ai.flag_color"),
        ("ai: {flag_color: purple, abstain_flag_color: purple}", "must differ"),
        ("ai: {abstain_flag_color: neon}", "abstain_flag_color"),
        ("ai: {abstain_flag_color: null}", "abstain_flag_color"),
        ("ai: {clear_on_abstain: 'yes'}", "clear_on_abstain"),
        ("ai: {max_transactions: 0}", "max_transactions"),
        ("ai: {max_transactions: true}", "max_transactions"),
        ("ai: {history_months: 0}", "history_months"),
        ("ai: {hints: 42}", "ai.hints"),
    ],
)
def test_ai_config_validation_errors(tmp_path, ai_block, expected):
    p = tmp_path / "rules.yaml"
    p.write_text(f"{ai_block}\nrules: []\n")
    with pytest.raises(RuleError, match=expected):
        load_rules(p)


def test_ai_key_rejected_in_rules_d(tmp_path):
    (tmp_path / "rules.yaml").write_text("rules: []\n")
    (tmp_path / "rules.d").mkdir()
    (tmp_path / "rules.d" / "extra.yaml").write_text("ai: {enabled: true}\nrules: []\n")
    with pytest.raises(RuleError, match="unsupported keys"):
        load_rules(tmp_path / "rules.yaml")


def test_rule_named_ai_is_reserved_when_ai_configured(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text(
        "ai: {enabled: true}\n"
        "rules:\n"
        "  - name: AI\n"
        "    match: {payee_equals: Foo}\n"
        "    set: {category: Groceries}\n"
    )
    with pytest.raises(RuleError, match="reserved"):
        load_rules(p)


# --- model resolution ---------------------------------------------------------


def test_resolve_model_picks_newest_active_and_prefers_dateless_alias(anthropic):
    client = AnthropicClient("sk-ant-test-secret-999")
    assert client.resolve_model("claude-haiku-5-*") == "claude-haiku-5-5"
    # Second call uses cache, no extra GET /models.
    assert client.resolve_model("claude-haiku-5-*") == "claude-haiku-5-5"
    assert len([c for c in anthropic.calls if c[1] == "/models"]) == 1

    # When 5.6 launches, a fresh client picks 5.6 automatically.
    anthropic.models.append(
        {"id": "claude-haiku-5-6", "created_at": "2027-01-15T00:00:00Z", "lifecycle": "active"}
    )
    anthropic.models.append(
        {"id": "claude-haiku-5-7", "created_at": "2027-02-01T00:00:00Z", "lifecycle": "retired"}
    )
    client2 = AnthropicClient("sk-ant-test-secret-999")
    assert client2.resolve_model("claude-haiku-5-*") == "claude-haiku-5-6"


def test_resolve_model_literal_skips_models_api_and_unmatched_errors(anthropic):
    client = AnthropicClient("sk-ant-test-secret-999")
    assert client.resolve_model("claude-haiku-5-5") == "claude-haiku-5-5"
    assert anthropic.calls == []
    with pytest.raises(AiError, match="no active Anthropic model"):
        client.resolve_model("claude-haiku-9-*")


# --- fallback categorization, overrides, payload hygiene, idempotency ---------


def test_ai_runs_after_rules_overrides_ynab_guess_and_is_idempotent(ynab, anthropic, capsys):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    # Deterministic rule match -> skipped by AI.
    det = ynab.add("chk", -50.00, "Greenleaf")
    # Deterministic rule match that's already up to date (still unapproved, category matches,
    # wait: approve=True will patch it; let's also add an approved txn and a pre-flagged txn).
    approved = ynab.add(
        "chk", -20.00, "Old Spot", approved=True, category_id=ynab.cat_id("Groceries")
    )
    pre_flagged = ynab.add("chk", -15.00, "Already Checked", flag_color="purple")
    # Unmatched with a flimsy YNAB auto-guess -> AI overrides and sets purple flag, unapproved!
    override = ynab.add(
        "chk",
        -18.50,
        "Bistro Nova",
        category_id=ynab.cat_id("Groceries"),
        category_name="Groceries",
    )
    # Unmatched where Haiku agrees with YNAB's auto-guess -> still sets purple flag for idempotency!
    confirm = ynab.add(
        "chk",
        -12.00,
        "Cafe Sol",
        category_id=ynab.cat_id("Restaurants"),
        category_name="Restaurants",
    )
    # Unmatched where Haiku abstains -> orange flag, category left alone.
    abstain = ynab.add("chk", -44.00, "Mystery Store")
    # Historical approved transaction -> used as few-shot example, not classified.
    ynab.add(
        "chk",
        -16.00,
        "Bistro Nova",
        days_ago=60,
        approved=True,
        category_id=ynab.cat_id("Restaurants"),
        category_name="Restaurants",
    )

    anthropic.by_payee = {
        "Bistro Nova": ("Everyday: Restaurants", "high", "local bistro"),
        "Cafe Sol": ("Everyday: Restaurants", "high", "coffee shop"),
        "Mystery Store": ("(abstain)", "low", "ambiguous store"),
    }

    # Dry run writes nothing.
    assert rules_main(["run"]) == 0
    out = capsys.readouterr().out
    assert "[ai] category=Restaurants (was Groceries) [high: local bistro], flag=purple" in out
    assert "[ai] category=Restaurants (confirmed) [high: coffee shop], flag=purple" in out
    assert "[ai] abstained [low: ambiguous store], flag=orange" in out
    assert override["category_id"] == ynab.cat_id("Groceries") and override["flag_color"] is None

    # Verify API contract & payload hygiene:
    msg_calls = [c for c in anthropic.calls if c[1] == "/messages"]
    assert len(msg_calls) == 1
    body = msg_calls[0][3]
    assert body["model"] == "claude-haiku-5-5"
    assert "temperature" not in body and "top_p" not in body and "top_k" not in body
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert anthropic.headers[-1]["anthropic-version"] == API_VERSION
    sent_txns = json.loads(body["messages"][0]["content"])["transactions"]
    sent_ids = {t["id"] for t in sent_txns}
    assert sent_ids == {override["id"], confirm["id"], abstain["id"]}
    for t in sent_txns:
        assert "category_id" not in t and "category_name" not in t and "budget_id" not in t
    # Approved history example made it into the cached system prompt.
    system_text = body["system"][0]["text"]
    assert "Bistro Nova" in system_text and body["system"][0]["cache_control"] == {
        "type": "ephemeral"
    }

    # Apply!
    anthropic.calls.clear()
    assert rules_main(["run", "--apply"]) == 0
    assert det["category_id"] == ynab.cat_id("Groceries") and det["approved"] is True
    assert override["category_id"] == ynab.cat_id("Restaurants")
    assert override["flag_color"] == "purple" and override["approved"] is False
    assert confirm["category_id"] == ynab.cat_id("Restaurants")
    assert confirm["flag_color"] == "purple" and confirm["approved"] is False
    assert abstain["category_id"] is None and abstain["flag_color"] == "orange"
    assert approved["flag_color"] is None and pre_flagged["category_id"] is None

    # Second run is a complete no-op with ZERO Anthropic calls!
    anthropic.calls.clear()
    assert rules_main(["run", "--apply"]) == 0
    assert anthropic.calls == []


def test_clear_on_abstain_clears_ynab_auto_guess(ynab, anthropic):
    Path("rules.yaml").write_text(
        BASE_AI_RULES.replace(
            "abstain_flag_color: orange", "abstain_flag_color: orange\n  clear_on_abstain: true"
        )
    )
    t = ynab.add(
        "chk",
        -33.00,
        "Mystery Box",
        category_id=ynab.cat_id("Groceries"),
        category_name="Groceries",
    )
    assert rules_main(["run", "--apply"]) == 0
    assert t["category_id"] is None and t["flag_color"] == "orange"


def test_zero_candidates_makes_no_ai_or_extra_history_calls(ynab, anthropic):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    ynab.add("chk", -50.00, "Greenleaf")  # covered by deterministic rule
    ynab.calls.clear()
    assert rules_main(["run"]) == 0
    assert anthropic.calls == []
    # Only the single 30-day transaction fetch; no 6-month history fetch.
    txn_fetches = [c for c in ynab.calls if c[1].endswith("/transactions")]
    assert len(txn_fetches) == 1


def test_kill_switches_and_missing_key(ynab, anthropic, monkeypatch, capsys):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    ynab.add("chk", -18.50, "Bistro Nova")
    anthropic.by_payee["Bistro Nova"] = ("Everyday: Restaurants", "high", "bistro")

    # --no-ai skips Anthropic.
    assert rules_main(["run", "--no-ai"]) == 0
    assert anthropic.calls == []

    # YNAB_DISABLE_AI skips Anthropic.
    monkeypatch.setenv("YNAB_DISABLE_AI", "1")
    assert rules_main(["run"]) == 0
    assert anthropic.calls == []
    monkeypatch.delenv("YNAB_DISABLE_AI")

    # Missing ANTHROPIC_API_KEY warns without failing deterministic rules.
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    det = ynab.add("chk", -10.00, "Greenleaf")
    assert rules_main(["run", "--apply"]) == 0
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().err
    assert det["category_id"] == ynab.cat_id("Groceries")


def test_anthropic_failure_does_not_block_deterministic_rules_and_scrubs_key(
    ynab, anthropic, mailbox, capsys
):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    det = ynab.add("chk", -25.00, "Greenleaf")
    ai_txn = ynab.add("chk", -18.50, "Bistro Nova")
    anthropic.fail_on.add("POST /messages")

    assert rules_main(["run", "--apply"]) == 0
    err = capsys.readouterr().err
    assert "AI categorization stopped" in err
    assert "sk-ant-test-secret-999" not in err
    assert det["category_id"] == ynab.cat_id("Groceries")
    assert ai_txn["category_id"] is None and ai_txn["flag_color"] is None

    body = mailbox[0].get_body(("plain",)).get_content()
    assert "AI categorization stopped" in body and "sk-ant-test-secret-999" not in body


def test_undo_restores_ai_category_and_flag_and_skips_manual_edits(ynab, anthropic):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    t1 = ynab.add(
        "chk",
        -18.50,
        "Bistro Nova",
        category_id=ynab.cat_id("Groceries"),
        category_name="Groceries",
    )
    t2 = ynab.add("chk", -12.00, "Cafe Sol")
    anthropic.by_payee = {
        "Bistro Nova": ("Everyday: Restaurants", "high", "bistro"),
        "Cafe Sol": ("Everyday: Restaurants", "high", "cafe"),
    }

    assert rules_main(["run", "--apply"]) == 0
    assert t1["category_id"] == ynab.cat_id("Restaurants") and t1["flag_color"] == "purple"
    assert t2["category_id"] == ynab.cat_id("Restaurants") and t2["flag_color"] == "purple"

    # Simulate user manually changing t2's category afterwards; undo must not clobber it.
    t2["category_id"] = ynab.cat_id("Comedy")
    assert rules_main(["undo", "--apply"]) == 0
    assert t1["category_id"] == ynab.cat_id("Groceries") and t1["flag_color"] is None
    # Its AI flag stays, so the next run doesn't replace that choice either.
    assert t2["category_id"] == ynab.cat_id("Comedy") and t2["flag_color"] == "purple"
    assert rules_main(["run", "--apply"]) == 0
    assert t2["category_id"] == ynab.cat_id("Comedy")


def test_undo_keeps_flag_when_you_categorized_an_abstention(ynab, anthropic):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    t = ynab.add("chk", -5.00, "Mystery Store")
    assert rules_main(["run", "--apply"]) == 0
    assert t["flag_color"] == "orange"
    t["category_id"] = ynab.cat_id("Comedy")
    assert rules_main(["undo", "--apply"]) == 0
    assert t["category_id"] == ynab.cat_id("Comedy") and t["flag_color"] == "orange"


# --- which transactions reach the model, and what it may pick -------------------


def sent_payees(anthropic) -> list[str]:
    return [
        t["payee"]
        for c in anthropic.calls
        if c[1] == "/messages"
        for t in json.loads(c[3]["messages"][0]["content"])["transactions"]
    ]


def test_ai_leaves_claimed_flagged_and_tracking_transactions_alone(ynab, anthropic, monkeypatch):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    ynab.accounts["brk"] = {
        "id": "brk",
        "name": "Acme Brokerage",
        "transfer_payee_id": "xfer-brk",
        "on_budget": False,
        "deleted": False,
    }
    monkeypatch.setenv("YNAB_DISABLED_RULES", "Greenleaf groceries, AppHub bundle")
    left_alone = [
        ynab.add("chk", -0.50, "Acme round up"),  # transfer whose other half hasn't arrived
        ynab.add("sav", 0.75, "Acme roundup"),  # ...from the receiving side
        ynab.add("chk", -5.00, "Greenleaf"),  # its rule is disabled
        ynab.add("chk", -27.98, "AppHub"),  # its split is disabled
        ynab.add("brk", 9.00, "Dividend"),  # tracking account
        ynab.add("chk", -6.00, "Follow Up", flag_color="red"),  # flagged by hand
    ]
    before = [dict(t) for t in left_alone]
    ynab.add("chk", -7.00, "Mystery Store")
    assert rules_main(["run", "--apply"]) == 0
    assert sent_payees(anthropic) == ["Mystery Store"]
    assert left_alone == before


def test_tracking_accounts_do_not_use_up_max_transactions(ynab, anthropic):
    Path("rules.yaml").write_text(
        BASE_AI_RULES.replace("  enabled: true", "  enabled: true\n  max_transactions: 1")
    )
    ynab.accounts["sav"]["on_budget"] = False
    ynab.add("sav", 9.00, "Dividend", days_ago=1)
    ynab.add("chk", -7.00, "Older Store", days_ago=5)
    assert rules_main(["run"]) == 0
    assert sent_payees(anthropic) == ["Older Store"]


def test_credit_card_payment_categories_are_not_offered(ynab, anthropic):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    ynab.groups.append(
        {"name": "Credit Card Payments", "deleted": False, "categories": [ynab._cat("Visa")]}
    )
    ynab.add("chk", -7.00, "Mystery Store")
    assert rules_main(["run"]) == 0
    body = next(c[3] for c in anthropic.calls if c[1] == "/messages")
    assert "Credit Card Payments" not in json.dumps(body)


def test_misspelled_exclusions_are_reported(ynab, anthropic, capsys):
    ynab.add("chk", -7.00, "Mystery Store")
    Path("rules.yaml").write_text("ai: {enabled: true, exclude_categories: [Grocerys]}\n")
    assert rules_main(["run"]) == 1
    assert "Grocerys" in capsys.readouterr().err
    assert anthropic.calls == []

    Path("rules.yaml").write_text("ai: {enabled: true, exclude_groups: [evryday]}\n")
    assert rules_main(["run"]) == 0
    assert "evryday" in capsys.readouterr().err


# --- incomplete replies & failures ----------------------------------------------


def test_missing_decision_is_retried_not_treated_as_abstention(ynab, anthropic, capsys):
    Path("rules.yaml").write_text(
        BASE_AI_RULES.replace("  enabled: true", "  enabled: true\n  clear_on_abstain: true")
    )
    t = ynab.add("chk", -7.00, "Mystery Store", category_id=ynab.cat_id("Groceries"))
    anthropic.handler = lambda txns, body: []
    assert rules_main(["run", "--apply"]) == 0
    assert t["category_id"] == ynab.cat_id("Groceries") and t["flag_color"] is None
    assert "no decision for 1 transaction(s)" in capsys.readouterr().err


def replace_messages_response(anthropic, monkeypatch, response: FakeResponse) -> None:
    original = anthropic.request

    def request(method, url, **kw):
        real = original(method, url, **kw)
        return response if url.endswith("/messages") else real

    monkeypatch.setattr(anthropic, "request", request)


@pytest.mark.parametrize("stop", ["max_tokens", "refusal"])
def test_early_stop_is_reported_and_leaves_room_for_thinking(
    ynab, anthropic, monkeypatch, capsys, stop
):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    t = ynab.add("chk", -7.00, "Mystery Store")
    replace_messages_response(
        anthropic,
        monkeypatch,
        FakeResponse(200, {"stop_reason": stop, "content": [{"type": "thinking", "thinking": ""}]}),
    )
    assert rules_main(["run", "--apply"]) == 0
    assert f"stop_reason={stop}" in capsys.readouterr().err
    assert t["flag_color"] is None
    body = next(c[3] for c in anthropic.calls if c[1] == "/messages")
    assert body["max_tokens"] == 16000 and body["output_config"]["effort"] == "low"


@pytest.mark.parametrize("failing", ["history", "accounts"])
def test_ynab_failure_in_ai_step_does_not_block_rules(
    ynab, anthropic, monkeypatch, capsys, failing
):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    det = ynab.add("chk", -5.00, "Greenleaf")
    ynab.add("chk", -7.00, "Mystery Store")
    original, fetches = ynab.request, []

    def request(method, url, **kw):
        if method == "GET" and url.endswith("/transactions"):
            fetches.append(url)
            fail = failing == "history" and len(fetches) == 2
        else:
            fail = failing == "accounts" and url.endswith("/accounts")
        if fail:
            return FakeResponse(500, {"error": {"detail": "boom"}})
        return original(method, url, **kw)

    monkeypatch.setattr(ynab, "request", request)
    assert rules_main(["run", "--apply"]) == 0
    assert det["category_id"] == ynab.cat_id("Groceries") and det["approved"] is True
    assert "warning: AI" in capsys.readouterr().err


def test_quiet_mode_hides_api_error_text_and_backtest_details(ynab, anthropic, monkeypatch, capsys):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    ynab.add("chk", -19.25, "Secret Bistro", approved=True, category_id=ynab.cat_id("Groceries"))
    ynab.add("chk", -7.00, "Mystery Store")
    anthropic.by_payee["Secret Bistro"] = ("Everyday: Restaurants", "high", "pasta")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    assert rules_main(["ai-backtest"]) == 0
    out = capsys.readouterr().out
    assert "1 wrong" in out
    for leaked in ("Secret Bistro", "19.25", "Restaurants", "pasta"):
        assert leaked not in out

    error = {"error": {"message": "bad enum value 'Everyday: Comedy'"}}
    replace_messages_response(anthropic, monkeypatch, FakeResponse(400, error))
    for command in ("run", "ai-backtest"):
        rules_main([command])
        captured = capsys.readouterr()
        assert "/messages -> 400" in captured.err
        assert "Comedy" not in captured.err + captured.out


# --- offline ai-backtest ------------------------------------------------------


def test_ai_backtest_chronological_split_and_metrics(ynab, anthropic, capsys):
    Path("rules.yaml").write_text(BASE_AI_RULES)
    # Training history (> 3 months ago) -> goes into prompt examples only.
    ynab.add(
        "chk",
        -16.00,
        "Bistro Nova",
        days_ago=140,
        approved=True,
        category_id=ynab.cat_id("Restaurants"),
        category_name="Restaurants",
    )
    # Recent covered by deterministic rule -> excluded from test set.
    ynab.add(
        "chk",
        -40.00,
        "Greenleaf",
        days_ago=10,
        approved=True,
        category_id=ynab.cat_id("Groceries"),
        category_name="Groceries",
    )
    # Recent unmatched approved -> evaluated!
    t_ok = ynab.add(
        "chk",
        -19.00,
        "Bistro Nova",
        days_ago=12,
        approved=True,
        category_id=ynab.cat_id("Restaurants"),
        category_name="Restaurants",
    )
    t_bad = ynab.add(
        "chk",
        -22.00,
        "Corner Mart",
        days_ago=8,
        approved=True,
        category_id=ynab.cat_id("Groceries"),
        category_name="Groceries",
    )
    t_abs = ynab.add(
        "chk",
        -55.00,
        "Ambiguous Shop",
        days_ago=5,
        approved=True,
        category_id=ynab.cat_id("Comedy"),
        category_name="Comedy",
    )

    anthropic.by_payee = {
        "Bistro Nova": ("Everyday: Restaurants", "high", "bistro"),
        "Corner Mart": ("Everyday: Restaurants", "high", "wrong guess"),
        "Ambiguous Shop": ("(abstain)", "low", "unsure"),
    }

    assert rules_main(["ai-backtest", "--months", "3"]) == 0
    out = capsys.readouterr().out
    assert "Model: claude-haiku-5-5" in out
    assert (
        "Evaluated 3 unmatched transaction(s): 2 categorized (1 right, 1 wrong — 50%), 1 abstained"
        in out
    )
    assert "DIFF" in out and "Corner Mart" in out and "you chose Groceries" in out
    assert "API usage: 1 call(s)" in out
    # Test txns were NOT leaked into training examples (Corner Mart only appeared recently).
    msg_body = [c for c in anthropic.calls if c[1] == "/messages"][0][3]
    system_text = msg_body["system"][0]["text"]
    assert "Bistro Nova" in system_text and "Corner Mart" not in system_text
    # Read-only: no writes to YNAB.
    assert not any(m in ("PATCH", "PUT", "DELETE") for m, _ in ynab.calls)
    assert (
        t_ok["flag_color"] is None and t_bad["flag_color"] is None and t_abs["flag_color"] is None
    )


def test_ai_backtest_requires_api_key(ynab, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert rules_main(["ai-backtest"]) == 2
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().err


# --- Gemini -------------------------------------------------------------------

GEMINI_RULES = BASE_AI_RULES.replace("claude-haiku-5-*", "gemini-helium")


def test_gemini_model_categorizes_with_the_gemini_key(ynab, gemini):
    Path("rules.yaml").write_text(GEMINI_RULES)
    det = ynab.add("chk", -5.00, "Greenleaf")
    t = ynab.add("chk", -18.50, "Bistro Nova")
    unsure = ynab.add("chk", -7.00, "Mystery Store")
    gemini.by_payee["Bistro Nova"] = ("Everyday: Restaurants", "high", "bistro")

    assert rules_main(["run", "--apply"]) == 0
    assert t["category_id"] == ynab.cat_id("Restaurants")
    assert t["flag_color"] == "purple" and t["approved"] is False
    assert unsure["category_id"] is None and unsure["flag_color"] == "orange"
    assert det["approved"] is True

    [body] = gemini.bodies
    assert body["model"] == "gemini-helium" and body["store"] is False
    assert body["generation_config"] == {"max_output_tokens": 16000, "thinking_level": "low"}
    schema = body["response_format"]["schema"]
    item = schema["properties"]["decisions"]["items"]["properties"]
    assert "Everyday: Restaurants" in item["category"]["enum"]
    assert "Bistro Nova is always Restaurants" in body["system_instruction"]
    assert gemini.headers[0]["x-goog-api-key"] == "gemini-test-secret-777"
    assert "x-api-key" not in gemini.headers[0]


def test_backtest_model_option_picks_the_provider_and_counts_tokens(ynab, gemini, capsys):
    Path("rules.yaml").write_text(BASE_AI_RULES)  # set to Claude, with no Anthropic key
    ynab.add("chk", -19.00, "Bistro Nova", approved=True, category_id=ynab.cat_id("Restaurants"))
    gemini.by_payee["Bistro Nova"] = ("Everyday: Restaurants", "high", "bistro")
    assert rules_main(["ai-backtest", "--model", "gemini-4-neon"]) == 0
    out = capsys.readouterr().out
    assert "Model: gemini-4-neon" in out and "1 right, 0 wrong" in out
    # Cached tokens are not counted twice, and thinking counts as output.
    assert "1000 in / 100 out (cache read 4000, write 0)" in out


@pytest.mark.parametrize(
    "response, expected",
    [
        (FakeResponse(200, {"status": "incomplete", "steps": []}), "status=incomplete"),
        (FakeResponse(200, {"steps": []}), "non-JSON"),
        (
            FakeResponse(429, {"error": {"message": "slow down gemini-test-secret-777"}}),
            "429: slow down ***",
        ),
        (FakeResponse(400, [{"error": {"message": "key not valid"}}]), "400: key not valid"),
    ],
)
def test_gemini_failures_do_not_block_rules(ynab, gemini, capsys, response, expected):
    Path("rules.yaml").write_text(GEMINI_RULES)
    det = ynab.add("chk", -5.00, "Greenleaf")
    t = ynab.add("chk", -7.00, "Mystery Store")
    gemini.response = response
    assert rules_main(["run", "--apply"]) == 0
    err = capsys.readouterr().err
    assert expected in err and "gemini-test-secret-777" not in err
    assert det["approved"] is True and t["flag_color"] is None


def test_gemini_needs_its_own_key_and_an_exact_model(ynab, gemini, monkeypatch, capsys):
    ynab.add("chk", -19.00, "Bistro Nova", approved=True, category_id=ynab.cat_id("Restaurants"))
    assert rules_main(["ai-backtest", "--model", "gemini-4-*"]) == 1
    assert "exact model ID" in capsys.readouterr().err
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-secret-999")
    assert rules_main(["ai-backtest", "--model", "gemini-4-neon"]) == 2
    assert "GEMINI_API_KEY is not set" in capsys.readouterr().err
    assert gemini.bodies == []
