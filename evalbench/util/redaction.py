"""Write-time secret redaction for persisted evaluation payloads."""

from __future__ import annotations

import base64
import json
import re
from typing import Any

REDACTED_PRIVATE_KEY = "[REDACTED_PRIVATE_KEY]"
REDACTED_TOKEN = "[REDACTED_TOKEN]"

_ALREADY_REDACTED_VALUES = frozenset({
    REDACTED_PRIVATE_KEY,
    REDACTED_TOKEN,
    "[REDACTED]",
})

# Matches Secret Manager resource paths, which reference secrets rather than
# carrying secret material.
_SECRET_REFERENCE_RE = re.compile(
    r"^projects/[^/\s]+/secrets/[^/\s]+(/versions/[^/\s]+)?$"
)

# PEM private-key blocks (plain, newline-escaped, or truncated). Explicitly
# requires PRIVATE KEY so public certificates and public keys stay untouched.
_PEM_BEGIN = (
    r"-----BEGIN(?:[ \t]+[A-Z0-9]+)*[ \t]+PRIVATE[ \t]+KEY"
    r"(?:[ \t]+BLOCK)?-----"
)
_PEM_END = (
    r"-----END(?:[ \t]+[A-Z0-9]+)*[ \t]+PRIVATE[ \t]+KEY"
    r"(?:[ \t]+BLOCK)?-----"
)
_LINE_BREAK = r"(?:\r?\n|\\+[rn])"
_PEM_ARMOR_HEADER = (
    r"(?:[A-Za-z0-9-]+:[ \t]*[^\r\n\"'\\]+" + _LINE_BREAK + r")"
)
_PEM_COMPLETE_RE = re.compile(
    _PEM_BEGIN
    + r"(?:" + _LINE_BREAK + r"|[ \t])*"
    + _PEM_ARMOR_HEADER + r"*"
    + r"(?:[A-Za-z0-9+/= \t\r\n]|\\+[rn])*"
    + _PEM_END
)
_PEM_TRUNCATED_RE = re.compile(
    _PEM_BEGIN
    + r"(?:"
    + _LINE_BREAK
    + _PEM_ARMOR_HEADER + r"*"
    + r"(?:"
    + r"[ \t]*[A-Za-z0-9+/=]{16,}"
    + r"(?:" + _LINE_BREAK + r"[ \t]*[A-Za-z0-9+/=]{16,})*"
    + r"(?:" + _LINE_BREAK + r"[ \t]*[A-Za-z0-9+/=]{4,}"
    + r"(?=[ \t]*(?:" + _LINE_BREAK + r"|$|[\"',}\])]|\.\.\.)))?"
    + r"|[ \t]*[A-Za-z0-9+/=]{4,}"
    + r"(?=[ \t]*(?:" + _LINE_BREAK + r"|$|[\"',}\])]|\.\.\.))"
    + r")"
    + r"|[ \t]*[A-Za-z0-9+/=]{16,}"
    + r"(?:" + _LINE_BREAK + r"[ \t]*[A-Za-z0-9+/=]{16,})*"
    + r"(?:" + _LINE_BREAK + r"[ \t]*[A-Za-z0-9+/=]{4,}"
    + r"(?=[ \t]*(?:" + _LINE_BREAK + r"|$|[\"',}\])]|\.\.\.)))?"
    + r")?"
)

# Headerless ASN.1 DER / OpenSSH private-key base64 prefixes. Each prefix
# encodes private-key-only ASN.1 structure (version=0 or OpenSSH magic) and
# does not match X.509 certificates or SubjectPublicKeyInfo public keys.
_ASN1_PRIVATE_KEY_PREFIX = (
    r"(?:"
    r"MII[A-Za-z0-9+/]{3}IBADANBgkq"               # PKCS#8 RSA (1024-4096)
    r"|MII[A-Za-z0-9+/]{3}IBAAK(?:CA[Qg]EA|BgQ)"   # PKCS#1 RSA (1024-4096)
    r"|MI[A-Za-z0-9+/]{2}AgEAMB[AM]GByqGSM49AgEG"  # PKCS#8 EC (P-256/384/521)
    r"|MC4CAQAwBQYDK2VwBCIEI"                      # PKCS#8 Ed25519
    r"|b3BlbnNzaC1rZXktdjEAAAA"                    # OpenSSH private key body
    r")"
)
_ASN1_PRIVATE_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9+/])"
    + _ASN1_PRIVATE_KEY_PREFIX
    + r"[A-Za-z0-9+/=]*"
    + r"(?:" + _LINE_BREAK + r"[ \t]*[A-Za-z0-9+/=]{16,})*"
    + r"(?:" + _LINE_BREAK + r"[ \t]*[A-Za-z0-9+/=]{2,}={1,2}"
    + r"(?=[ \t]*(?:" + _LINE_BREAK + r"|$|[\"',}\])])))?"
)

