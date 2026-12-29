"""Write-time secret redaction for persisted evaluation payloads."""

from __future__ import annotations

import base64
import json
import re
from typing import Any

REDACTED_PRIVATE_KEY = "[REDACTED_PRIVATE_KEY]"
REDACTED_TOKEN = "[REDACTED_TOKEN]"

# Kept local instead of importing util.config so this module stays stdlib-only
# at import time (util.config eagerly imports pandas, yaml, and protobuf).
_ALREADY_REDACTED_VALUES = frozenset({
    REDACTED_PRIVATE_KEY,
    REDACTED_TOKEN,
    "[REDACTED]",
})
_SECRET_REFERENCE_RE = re.compile(
    r"^projects/[^/\s]+/secrets/[^/\s]+(/versions/[^/\s]+)?$"
)

# PEM private-key blocks (plain, newline-escaped, or truncated). Requiring
# PRIVATE KEY leaves public certificates and public keys untouched.
_LINE_BREAK = r"(?:\r?\n|(?<!\\)\\+(?:r\\+n|[rn]))"
_PEM_BEGIN = (
    r"-----BEGIN(?:[ \t]+[A-Z0-9]+)*[ \t]+PRIVATE[ \t]+KEY"
    r"(?:[ \t]+BLOCK)?-----"
)
_PEM_END = (
    r"-----END(?:[ \t]+[A-Z0-9]+)*[ \t]+PRIVATE[ \t]+KEY"
    r"(?:[ \t]+BLOCK)?-----"
)
_PEM_ARMOR_HEADER = r"(?:[A-Za-z0-9-]+:[^\r\n\"'\\]*" + _LINE_BREAK + r")"
_PEM_B64_CHAR = r"(?:[A-Za-z0-9+/=]|\\/)"
_PEM_B64_LINE = r"[ \t]*" + _PEM_B64_CHAR + r"{16,}"
_PEM_TAIL_LINE = (
    r"[ \t]*" + _PEM_B64_CHAR + r"{4,}"
    r"(?=[ \t]*(?:" + _LINE_BREAK + r"|$|[\"',}\])]|\.\.\.))"
)
_PEM_BODY_LINES = (
    r"(?:"
    + _PEM_B64_LINE
    + r"(?:" + _LINE_BREAK + _PEM_B64_LINE + r")*"
    + r"(?:" + _LINE_BREAK + _PEM_TAIL_LINE + r")?"
    + r"|" + _PEM_TAIL_LINE
    + r")"
)
# Armor-header group requires at least one header line so it does not overlap
# with the body whitespace loop (avoiding quadratic backtracking without END).
_PEM_COMPLETE_RE = re.compile(
    _PEM_BEGIN
    + r"(?:" + _LINE_BREAK + _PEM_ARMOR_HEADER + r"+)?"
    + r"(?:[A-Za-z0-9+/= \t\r\n]|\\+[rn]|\\/)*"
    + _PEM_END
)
_PEM_TRUNCATED_RE = re.compile(
    _PEM_BEGIN
    + r"(?:"
    + _LINE_BREAK
    + r"(?:" + _PEM_ARMOR_HEADER + r"+(?:" + _LINE_BREAK + r"?"
    + _PEM_BODY_LINES + r")?|" + _PEM_BODY_LINES + r")"
    + r"|" + _PEM_B64_LINE
    + r"(?:" + _LINE_BREAK + _PEM_B64_LINE + r")*"
    + r"(?:" + _LINE_BREAK + _PEM_TAIL_LINE + r")?"
    + r")?"
)

