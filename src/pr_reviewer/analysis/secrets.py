"""Committed-secret detection and redaction.

Secret values in the change are (1) reported as a critical security finding without
needing the LLM, and (2) masked everywhere the diff leaves the developer's machine or
is stored: the LLM prompt, saved review history and the UI.
"""
from __future__ import annotations

import fnmatch
import math
import re
from typing import Optional

from .changeset import ChangeSet
from .rules import Evidence, Finding

MASK = "«redacted-secret»"

# Well-known credential formats (value-only patterns).
_TOKEN_PATTERNS = [
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_\-]{30,}")),
    ("Google OAuth client secret", re.compile(r"GOCSPX-[0-9A-Za-z_\-]{20,}")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[0-9A-Za-z]{30,}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[0-9A-Za-z\-]{10,}\b")),
    # sk- / sk-proj- + 20+ key characters mixing upper case, lower case and digits, and not `-word-word` (CSS class
    # names such as `sk-chasing-dots-spinner` are not keys).
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-)?(?=[0-9A-Za-z_\-]*[A-Z])(?=[0-9A-Za-z_\-]*[a-z])(?=[0-9A-Za-z_\-]*\d)"
                                  r"(?![0-9A-Za-z_\-]*-[a-z]{3,}-[a-z]{3,}(?![0-9A-Za-z_]))[0-9A-Za-z_\-]{20,}(?![0-9A-Za-z_\-])")),
    ("Azure storage key", re.compile(r"AccountKey=[0-9A-Za-z+/=]{40,}")),
    ("Private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("JWT", re.compile(r"\beyJ[0-9A-Za-z_\-]{10,}\.[0-9A-Za-z_\-]{10,}\.[0-9A-Za-z_\-]{10,}\b")),
]

# key = "value" / "Key": "value" / Password=value; in JSON, config, C#, TS, SQL connection strings. Only the key and
# separator are matched by the regex; the value is read by `_read_value`, which follows the quoting rules of the literal
# (a quoted value runs to its matching closing quote, so separators and spaces inside it are part of the value).
_SECRET_WORDS = (r"secret|password|passwd|pwd|apikey|api_key|api-key|accesskey|access_key|token|privatekey|private_key|"
                 r"clientsecret|client_secret|connectionstring|sas|signingkey|encryptionkey")
_KEY = re.compile(r"""(?P<key>["'`]?[\w.\-:]*?(?:""" + _SECRET_WORDS + r""")[\w.\-]*["'`]?)(?P<sep>\s*[:=]\s*)""",
                  re.IGNORECASE)
_KEY_WORD = re.compile(_SECRET_WORDS, re.IGNORECASE)
_UNQUOTED = re.compile(r"""[^"'`\s;,}<>]{6,}""")
_MIN_LEN = 6
# web.config / app.config: <add key="ApiSecret" value="..."/>
_XML_ADD = re.compile(r"""<add\b[^>]*?\bkey\s*=\s*(["'])(?P<key>[^"']*)\1[^>]*?\bvalue\s*=\s*(["'])(?P<val>.*?)\3""",
                      re.IGNORECASE)
_PLACEHOLDER = re.compile(r"^(?:\$\{?\w+\}?|%\w+%|<[^>]+>|\{\{[^}]+\}\}|x{4,}|\*{3,}|changeme|password|secret|"
                          r"your[-_ ].*|todo|null|none|true|false|\d{1,5}|#\{[^}]+\}|\$\([\w.]+\))$", re.IGNORECASE)
# `scheme://user:password@host` anywhere in a line (mongodb://, redis://, amqp://, postgres://, sqlserver://, https://, …).
# Group 2 is the password; it is reported and masked whatever key (if any) holds the URL.
_URL_USERINFO = re.compile(r"""\b([a-z][a-z0-9+.\-]*://[^\s/:@'"`]*:)([^\s/@'"`]+)(@[^\s/@'"`]+)""", re.IGNORECASE)
_PWD_IN_CONN = re.compile(r"((?:Password|Pwd)\s*=\s*)([^;'\"\s]{4,})", re.IGNORECASE)

