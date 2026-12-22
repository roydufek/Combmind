"""Secret scrubbing for anything that enters the archive (conversation text, screenshot descriptions).

Conservative on purpose: a false positive costs a few characters of a log line; a false negative puts a credential in the brain.
"""
from __future__ import annotations

import re

def _looks_secret(v: str) -> bool:
    """A random-looking credential, not a name: 8+ chars of token alphabet mixing upper+lower or letters+digits; never a path,
    file name, --flag, ENV_NAME or record id."""
    if len(v) < 8 or not re.fullmatch(r"[A-Za-z0-9._~+=-]+", v):
        return False
    if v.startswith(("-", "~", ".")) or re.fullmatch(r"[A-Z][A-Z0-9_]+", v) or re.fullmatch(r"[A-Z]-\d{4}", v):
        return False
    if re.search(r"\.(md|py|sh|ps1|json|ya?ml|toml|env|txt|conf|cfg|pem|key|crt|pub|db|log|service|timer)$", v, re.I):
        return False
    letters, digits = re.search(r"[A-Za-z]", v), re.search(r"\d", v)
    mixed_case = re.search(r"[a-z]", v) and re.search(r"[A-Z]", v)
    return bool(letters and (digits or mixed_case))


PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[private-key]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "[jwt]"),
    (re.compile(r"\b(sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{16,}|xox[abpr]-[A-Za-z0-9-]{10,}"
                r"|AKIA[0-9A-Z]{16}|tskey-[A-Za-z0-9-]{16,}|ya29\.[A-Za-z0-9_-]{20,}"
                r"|brn_[A-Za-z0-9_-]{20,})"), "[token]"),     # v0.17.2: the brain's own connection keys
    (re.compile(r"(?i)\b((?:pass(?:word|wd)?|secret|token|api[_-]?key|auth(?:orization)?|bearer|private[_-]?key|client[_-]?secret)"
                r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;]{6,})"), r"\1[redacted]"),
    # v0.9.0 (L-0193): a value QUOTED right after a secret word, at any length — "Gotify token `AK…`", "PAT: `…`", "key is '…'".
    # A short token in prose passed every format-based pattern above (redact by context, not by length — L-0183). Only values
    # that LOOK random are redacted (see _looks_secret): paths, file names, flags and ENV_NAMES after "key"/"token" stay readable.
    (re.compile(r"(?i)\b((?:token|key|pat|password|passwd|passphrase|secret|credential)s?\b[^`\"'\n]{0,15}[`\"'])"
                r"(?!\[)([^`\"'\s]{6,})([`\"'])"),
     lambda m: m.group(1) + ("[redacted]" if _looks_secret(m.group(2)) else m.group(2)) + m.group(3)),
    # v0.30.0 (T-0181): config-file syntax — a secret word, then whitespace, then the value ("client-key Ab3…" in Proxmox's
    # domains.cfg, "password hunter2x…" in .netrc-style files). Only values that LOOK random are redacted, so prose like
    # "password manager" or "token budget" stays readable.
    (re.compile(r"(?i)\b((?:client[-_]?(?:key|secret)|secret|password|passwd|passphrase|token|api[-_]?key|access[-_]?key|"
                r"private[-_]?key|auth[-_]?key)[ \t]+)([^\s\"',;]{8,})"),
     lambda m: m.group(1) + ("[redacted]" if _looks_secret(m.group(2)) else m.group(2))),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[redacted]"),
    (re.compile(r"(https?://[^\s:/@]+:)([^\s@/]{6,})(@)"), r"\1[redacted]\3"),          # user:password@host
    (re.compile(r"\b[0-9a-f]{40,}\b"), "[hex]"),                                          # long hex = tokens/hashes
    (re.compile(r"\b[A-Za-z0-9+_-]{48,}={0,2}"), "[blob]"),        # long base64-ish runs ('/' excluded: file paths survive)
]


def scrub(text: str) -> str:
    for pat, rep in PATTERNS:
        text = pat.sub(rep, text)
    return text