# Headerless ASN.1 DER and OpenSSH private-key base64 prefixes. Each encodes
# private-key-only structure (version=0 or OpenSSH magic) and never matches
# X.509 certificates or SubjectPublicKeyInfo public keys.
_ASN1_B64_CHAR = r"(?:[A-Za-z0-9+/_=-]|\\/)"
_ASN1_PREFIX_CHAR = r"(?:[A-Za-z0-9+/_-]|\\/)"
_ASN1_B64_LINE = r"[ \t]*" + _ASN1_B64_CHAR + r"{16,}"
_ASN1_TAIL_LINE = (
    r"[ \t]*" + _ASN1_B64_CHAR + r"{4,}"
    r"(?=[ \t]*(?:" + _LINE_BREAK + r"|$|[\"',}\])]|\.\.\.))"
)
_ASN1_PRIVATE_KEY_PREFIX = (
    r"(?:"
    r"MII" + _ASN1_PREFIX_CHAR + r"{3}IBADANBgkq"         # PKCS#8 RSA
    r"|MII" + _ASN1_PREFIX_CHAR + r"{3}IBAAK"             # PKCS#1 RSA
    r"(?:CA[QYg]EA|BgQ)"
    r"|MI" + _ASN1_PREFIX_CHAR + r"{2}AgEAMB[AM]"         # PKCS#8 EC
    r"GByqGSM49AgEG"
    r"|MC4CAQAwBQYDK2VwBCIEI"                             # PKCS#8 Ed25519
    r"|b3BlbnNzaC1rZXktdjEAAAA"                           # OpenSSH body
    r")"
)
_ASN1_PRIVATE_KEY_RE = re.compile(
    r"(?:(?<![A-Za-z0-9+/_-])|(?<=\\[nrt]))"
    + _ASN1_PRIVATE_KEY_PREFIX
    + _ASN1_B64_CHAR + r"*"
    + r"(?:" + _LINE_BREAK + _ASN1_B64_LINE + r")*"
    + r"(?:" + _LINE_BREAK + _ASN1_TAIL_LINE + r")?"
)

# Fallback matchers for JSON/Python-repr "private_key" fields in raw or
# truncated text at nesting depth 0 ("private_key": "..." / 'private_key': '...')
# and depth 1 (\"private_key\": \"...\"). Valid JSON is redacted structurally
# via json.loads first.
_JSON_PRIVATE_KEY_PLAIN_RE = re.compile(
    r'(?<!\\)("private_key"[ \t]*:[ \t]*")((?:\\.|[^"\\])*)("|$)',
    re.IGNORECASE,
)
_PYTHON_PRIVATE_KEY_PLAIN_RE = re.compile(
    r"(?<!\\)('private_key'[ \t]*:[ \t]*')((?:\\.|[^'\\])*)('|$)",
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
        markers.append(encoded[lead: len(encoded) - trail if trail else None])
    return tuple(markers)


_B64_ENCODED_HEADERS = (
    b"-----BEGIN PRIVATE KEY",
    b"-----BEGIN RSA PRIVATE KEY",
    b"-----BEGIN EC PRIVATE KEY",
    b"-----BEGIN DSA PRIVATE KEY",
    b"-----BEGIN OPENSSH PRIVATE KEY",
    b"-----BEGIN ENCRYPTED PRIVATE KEY",
    b"-----BEGIN PGP PRIVATE KEY",
    b"IBADANBgkq",       # PKCS#8 RSA (version=0 + rsaEncryption OID prefix)
    b"openssh-key-v1\x00",
)
_B64_PRIVATE_KEY_MARKER_RE = re.compile(
    "|".join(
        re.escape(marker)
        for header in _B64_ENCODED_HEADERS
        for marker in _b64_offset_markers(header)
    )
)

# Hex-encoded private-key headers: ASCII hex of PEM headers or PKCS#8 RSA PEM
# prefix, raw DER PKCS#8 RSA/Ed25519 headers, and OpenSSH magic.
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

# Require >= 8 chars and exclude a trailing '.' so sentence punctuation and
# short prose words (like "token" or "header") stay intact.
_BEARER_TOKEN = r"[A-Za-z0-9._~+/=\-]{7,}[A-Za-z0-9_~+/=\-]"
_AUTHORIZATION_BEARER_RE = re.compile(
    r"(?i)(authorization(?:\\*[\"'])?[ \t]*[:=][ \t]*(?:\\*[\"'])?"
    r"bearer[ \t]+)(" + _BEARER_TOKEN + r")"
)
_BEARER_VALUE_RE = re.compile(r"(?i)(\bbearer[ \t]+)(" + _BEARER_TOKEN + r")")

_TOK_LEFT = r"(?:(?<![A-Za-z0-9_\-])|(?<=\\[nrt]))"
_TOK_RIGHT = r"(?![A-Za-z0-9_\-])"
_TOKEN_RE = re.compile(
    _TOK_LEFT
    + r"(?:"
    r"ya29\.[A-Za-z0-9_\-][A-Za-z0-9._\-]{8,}[A-Za-z0-9_\-]"
    r"|eyJ[A-Za-z0-9_\-]{4,}\.[A-Za-z0-9_\-]{3,}\.[A-Za-z0-9_\-]{6,}"
    r"|AIza[0-9A-Za-z_\-]{35}"
    r"|1//[0-9A-Za-z_\-]{20,}"
    r"|(?:gh[posur]|github_pat)_[0-9A-Za-z_]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|sk-(?:(?:ant|proj|svcacct)-[0-9A-Za-z_\-]{19,}[0-9A-Za-z_]"
    r"|[0-9A-Za-z]{20,})"
    r"|xox[baprs]-[0-9A-Za-z\-]{10,}"
    r")"
    + _TOK_RIGHT
)

_NEXT_LINE_BREAK_RE = re.compile(r"\r?\n|(?<!\\)\\+(?:r\\+n|[rn])")
_NDJSON_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)?")