# `Password=...` of a connection string written inside a string literal in source code.
_CONN_IN_LITERAL = re.compile(r"""["'`][^"'`]*\b(?:Password|Pwd)=[^;'"\s]{4,}""", re.IGNORECASE)

# Files where `key = value` is data, not code: every non-placeholder value counts there.
_CONFIG_EXT = (".json", ".config", ".xml", ".yml", ".yaml", ".env", ".ini", ".properties", ".pubxml", ".publishsettings")
# Keys that name something (a route, a cache-key prefix, a header) rather than hold a secret.
_NAME_KEY = re.compile(r"(route|uri|url|path|prefix|suffix|name|header|type|endpoint|claim|scheme|field|param|"
                       r"label|placeholder|pattern|regex|message|error)$", re.IGNORECASE)
# Config keys that describe a secret's settings rather than hold it (TokenEndpoint, PasswordResetUrl, SecretName,
# AccessTokenLifetime, TokenExpiryMinutes, PasswordPolicy, RefreshTokenEnabled, …).
_CONFIG_NAME_KEY = re.compile(r"(route|uri|url|path|prefix|suffix|name|header|type|endpoint|claim|scheme|field|param|"
                              r"label|placeholder|pattern|regex|message|error|lifetime|expiry|expiration|expires|"
                              r"timeout|minutes|seconds|hours|days|enabled|disabled|policy|length|count|size|version|"
                              r"provider|issuer|audience|format|mode|store|location|file|folder|dir|id)$", re.IGNORECASE)
_URL = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)
_URL_CREDS = re.compile(r"^[a-z][a-z0-9+.\-]*://[^/@\s]+:[^/@\s]+@", re.IGNORECASE)
_URL_SECRET_PARAM = re.compile(r"[?&](?:sig|key|code|token|access_token|password|pwd|secret|apikey|api_key)=[^&\s]+",
                               re.IGNORECASE)
_BENIGN = re.compile(r"^(?:@Microsoft\.KeyVault\(.*\)|\d+(?:\.\d+)?|true|false|yes|no|on|off|"
                     r"(?:\d+\.)?\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)$", re.IGNORECASE)
_WORDLIKE = re.compile(r"[A-Za-z]+(?:[\s_.\-][A-Za-z]+)*")


def _is_config(path: str) -> bool:
    p = path.lower().rsplit("/", 1)[-1]
    return not path or p.endswith(_CONFIG_EXT) or p.startswith(".env")


def _entropy(s: str) -> float:
    return -sum(s.count(c) / len(s) * math.log2(s.count(c) / len(s)) for c in set(s))


def _looks_random(v: str) -> bool:
    """Generic tokens/keys: long enough, high entropy, and mixing character classes (a word like
    "auth_token" or "Bearer" is a name, not a credential)."""
    classes = sum(bool(re.search(rx, v)) for rx in (r"[a-z]", r"[A-Z]", r"\d"))
    return len(v) >= 8 and _entropy(v) >= 3.0 and classes >= 2 and not re.fullmatch(r"[A-Za-z]+(?:[_-][A-Za-z]+)*", v)


def _read_value(line: str, pos: int):
    """The value starting at `pos`: (start, end, value as checked, quote, prefix) or None.

    Quoted values run to the matching closing quote: `\\"` escapes in normal strings, `""` in C# verbatim `@"..."`.
    For C# interpolated `$"..."` and TS template literals only the literal parts count (`{expr}` / `${expr}` are code).
    An unterminated literal is not a value (it is usually a log message or a multi-line string)."""
    m = re.compile(r"(\$@|@\$|@|\$)?([\"'`])").match(line, pos)
    if not m:
        u = _UNQUOTED.match(line, pos)
        return (u.start(), u.end(), u.group(0), "", "") if u else None
    prefix, q = m.group(1) or "", m.group(2)
    verbatim, i, n = "@" in prefix, m.end(), len(line)
    while i < n:
        c = line[i]
        if verbatim and c == q and i + 1 < n and line[i + 1] == q:
            i += 2
            continue
        if not verbatim and c == "\\":
            i += 2
            continue
        if c == q:
            break
        i += 1
    if i >= n:
        return None
    raw = line[m.end():i]
    if "$" in prefix:
        literal = re.sub(r"\{\{|\}\}", "", raw)
        literal = re.sub(r"\{[^{}]*\}", "", literal)
    elif q == "`":
        literal = re.sub(r"\$\{[^}]*\}", "", raw)
    else:
        literal = raw
    return m.end(), i, literal if literal != raw else raw, q, prefix