# Fallback matchers for JSON "private_key" fields embedded in raw or truncated
# text at nesting depth 0 ("private_key": "...") and depth 1
# (\"private_key\": \"...\"). Valid JSON strings are redacted structurally via
# json.loads first.
_JSON_PRIVATE_KEY_PLAIN_RE = re.compile(
    r'(?<!\\)("private_key"[ \t]*:[ \t]*")'
    r'((?:\\.|[^"\\])*)'
    r'(")',
    re.IGNORECASE,
)
_JSON_PRIVATE_KEY_ESCAPED_RE = re.compile(
    r'(\\"private_key\\"[ \t]*:[ \t]*\\")'
    r'((?:[^"\\]|\\\\\\\\|\\\\\\"|\\\\[^"\\]|\\[^"\\])*)'
    r'(\\")',
    re.IGNORECASE,
)


def _b64_offset_markers(header: bytes) -> tuple[str, ...]:
    """Returns invariant base64 substrings of `header` for byte offsets 0-2."""
    markers: list[str] = []
    for offset in (0, 1, 2):
        encoded = base64.b64encode(b"\x00" * offset + header).decode("ascii")
        lead = 0 if offset == 0 else (2 if offset == 1 else 3)
        rem = (offset + len(header)) % 3
        trail = 0 if rem == 0 else (3 if rem == 1 else 2)
        core = encoded[lead: len(encoded) - trail if trail else None]
        markers.append(core)
    return tuple(markers)


_B64_ENCODED_HEADERS = (
    b"-----BEGIN PRIVATE KEY",
    b"-----BEGIN RSA PRIVATE KEY",
    b"-----BEGIN EC PRIVATE KEY",
    b"-----BEGIN DSA PRIVATE KEY",
    b"-----BEGIN OPENSSH PRIVATE KEY",
    b"-----BEGIN ENCRYPTED PRIVATE KEY",
    b"-----BEGIN PGP PRIVATE KEY",
    b"IBADANBgkqhkiG9w0BAQEFAASC",
    b"IBADANBgkq",
    b"openssh-key-v1\x00",
)
_B64_PRIVATE_KEY_MARKER_RE = re.compile(
    "|".join(
        re.escape(marker)
        for header in _B64_ENCODED_HEADERS
        for marker in _b64_offset_markers(header)
    )
)

# Hex-encoded private-key headers (ASCII hex of PEM headers / PKCS#8 RSA PEM
# prefix, raw DER PKCS#8 RSA/Ed25519 headers, and OpenSSH magic).
_HEX_PRIVATE_KEY_MARKER_RE = re.compile(
    r"(?:"
    r"2d2d2d2d2d424547494e20(?:[0-9a-f]{2}){0,20}50524956415445204b4559"
    r"|4d4949(?:[0-9a-f]{2}){3}49424144414e42676b71"
    r"|3082[0-9a-f]{4}020100300d06092a864886f70d010101050004"
    r"|302e020100300506032b657004220420"
    r"|6f70656e7373682d6b65792d763100"
    r")",
    re.IGNORECASE,
)

_AUTHORIZATION_BEARER_RE = re.compile(
    r"(?i)(authorization(?:\\*[\"'])?[ \t]*[:=][ \t]*(?:\\*[\"'])?"
    r"bearer[ \t]+)([A-Za-z0-9._~+/=\-]{8,})"
)
_BEARER_VALUE_RE = re.compile(
    r"(?i)(\bbearer[ \t]+)([A-Za-z0-9._~+/=\-]{8,})"
)