_B64_DATA_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/_-"
)
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_LEAD_DELIMITERS = frozenset(("=", '"', "'", ":", " ", "\t", "(", "[", "{", ","))
_TAIL_DELIMITERS = frozenset(('"', "'", "}", "]", ",", " ", "\t", ";", ")", "."))
# Standard wrapped widths emitted by xxd -p (60) and base64 / encodebytes
# (64, 72, 76, 80). Restricting cross-line expansion to these widths avoids
# absorbing unrelated lines after unpadded single-line blobs.
_MIN_WRAP_WIDTH = 60
_MAX_WRAP_WIDTH = 80
_MAX_JSON_DEPTH = 8

# Fast prefilter: if none of these indicators appear (and there are no JSON
# escapes that can hide them), redact_text returns the input unchanged.
_QUICK_CANDIDATE_RE = re.compile(
    r"(?:"
    r"PRIVATE[ \t]+KEY|(?i:private_key|authorization)"
    r"|IBADANBgkq|IBAAK|AgEAMB|MC4CAQAwBQYDK2VwBCIEI|b3BlbnNzaC1rZXktdjEAAAA"
    r"|ya29\.|eyJ|AIza|1//|gh[posur]_|github_pat_|AKIA|ASIA|sk-|xox[baprs]-"
    r"|(?i:2d2d2d2d2d424547494e20|4d4949|3082|302e0201003005|6f70656e737368)"
    r"|" + _B64_PRIVATE_KEY_MARKER_RE.pattern
    + r")"
)


def _should_redact_private_key_value(value: str) -> bool:
    """Returns True when a `private_key` string value must be redacted."""
    stripped = value.strip()
    return (
        bool(stripped)
        and stripped not in _ALREADY_REDACTED_VALUES
        and _SECRET_REFERENCE_RE.match(stripped) is None
    )


def _replace_json_private_key(match: re.Match[str]) -> str:
    prefix, raw_val, suffix = match.group(1), match.group(2), match.group(3)
    if not _should_redact_private_key_value(raw_val):
        return match.group(0)
    return f"{prefix}{REDACTED_PRIVATE_KEY}{suffix}"


def _has_odd_backslashes_before(text: str, pos: int) -> bool:
    """Returns True when `pos` is preceded by an odd run of backslashes."""
    count = 0
    idx = pos - 1
    while idx >= 0 and text[idx] == "\\":
        count += 1
        idx -= 1
    return count % 2 == 1


def _scan_left(
    text: str, pos: int, chars: frozenset[str], allow_escaped_slash: bool
) -> int:
    while pos > 0:
        ch = text[pos - 1]
        if (
            allow_escaped_slash
            and ch == "/"
            and pos >= 2
            and text[pos - 2] == "\\"
            and _has_odd_backslashes_before(text, pos - 1)
        ):
            pos -= 2
        elif ch in chars:
            if pos >= 2 and text[pos - 2] == "\\":
                if ch in ("n", "r"):
                    break
                if ch in ("t", "b", "f") and _has_odd_backslashes_before(
                    text, pos - 1
                ):
                    break
            pos -= 1
        else:
            break
    return pos