def _keyed(line: str):
    """(key, value as checked, value start, value end, quote, interpolated) for every `key = value` in the line."""
    out = []
    for m in _KEY.finditer(line):
        v = _read_value(line, m.end())
        if v is None:
            continue
        start, end, val, q, prefix = v
        interpolated = "$" in prefix or (q == "`" and "${" in line[start:end])
        out.append((m.group("key").strip("\"'`"), val, start, end, q, interpolated))
    for m in _XML_ADD.finditer(line):
        if _KEY_WORD.search(m.group("key")):
            out.append((m.group("key"), m.group("val"), m.start("val"), m.end("val"), '"', False))
    return out


def _benign_config_value(val: str) -> bool:
    """URLs without credentials, Key Vault references, timespans, booleans and numbers are settings, not secrets."""
    v = val.strip()
    if _BENIGN.match(v):
        return True
    if _URL.match(v):
        return not (_URL_CREDS.match(v) or _URL_SECRET_PARAM.search(v))
    return "vault.azure.net" in v.lower()


def _url_with_secret(val: str) -> bool:
    v = val.strip()
    return bool(_URL.match(v) and (_URL_CREDS.match(v) or _URL_SECRET_PARAM.search(v)))


def _keyed_hits(line: str, path: str = "") -> list[tuple[str, str]]:
    """`key = value` pairs that hold a credential. Config files: any non-placeholder value whose key does not name a
    setting (…Url, …Name, …Lifetime) and whose value is not a plain setting (URL without credentials, Key Vault
    reference, timespan, number, boolean). Source code: only a string literal (`token = svc.Create()` is an
    expression), and a generic token/key literal must look random; password literals count even when weak."""
    out = []
    config = _is_config(path)
    for key, val, _s, _e, q, interpolated in _keyed(line):
        last = re.split(r"[.:]", key)[-1] or key
        if len(val.strip()) < _MIN_LEN or _PLACEHOLDER.match(val.strip()) or val.lower() in ("string", "boolean", "number"):
            continue
        if q == "`" and interpolated:
            continue   # TS template with ${...}: built from code
        if re.search(r"connectionstring", key, re.I):
            continue   # judged by its Password= part (see _conn_password), not as a whole
        if config:
            if _url_with_secret(val):
                out.append((key, val))
                continue
            if _CONFIG_NAME_KEY.search(last) or _benign_config_value(val):
                continue
        else:
            if not q or _NAME_KEY.search(last) or not _code_literal_secret(key, last, val):
                continue
        out.append((key, val))
    return out


def _norm_name(s: str) -> str:
    return re.sub(r"[\W_]", "", s).lower()


def _code_literal_secret(key: str, last: str, val: str) -> bool:
    """A string literal under a secret-like key in source code. Messages, labels and names are not credentials:
    a value with whitespace is a sentence (known formats and connection-string passwords are detected separately),
    a value equal to its key name (or to the end of it) is a self-named constant. Password keys need a value that
    looks like a password; other keys (token, secret, key) need a random-looking value."""
    v = val.strip()
    if re.search(r"\s", v):
        return False
    nv = _norm_name(v)
    if nv and any(nk == nv or nk.endswith(nv) for nk in (_norm_name(key), _norm_name(last))):
        return False
    if re.search(r"pass|pwd", key, re.I):
        return (len(v) >= _MIN_LEN and not _PLACEHOLDER.match(v) and not _URL.match(v) and "/" not in v
                and not re.fullmatch(r"[a-z]+(?:[_\-.][a-z]+)*", v) and not re.fullmatch(r"[A-Za-z]+(?:\.[A-Za-z]+)+", v))
    return _looks_random(v)


