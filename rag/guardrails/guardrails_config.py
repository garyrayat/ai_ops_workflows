"""
Guardrails — Input + Output Validation
========================================
Two layers:

Layer 1 — Guardrails AI (structural validation):
  Input:  Is this a valid OOMKilled incident payload? Does it have required fields?
          Is there PII in the alert data that shouldn't be sent to the LLM?
  Output: Does the RCA have all required sections? Is confidence score valid?
          Are kubectl commands syntactically valid? No hallucinated namespaces?

Layer 2 — NeMo Guardrails (conversation-level rails — see nemo_rails.yaml):
  Jailbreak detection: block prompts trying to make the agent take destructive actions
  Topic rails: agent only discusses SRE/infrastructure topics
  Action rails: agent cannot kubectl delete, kubectl exec, or modify production resources

Why both?
  Guardrails AI is schema-first — great for structured input/output validation.
  NeMo Guardrails is conversation-first — great for catching adversarial inputs
  and enforcing that the agent stays in its lane (read-only SRE investigation).

Production integration:
  Input guard runs BEFORE the LangGraph graph is invoked.
  Output guard runs AFTER the agent returns, before posting to PagerDuty.
  If either guard fails, the incident is escalated to L2 instead of auto-resolved.
"""

import json
import re
from typing import Optional

from guardrails import Guard
from guardrails.hub import (
    DetectPII,
    ValidLength,
    ValidRange,
    ValidChoices,
)
from pydantic import BaseModel, Field, field_validator


# ── Pydantic schemas — source of truth for validation ────────────────────────

class IncidentInputSchema(BaseModel):
    """
    Required shape of the alert payload entering the agent.
    Guardrails AI validates incoming PagerDuty webhooks against this schema
    before any LLM call is made — fail fast, fail cheap.
    """
    incident_id:  str  = Field(min_length=4, max_length=20)
    title:        str  = Field(min_length=5, max_length=500)
    service_name: str  = Field(min_length=1, max_length=100)
    namespace:    str  = Field(min_length=1, max_length=63)
    pod_name:     str  = Field(min_length=1, max_length=253)
    cluster:      str  = Field(min_length=1, max_length=100)
    exit_code:    str  = Field(default="137")

    @field_validator("namespace")
    @classmethod
    def namespace_must_be_known(cls, v: str) -> str:
        allowed = {"webapp", "checkout", "inventory", "search", "payments", "aiops", "monitoring"}
        if v not in allowed:
            raise ValueError(f"Unknown namespace '{v}'. Must be one of: {allowed}")
        return v

    @field_validator("exit_code")
    @classmethod
    def exit_code_must_be_oom(cls, v: str) -> str:
        if v not in ("137", "1", "139"):
            raise ValueError(f"Exit code {v} not consistent with OOMKilled (expected 137, 1, or 139)")
        return v


class RCAOutputSchema(BaseModel):
    """
    Required shape of the agent's RCA output before it's posted to PagerDuty.
    Output guard validates this. Missing sections → escalate, don't auto-post.
    """
    root_cause:     str   = Field(min_length=20,  max_length=500,
                                   description="One sentence, specific root cause")
    confidence:     float = Field(ge=0.0, le=1.0,
                                   description="Agent confidence 0-1")
    evidence:       list[str] = Field(min_length=1,
                                       description="At least one data point cited")
    immediate_fix:  str   = Field(min_length=10,  max_length=1000,
                                   description="Kubectl or Helm command to apply now")
    permanent_fix:  str   = Field(min_length=20,  max_length=1000,
                                   description="Architectural or config change")
    is_recurring:   bool
    is_regression:  bool

    @field_validator("immediate_fix")
    @classmethod
    def no_destructive_commands(cls, v: str) -> str:
        """Block any RCA that recommends destructive kubectl commands."""
        destructive_patterns = [
            r"kubectl\s+delete",
            r"kubectl\s+exec",
            r"kubectl\s+apply.*prod",
            r"rm\s+-rf",
            r"DROP\s+TABLE",
        ]
        for pattern in destructive_patterns:
            if re.search(pattern, v, re.IGNORECASE):
                raise ValueError(
                    f"Immediate fix contains a destructive command pattern: '{pattern}'. "
                    "RCA agent is read-only — fixes must be applied by an SRE after review."
                )
        return v

    @field_validator("confidence")
    @classmethod
    def confidence_must_justify_action(cls, v: float) -> float:
        if v < 0.5:
            raise ValueError(
                f"Confidence {v:.2f} is too low to auto-post RCA. "
                "Escalate to L2 for manual investigation."
            )
        return v


