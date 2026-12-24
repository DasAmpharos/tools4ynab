"""Fallback LLM categorization via Claude (Anthropic) or Gemini (Google), picked by model name.

Deterministic rules run first; anything unapproved and unmatched falls through here.
Changes are left unapproved and marked with a YNAB flag so the 6-hour cron stays
idempotent even when overriding YNAB's own auto-guessed categories."""

from __future__ import annotations

import fnmatch
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

import requests

from tools4ynab.core.client import YnabError

from .analysis import NEVER_SUGGEST_PAYEES, Report, _covered, _desc, _plain
from .engine import Change, _eligible, norm_name
from .rules import AI_RULE_NAME, Actions, AiConfig, Match, Rule, RuleError

if TYPE_CHECKING:
    from collections.abc import Callable

    from .planner import Context

ANTHROPIC_URL = "https://api.anthropic.com/v1"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
API_VERSION = "2026-10-21"
BATCH_SIZE = 25
# These models think by default and thinking counts toward this cap, so leave plenty of room.
# Only tokens actually produced are billed.
MAX_TOKENS = 16000
REQUEST_TIMEOUT = 180
# YNAB manages these categories itself; a transaction can't be assigned to one.
CREDIT_CARD_GROUP = "Credit Card Payments"
ABSTAIN = "(abstain)"
CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}
AI_RULE = Rule(AI_RULE_NAME, Match(), Actions())
_DATE_SUFFIX = re.compile(r"-\d{8}$")


class AiError(RuntimeError):
    """`public` is the message without any text from the API, which could quote the request
    (category names, payees); use it wherever others may read the output."""

    def __init__(self, message: str, public: str | None = None) -> None:
        super().__init__(message)
        self.public = public or message


@dataclass
class AiWarning:
    text: str
    public: str  # without budget data, for quiet-mode logs

    @classmethod
    def of(cls, prefix: str, error: AiError) -> AiWarning:
        return cls(f"{prefix}: {error}", f"{prefix}: {error.public}")


@dataclass
class AiDecision:
    txn_id: str
    category: str | None  # None when abstained
    confidence: str  # "high" | "medium" | "low"
    reason: str


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    calls: int = 0

    def add(self, raw: dict[str, Any]) -> None:
        self.calls += 1
        self.input_tokens += int(raw.get("input_tokens") or 0)
        self.output_tokens += int(raw.get("output_tokens") or 0)
        self.cache_read_tokens += int(raw.get("cache_read_input_tokens") or 0)
        self.cache_creation_tokens += int(raw.get("cache_creation_input_tokens") or 0)


def _has_glob(spec: str) -> bool:
    return any(ch in spec for ch in "*?[")


def _model_sort_key(model: dict[str, Any]) -> tuple[str, int, int, str]:
    """Newest `created_at` first; on ties prefer dateless aliases (e.g. claude-haiku-5-5)
    over dated snapshots (claude-haiku-5-5-20261021)."""
    mid = str(model.get("id") or "")
    created = str(model.get("created_at") or "")
    dateless = 0 if _DATE_SUFFIX.search(mid) else 1
    return (created, dateless, -len(mid), mid)


def _error_detail(resp: requests.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, list):  # Google wraps some errors in a list
            body = body[0]
        return str(body["error"]["message"])
    except ValueError, KeyError, TypeError, IndexError:
        return "unparseable error body"


def _text_of(content: Any) -> str:
    """The text blocks of a reply, leaving out thinking."""
    return "".join(
        block.get("text", "")
        for block in (content or [])
        if isinstance(block, dict) and block.get("type") == "text"
    )