def _url_credentials(text: str) -> list[str]:
    """Passwords of `scheme://user:password@host` URLs in the line (placeholders such as `${PASS}` excluded)."""
    return [m.group(2) for m in _URL_USERINFO.finditer(text)
            if MASK not in m.group(2) and not _PLACEHOLDER.match(m.group(2)) and not re.fullmatch(r"[\W_]*", m.group(2))]


def _conn_password(line: str, path: str) -> bool:
    """`Password=...` of a connection string; in source code it must sit inside a string literal."""
    return bool(_PWD_IN_CONN.search(line)) if _is_config(path) else bool(_CONN_IN_LITERAL.search(line))


def _line_hits(text: str, path: str) -> list[tuple[str, str]]:
    """(kind, value) for every credential detection in one line."""
    hits = [(name, m.group(0)) for name, rx in _TOKEN_PATTERNS for m in rx.finditer(text)]
    hits += [(f"{k} value", v) for k, v in _keyed_hits(text, path)]
    if _conn_password(text, path):
        hits += [("connection-string password", m.group(2)) for m in _PWD_IN_CONN.finditer(text)]
    hits += [("credentials in URL", v) for v in _url_credentials(text)]
    return hits


def _strength(kind: str, value: str, path: str) -> str:
    """critical for known formats, random-looking values and passwords in code; medium for a word-like config value
    (it may be a real passphrase, or just a setting the rules don't know)."""
    if not kind.endswith(" value") or not _is_config(path):
        return "critical"
    v = value.strip()
    return "medium" if _WORDLIKE.fullmatch(v) and not _looks_random(v) else "critical"


def redact(text: str) -> str:
    """Mask secret values but keep the key names so a reviewer can still see what was committed. Broader than
    detection (every non-placeholder value of a secret-like key is masked, whatever the file type), so anything
    detection flags is masked too."""
    if not text:
        return text
    for _, rx in _TOKEN_PATTERNS:
        text = rx.sub(MASK, text)
    text = _URL_USERINFO.sub(lambda m: m.group(1) + (m.group(2) if _PLACEHOLDER.match(m.group(2)) else MASK) + m.group(3),
                             text)
    text = _PWD_IN_CONN.sub(lambda m: m.group(1) + MASK, text)
    out = []
    for line in text.split("\n"):
        spans = []
        for key, val, start, end, _q, _i in _keyed(line):
            raw = line[start:end].strip()
            if not raw or MASK in raw or _PLACEHOLDER.match(raw) or re.search(r"connectionstring", key, re.I):
                continue
            spans.append((start, end))
        for start, end in sorted(set(spans), reverse=True):
            if any(s < start < e for s, e in spans if (s, e) != (start, end)):
                continue
            line = line[:start] + MASK + line[end:]
        out.append(line)
    return "\n".join(out)


def parse_allowlist(text: str) -> tuple[list[str], list[re.Pattern]]:
    """`.prr-secrets-allow`: one rule per line; `re:<regex>` is matched against the value or the line, anything else
    is a glob path pattern (fnmatch, `**` allowed). Blank lines and `#` comments are ignored."""
    globs, rxs = [], []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            try:
                rxs.append(re.compile(line[3:].strip()))
            except re.error:
                continue
        else:
            globs.append(line.lstrip("/"))
    return globs, rxs


ALLOW_FILE = ".prr-secrets-allow"


def _path_allowed(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, g) or fnmatch.fnmatch(path, g.replace("**/", "")) for g in globs)