_TOKEN_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9_\-])ya29\.[A-Za-z0-9_\-][A-Za-z0-9._\-]{8,}[A-Za-z0-9_\-]"
    r"(?![A-Za-z0-9_\-])"
    r"|(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{4,}\.[A-Za-z0-9_\-]{3,}"
    r"\.[A-Za-z0-9_\-]{6,}(?![A-Za-z0-9_\-])"
    r"|(?<![A-Za-z0-9_\-])AIza[0-9A-Za-z_\-]{35}(?![A-Za-z0-9_\-])"
    r"|(?<![A-Za-z0-9_])1//[0-9A-Za-z_\-]{20,}(?![A-Za-z0-9_\-])"
    r"|\b(?:gh[posur]|github_pat)_[0-9A-Za-z_]{20,}\b"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\bsk-(?:(?:ant|proj|svcacct)-[0-9A-Za-z_\-]{19,}[0-9A-Za-z_]"
    r"|[0-9A-Za-z]{20,})\b"
    r"|(?<![A-Za-z0-9_\-])xox[baprs]-[0-9A-Za-z\-]{10,}(?![A-Za-z0-9_\-])"
    r")"
)

# Line-break regexes for outward blob expansion on wrapped base64/hex payloads.
_NEXT_LINE_BREAK_RE = re.compile(r"\r?\n|\\+[rn]")
_PREV_LINE_BREAK_RE = re.compile(r"(?:\r?\n|\\+[rn])\Z")

_B64_DATA_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/_-"
)
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")

_MAX_JSON_DEPTH = 8

# Fast linear-time prefilter: if none of these indicators appear (and there are
# no JSON escapes that could hide them), redact_text returns immediately.
_QUICK_CANDIDATE_RE = re.compile(
    r"(?:"
    r"PRIVATE[ \t]+KEY|(?i:private_key)"
    r"|IBADANBgkq|IBAAK|AgEAMB|MC4CAQAwBQYDK2VwBCIEI|b3BlbnNzaC1rZXktdjEAAAA"
    r"|ya29\.|eyJ|AIza|1//|gh[posur]_|github_pat_|AKIA|ASIA|sk-|xox[baprs]-"
    r"|(?i:authorization)"
    r"|(?i:2d2d2d2d2d424547494e20|4d4949|3082|302e0201003005|6f70656e737368)"
    r"|" + _B64_PRIVATE_KEY_MARKER_RE.pattern
    + r")"
)


def _should_redact_private_key_value(value: str) -> bool:
    """Returns True when a JSON `private_key` string value must be redacted."""
    stripped = value.strip()
    if not stripped:
        return False
    if stripped in _ALREADY_REDACTED_VALUES:
        return False
    if _SECRET_REFERENCE_RE.match(stripped):
        return False
    return True


def _replace_json_private_key(match: re.Match[str]) -> str:
    prefix, raw_val, suffix = match.group(1), match.group(2), match.group(3)
    if not _should_redact_private_key_value(raw_val):
        return match.group(0)
    return f"{prefix}{REDACTED_PRIVATE_KEY}{suffix}"


def _is_b64_continuation_line(chunk: str) -> bool:
    """Returns True when `chunk` looks like a wrapped base64 line."""
    normalized = chunk.replace(r"\/", "/")
    if not normalized:
        return False
    body = normalized.rstrip("=")
    pad_len = len(normalized) - len(body)
    if pad_len > 2 or not body:
        return False
    if not all(ch in _B64_DATA_CHARS for ch in body):
        return False
    return len(normalized) >= 16 or (pad_len > 0 and len(body) >= 2)


def _is_hex_continuation_line(chunk: str) -> bool:
    """Returns True when `chunk` looks like a wrapped hex line."""
    if len(chunk) < 2 or len(chunk) % 2 != 0:
        return False
    if not all(ch in _HEX_CHARS for ch in chunk):
        return False
    return len(chunk) >= 16


