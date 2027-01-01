"""Assessors for the optional AI fraud assessment. Model-agnostic: the live one speaks the
OpenAI-compatible chat-completions protocol that most model servers and gateways (including a
BOSS install's model gateway) expose, so any configured model can sit behind it. The scripted
one is zero-spend and deterministic, for tests and the scripted acceptance run.

CLAIMS_AI_MODE      off (default) | scripted | openai_compatible
CLAIMS_AI_BASE_URL  the server's base URL (…/v1)
CLAIMS_AI_MODEL     the model name the server knows
CLAIMS_AI_KEY_ENV   the NAME of the environment variable that holds the key (the value is
                    resolved from the vault into the environment by BOSS; it is never logged)"""
from __future__ import annotations

import json
import os
import urllib.request
from typing import Optional

from .fraud import Assessor, ScriptedAssessor


class OpenAICompatibleAssessor:
    def __init__(self, base_url: str, model: str, key_env: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._key_env = key_env
        self.timeout = timeout

    def complete(self, instruction: str, evidence_json: str) -> str:
        body = json.dumps({
            "model": self.model, "temperature": 0,
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": "<claim_evidence>\n" + evidence_json
                                            + "\n</claim_evidence>"},
            ]}).encode("utf-8")
        request = urllib.request.Request(self.base_url + "/chat/completions", data=body,
                                         method="POST",
                                         headers={"Content-Type": "application/json"})
        key = os.environ.get(self._key_env, "")
        if key:
            request.add_header("Authorization", "Bearer " + key)
        with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310
            answer = json.loads(response.read().decode("utf-8"))
        return answer["choices"][0]["message"]["content"]


def from_env() -> Optional[Assessor]:
    mode = os.environ.get("CLAIMS_AI_MODE", "off").strip().lower()
    if mode == "scripted":
        return ScriptedAssessor()
    if mode == "openai_compatible":
        base = os.environ.get("CLAIMS_AI_BASE_URL", "")
        model = os.environ.get("CLAIMS_AI_MODEL", "")
        if base and model:
            return OpenAICompatibleAssessor(base, model,
                                            os.environ.get("CLAIMS_AI_KEY_ENV",
                                                           "CLAIMS_AI_API_KEY"))
    return None
