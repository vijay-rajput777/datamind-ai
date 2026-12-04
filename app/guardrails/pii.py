"""PII and secret detection and masking. Pure functions, no network, no model."""

import re
from collections import Counter

from app.guardrails.types import Finding

EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
SSN = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,4})?\b")
PHONE = re.compile(r"(?<![\w.])(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?)?\d{2,4}[\s.-]\d{3,4}[\s.-]?\d{3,4}(?!\w)")
PAN_IN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")  # Indian PAN
IPV4 = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")
SECRETS = {
    "API_KEY": re.compile(r"\b(?:gsk_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|dm_[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{30,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
    "JWT": re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    "PRIVATE_KEY": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "CONNECTION_STRING": re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:@/]+:[^\s@/]+@[^\s/]+", re.I),
}
DEFAULT_SENSITIVE_COLUMNS = (
    "password", "passwd", "pwd", "secret", "token", "api_key", "apikey", "private_key", "ssn", "social_security",
    "card_number", "cardnumber", "credit_card", "cvv", "cvc", "pin_code", "aadhaar", "aadhar", "passport",
)


def luhn_ok(digits: str) -> bool:
    total, flip = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if flip:
            d *= 2
            d -= 9 if d > 9 else 0
        total += d
        flip = not flip
    return total % 10 == 0


def _card_matches(text: str):
    for m in CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and luhn_ok(digits) and len(set(digits)) > 1:
            yield m


def mask_email(value: str) -> str:
    local, _, domain = value.partition("@")
    return f"{local[:1]}***@{domain}"


def _digits(m: re.Match) -> int:
    return len(re.sub(r"\D", "", m.group()))


def mask_text(text: str, stage: str = "output", pii: bool = True) -> tuple[str, list[Finding]]:
    """Redact secrets always, and PII when `pii` is true. Returns the new text and what was found."""
    found: Counter[str] = Counter()

    def sub(pattern, label, repl, text, guard=None):
        def f(m):
            if guard and not guard(m):
                return m.group()
            found[label] += 1
            return repl(m) if callable(repl) else repl

        return pattern.sub(f, text)

    for label, pat in SECRETS.items():
        text = sub(pat, f"SECRET_{label}", "[REDACTED:SECRET]", text)
    if pii:
        text = sub(EMAIL, "PII_EMAIL", lambda m: mask_email(m.group()), text)
        text = sub(SSN, "PII_SSN", "[REDACTED:SSN]", text)
        card_spans = {m.span() for m in _card_matches(text)}
        text = sub(CARD, "PII_CARD", lambda m: "[REDACTED:CARD ****" + re.sub(r"\D", "", m.group())[-4:] + "]", text, guard=lambda m: m.span() in card_spans)
        text = sub(IBAN, "PII_IBAN", "[REDACTED:IBAN]", text, guard=lambda m: _digits(m) >= 2 and len(m.group().replace(" ", "")) >= 15)
        text = sub(PAN_IN, "PII_PAN", "[REDACTED:PAN]", text)
        text = sub(PHONE, "PII_PHONE", "[REDACTED:PHONE]", text, guard=lambda m: 9 <= _digits(m) <= 15)
        text = sub(IPV4, "PII_IP", "[REDACTED:IP]", text)
    return text, [Finding(stage, rule, "REDACT", "masked in text", n) for rule, n in found.items()]


def is_sensitive_column(name: str, patterns: tuple[str, ...] | list[str] = DEFAULT_SENSITIVE_COLUMNS) -> bool:
    n = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    compact = n.replace("_", "")
    return any(p.replace("_", "") in compact for p in patterns)


def mask_result(
    columns: list[str], rows: list[list], patterns: tuple[str, ...] | list[str], pii: bool, stage: str = "result"
) -> tuple[list[list], list[Finding]]:
    """Redact whole sensitive columns by name and PII/secrets inside string cells."""
    sensitive = [is_sensitive_column(c, patterns) for c in columns]
    found: Counter[str] = Counter()
    out: list[list] = []
    for row in rows:
        new = []
        for i, v in enumerate(row):
            if sensitive[i] and v is not None:
                found["SENSITIVE_COLUMN"] += 1
                new.append("[REDACTED]")
            elif isinstance(v, str) and v:
                masked, fs = mask_text(v, stage, pii)
                for f in fs:
                    found[f.rule] += f.count
                new.append(masked)
            else:
                new.append(v)
        out.append(new)
    cols = sorted({c for c, s in zip(columns, sensitive) if s})
    findings = [Finding(stage, rule, "REDACT", ("columns: " + ", ".join(cols))[:200] if rule == "SENSITIVE_COLUMN" else "masked in result cells", n) for rule, n in found.items()]
    return out, findings
