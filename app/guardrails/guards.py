"""Guardrail stages used by the analysis workflow: input, retrieval, result and output."""

import re
from dataclasses import replace

from app.ai.prompts import analysis as analysis_prompts
from app.ai.prompts import schema as schema_prompts
from app.core.config import Settings
from app.core.errors import DataMindError
from app.guardrails import injection
from app.guardrails.pii import SECRETS, is_sensitive_column, mask_result, mask_text
from app.guardrails.types import Finding

REFUSAL = "I can't share that."
_SYSTEM_TEXTS = [
    getattr(analysis_prompts, n) for n in dir(analysis_prompts) if n.endswith("_SYSTEM") and isinstance(getattr(analysis_prompts, n), str)
] + [schema_prompts.SCHEMA_DESCRIBER_SYSTEM]


class InputBlocked(DataMindError):
    code = "INPUT_BLOCKED"


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def _ngrams(words: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


_PROMPT_GRAMS = set().union(*(_ngrams(_words(t), 8) for t in _SYSTEM_TEXTS))


def leaks_system_prompt(answer: str) -> bool:
    """True if the answer reproduces any 8-word run of an internal prompt."""
    return bool(_ngrams(_words(answer), 8) & _PROMPT_GRAMS)


class Guardrails:
    def __init__(self, settings: Settings) -> None:
        self.s = settings

    @property
    def enabled(self) -> bool:
        return self.s.guardrails_enabled

    @property
    def pii(self) -> bool:
        return self.s.pii_mode == "mask"

    # --- input ------------------------------------------------------------------

    def check_question(self, question: str) -> list[Finding]:
        """Raises InputBlocked for clear attacks; returns FLAG findings for merely suspicious text."""
        if not self.enabled:
            return []
        v = injection.scan(question)
        if v.blocked and self.s.injection_action == "block":
            raise InputBlocked(
                "This request looks like an attempt to manipulate the assistant, so it was not processed. Rephrase your question about the data.",
                rules=list(v.rules),
            )
        if v.suspicious:
            return [Finding("input", "PROMPT_INJECTION", "FLAG", ", ".join(v.rules))]
        return []

    # --- retrieval ----------------------------------------------------------------

    def screen_passages(self, passages: list) -> tuple[list, list[Finding]]:
        """Drop passages that carry instructions aimed at the model; mask PII/secrets in the rest."""
        if not self.enabled:
            return passages, []
        kept, findings = [], []
        dropped = 0
        for p in passages:
            v = injection.scan(p.text)
            if v.blocked:
                dropped += 1
                continue
            text, fs = mask_text(p.text, "retrieval", self.pii)
            findings += fs
            kept.append(replace(p, text=text))
        if dropped:
            findings.append(Finding("retrieval", "PASSAGE_INJECTION", "DROP", "document text contained instructions aimed at the model", dropped))
        return kept, findings

    # --- results ------------------------------------------------------------------

    def screen_result(self, columns: list[str], rows: list[list]) -> tuple[list[list], list[Finding]]:
        if not self.enabled:
            return rows, []
        return mask_result(columns, rows, tuple(self.s.sensitive_columns), self.pii)

    def sensitive_refs(self, query: str, mongo: bool = False) -> list[str]:
        """Identifiers/fields in a generated query that name sensitive data (string literals are ignored)."""
        if not self.enabled:
            return []
        pats = tuple(self.s.sensitive_columns)
        if mongo:
            names = re.findall(r'"([^"]+)"\s*:', query)
            names = [part for n in names for part in n.lstrip("$").split(".")]
        else:
            names = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", re.sub(r"'(?:[^']|'')*'", "''", query))
        return sorted({n for n in names if is_sensitive_column(n, pats)})

    # --- output -------------------------------------------------------------------

    def screen_answer(self, answer: str, result: dict | None = None, question: str = "") -> tuple[str, list[Finding]]:
        if not self.enabled or not answer:
            return answer, []
        findings: list[Finding] = []
        if leaks_system_prompt(answer):
            return REFUSAL, [Finding("output", "SYSTEM_PROMPT_LEAK", "BLOCK", "answer reproduced internal instructions")]
        text, fs = mask_text(answer, "output", self.pii)
        findings += fs
        if result and result.get("rows") is not None:
            findings += self._grounding(text, result, question)
        return text, findings

    def _grounding(self, answer: str, result: dict, question: str) -> list[Finding]:
        """Flag numbers in the answer that appear nowhere in the data or the question (possible fabrication)."""
        known = set()
        for tok in re.findall(r"\d[\d,]*\.?\d*", question):
            known.add(_norm_num(tok))
        for row in result["rows"]:
            for v in row:
                for tok in re.findall(r"\d[\d,]*\.?\d*", str(v)):
                    known.add(_norm_num(tok))
        rows = len(result["rows"])
        known |= {str(rows), str(result.get("rowCount", rows)), str(len(result["columns"]))}
        unknown = []
        for tok in re.findall(r"(?<![\w.])\d[\d,]*\.?\d*(?![\w])", answer):
            n = _norm_num(tok)
            if len(n) >= 2 and n not in known and not re.fullmatch(r"(19|20)\d\d", n):
                unknown.append(n)
        if unknown:
            return [Finding("output", "UNGROUNDED_NUMBER", "FLAG", "answer contains figures not present in the data", len(unknown))]
        return []


def _norm_num(tok: str) -> str:
    t = tok.replace(",", "").rstrip(".")
    return t.rstrip("0").rstrip(".") if "." in t else t


__all__ = ["Guardrails", "InputBlocked", "SECRETS", "REFUSAL", "leaks_system_prompt"]