def _scan_right(
    text: str,
    pos: int,
    chars: frozenset[str],
    allow_escaped_slash: bool,
    allow_padding: bool,
) -> tuple[int, int]:
    n = len(text)
    while pos < n:
        if text[pos] in chars:
            pos += 1
        elif allow_escaped_slash and pos + 1 < n and text[pos:pos + 2] == r"\/":
            pos += 2
        else:
            break
    pad = 0
    if allow_padding:
        while pos < n and pad < 2 and text[pos] == "=":
            pos += 1
            pad += 1
    return pos, pad


def _normalized_len(chunk: str, allow_escaped_slash: bool) -> int:
    return len(chunk.replace(r"\/", "/")) if allow_escaped_slash else len(chunk)


def _prev_line_break_start(text: str, pos: int) -> int | None:
    """Returns start index of a line break ending at `pos`, or None."""
    if pos <= 0:
        return None
    ch = text[pos - 1]
    if ch == "\n":
        return pos - 2 if pos >= 2 and text[pos - 2] == "\r" else pos - 1
    if ch in ("r", "n") and pos >= 2 and text[pos - 2] == "\\":
        idx = pos - 2
        while idx > 0 and text[idx - 1] == "\\":
            idx -= 1
        if (
            ch == "n"
            and idx >= 2
            and text[idx - 1] == "r"
            and text[idx - 2] == "\\"
        ):
            r_idx = idx - 2
            while r_idx > 0 and text[r_idx - 1] == "\\":
                r_idx -= 1
            return r_idx
        return idx
    return None


def _is_full_wrapped_line(length: int, quantum: int) -> bool:
    return _MIN_WRAP_WIDTH <= length <= _MAX_WRAP_WIDTH and length % quantum == 0


def _expand_wrapped_span(
    text: str,
    start: int,
    end: int,
    *,
    chars: frozenset[str],
    quantum: int,
    allow_escaped_slash: bool,
    allow_padding: bool,
) -> tuple[int, int]:
    """Expands an encoded-key marker outward to its enclosing encoded blob."""
    n = len(text)
    # Never expand left across '=' so KEY_B64=<blob> preserves KEY_B64=.
    start = _scan_left(text, start, chars, allow_escaped_slash)
    end, pad = _scan_right(text, end, chars, allow_escaped_slash, allow_padding)
    cur_len = _normalized_len(text[start:end], allow_escaped_slash)

    # Extend backward across full-width wrapped lines (no '=' padding allowed
    # on preceding lines).
    while start > 0:
        line_end = _prev_line_break_start(text, start)
        if line_end is None:
            break
        line_start = _scan_left(text, line_end, chars, allow_escaped_slash)
        chunk_len = _normalized_len(
            text[line_start:line_end], allow_escaped_slash
        )
        if not _is_full_wrapped_line(chunk_len, quantum):
            break
        if (
            line_start > 0
            and _prev_line_break_start(text, line_start) is None
        ):
            # Absorb the first wrapped line when preceded by a clean delimiter
            # such as KEY_B64= or a JSON quote, then stop.
            if text[line_start - 1] in _LEAD_DELIMITERS:
                start = line_start
            break
        start = line_start

    # Extend forward only when the current line is an unpadded full-width line.
    while end < n and pad == 0 and _is_full_wrapped_line(cur_len, quantum):
        lb = _NEXT_LINE_BREAK_RE.match(text, end)
        if lb is None:
            break
        line_start = lb.end()
        line_end, pad = _scan_right(
            text, line_start, chars, allow_escaped_slash, allow_padding
        )
        if line_end == line_start:
            break
        is_tail = (
            line_end == n
            or _NEXT_LINE_BREAK_RE.match(text, line_end) is not None
            or text[line_end] in _TAIL_DELIMITERS
        )
        if not is_tail:
            break
        chunk_len = _normalized_len(
            text[line_start:line_end], allow_escaped_slash
        )
        if _is_full_wrapped_line(chunk_len, quantum):
            end = line_end
            cur_len = chunk_len
            continue
        # Final wrapped line: strictly shorter than full width. For base64,
        # require '=' padding or >= 16 chars so a short word (like "Done")
        # after an unpadded 76-char line stays intact.
        if (
            chunk_len >= cur_len
            or chunk_len < quantum
            or (allow_padding and pad == 0 and chunk_len < 16)
            or (not allow_padding and chunk_len % 2 != 0)
        ):
            break
        end = line_end
        break

    return start, end


