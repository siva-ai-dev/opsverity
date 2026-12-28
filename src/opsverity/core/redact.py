"""Finding secrets and removing them from text. Patterns can miss unusual secrets."""

import hashlib
import re

NAME = re.compile(r"PASS|SECRET|TOKEN|API_?KEY|PRIVATE|CREDENTIAL|ACCESS_KEY", re.I)
URL_LOGIN = re.compile(r"(?<=://)([^/\s:@]*):([^/\s@]+)@")
ASSIGNED = re.compile(
    r"(?i)\b([\w-]*(?:password|passwd|secret|token|api[_-]?key)[\w-]*[\"']?\s*[=:]\s*[\"']?)([^\s\"',;&]+)"
)
BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[a-z0-9._~+/=-]{8,}")
HIDDEN = "[hidden]"


def is_secret(name: str, value: str) -> bool:
    return bool(NAME.search(name) or URL_LOGIN.search(value or ""))


def fingerprint(value: str) -> str:
    """Lets us see that a secret changed without storing it."""
    return "secret:" + hashlib.sha256(value.encode()).hexdigest()[:12]


def secret_values(env: dict[str, str]) -> set[str]:
    found = set()
    for name, value in env.items():
        if NAME.search(name) and len(value) >= 4:
            found.add(value)
        found.update(m[2] for m in URL_LOGIN.finditer(value) if len(m[2]) >= 4)
    return found


def redact(text: str, known: set[str] = frozenset()) -> str:
    for value in sorted(known, key=len, reverse=True):
        text = text.replace(value, HIDDEN)
    text = URL_LOGIN.sub(rf"\1:{HIDDEN}@", text)
    text = BEARER.sub(rf"\1 {HIDDEN}", text)
    return ASSIGNED.sub(rf"\1{HIDDEN}", text)