def _expand_b64_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Expands a base64 match outward to its enclosing base64 blob."""
    n = len(text)
    # Never expand left across '=' so KEY=base64... preserves KEY=.
    while start > 0:
        if text[start - 1] in _B64_DATA_CHARS:
            start -= 1
        elif start >= 2 and text[start - 2:start] == r"\/":
            start -= 2
        else:
            break

    while end < n:
        if text[end] in _B64_DATA_CHARS:
            end += 1
        elif end + 1 < n and text[end:end + 2] == r"\/":
            end += 2
        else:
            break
    # Base64 padding '=' only appears at the end (at most two characters).
    pad = 0
    while end < n and pad < 2 and text[end] == "=":
        end += 1
        pad += 1

    # Extend backward across wrapped base64 lines.
    while start > 0:
        lb = _PREV_LINE_BREAK_RE.search(text, 0, start)
        if lb is None:
            break
        line_end = lb.start()
        line_start = line_end
        while line_start > 0:
            if text[line_start - 1] in _B64_DATA_CHARS:
                line_start -= 1
            elif (
                line_start >= 2
                and text[line_start - 2:line_start] == r"\/"
            ):
                line_start -= 2
            else:
                break
        chunk = text[line_start:line_end]
        if not _is_b64_continuation_line(chunk):
            break
        # Require the line to begin at start-of-string or a line break so
        # prose or JSON prefixes on the line above stay intact. If the first
        # wrapped line starts right after a delimiter (e.g. KEY_B64=...), absorb
        # that base64 segment and stop.
        if line_start > 0 and _PREV_LINE_BREAK_RE.search(
            text, 0, line_start
        ) is None:
            if (
                text[line_start - 1] in ("=", '"', "'", ":", " ", "\t")
                and len(chunk) >= 32
            ):
                start = line_start
            break
        start = line_start

    # Extend forward across wrapped base64 lines.
    while end < n:
        lb = _NEXT_LINE_BREAK_RE.match(text, end)
        if lb is None:
            break
        line_start = lb.end()
        line_end = line_start
        while line_end < n:
            if text[line_end] in _B64_DATA_CHARS:
                line_end += 1
            elif line_end + 1 < n and text[line_end:line_end + 2] == r"\/":
                line_end += 2
            else:
                break
        line_pad = 0
        while line_end < n and line_pad < 2 and text[line_end] == "=":
            line_end += 1
            line_pad += 1
        chunk = text[line_start:line_end]
        if not _is_b64_continuation_line(chunk):
            break
        if line_end < n and (
            _NEXT_LINE_BREAK_RE.match(text, line_end) is None
            and text[line_end] not in ('"', "'", "}", "]", ",", " ", "\t")
        ):
            break
        end = line_end
        if line_pad > 0:
            break

    return start, end


def _expand_hex_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Expands a hex match outward to its enclosing hex blob."""
    n = len(text)
    while start > 0 and text[start - 1] in _HEX_CHARS:
        start -= 1
    while end < n and text[end] in _HEX_CHARS:
        end += 1
    prev_line_len = end - start

    while start > 0:
        lb = _PREV_LINE_BREAK_RE.search(text, 0, start)
        if lb is None:
            break
        line_end = lb.start()
        line_start = line_end
        while line_start > 0 and text[line_start - 1] in _HEX_CHARS:
            line_start -= 1
        chunk = text[line_start:line_end]
        if not _is_hex_continuation_line(chunk):
            break
        if line_start > 0 and _PREV_LINE_BREAK_RE.search(
            text, 0, line_start
        ) is None:
            if (
                text[line_start - 1] in ("=", '"', "'", ":", " ", "\t")
                and len(chunk) >= 32
            ):
                start = line_start
            break
        start = line_start

    while end < n:
        lb = _NEXT_LINE_BREAK_RE.match(text, end)
        if lb is None:
            break
        line_start = lb.end()
        line_end = line_start
        while line_end < n and text[line_end] in _HEX_CHARS:
            line_end += 1
        chunk = text[line_start:line_end]
        if not chunk or len(chunk) % 2 != 0:
            break
        is_tail = (
            line_end == n
            or _NEXT_LINE_BREAK_RE.match(text, line_end) is not None
            or text[line_end] in ('"', "'", "}", "]", ",", " ", "\t")
        )
        if not is_tail:
            break
        if len(chunk) < 16:
            # Allow a short final even-length hex line only after a wrapped
            # hex line (e.g. xxd -p 60-char lines) and only as the last line.
            if prev_line_len < 32:
                break
            next_lb = _NEXT_LINE_BREAK_RE.match(text, line_end)
            if next_lb is not None:
                after = next_lb.end()
                if after < n and text[after] in _HEX_CHARS:
                    break
            end = line_end
            break
        end = line_end
        prev_line_len = len(chunk)

    return start, end