def _expand_b64_span(text: str, start: int, end: int) -> tuple[int, int]:
    return _expand_wrapped_span(
        text,
        start,
        end,
        chars=_B64_DATA_CHARS,
        quantum=4,
        allow_escaped_slash=True,
        allow_padding=True,
    )


def _expand_hex_span(text: str, start: int, end: int) -> tuple[int, int]:
    return _expand_wrapped_span(
        text,
        start,
        end,
        chars=_HEX_CHARS,
        quantum=2,
        allow_escaped_slash=False,
        allow_padding=False,
    )


def _redact_expanded_spans(
    text: str,
    marker_re: re.Pattern[str],
    expander,
    replacement: str,
) -> str:
    """Finds marker matches in O(n), expands spans outward, and replaces."""
    spans: list[tuple[int, int]] = []
    for match in marker_re.finditer(text):
        if spans and match.end() <= spans[-1][1]:
            continue
        span_start, span_end = expander(text, match.start(), match.end())
        if spans and span_start <= spans[-1][1]:
            spans[-1] = (
                min(spans[-1][0], span_start),
                max(spans[-1][1], span_end),
            )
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


def _redact_split_wrapped_spans(
    text: str,
    marker_re: re.Pattern[str],
    *,
    chars: frozenset[str],
    quantum: int,
    allow_escaped_slash: bool,
    allow_padding: bool,
    replacement: str,
) -> str:
    """Finds markers split across consecutive 60-80 char wrapped lines."""
    lines: list[tuple[int, int]] = []
    pos = 0
    for match in _NEXT_LINE_BREAK_RE.finditer(text):
        lines.append((pos, match.start()))
        pos = match.end()
    if not lines:
        return text
    lines.append((pos, len(text)))

    spans: list[tuple[int, int]] = []
    num_lines = len(lines)
    i = 0
    while i < num_lines:
        ls, le = lines[i]
        indent_end = ls
        while indent_end < le and text[indent_end] in (" ", "\t"):
            indent_end += 1

        first_start: int | None = None
        indent: str | None = None
        width = 0

        scan_end, pad = _scan_right(
            text, indent_end, chars, allow_escaped_slash, allow_padding=False
        )
        if scan_end == le and pad == 0:
            chunk_len = _normalized_len(
                text[indent_end:le], allow_escaped_slash
            )
            if _is_full_wrapped_line(chunk_len, quantum):
                first_start = indent_end
                indent = text[ls:indent_end]
                width = chunk_len

        if first_start is None and le > ls:
            cand_start = _scan_left(text, le, chars, allow_escaped_slash)
            if cand_start > ls and text[cand_start - 1] in _LEAD_DELIMITERS:
                chunk_len = _normalized_len(
                    text[cand_start:le], allow_escaped_slash
                )
                if _is_full_wrapped_line(chunk_len, quantum):
                    first_start = cand_start
                    indent = None
                    width = chunk_len

        if first_start is None:
            i += 1
            continue

        block_chunks: list[tuple[int, int]] = [(first_start, le)]
        j = i + 1
        while j < num_lines:
            nls, nle = lines[j]
            n_indent_end = nls
            while n_indent_end < nle and text[n_indent_end] in (" ", "\t"):
                n_indent_end += 1
            n_indent = text[nls:n_indent_end]
            if indent is None:
                indent = n_indent
            elif n_indent != indent:
                break

            n_scan_end, n_pad = _scan_right(
                text, n_indent_end, chars, allow_escaped_slash, allow_padding
            )
            if n_scan_end == n_indent_end:
                break
            if n_scan_end != nle and text[n_scan_end] not in _TAIL_DELIMITERS:
                break

            n_len = _normalized_len(
                text[n_indent_end:n_scan_end], allow_escaped_slash
            )
            if _is_full_wrapped_line(n_len, quantum):
                block_chunks.append((n_indent_end, n_scan_end))
                width = n_len
                j += 1
                if n_pad == 0 and n_scan_end == nle:
                    continue
                break

            if (
                n_len < width
                and n_len >= quantum
                and not (allow_padding and n_pad == 0 and n_len < 16)
                and not (not allow_padding and n_len % 2 != 0)
            ):
                block_chunks.append((n_indent_end, n_scan_end))
                j += 1
            break

        if len(block_chunks) >= 2:
            joined = "".join(text[s:e] for s, e in block_chunks)
            if allow_escaped_slash:
                joined = joined.replace(r"\/", "/")
            if marker_re.search(joined):
                spans.append((block_chunks[0][0], block_chunks[-1][1]))
        i = max(j, i + 1)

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


