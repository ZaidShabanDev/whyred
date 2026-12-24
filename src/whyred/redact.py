import re
from collections import Counter
from dataclasses import dataclass
from functools import partial

# Skip values that are already hidden, by us or by Azure DevOps' own *** masking.
_NOT_HIDDEN_YET = r"(?!\[REDACTED:)(?!\*{3})"
_QUOTED_OR_BARE_VALUE = r"\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s\"';,]+"
_SECRET_NAME_ENDINGS = (
    r"password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|account[_-]?key|credentials?|_auth"
)
_SECRET_NAME = rf"[A-Za-z0-9_.:-]{{0,60}}(?:{_SECRET_NAME_ENDINGS})"


@dataclass(frozen=True)
class RedactionRule:
    name: str
    pattern: re.Pattern[str]


@dataclass(frozen=True)
class RedactionResult:
    text: str
    counts: dict[str, int]

    @property
    def total(self) -> int:
        return sum(self.counts.values())


# Order matters: exact formats first, broad keyword rules last, so each secret gets the most specific label.
RULES: tuple[RedactionRule, ...] = (
    RedactionRule(
        "private_key",
        re.compile(
            r"(?P<secret>-----BEGIN[A-Z ]*PRIVATE KEY-----(?:.*?-----END[A-Z ]*PRIVATE KEY-----|.*))",
            re.DOTALL,
        ),
    ),
    RedactionRule(
        "jwt",
        re.compile(r"(?P<secret>\beyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*)"),
    ),
    RedactionRule(
        "url_credentials",
        re.compile(rf"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:{_NOT_HIDDEN_YET}(?P<secret>[^\s/@]+)@", re.IGNORECASE),
    ),
    RedactionRule(
        "authorization",
        re.compile(
            rf"\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token|negotiate|ntlm)\s+"
            rf"{_NOT_HIDDEN_YET}(?P<secret>[^\s\"']+)",
            re.IGNORECASE,
        ),
    ),
    RedactionRule(
        "aws_access_key_id",
        re.compile(r"(?P<secret>\b(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}\b)"),
    ),
    RedactionRule(
        "aws_secret_access_key",
        re.compile(
            rf"aws_?secret_?(?:access_?)?key[\"']?\s*[:=]\s*[\"']?{_NOT_HIDDEN_YET}"
            r"(?P<secret>[A-Za-z0-9/+=]{40})(?![A-Za-z0-9/+=])",
            re.IGNORECASE,
        ),
    ),
    # Microsoft documents 84 characters with a fixed AZDO signature near the end, but not the exact alphabet.
    RedactionRule(
        "azure_devops_pat",
        re.compile(r"(?P<secret>\b[A-Za-z0-9]{72,80}AZDO[A-Za-z0-9]{0,8}\b)"),
    ),
    RedactionRule(
        "azure_devops_pat",
        re.compile(r"(?P<secret>\b[a-z0-9]{52}\b)"),
    ),
    RedactionRule(
        "github_token",
        re.compile(r"(?P<secret>\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,}))"),
    ),
    RedactionRule(
        "anthropic_api_key",
        re.compile(r"(?P<secret>\bsk-ant-[A-Za-z0-9_-]{20,})"),
    ),
    RedactionRule(
        "password",
        re.compile(
            rf"\b(?:password|pwd)\s*=\s*{_NOT_HIDDEN_YET}(?P<secret>\"[^\"\r\n]*\"|'[^'\r\n]*'|[^;\r\n\"']+)",
            re.IGNORECASE,
        ),
    ),
    RedactionRule(
        "sqlcmd_password",
        re.compile(rf"(?i:\bsqlcmd\b)[^\r\n]*?\s-P\s*{_NOT_HIDDEN_YET}(?P<secret>[^\s\"']+)"),
    ),
    RedactionRule(
        "secret_argument",
        re.compile(
            rf"(?<![\w-])(?:--?|/)(?:password|passwd|pwd|token|api-?key|secret|client-?secret)(?:\s+|[:=])"
            rf"{_NOT_HIDDEN_YET}(?!-)(?P<secret>[^\s\"']+)",
            re.IGNORECASE,
        ),
    ),
    RedactionRule(
        "sas_signature",
        re.compile(rf"[?&]sig={_NOT_HIDDEN_YET}(?P<secret>[^&\s\"'#<>]+)", re.IGNORECASE),
    ),
    # nuget.config and web.config appSettings: <add key="ClearTextPassword" value="..."/>
    RedactionRule(
        "xml_secret",
        re.compile(
            rf"\bkey\s*=\s*[\"']{_SECRET_NAME}[\"']\s+value\s*=\s*{_NOT_HIDDEN_YET}"
            r"(?P<secret>\"[^\"\r\n]+\"|'[^'\r\n]+')",
            re.IGNORECASE,
        ),
    ),
    # The closing tag is required, so a C# generic such as Task<AccessToken> in a compile error is left alone.
    RedactionRule(
        "xml_secret",
        re.compile(
            rf"<(?P<tag>{_SECRET_NAME})(?:\s[^>\r\n]*)?>{_NOT_HIDDEN_YET}(?P<secret>[^<\r\n]+)</(?P=tag)\s*>",
            re.IGNORECASE,
        ),
    ),
    RedactionRule(
        "secret",
        re.compile(
            rf"\b[A-Za-z0-9_.-]{{0,60}}(?:{_SECRET_NAME_ENDINGS})[\"']?\s*[:=]\s*{_NOT_HIDDEN_YET}"
            rf"(?P<secret>{_QUOTED_OR_BARE_VALUE})",
            re.IGNORECASE,
        ),
    ),
)


def redact(text: str) -> RedactionResult:
    """Replace every secret in `text` with [REDACTED:<rule>], keeping the line count unchanged."""
    counts: Counter[str] = Counter()
    for rule in RULES:
        text, found = rule.pattern.subn(partial(_hide_secret, rule_name=rule.name), text)
        if found:
            counts[rule.name] += found
    return RedactionResult(text=text, counts=dict(counts))


def _hide_secret(match: re.Match[str], rule_name: str) -> str:
    whole = match.group(0)
    secret_start = match.start("secret") - match.start()
    secret_end = match.end("secret") - match.start()
    kept_line_breaks = "".join(re.findall(r"\r?\n", match.group("secret")))
    return whole[:secret_start] + f"[REDACTED:{rule_name}]" + kept_line_breaks + whole[secret_end:]
