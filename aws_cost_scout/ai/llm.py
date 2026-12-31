"""
ai/llm.py
---------
The language model that writes the explanation: Amazon Bedrock.

Bedrock runs inside AWS and uses the same AWS credentials (profile, SSO or
IAM role) as the scan, so there is no API key to store and the finding data
does not leave AWS. The model only rewrites and prioritizes; every number
comes from the rule engine (ai/explain.py checks this).

    get_llm("bedrock", session)   Bedrock Converse API
                                  model: BEDROCK_MODEL_ID (default amazon.nova-lite-v1:0)
                                  region: BEDROCK_REGION (default us-east-1)
    get_llm("mock")               no model call: builds the answer from the retrieved notes.
                                  For demos without Bedrock access and for the tests; the report says so.

Needs bedrock:InvokeModel and model access enabled in the Bedrock console.
"""

from __future__ import annotations

import json
import os
import re

DEFAULT_BEDROCK_MODEL = "amazon.nova-lite-v1:0"
PROVIDERS = ("bedrock", "mock")


class LLMError(RuntimeError):
    """The model could not be called (credentials, model access, network)."""


class BedrockLLM:
    name = "bedrock"

    def __init__(self, session=None, region: str | None = None, model_id: str | None = None):
        try:                                       # loads .env once (python-dotenv), if present
            import aws_cost_scout.utils.config     # noqa: F401
        except Exception:
            pass
        if session is None:
            import boto3
            session = boto3.Session()
        self.region = region or os.environ.get("BEDROCK_REGION", "us-east-1")
        self.model = model_id or os.environ.get("BEDROCK_MODEL_ID", DEFAULT_BEDROCK_MODEL)
        self.client = session.client("bedrock-runtime", region_name=self.region)

    def complete(self, system: str, user: str, max_tokens: int = 700) -> str:
        try:
            resp = self.client.converse(
                modelId=self.model,
                system=[{"text": system}],
                messages=[{"role": "user", "content": [{"text": user}]}],
                inferenceConfig={"maxTokens": max_tokens, "temperature": 0.2},
            )
        except Exception as exc:
            raise LLMError(f"Bedrock model {self.model} in {self.region}: {exc}. Check that model access is "
                           "enabled in the Bedrock console and that your profile allows bedrock:InvokeModel. "
                           "Use --ai-provider mock to try the AI layer without Bedrock.") from exc
        return "".join(part.get("text", "") for part in resp["output"]["message"]["content"])


class MockLLM:
    """Deterministic stand-in: no network, no cost. Uses only the finding and the retrieved notes."""

    name = "mock"
    model = "mock (no model call)"

    def complete(self, system: str, user: str, max_tokens: int = 700) -> str:
        finding = _section(user, "FINDING")
        notes = _section(user, "BEST PRACTICES")
        ids = re.findall(r"^\[([a-z]{3}-\d{2})\]", notes, flags=re.M)
        first = re.search(r"^\[[a-z]{3}-\d{2}\] [^\n]+\n([^\n]+)", notes, flags=re.M)
        title = re.search(r"^Title: (.+)$", finding, flags=re.M)
        action = re.search(r"^Action: (.+)$", finding, flags=re.M)
        sev = re.search(r"^Severity: (\w+)", finding, flags=re.M)
        tip = (first.group(1).split(". ")[0].rstrip(".") + ".") if first else ""
        return json.dumps({
            "explanation": f"{title.group(1) if title else 'This finding'}. {tip}".strip(),
            "priority": {"HIGH": "high", "LOW": "low"}.get(sev.group(1).upper() if sev else "", "medium"),
            "steps": [
                "Confirm with the resource owner that the evidence matches how the database is used.",
                action.group(1) if action else "Apply the recommended change.",
                "Watch the CloudWatch metrics for a week after the change.",
            ],
            "sources": ids[:2],
        })


def _section(text: str, name: str) -> str:
    m = re.search(rf"### {name}\n(.*?)(?=\n### |\Z)", text, flags=re.S)
    return m.group(1) if m else ""


def get_llm(provider: str = "bedrock", session=None, region: str | None = None):
    provider = (provider or "bedrock").lower()
    if provider == "mock":
        return MockLLM()
    if provider == "bedrock":
        return BedrockLLM(session=session, region=region)
    raise LLMError(f"Unknown AI provider {provider!r}. Choose one of: {', '.join(PROVIDERS)}")