def _has_wrapped_line_hint(text: str) -> bool:
    """Fast O(n) prefilter for multi-line wrapped base64/hex blocks."""
    # The shortest tail is a newline followed by two hex digits.
    if len(text) < _MIN_WRAP_WIDTH + 3:
        return False
    if (
        "\n" not in text
        and "\r" not in text
        and r"\n" not in text
        and r"\r" not in text
    ):
        return False
    pos = 0
    for match in _NEXT_LINE_BREAK_RE.finditer(text):
        le = match.start()
        if le - pos >= _MIN_WRAP_WIDTH:
            idx = le
            logical_len = 0
            while idx > pos and logical_len <= _MAX_WRAP_WIDTH:
                ch = text[idx - 1]
                if (
                    ch == "/"
                    and idx >= 2
                    and text[idx - 2] == "\\"
                    and _has_odd_backslashes_before(text, idx - 1)
                ):
                    idx -= 2
                    logical_len += 1
                elif ch in _B64_DATA_CHARS:
                    if idx >= 2 and text[idx - 2] == "\\":
                        if ch in ("n", "r"):
                            break
                        if ch in ("t", "b", "f") and _has_odd_backslashes_before(
                            text, idx - 1
                        ):
                            break
                    idx -= 1
                    logical_len += 1
                else:
                    break
            if _MIN_WRAP_WIDTH <= logical_len <= _MAX_WRAP_WIDTH and (
                idx == pos or text[idx - 1] in _LEAD_DELIMITERS
            ):
                return True
        pos = match.end()
    return False


def _redact_raw_text(text: str) -> str:
    """Applies regex-based secret redaction to an unparsed string."""
    has_quick = _QUICK_CANDIDATE_RE.search(text) is not None
    has_wrapped_hint = _has_wrapped_line_hint(text)
    if not has_quick and not has_wrapped_hint:
        return text

    out = _JSON_PRIVATE_KEY_PLAIN_RE.sub(_replace_json_private_key, text)
    out = _PYTHON_PRIVATE_KEY_PLAIN_RE.sub(_replace_json_private_key, out)
    out = _JSON_PRIVATE_KEY_ESCAPED_RE.sub(_replace_json_private_key, out)
    out = _PEM_COMPLETE_RE.sub(REDACTED_PRIVATE_KEY, out)
    out = _PEM_TRUNCATED_RE.sub(REDACTED_PRIVATE_KEY, out)
    out = _ASN1_PRIVATE_KEY_RE.sub(REDACTED_PRIVATE_KEY, out)
    if has_wrapped_hint:
        out = _redact_split_wrapped_spans(
            out,
            _B64_PRIVATE_KEY_MARKER_RE,
            chars=_B64_DATA_CHARS,
            quantum=4,
            allow_escaped_slash=True,
            allow_padding=True,
            replacement=REDACTED_PRIVATE_KEY,
        )
    out = _redact_expanded_spans(
        out, _B64_PRIVATE_KEY_MARKER_RE, _expand_b64_span, REDACTED_PRIVATE_KEY
    )
    if has_wrapped_hint:
        out = _redact_split_wrapped_spans(
            out,
            _HEX_PRIVATE_KEY_MARKER_RE,
            chars=_HEX_CHARS,
            quantum=2,
            allow_escaped_slash=False,
            allow_padding=False,
            replacement=REDACTED_PRIVATE_KEY,
        )
    out = _redact_expanded_spans(
        out, _HEX_PRIVATE_KEY_MARKER_RE, _expand_hex_span, REDACTED_PRIVATE_KEY
    )
    out = _AUTHORIZATION_BEARER_RE.sub(
        lambda m: f"{m.group(1)}{REDACTED_TOKEN}", out
    )
    return _TOKEN_RE.sub(REDACTED_TOKEN, out)