def _redact_expanded_spans(
    text: str,
    marker_re: re.Pattern[str],
    expander,
    replacement: str,
) -> str:
    """Finds marker matches in O(n), expands spans outward, and replaces."""
    spans: list[tuple[int, int]] = []
    for match in marker_re.finditer(text):
        span_start, span_end = expander(text, match.start(), match.end())
        if spans and span_start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], span_end))
        else:
            spans.append((span_start, span_end))
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for span_start, span_end in spans:
        parts.append(text[cursor:span_start])
        parts.append(replacement)
        cursor = span_end
    parts.append(text[cursor:])
    return "".join(parts)


def _redact_raw_text(text: str) -> str:
    """Applies regex-based secret redaction to an unparsed string."""
    if not _QUICK_CANDIDATE_RE.search(text):
        return text

    out = text
    out = _JSON_PRIVATE_KEY_PLAIN_RE.sub(_replace_json_private_key, out)
    out = _JSON_PRIVATE_KEY_ESCAPED_RE.sub(_replace_json_private_key, out)
    out = _PEM_COMPLETE_RE.sub(REDACTED_PRIVATE_KEY, out)
    out = _PEM_TRUNCATED_RE.sub(REDACTED_PRIVATE_KEY, out)
    out = _ASN1_PRIVATE_KEY_RE.sub(REDACTED_PRIVATE_KEY, out)
    out = _redact_expanded_spans(
        out, _B64_PRIVATE_KEY_MARKER_RE, _expand_b64_span, REDACTED_PRIVATE_KEY
    )
    out = _redact_expanded_spans(
        out, _HEX_PRIVATE_KEY_MARKER_RE, _expand_hex_span, REDACTED_PRIVATE_KEY
    )
    out = _AUTHORIZATION_BEARER_RE.sub(
        lambda m: f"{m.group(1)}{REDACTED_TOKEN}", out
    )
    out = _TOKEN_RE.sub(REDACTED_TOKEN, out)
    return out


def _redact_json_object(obj: Any, depth: int = 0) -> tuple[Any, bool]:
    """Recursively redacts a decoded JSON structure, returning (value, changed)."""
    if isinstance(obj, dict):
        changed = False
        out_dict: dict[Any, Any] = {}
        for key, value in obj.items():
            if (
                isinstance(key, str)
                and key.lower() == "private_key"
                and isinstance(value, str)
                and _should_redact_private_key_value(value)
            ):
                out_dict[key] = REDACTED_PRIVATE_KEY
                changed = True
            elif (
                isinstance(key, str)
                and key.lower() == "authorization"
                and isinstance(value, str)
            ):
                redacted_auth = _BEARER_VALUE_RE.sub(
                    lambda m: f"{m.group(1)}{REDACTED_TOKEN}", value
                )
                new_val = _redact_text_with_depth(redacted_auth, depth + 1)
                out_dict[key] = new_val
                if new_val != value:
                    changed = True
            else:
                new_val, item_changed = _redact_json_object(value, depth)
                out_dict[key] = new_val
                if item_changed:
                    changed = True
        return (out_dict, True) if changed else (obj, False)

    if isinstance(obj, list):
        changed = False
        out_list: list[Any] = []
        for item in obj:
            new_item, item_changed = _redact_json_object(item, depth)
            out_list.append(new_item)
            if item_changed:
                changed = True
        return (out_list, True) if changed else (obj, False)

    if isinstance(obj, str):
        new_str = _redact_text_with_depth(obj, depth + 1)
        return (new_str, True) if new_str != obj else (obj, False)

    return obj, False


def _looks_like_json_container(stripped: str) -> bool:
    return (
        len(stripped) >= 2
        and (
            (stripped[0] == "{" and stripped[-1] == "}")
            or (stripped[0] == "[" and stripped[-1] == "]")
        )
    )


