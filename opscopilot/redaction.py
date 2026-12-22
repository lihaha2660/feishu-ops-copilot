"""Defence-in-depth redaction for tool output and model responses.

The redactor is deliberately deterministic and local: secrets never need to be
sent to a second model or an external DLP service to be masked. It reports
only category counts, never the matched values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping


@dataclass(frozen=True, slots=True)
class Finding:
    category: str
    count: int


@dataclass(frozen=True, slots=True)
class RedactionResult:
    text: str
    findings: tuple[Finding, ...] = ()

    @property
    def total(self) -> int:
        return sum(item.count for item in self.findings)


_SENSITIVE_WORDS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "api_key",
    "api-key",
    "apikey",
    "access_key",
    "secret_key",
    "private_key",
    "authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
)

_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?P<prefix>
        (?P<quote>["']?)
        (?P<key>
            password|passwd|pwd|secret|token|api[_-]?key|apikey|
            access[_-]?key|secret[_-]?key|private[_-]?key|authorization|
            set-cookie|cookie|x-api-key|
            client[_-]?secret|app[_-]?secret|access[_-]?token|refresh[_-]?token|
            auth[_-]?token|api[_-]?token
        )
        (?P=quote)\s*[:=]\s*
    )
    (?:
        "(?P<double>[^"\r\n]*)" |
        '(?P<single>[^'\r\n]*)' |
        (?P<bare>[^\s,;&}\[\]\r\n]+)
    )
    """
)

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{5,}\b")
_PROVIDER_KEY = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,}|"
    r"glpat-[A-Za-z0-9_-]{16,}|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|"
    r"AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{8,}={0,2}")
_URL_USERINFO = re.compile(
    r"(?i)(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<user>[^\s:/@]+):(?P<password>[^\s/@]+)@"
)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PRIVATE_IPV4 = re.compile(
    r"(?<![\d.])(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?![\d.])"
)
_PLACEHOLDER = re.compile(r"\[REDACTED:[a-z-]+\]")
_BENIGN_VALUES = {"", "null", "none", "true", "false", "undefined", "expired", "***", "******", "bearer"}


@dataclass(frozen=True, slots=True)
class _Rule:
    category: str
    pattern: re.Pattern[str]
    replacement: Any


class Redactor:
    """Mask credentials, private keys, emails and private network addresses."""

    def __init__(self, *, mask_emails: bool = True, mask_private_ips: bool = True) -> None:
        self.mask_emails = mask_emails
        self.mask_private_ips = mask_private_ips

    def redact(self, text: str) -> RedactionResult:
        if not isinstance(text, str) or not text:
            return RedactionResult(str(text or ""))
        counts: dict[str, int] = {}
        value = text

        def count(category: str, n: int = 1) -> None:
            if n:
                counts[category] = counts.get(category, 0) + n

        value, n = _PRIVATE_KEY.subn("[REDACTED:private-key]", value)
        count("private_key", n)

        def replace_bearer(match: re.Match[str]) -> str:
            return "Bearer [REDACTED:token]"

        value, n = _BEARER.subn(replace_bearer, value)
        count("bearer", n)

        value, n = _JWT.subn("[REDACTED:jwt]", value)
        count("jwt", n)

        value, n = _PROVIDER_KEY.subn("[REDACTED:api-key]", value)
        count("api_key", n)

        def replace_userinfo(match: re.Match[str]) -> str:
            return f"{match.group('scheme')}[REDACTED:credentials]@"

        value, n = _URL_USERINFO.subn(replace_userinfo, value)
        count("url_credentials", n)

        def replace_assignment(match: re.Match[str]) -> str:
            raw = next((match.group(name) for name in ("double", "single", "bare") if match.group(name) is not None), "")
            if not raw or _PLACEHOLDER.fullmatch(raw) or raw.lower() in _BENIGN_VALUES:
                return match.group(0)
            count("credential", 1)
            quote = match.group("quote") or ('"' if match.group("double") is not None else "'" if match.group("single") is not None else "")
            placeholder = "[REDACTED:credential]"
            return f"{match.group('prefix')}{quote}{placeholder}{quote}"

        value = _ASSIGNMENT.sub(replace_assignment, value)

        if self.mask_emails:
            def mask_email(match: re.Match[str]) -> str:
                raw = match.group(0)
                if _PLACEHOLDER.search(raw):
                    return raw
                local, _, domain = raw.partition("@")
                count("email", 1)
                return f"{local[:1]}***@{domain}"

            value = _EMAIL.sub(mask_email, value)
        if self.mask_private_ips:
            value, n = _PRIVATE_IPV4.subn("[REDACTED:private-ip]", value)
            count("private_ip", n)

        findings = tuple(Finding(key, counts[key]) for key in sorted(counts))
        return RedactionResult(value, findings)

    def redact_data(self, value: Any) -> tuple[Any, tuple[Finding, ...]]:
        """Recursively redact strings and values under credential-like keys."""
        counts: dict[str, int] = {}

        def add(findings: Iterable[Finding]) -> None:
            for item in findings:
                counts[item.category] = counts.get(item.category, 0) + item.count

        def walk(item: Any) -> Any:
            if isinstance(item, str):
                result = self.redact(item)
                add(result.findings)
                return result.text
            if isinstance(item, Mapping):
                cleaned: dict[Any, Any] = {}
                for key, val in item.items():
                    normalized = str(key).strip().lower().replace("-", "_")
                    if (
                        normalized in {word.replace("-", "_") for word in _SENSITIVE_WORDS}
                        and isinstance(val, (str, int, float))
                        and str(val).strip().lower() not in _BENIGN_VALUES
                        and not _PLACEHOLDER.fullmatch(str(val).strip())
                    ):
                        counts["credential"] = counts.get("credential", 0) + 1
                        cleaned[key] = "[REDACTED:credential]"
                    else:
                        cleaned[key] = walk(val)
                return cleaned
            if isinstance(item, tuple):
                return [walk(entry) for entry in item]
            if isinstance(item, list):
                return [walk(entry) for entry in item]
            return item

        cleaned = walk(value)
        findings = tuple(Finding(key, counts[key]) for key in sorted(counts))
        return cleaned, findings