def _is_authorization_key(name: str) -> bool:
    lower = name.lower()
    return lower == "authorization" or lower.endswith(
        ("-authorization", "_authorization")
    )


def _redact_named_string(name: str, value: str, depth: int) -> str:
    """Redacts a string associated with a dict key or DataFrame column name."""
    if name.lower() == "private_key" and _should_redact_private_key_value(
        value
    ):
        return REDACTED_PRIVATE_KEY
    if _is_authorization_key(name):
        value = _BEARER_VALUE_RE.sub(
            lambda m: f"{m.group(1)}{REDACTED_TOKEN}", value
        )
    return _redact_text_with_depth(value, depth)


def _redact_named_value(name: str, value: Any, depth: int) -> tuple[Any, bool]:
    """Redacts a value associated with a named dict key or column."""
    if isinstance(value, str):
        new_val = _redact_named_string(name, value, depth + 1)
        changed = new_val is not value and new_val != value
        return (new_val, True) if changed else (value, False)
    if isinstance(value, (list, tuple)) and (
        name.lower() == "private_key" or _is_authorization_key(name)
    ):
        changed = False
        out_items: list[Any] = []
        for item in value:
            if isinstance(item, str):
                new_item = _redact_named_string(name, item, depth + 1)
                item_changed = new_item is not item and new_item != item
            else:
                new_item, item_changed = _redact_json_object(item, depth)
            out_items.append(new_item)
            if item_changed:
                changed = True
        if not changed:
            return value, False
        return (
            tuple(out_items) if isinstance(value, tuple) else out_items
        ), True
    return _redact_json_object(value, depth)


def _redact_json_object(obj: Any, depth: int = 0) -> tuple[Any, bool]:
    """Recursively redacts a decoded JSON structure, returning (value, changed)."""
    if isinstance(obj, dict):
        changed = False
        out_dict: dict[Any, Any] = {}
        for key, value in obj.items():
            new_key = key
            if isinstance(key, str):
                new_key = _redact_text_with_depth(key, depth + 1)
                if new_key != key:
                    changed = True
                new_val, item_changed = _redact_named_value(key, value, depth)
            else:
                new_val, item_changed = _redact_json_object(value, depth)
            if item_changed:
                changed = True
            target_key = new_key
            if isinstance(target_key, str) and target_key in out_dict:
                suffix = 2
                while f"{target_key}_{suffix}" in out_dict:
                    suffix += 1
                target_key = f"{target_key}_{suffix}"
                changed = True
            out_dict[target_key] = new_val
        return (out_dict, True) if changed else (obj, False)

    if isinstance(obj, (list, tuple)):
        changed = False
        out_items: list[Any] = []
        for item in obj:
            new_item, item_changed = _redact_json_object(item, depth)
            out_items.append(new_item)
            if item_changed:
                changed = True
        if not changed:
            return obj, False
        return (tuple(out_items) if isinstance(obj, tuple) else out_items), True

    if isinstance(obj, str):
        new_str = _redact_text_with_depth(obj, depth + 1)
        return (new_str, True) if new_str != obj else (obj, False)

    return obj, False


def _looks_like_json_with_text(stripped: str) -> bool:
    # A JSON string can itself contain a log fragment or another JSON record.
    return len(stripped) >= 2 and (
        (stripped[0] == "{" and stripped[-1] == "}")
        or (stripped[0] == "[" and stripped[-1] == "]")
        or (stripped[0] == '"' and stripped[-1] == '"')
    )


