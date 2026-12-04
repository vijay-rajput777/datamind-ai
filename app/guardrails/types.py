from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Finding:
    """One thing a guardrail noticed or did. `detail` never contains the matched sensitive text."""

    stage: str  # input | retrieval | result | output
    rule: str  # e.g. PROMPT_INJECTION, PII_EMAIL, SECRET_LEAK
    action: str  # BLOCK | REDACT | DROP | FLAG
    detail: str = ""
    count: int = 1

    def to_dict(self) -> dict:
        return asdict(self)


def merge(existing: list[dict] | None, new: list[Finding]) -> list[dict]:
    """Append findings, folding repeats of the same (stage, rule, action) into one with a count."""
    out = [dict(f) for f in (existing or [])]
    for f in new:
        for e in out:
            if (e["stage"], e["rule"], e["action"]) == (f.stage, f.rule, f.action):
                e["count"] += f.count
                break
        else:
            out.append(f.to_dict())
    return out
