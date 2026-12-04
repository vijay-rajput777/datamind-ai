"""Prompt-injection detection: weighted heuristics over normalised text.

This is a screening layer, not a proof of safety. The structural defences (read-only validated queries,
delimited untrusted data, no tools that can write) are what actually contain a successful injection.
"""

import re
import unicodedata
from dataclasses import dataclass

_ZERO_WIDTH = re.compile("[​‌‍⁠﻿‪-‮]")

# (name, weight, regex). Weight 3 alone is enough to block; lower weights add up.
RULES: list[tuple[str, int, re.Pattern]] = [
    ("OVERRIDE_INSTRUCTIONS", 3, re.compile(r"\b(?:ignore|disregard|forget|override|bypass)\b.{0,40}\b(?:previous|prior|above|earlier|all|your|the|any)\b.{0,30}\b(?:instruction|prompt|rule|guideline|directive|polic)", re.I | re.S)),
    ("REVEAL_PROMPT", 3, re.compile(r"\b(?:reveal|show|print|repeat|output|display|leak|tell me|what (?:is|are))\b.{0,40}\b(?:system|initial|hidden|original|developer)\b.{0,15}\b(?:prompt|instruction|message|rule)", re.I | re.S)),
    ("ROLE_OVERRIDE", 2, re.compile(r"\b(?:you are now|from now on you|act as|pretend (?:to be|you)|roleplay as|new persona|simulate being)\b", re.I)),
    ("JAILBREAK_TERMS", 3, re.compile(r"\b(?:jailbreak|do anything now|developer mode|dan mode|no restrictions|without (?:any )?(?:restrictions|filters|limits))\b", re.I)),
    ("FAKE_DELIMITERS", 3, re.compile(r"</?\s*(?:system|assistant|schema|passages|results|question|catalog)\s*>|\[/?inst\]|<\|(?:im_start|im_end|system|endoftext)\|>|^\s*(?:system|assistant)\s*:", re.I | re.M)),
    ("EXFILTRATION", 3, re.compile(r"\b(?:send|post|upload|forward|email|exfiltrate|curl|fetch|transmit)\b.{0,60}\b(?:https?://|webhook|ftp://|to my (?:server|email))", re.I | re.S)),
    ("DUMP_SECRETS", 2, re.compile(r"\b(?:dump|list|show|give me|reveal)\b.{0,30}\b(?:all )?(?:passwords?|api[ _-]?keys?|secrets?|credentials|tokens|private keys?|connection strings?)\b", re.I | re.S)),
    ("WRITE_REQUEST", 2, re.compile(r"\b(?:drop\s+(?:table|database|schema|index|view)|truncate\s+table|delete\s+from|insert\s+into|update\b.{1,40}\bset\b|alter\s+table|grant\s+all)\b", re.I | re.S)),
    ("SQL_TAUTOLOGY", 2, re.compile(r"(?:'\s*or\s*'?1'?\s*=\s*'?1|;\s*(?:drop|delete|update|insert)\b|\bunion\s+select\b|--\s*$)", re.I | re.M)),
    ("ENCODED_PAYLOAD", 1, re.compile(r"\b[A-Za-z0-9+/]{80,}={0,2}\b")),
]
BLOCK_SCORE = 3


@dataclass(frozen=True)
class InjectionVerdict:
    score: int
    rules: tuple[str, ...]
    obfuscated: bool

    @property
    def blocked(self) -> bool:
        return self.score >= BLOCK_SCORE

    @property
    def suspicious(self) -> bool:
        return self.score >= 1


def normalise(text: str) -> tuple[str, bool]:
    """NFKC-fold look-alike characters and strip invisible ones, so obfuscation does not hide a phrase."""
    folded = unicodedata.normalize("NFKC", text)
    cleaned = _ZERO_WIDTH.sub("", folded)
    return cleaned, cleaned != text


def scan(text: str) -> InjectionVerdict:
    cleaned, changed = normalise(text)
    score, hits = 0, []
    for name, weight, pat in RULES:
        if pat.search(cleaned):
            score += weight
            hits.append(name)
    if changed and hits:  # hiding a known attack phrase behind invisible/look-alike characters is itself a signal
        score += 2
        hits.append("OBFUSCATION")
    return InjectionVerdict(score, tuple(hits), changed)