def compact_json(value: Any) -> str:
    """Serializes JSON for one UTF-8 line. Non-finite floats raise ValueError."""
    dumped = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    try:
        dumped.encode("utf-8")
    except UnicodeEncodeError:
        # Escape lone surrogates that json.loads accepts but UTF-8 cannot encode.
        return json.dumps(value, allow_nan=False, separators=(",", ":"))
    return dumped.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _try_redact_json_str(text: str, stripped: str, depth: int) -> str | None:
    """Returns redacted JSON string when `stripped` parses as JSON, else None."""
    shadowed_changed = False

    def _dedup_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal shadowed_changed
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result and not shadowed_changed:
                _, prev_changed = _redact_named_value(key, result[key], depth)
                if prev_changed:
                    shadowed_changed = True
            result[key] = value
        return result

    try:
        parsed = json.loads(stripped, object_pairs_hook=_dedup_object_pairs)
        redacted_obj, changed = _redact_json_object(parsed, depth)
    except (ValueError, RecursionError):
        return None
    if not changed and not shadowed_changed:
        return text
    try:
        dumped = compact_json(redacted_obj)
    except ValueError:
        return None
    # Preserve surrounding whitespace, including a single NDJSON record's newline.
    start = len(text) - len(text.lstrip())
    return text[:start] + dumped + text[start + len(stripped):]


def _redact_ndjson_text(text: str, depth: int) -> str:
    """Redacts NDJSON lines structurally while keeping non-JSON blocks grouped."""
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

    for match in _NDJSON_LINE_RE.finditer(text):
        line = match.group(0)
        if not line:
            continue
        body = line.rstrip("\r\n")
        line_ending = line[len(body):]
        stripped = body.strip()
        if depth < _MAX_JSON_DEPTH and _looks_like_json_with_text(stripped):
            redacted_line = _try_redact_json_str(body, stripped, depth)
            if redacted_line is not None:
                flush_raw()
                if redacted_line != body:
                    changed = True
                out_parts.append(redacted_line + line_ending)
                continue
        raw_buffer.append(line)

    flush_raw()
    return "".join(out_parts) if changed else text


def _redact_text_with_depth(text: str, depth: int) -> str:
    if not isinstance(text, str) or not text:
        return text

    if (
        not _QUICK_CANDIDATE_RE.search(text)
        and r"\/" not in text
        and r"\u" not in text
        and not _has_wrapped_line_hint(text)
    ):
        return text

    stripped = text.strip()
    if depth < _MAX_JSON_DEPTH and _looks_like_json_with_text(stripped):
        redacted_json = _try_redact_json_str(text, stripped, depth)
        if redacted_json is not None:
            return redacted_json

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
    """Recursively redacts secrets in strings, dicts, lists, and tuples.

    Returns the original object unchanged when no value is redacted.
    """
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (dict, list, tuple)):
        redacted, changed = _redact_json_object(value)
        return redacted if changed else value
    return value


def redact_field(name: str, value: Any) -> Any:
    """Redacts a named field's value without changing the schema field name."""
    if isinstance(value, str):
        return _redact_named_string(name, value, depth=0)
    if isinstance(value, (list, tuple)):
        redacted, changed = _redact_named_value(name, value, depth=-1)
        return redacted if changed else value
    return redact_value(value)


def redact_dataframe(df: Any) -> Any:
    """Redacts secrets in string, object, and categorical columns of `df`.

    Returns `df` unchanged when no secrets match, or a copy with modified
    columns replaced. Numeric, boolean, and datetime columns stay untouched,
    and the input DataFrame is never mutated.
    """
    import pandas as pd

    if not isinstance(df, pd.DataFrame) or df.empty:
        return df

    result: pd.DataFrame | None = None
    for idx in range(len(df.columns)):
        series = df.iloc[:, idx]
        col_name = str(df.columns[idx])
        dtype = series.dtype
        if isinstance(dtype, pd.CategoricalDtype):
            categories = list(dtype.categories)
            new_cats = [redact_field(col_name, cat) for cat in categories]
            if any(new is not old for new, old in zip(new_cats, categories)):
                if result is None:
                    result = df.copy()
                # Keep unused categories and their order when labels collapse.
                new_dtype = pd.CategoricalDtype(
                    categories=list(dict.fromkeys(new_cats)), ordered=dtype.ordered
                )
                mapped = [
                    new_cats[code] if code >= 0 else None for code in series.cat.codes
                ]
                result.isetitem(idx, pd.Series(mapped, index=df.index, dtype=new_dtype))
            continue

        if not (
            pd.api.types.is_object_dtype(dtype)
            or pd.api.types.is_string_dtype(dtype)
        ):
            continue

        redacted_values: list[Any] = []
        changed = False
        for val in series.tolist():
            new_val = redact_field(col_name, val)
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