def _redact_ndjson_text(text: str, depth: int) -> str:
    """Redacts NDJSON lines structurally while keeping non-JSON blocks grouped."""
    lines = text.splitlines(keepends=True)
    out_parts: list[str] = []
    raw_buffer: list[str] = []
    changed = False

    def flush_raw() -> None:
        nonlocal changed
        if not raw_buffer:
            return
        block = "".join(raw_buffer)
        raw_buffer.clear()
        redacted_block = _redact_raw_text(block)
        if redacted_block != block:
            changed = True
        out_parts.append(redacted_block)

    for line in lines:
        line_ending = ""
        if line.endswith("\r\n"):
            body, line_ending = line[:-2], "\r\n"
        elif line.endswith("\n") or line.endswith("\r"):
            body, line_ending = line[:-1], line[-1]
        else:
            body = line

        stripped = body.strip()
        if depth < _MAX_JSON_DEPTH and _looks_like_json_container(stripped):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                raw_buffer.append(line)
                continue
            flush_raw()
            redacted_obj, obj_changed = _redact_json_object(parsed, depth)
            if obj_changed:
                changed = True
                out_parts.append(
                    json.dumps(redacted_obj, ensure_ascii=False) + line_ending
                )
            else:
                out_parts.append(line)
        else:
            raw_buffer.append(line)

    flush_raw()
    return "".join(out_parts) if changed else text


def _redact_text_with_depth(text: str, depth: int) -> str:
    if not isinstance(text, str) or not text:
        return text

    # Fast path when no secret indicator or JSON escape that can hide one exists.
    if (
        not _QUICK_CANDIDATE_RE.search(text)
        and r"\/" not in text
        and r"\u" not in text
    ):
        return text

    stripped = text.strip()
    if depth < _MAX_JSON_DEPTH and _looks_like_json_container(stripped):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            pass
        else:
            redacted_obj, changed = _redact_json_object(parsed, depth)
            if not changed:
                return text
            return json.dumps(redacted_obj, ensure_ascii=False)

    if "\n" in text or "\r" in text:
        return _redact_ndjson_text(text, depth)

    return _redact_raw_text(text)


def redact_text(text: str) -> str:
    """Redacts private keys and bearer/OAuth tokens from `text`.

    Preserves valid JSON (including nested JSON and NDJSON lines) and leaves
    public certificates and public keys untouched.
    """
    return _redact_text_with_depth(text, depth=0)


def redact_value(value: Any) -> Any:
    """Recursively redacts secrets in strings, dicts, lists, and tuples."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        redacted, changed = _redact_json_object(value)
        return redacted if changed else value
    if isinstance(value, list):
        redacted, changed = _redact_json_object(value)
        return redacted if changed else value
    if isinstance(value, tuple):
        new_items = [redact_value(item) for item in value]
        if any(new is not old for new, old in zip(new_items, value)):
            return tuple(new_items)
        return value
    return value


def redact_dataframe(df: Any) -> Any:
    """Returns a copy of `df` with secrets redacted in string/object columns.

    Numeric, boolean, and datetime columns stay untouched, and the input
    DataFrame is never mutated.
    """
    import pandas as pd

    if not isinstance(df, pd.DataFrame) or df.empty:
        return df

    result: pd.DataFrame | None = None
    for idx in range(len(df.columns)):
        series = df.iloc[:, idx]
        dtype = series.dtype
        if isinstance(dtype, pd.CategoricalDtype):
            categories = list(dtype.categories)
            new_cats = [redact_value(cat) for cat in categories]
            if any(new is not old for new, old in zip(new_cats, categories)):
                if result is None:
                    result = df.copy()
                # Remap via values so collapsed duplicate categories remain valid.
                mapped = [redact_value(val) for val in series.tolist()]
                result.isetitem(
                    idx, pd.Series(mapped, index=df.index, dtype="category")
                )
            continue

        if not (
            pd.api.types.is_object_dtype(dtype)
            or pd.api.types.is_string_dtype(dtype)
        ):
            continue

        values = series.tolist()
        redacted_values: list[Any] = []
        changed = False
        for val in values:
            new_val = redact_value(val)
            redacted_values.append(new_val)
            if new_val is not val:
                changed = True

        if changed:
            if result is None:
                result = df.copy()
            result.isetitem(
                idx, pd.Series(redacted_values, index=df.index, dtype=dtype)
            )

    return result if result is not None else df