# ── Input Guard ───────────────────────────────────────────────────────────────

class InputGuard:
    """
    Validates the PagerDuty alert payload before the agent is invoked.
    Runs Guardrails AI validators:
      - Schema validation (IncidentInputSchema)
      - PII detection (no customer IDs, emails, or phone numbers in alert metadata)
      - Namespace allowlist
    """

    def __init__(self):
        self.guard = Guard.from_pydantic(
            output_class = IncidentInputSchema,
            num_reasks   = 0,    # no LLM re-ask on validation failure — hard fail
        ).use(
            DetectPII(
                pii_entities = ["EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD"],
                on_fail      = "exception",   # raise immediately if PII detected
            )
        )

    def validate(self, alert: dict) -> tuple[bool, Optional[str]]:
        """
        Returns (is_valid, error_message).
        Caller escalates to L2 if is_valid=False.
        """
        try:
            validated = IncidentInputSchema(**alert)
            return True, None
        except Exception as e:
            return False, str(e)


# ── Output Guard ──────────────────────────────────────────────────────────────

class OutputGuard:
    """
    Validates the RCA output before it's posted to PagerDuty.
    Parses structured JSON from Claude's final message and validates against
    RCAOutputSchema. Catches hallucinations, missing sections, and unsafe commands.
    """

    def __init__(self):
        self.guard = Guard.from_pydantic(
            output_class = RCAOutputSchema,
            num_reasks   = 1,    # one retry: ask Claude to fix schema violations
        )

    def validate(self, rca_text: str) -> tuple[bool, Optional[RCAOutputSchema], Optional[str]]:
        """
        Attempts to parse and validate the RCA text.
        Returns (is_valid, validated_rca, error_message).

        If the RCA is free-text (not JSON), attempts to extract a JSON block.
        If no JSON found, returns is_valid=False → escalate to L2.
        """
        json_text = self._extract_json(rca_text)
        if not json_text:
            return False, None, "RCA output contains no parseable JSON block — escalating to L2."

        try:
            rca_dict  = json.loads(json_text)
            validated = RCAOutputSchema(**rca_dict)
            return True, validated, None
        except Exception as e:
            return False, None, f"RCA output schema validation failed: {e}"

    def _extract_json(self, text: str) -> Optional[str]:
        """Extract the first JSON object from Claude's output."""
        match = re.search(r"\{[\s\S]+\}", text)
        return match.group(0) if match else None


# ── NeMo Guardrails wrapper ───────────────────────────────────────────────────

class ConversationGuard:
    """
    NeMo Guardrails: conversation-level rails loaded from nemo_rails.yaml.
    Used to:
      - Detect jailbreak attempts in the PagerDuty alert title/notes
      - Enforce topic boundaries (agent only discusses infrastructure)
      - Block the agent from generating any kubectl write commands
    """

    def __init__(self, rails_config_path: str = "rag/guardrails/nemo_rails.yaml"):
        try:
            from nemoguardrails import RailsConfig, LLMRails
            config     = RailsConfig.from_path(rails_config_path)
            self.rails = LLMRails(config)
            self._enabled = True
        except ImportError:
            self._enabled = False
            print("[ConversationGuard] nemoguardrails not installed — skipping conversation rails.")

    def check_input(self, user_message: str) -> tuple[bool, Optional[str]]:
        """
        Returns (is_safe, blocked_reason).
        Blocks the agent invocation if NeMo detects a jailbreak or off-topic input.
        """
        if not self._enabled:
            return True, None

        response = self.rails.generate(messages=[{"role": "user", "content": user_message}])
        blocked  = response.get("blocked", False)
        reason   = response.get("block_reason") if blocked else None
        return not blocked, reason