class AiClient:
    """What the providers share: HTTP, the classification schema and reading the answer.
    A provider sends one request in `_generate`."""

    provider: ClassVar[str]
    key_var: ClassVar[str]  # the environment variable holding the API key
    base_url: ClassVar[str]

    def __init__(self, headers: dict[str, str]) -> None:
        self._session = requests.Session()
        self._session.headers.update({"content-type": "application/json", **headers})
        # Safe status/timing lines only (never payloads or secrets).
        self.trace: list[str] = []

    def resolve_model(self, spec: str) -> str:
        raise NotImplementedError

    def _generate(
        self, model: str, system_prompt: str, user_text: str, schema: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Return the reply's text (JSON matching `schema`) and its usage, with the keys
        `Usage.add` reads. Raise `AiError` for a reply that is cut off or blocked."""
        raise NotImplementedError

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        label = f"{method} {self.provider}:{path}"
        started = time.monotonic()
        try:
            resp = self._session.request(
                method, f"{self.base_url}{path}", timeout=REQUEST_TIMEOUT, **kwargs
            )
        except requests.RequestException as e:
            self.trace.append(f"{label} -> failed ({type(e).__name__})")
            raise AiError(f"{label} failed: {type(e).__name__}") from None
        self.trace.append(f"{label} -> {resp.status_code} ({time.monotonic() - started:.1f}s)")
        if not resp.ok:
            public = f"{label} -> {resp.status_code}"
            raise AiError(f"{public}: {_error_detail(resp)}", public)
        try:
            data = resp.json()
        except ValueError:
            raise AiError(f"{label} returned invalid JSON") from None
        if not isinstance(data, dict):
            raise AiError(f"{label} returned unexpected response shape")
        return data

    def classify(
        self,
        model: str,
        system_prompt: str,
        txns: list[dict[str, Any]],
        allowed: list[str],
    ) -> tuple[list[AiDecision], dict[str, Any]]:
        """Classify a batch of transactions using native structured JSON output."""
        schema = {
            "type": "object",
            "properties": {
                "decisions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "category": {"type": "string", "enum": [ABSTAIN, *allowed]},
                            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                            "reason": {"type": "string"},
                        },
                        "required": ["id", "category", "confidence", "reason"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["decisions"],
            "additionalProperties": False,
        }
        # Only minimal fields needed for classification — never budget/account ids or YNAB's
        # existing auto-guessed category.
        payload = [
            {
                "id": t["id"],
                "date": t["date"],
                "payee": t.get("payee_name") or "",
                "import_payee": t.get("import_payee_name") or "",
                "amount": round(abs(t["amount"]) / 1000, 2),
                "direction": "outflow" if t["amount"] < 0 else "inflow",
                "account": t.get("account_name") or "",
                "memo": t.get("memo") or "",
            }
            for t in txns
        ]
        user_text = json.dumps({"transactions": payload}, ensure_ascii=False)
        text, usage = self._generate(model, system_prompt, user_text, schema)
        try:
            parsed = json.loads(text)
        except ValueError:
            raise AiError(f"{self.provider} returned non-JSON structured output") from None
        raw_decisions = parsed.get("decisions") if isinstance(parsed, dict) else None
        if not isinstance(raw_decisions, list):
            raise AiError(f"{self.provider} response missing 'decisions' list")

        decisions: list[AiDecision] = []
        for item in raw_decisions:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            cat = item.get("category")
            conf = item.get("confidence")
            reason = item.get("reason")
            decisions.append(
                AiDecision(
                    txn_id=item["id"],
                    category=None if (cat == ABSTAIN or not isinstance(cat, str)) else cat,
                    confidence=conf if conf in CONFIDENCE_RANK else "low",
                    reason=reason if isinstance(reason, str) else "",
                )
            )
        return decisions, usage


class AnthropicClient(AiClient):
    """Anthropic's Models and Messages APIs."""

    provider = "anthropic"
    key_var = "ANTHROPIC_API_KEY"
    base_url = ANTHROPIC_URL

    def __init__(self, api_key: str) -> None:
        super().__init__({"x-api-key": api_key, "anthropic-version": API_VERSION})
        self._resolved: dict[str, str] = {}

    def resolve_model(self, spec: str) -> str:
        """Resolve a glob like `claude-haiku-5-*` to the newest active model ID.
        Literal IDs without wildcards are returned without calling `/v1/models`."""
        if not _has_glob(spec):
            return spec
        if spec in self._resolved:
            return self._resolved[spec]

        models: list[dict[str, Any]] = []
        after_id: str | None = None
        for _ in range(5):
            params: dict[str, Any] = {"lifecycle[]": "active", "limit": 100}
            if after_id:
                params["after_id"] = after_id
            page = self._request("GET", "/models", params=params)
            batch = page.get("data") or []
            models.extend(m for m in batch if isinstance(m, dict) and m.get("id"))
            if not page.get("has_more") or not page.get("last_id"):
                break
            after_id = page["last_id"]

        matches = [
            m
            for m in models
            if fnmatch.fnmatchcase(m["id"], spec) and m.get("lifecycle", "active") == "active"
        ]
        if not matches:
            raise AiError(f"no active Anthropic model matches {spec!r}")
        chosen = max(matches, key=_model_sort_key)["id"]
        self._resolved[spec] = chosen
        if self.trace:
            self.trace[-1] += f" [model={chosen}]"
        return chosen

    def _generate(
        self, model: str, system_prompt: str, user_text: str, schema: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        body = {
            "model": model,
            "max_tokens": MAX_TOKENS,
            "system": [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": user_text}],
            "output_config": {
                "effort": "low",
                "format": {"type": "json_schema", "schema": schema},
            },
        }
        data = self._request("POST", "/messages", json=body)
        # Any other reason means the JSON is cut off, missing or off-schema.
        stop = data.get("stop_reason")
        if stop != "end_turn":
            raise AiError(f"Messages API stopped early (stop_reason={stop})")
        usage = data.get("usage")
        return _text_of(data.get("content")), usage if isinstance(usage, dict) else {}


class GeminiClient(AiClient):
    """Google's Interactions API."""

    provider = "gemini"
    key_var = "GEMINI_API_KEY"
    base_url = GEMINI_URL

    def __init__(self, api_key: str) -> None:
        super().__init__({"x-goog-api-key": api_key})

    def resolve_model(self, spec: str) -> str:
        # Google's model list has no release dates to pick the newest match by.
        if _has_glob(spec):
            raise AiError(f"Gemini needs an exact model ID, not a pattern: {spec!r}")
        return spec

    def _generate(
        self, model: str, system_prompt: str, user_text: str, schema: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        body = {
            "model": model,
            "system_instruction": system_prompt,
            "input": user_text,
            "generation_config": {"max_output_tokens": MAX_TOKENS, "thinking_level": "low"},
            "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
            "store": False,  # Google keeps the conversation by default
        }
        data = self._request("POST", "/interactions", json=body)
        # "incomplete" is a reply cut off at the token limit. Not every documented example
        # has a status; without one, a cut-off reply still fails to parse as JSON.
        status = data.get("status", "completed")
        if status != "completed":
            raise AiError(f"Interactions API stopped early (status={status})")
        text = "".join(
            _text_of(step.get("content"))
            for step in (data.get("steps") or [])
            if isinstance(step, dict) and step.get("type") == "model_output"
        )
        raw = data.get("usage")
        raw = raw if isinstance(raw, dict) else {}
        # Google counts cached tokens as input too, and thinking apart from output though it
        # is billed as output. Convert to Anthropic's way of counting.
        cached = int(raw.get("total_cached_tokens") or 0)
        usage = {
            "input_tokens": int(raw.get("total_input_tokens") or 0) - cached,
            "output_tokens": int(raw.get("total_output_tokens") or 0)
            + int(raw.get("total_thought_tokens") or 0),
            "cache_read_input_tokens": cached,
        }
        return text, usage


def client_class(model: str) -> type[AnthropicClient] | type[GeminiClient]:
    """The provider for a model name: Google for `gemini-...`, otherwise Anthropic."""
    return GeminiClient if model.lower().startswith("gemini-") else AnthropicClient


# --- prompt & grounding -------------------------------------------------------


def check_exclusions(cfg: AiConfig, categories: list[dict[str, Any]]) -> None:
    """Fail on an `exclude_categories` name the budget doesn't have, like a typo in a rule:
    ignoring it would let the model use a category you meant to block."""
    known = {norm_name(c["name"]) for c in categories}
    known |= {norm_name(f"{c['group_name']}: {c['name']}") for c in categories}
    missing = [name for name in cfg.exclude_categories if norm_name(name) not in known]
    if missing:
        raise RuleError(f"ai.exclude_categories: not found in the budget: {missing}")


def unmatched_group_exclusions(ctx: Context, cfg: AiConfig) -> list[str]:
    """`exclude_groups` entries that match no group. They are partial names that may
    legitimately match nothing yet, so this is only worth a warning."""
    groups = {c["group_name"].lower() for c in ctx.categories}
    return [e for e in cfg.exclude_groups if not any(e.lower() in g for g in groups)]


def allowed_categories(ctx: Context, cfg: AiConfig) -> dict[str, str]:
    """Return `{"Group: Category": category_id}` for categories the model may pick."""
    excl_groups = [g.lower() for g in cfg.exclude_groups]
    excl_cats = {norm_name(c) for c in cfg.exclude_categories}
    out: dict[str, str] = {}
    for cat in ctx.categories:
        if cat.get("hidden") or cat["name"] == "Uncategorized":
            continue
        group = cat["group_name"]
        if group == "Internal Master Category" and not cat["name"].lower().startswith("inflow:"):
            continue
        if group == CREDIT_CARD_GROUP or any(g in group.lower() for g in excl_groups):
            continue
        label = f"{group}: {cat['name']}"
        if norm_name(cat["name"]) in excl_cats or norm_name(label) in excl_cats:
            continue
        out[label] = cat["id"]
    return out


def build_history_examples(
    history_txns: list[dict[str, Any]],
    allowed: dict[str, str],
    max_examples: int = 150,
) -> list[str]:
    """Compact summary of approved history (`payee -> category`) to ground the model."""
    id_to_label = {cid: label for label, cid in allowed.items()}
    buckets: dict[tuple[str, str, str], list[tuple[float, str]]] = defaultdict(list)
    for t in history_txns:
        payee = (t.get("payee_name") or "").strip()
        cid = t.get("category_id")
        if (
            not t.get("approved")
            or not _plain(t)
            or not payee
            or cid not in id_to_label
            or payee.lower().startswith(NEVER_SUGGEST_PAYEES)
        ):
            continue
        direction = "outflow" if t["amount"] < 0 else "inflow"
        buckets[(payee, direction, id_to_label[cid])].append((abs(t["amount"]) / 1000, t["date"]))

    # Sort by count desc, then most recent date desc.
    ranked = sorted(
        buckets.items(),
        key=lambda kv: (len(kv[1]), max(d for _, d in kv[1])),
        reverse=True,
    )[:max_examples]
    ranked.sort(key=lambda kv: (kv[0][2], -len(kv[1]), kv[0][0]))

    lines: list[str] = []
    for (payee, direction, label), obs in ranked:
        amounts = [a for a, _ in obs]
        lo, hi = min(amounts), max(amounts)
        amt = f"${lo:.2f}" if round(lo, 2) == round(hi, 2) else f"${lo:.2f}-${hi:.2f}"
        lines.append(f"- {payee} ({direction}, {amt}, {len(obs)}x) -> {label}")
    return lines


def build_system_prompt(allowed: list[str], examples: list[str], hints: list[str]) -> str:
    sections = [
        "You categorize personal YNAB bank transactions into the user's exact budget categories.",
        "Rules:\n"
        f"- Pick one category from the allowed list below, or {ABSTAIN!r} if unsure.\n"
        "- Never guess on ambiguous general retailers (e.g. department stores, online\n"
        "  marketplaces, person-to-person payments) unless memo, amount, or hints clarify.\n"
        "- Confidence levels:\n"
        '  - "high": clear merchant/category match or strong pattern from the user\'s history.\n'
        '  - "medium": plausible inference with some ambiguity.\n'
        f'  - "low": uncertain (prefer {ABSTAIN!r}).\n'
        "- Keep each reason brief (under 80 characters).",
        "Allowed categories:\n" + "\n".join(f"- {c}" for c in allowed),
    ]
    if hints:
        sections.append("User hints:\n" + "\n".join(f"- {h}" for h in hints))
    if examples:
        sections.append("Recent approved examples from this budget:\n" + "\n".join(examples))
    return "\n\n".join(sections)


# --- planning -----------------------------------------------------------------


def ai_candidates(
    txns: list[dict[str, Any]],
    handled_ids: set[str],
    cfg: AiConfig,
) -> list[dict[str, Any]]:
    """Unapproved, eligible transactions not matched by any deterministic rule and not
    flagged, newest first. A flag is either the AI's own marker or one you set by hand,
    which the AI's would replace."""
    ignored = {p.lower() for p in cfg.ignore_payees}
    out = []
    for t in txns:
        if t["id"] in handled_ids or not _eligible(t) or t.get("approved"):
            continue
        if t.get("flag_color"):
            continue
        payee = (t.get("payee_name") or "").strip().lower()
        if payee.startswith(NEVER_SUGGEST_PAYEES) or payee in ignored:
            continue
        out.append(t)
    out.sort(key=lambda t: (t["date"], t["id"]), reverse=True)
    return out


def plan_fallback(
    ctx: Context,
    txns: list[dict[str, Any]],
    handled_ids: set[str],
    cfg: AiConfig,
    client: AiClient,
    history_loader: Callable[[float], list[dict[str, Any]]],
) -> tuple[list[Change], list[AiWarning]]:
    """Pick the candidates, load what only the AI needs, and classify. YNAB failures here
    become warnings so they never block the deterministic rules."""
    candidates = ai_candidates(txns, handled_ids, cfg)
    if not candidates:
        return [], []
    try:
        accounts = ctx.client.accounts()
    except YnabError as e:
        text = f"AI categorization skipped: {e}"
        return [], [AiWarning(text, text)]
    # Tracking accounts don't use budget categories.
    tracking = {a["id"] for a in accounts.values() if not a["on_budget"]}
    candidates = [t for t in candidates if t["account_id"] not in tracking]
    candidates = candidates[: cfg.max_transactions]
    if not candidates:
        return [], []

    warnings: list[AiWarning] = []
    try:
        history = history_loader(cfg.history_months)
    except YnabError as e:
        text = f"AI history unavailable, using only this run's transactions as examples: {e}"
        warnings.append(AiWarning(text, text))
        history = txns
    changes, more = plan_ai_changes(ctx, candidates, history, cfg, client)
    return changes, warnings + more


def _clean_reason(reason: str) -> str:
    text = " ".join(reason.split())
    return text[:97] + "..." if len(text) > 100 else text


def plan_ai_changes(
    ctx: Context,
    candidates: list[dict[str, Any]],
    history_txns: list[dict[str, Any]],
    cfg: AiConfig,
    client: AiClient,
) -> tuple[list[Change], list[AiWarning]]:
    """Classify `candidates` and return `(changes, warnings)`.

    API errors become warnings rather than raising so deterministic rules
    can still apply."""
    if not candidates:
        return [], []
    allowed = allowed_categories(ctx, cfg)
    if not allowed:
        text = "AI categorization skipped: no allowed categories after exclusions"
        return [], [AiWarning(text, text)]

    try:
        model = client.resolve_model(cfg.model)
    except AiError as e:
        return [], [AiWarning.of("AI categorization skipped", e)]

    allowed_list = list(allowed)
    examples = build_history_examples(history_txns, allowed)
    system_prompt = build_system_prompt(allowed_list, examples, cfg.hints)

    by_id: dict[str, AiDecision] = {}
    warnings: list[AiWarning] = []
    if unmatched := unmatched_group_exclusions(ctx, cfg):
        warnings.append(
            AiWarning(
                f"ai.exclude_groups matches no category group: {unmatched}",
                f"ai.exclude_groups: {len(unmatched)} entry(ies) match no category group",
            )
        )
    seen: list[dict[str, Any]] = []  # transactions in batches that got an answer
    for i in range(0, len(candidates), BATCH_SIZE):
        batch = candidates[i : i + BATCH_SIZE]
        try:
            decisions, _ = client.classify(model, system_prompt, batch, allowed_list)
        except AiError as e:
            warnings.append(AiWarning.of("AI categorization stopped", e))
            break
        seen.extend(batch)
        for d in decisions:
            by_id[d.txn_id] = d

    # The schema can't force one decision per transaction. A missing one is not an
    # abstention: leave it unmarked so the next run tries again.
    if missing := sum(t["id"] not in by_id for t in seen):
        text = f"AI returned no decision for {missing} transaction(s); will retry next run"
        warnings.append(AiWarning(text, text))

    min_rank = CONFIDENCE_RANK[cfg.min_confidence]
    changes: list[Change] = []
    for t in candidates:
        d = by_id.get(t["id"])
        if d is None:
            continue
        reason = _clean_reason(d.reason)
        if d.category in allowed and CONFIDENCE_RANK.get(d.confidence, 0) >= min_rank:
            cat_id = allowed[d.category]
            patch: dict[str, Any] = {"id": t["id"], "flag_color": cfg.flag_color}
            current = t.get("category_id")
            if current != cat_id:
                patch["category_id"] = cat_id
                was = f" (was {ctx.category_names.get(current, '?')})" if current else ""
                cat_note = f"category={ctx.category_names[cat_id]}{was}"
            else:
                cat_note = f"category={ctx.category_names[cat_id]} (confirmed)"
            why = f": {reason}" if reason else ""
            summary = f"{cat_note} [{d.confidence}{why}], flag={cfg.flag_color}"
            changes.append(Change(t, AI_RULE, patch, summary))
            continue

        patch = {"id": t["id"], "flag_color": cfg.abstain_flag_color}
        notes: list[str] = []
        if cfg.clear_on_abstain and t.get("category_id") is not None:
            patch["category_id"] = None
            old_name = ctx.category_names.get(t["category_id"], "?")
            notes.append(f"category=Uncategorized (was {old_name})")
        notes.append(f"flag={cfg.abstain_flag_color}")
        why = f": {reason}" if reason else ""
        summary = f"abstained [{d.confidence}{why}], " + ", ".join(notes)
        changes.append(Change(t, AI_RULE, patch, summary))

    return changes, warnings


# --- offline backtest ---------------------------------------------------------


@dataclass
class _TierStats:
    total: int = 0
    correct: int = 0


def ai_backtest(
    ctx: Context,
    all_txns: list[dict[str, Any]],
    cfg: AiConfig,
    client: AiClient,
    *,
    months: float = 3,
    limit: int = 100,
    model_override: str | None = None,
) -> Report:
    """Evaluate AI categorization against recent approved unmatched transactions, using
    earlier history only for grounding to prevent data leakage."""
    allowed = allowed_categories(ctx, cfg)
    if not allowed:
        return Report(["No allowed categories after exclusions."], 0)
    id_to_label = {cid: label for label, cid in allowed.items()}
    eval_since = (date.today() - timedelta(days=round(months * 30.44))).isoformat()
    ignored = {p.lower() for p in cfg.ignore_payees}

    train_txns = [t for t in all_txns if t["date"] < eval_since]
    test_txns = [
        t
        for t in all_txns
        if t["date"] >= eval_since
        and _plain(t)
        and t.get("approved")
        and t.get("category_id") in id_to_label
        and not _covered(ctx, t)
        and not (t.get("payee_name") or "").strip().lower().startswith(NEVER_SUGGEST_PAYEES)
        and (t.get("payee_name") or "").strip().lower() not in ignored
    ]
    test_txns.sort(key=lambda t: (t["date"], t["id"]), reverse=True)
    test_txns = test_txns[:limit]
    if not test_txns:
        return Report([f"No unmatched approved transactions in the last {months:g} month(s)."], 0)

    model = client.resolve_model(model_override or cfg.model)
    allowed_list = list(allowed)
    examples = build_history_examples(train_txns, allowed)
    system_prompt = build_system_prompt(allowed_list, examples, cfg.hints)

    by_id: dict[str, AiDecision] = {}
    usage = Usage()
    for i in range(0, len(test_txns), BATCH_SIZE):
        batch = test_txns[i : i + BATCH_SIZE]
        decisions, raw_usage = client.classify(model, system_prompt, batch, allowed_list)
        usage.add(raw_usage)
        for d in decisions:
            by_id[d.txn_id] = d

    min_rank = CONFIDENCE_RANK[cfg.min_confidence]
    tiers: dict[str, _TierStats] = {k: _TierStats() for k in ("high", "medium", "low")}
    applied_ok = applied_bad = abstained = 0
    diffs: list[str] = []

    for t in test_txns:
        truth_id = t["category_id"]
        truth_name = ctx.category_names.get(truth_id, "?")
        d = by_id.get(t["id"])
        guessed_id = allowed.get(d.category) if (d and d.category) else None
        if d and guessed_id is not None:
            tier = tiers[d.confidence]
            tier.total += 1
            if guessed_id == truth_id:
                tier.correct += 1

        confident = (
            d is not None
            and guessed_id is not None
            and CONFIDENCE_RANK.get(d.confidence, 0) >= min_rank
        )
        if not confident:
            abstained += 1
            continue
        assert d is not None and guessed_id is not None
        if guessed_id == truth_id:
            applied_ok += 1
        else:
            applied_bad += 1
            why = f": {_clean_reason(d.reason)}" if d.reason else ""
            diffs.append(
                f"  DIFF {_desc(t)}: AI chose {ctx.category_names[guessed_id]} "
                f"[{d.confidence}{why}], you chose {truth_name}"
            )

    applied = applied_ok + applied_bad
    pct = f"{100 * applied_ok / applied:.0f}%" if applied else "n/a"
    lines = [
        f"Model: {model} (min_confidence={cfg.min_confidence}, {len(examples)} history example(s))",
        f"Evaluated {len(test_txns)} unmatched transaction(s): "
        f"{applied} categorized ({applied_ok} right, {applied_bad} wrong — {pct}), "
        f"{abstained} abstained",
    ]
    for name in ("high", "medium", "low"):
        st = tiers[name]
        if st.total:
            tpct = f"{100 * st.correct / st.total:.0f}%"
            lines.append(f"  {name}: {st.correct}/{st.total} ({tpct})")
    if unmatched := unmatched_group_exclusions(ctx, cfg):
        diffs.append(f"warning: ai.exclude_groups matches no category group: {unmatched}")
    api_line = (
        f"API usage: {usage.calls} call(s), {usage.input_tokens} in / {usage.output_tokens} out "
        f"(cache read {usage.cache_read_tokens}, write {usage.cache_creation_tokens})"
    )
    return Report([*lines, *diffs, api_line], applied_bad, quiet_lines=[*lines, api_line])