def find_committed_secrets(cs: ChangeSet, allow: Optional[str] = None) -> list[Finding]:
    """One finding per file that adds credentials (values never included): critical, or medium when every value is a
    word-like config value. `allow` is the text of `.prr-secrets-allow` on the target branch; when None it is the base
    side of the PR's change to that file (never the PR's own version, so a PR cannot allow its own secrets)."""
    if allow is None:
        own = cs.file(ALLOW_FILE)
        allow = (own.base_content or "") if own is not None and own.status != "added" else ""
    globs, rxs = parse_allowlist(allow)
    findings = []
    for f in cs.files:
        if not f.head_content or not f.added_lines or f.path == ALLOW_FILE or _path_allowed(f.path, globs):
            continue
        lines = f.head_content.splitlines()
        base = f.base_content or ""
        base_lines = {b.strip().lstrip("\ufeff") for b in base.splitlines()}
        hits: list[tuple[int, str, str]] = []
        existing: list[tuple[int, str]] = []
        for ln in sorted(f.added_lines):
            if not 0 < ln <= len(lines):
                continue
            text = lines[ln - 1]
            if any(rx.search(text) for rx in rxs):
                continue
            line_known = bool(base) and text.strip().lstrip("\ufeff") in base_lines
            seen: dict[str, str] = {}
            old: list[str] = []
            for kind, value in _line_hits(text, f.path):
                if any(rx.search(value) for rx in rxs):
                    continue
                if line_known or (base and value and value in base):
                    old.append(kind)   # already on the target branch: moved or re-formatted, not added by this PR
                    continue
                sev = _strength(kind, value, f.path)
                if seen.get(kind) != "critical":
                    seen[kind] = sev
            for kind, sev in seen.items():
                hits.append((ln, kind, sev))
            for kind in dict.fromkeys(old):
                if kind not in seen:
                    existing.append((ln, kind))
        if existing:
            ekinds = list(dict.fromkeys(k for _, k in existing))
            findings.append(Finding(
                rule="existing-secret", severity="medium",
                title=f"Credentials already in source control in {f.path}",
                message=(f"This change touches {len(existing)} line(s) holding credential value(s) "
                         f"({', '.join(ekinds[:6])}{'…' if len(ekinds) > 6 else ''}) that were already in this file on "
                         f"the target branch before this pull request. They are not new, so this does not block the "
                         f"pull request, but they are exposed to everyone with repository access. Values are masked in "
                         f"this report."),
                repo=cs.role, file=f.path, line=existing[0][0],
                evidence=[Evidence(cs.role, f.path, ln, k, "credential (pre-existing)") for ln, k in existing[:15]],
                category="security",
                impact="The values are exposed to everyone with repository access and remain in git history.",
                resolution=(f"The values are moved out of `{f.path}` to a secure source (user secrets, pipeline "
                            f"variables or Azure Key Vault) and rotated.")))
        if not hits:
            continue
        kinds = list(dict.fromkeys(k for _, k, _ in hits))
        severity = "critical" if any(sev == "critical" for *_, sev in hits) else "medium"
        weak = severity == "medium"
        findings.append(Finding(
            rule="committed-secret", severity=severity,
            title=f"{'Possible credentials' if weak else 'Credentials'} committed in {f.path}",
            message=(f"This change adds {len(hits)} {'possible ' if weak else ''}credential value(s) to source control "
                     f"({', '.join(kinds[:6])}{'…' if len(kinds) > 6 else ''}). Anyone with access to the repository "
                     f"or its history can use them, and they stay in git history even if removed later. "
                     + ("The values look like words, so they may be settings rather than secrets; if so, add them to "
                        f"`{ALLOW_FILE}`. " if weak else "")
                     + "Values are masked in this report."),
            repo=cs.role, file=f.path, line=hits[0][0],
            evidence=[Evidence(cs.role, f.path, ln, k, "credential") for ln, k, _ in hits[:15]],
            category="security",
            impact="The values are exposed to everyone with repository access and remain in git history.",
            resolution=(f"No credential values are stored in `{f.path}` or anywhere in source control; they are read "
                        f"from a secure source (user secrets, environment or pipeline variables, or Azure Key Vault), "
                        f"and the exposed values are rotated.")))
    return findings
