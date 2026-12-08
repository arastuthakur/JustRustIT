"""Shared lexical scanner and token-stream AST helpers for C, C++, Java, and Go."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator


@dataclass(frozen=True)
class Token:
    kind: str  # IDENT | NUMBER | STRING | CHAR | OP | PUNCT | PREPROC | COMMENT
    value: str
    line: int
    col: int
    offset: int


MULTI_OPS: tuple[str, ...] = (
    "<<=", ">>=", "...",
    "::", "->", ":=", "<-", "==", "!=", "<=", ">=", "&&", "||",
    "++", "--", "<<", ">>", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
)


def tokenize(
    source: str,
    *,
    enable_preproc: bool = False,
    enable_backtick_strings: bool = False,
    enable_raw_cpp_strings: bool = False,
    keep_comments: bool = False,
) -> list[Token]:
    """Deterministic lexical scanner producing tokens with exact line/col/offset spans."""
    tokens: list[Token] = []
    n = len(source)
    i = 0
    line = 1
    col = 1

    def advance(count: int = 1) -> None:
        nonlocal i, line, col
        for _ in range(count):
            if i >= n:
                return
            ch = source[i]
            i += 1
            if ch == "\n":
                line += 1
                col = 1
            else:
                col += 1

    while i < n:
        ch = source[i]

        # Whitespace
        if ch in " \t\r\n\f\v":
            advance()
            continue

        # Preprocessor directive at start of line (or leading spaces)
        if enable_preproc and ch == "#":
            start_i, start_line, start_col = i, line, col
            while i < n:
                if source[i] == "\\" and i + 1 < n and source[i + 1] == "\n":
                    advance(2)
                elif source[i] == "\\" and i + 2 < n and source[i + 1] == "\r" and source[i + 2] == "\n":
                    advance(3)
                elif source[i] == "\n":
                    break
                else:
                    advance()
            tokens.append(Token("PREPROC", source[start_i:i], start_line, start_col, start_i))
            continue

        # Single-line comment //
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            start_i, start_line, start_col = i, line, col
            while i < n and source[i] != "\n":
                advance()
            if keep_comments:
                tokens.append(Token("COMMENT", source[start_i:i], start_line, start_col, start_i))
            continue

        # Block comment /* ... */
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            start_i, start_line, start_col = i, line, col
            advance(2)
            while i < n and not (source[i] == "*" and i + 1 < n and source[i + 1] == "/"):
                advance()
            if i < n:
                advance(2)
            if keep_comments:
                tokens.append(Token("COMMENT", source[start_i:i], start_line, start_col, start_i))
            continue

        # Go raw string `...`
        if enable_backtick_strings and ch == "`":
            start_i, start_line, start_col = i, line, col
            advance()
            while i < n and source[i] != "`":
                advance()
            if i < n:
                advance()
            tokens.append(Token("STRING", source[start_i:i], start_line, start_col, start_i))
            continue

        # C++ raw string R"delim(...)delim"
        if enable_raw_cpp_strings and ch == "R" and i + 1 < n and source[i + 1] == '"':
            start_i, start_line, start_col = i, line, col
            advance(2)
            delim_start = i
            while i < n and source[i] not in ("(", "\n"):
                advance()
            delim = source[delim_start:i]
            if i < n and source[i] == "(":
                advance()
                end_marker = f"){delim}\""
                while i < n and not source.startswith(end_marker, i):
                    advance()
                if i < n:
                    advance(len(end_marker))
            tokens.append(Token("STRING", source[start_i:i], start_line, start_col, start_i))
            continue

        # Normal string "..." or char '...'
        if ch in ('"', "'"):
            quote = ch
            kind = "STRING" if quote == '"' else "CHAR"
            start_i, start_line, start_col = i, line, col
            advance()
            while i < n:
                if source[i] == "\\":
                    advance(2 if i + 1 < n else 1)
                elif source[i] == quote:
                    advance()
                    break
                elif source[i] == "\n":
                    break
                else:
                    advance()
            tokens.append(Token(kind, source[start_i:i], start_line, start_col, start_i))
            continue

        # Identifier
        if ch.isalpha() or ch == "_":
            start_i, start_line, start_col = i, line, col
            while i < n and (source[i].isalnum() or source[i] == "_"):
                advance()
            tokens.append(Token("IDENT", source[start_i:i], start_line, start_col, start_i))
            continue

        # Number
        if ch.isdigit() or (ch == "." and i + 1 < n and source[i + 1].isdigit()):
            start_i, start_line, start_col = i, line, col
            while i < n and (source[i].isalnum() or source[i] in "._"):
                if source[i] in "eEpP" and i + 1 < n and source[i + 1] in "+-":
                    advance(2)
                else:
                    advance()
            tokens.append(Token("NUMBER", source[start_i:i], start_line, start_col, start_i))
            continue

        # Multi-character operators
        matched_op = None
        for op in MULTI_OPS:
            if source.startswith(op, i):
                matched_op = op
                break
        if matched_op:
            start_i, start_line, start_col = i, line, col
            advance(len(matched_op))
            tokens.append(Token("OP", matched_op, start_line, start_col, start_i))
            continue

        # Punctuation / single-char operator
        start_i, start_line, start_col = i, line, col
        advance()
        kind = "PUNCT" if ch in "(){}[];:,." else "OP"
        tokens.append(Token(kind, ch, start_line, start_col, start_i))

    return tokens


def find_matching_delim(
    tokens: list[Token], start_idx: int, open_val: str = "(", close_val: str = ")"
) -> int:
    """Find index of matching closing delimiter, or -1 if unbalanced."""
    depth = 0
    for idx in range(start_idx, len(tokens)):
        val = tokens[idx].value
        if val == open_val:
            depth += 1
        elif val == close_val:
            depth -= 1
            if depth == 0:
                return idx
    return -1


def join_tokens(tokens: list[Token]) -> str:
    """Reconstruct readable source snippet from a token slice."""
    if not tokens:
        return ""
    out: list[str] = []
    no_space_before = {"(", ")", "[", "]", ";", ",", ".", "::", "->", ">"}
    no_space_after = {"(", "[", ".", "::", "->", "&", "*"}
    for idx, tok in enumerate(tokens):
        if idx > 0:
            prev = tokens[idx - 1]
            if tok.value not in no_space_before and prev.value not in no_space_after:
                out.append(" ")
        out.append(tok.value)
    return "".join(out)


def extract_calls_from_tokens(
    tokens: list[Token], exclude_keywords: frozenset[str]
) -> list[str]:
    """Extract function/method call names from a token stream."""
    calls: list[str] = []
    seen: set[str] = set()
    n = len(tokens)
    for i in range(n - 1):
        tok = tokens[i]
        nxt = tokens[i + 1]
        if tok.kind == "IDENT" and nxt.value == "(":
            name = tok.value
            if name in exclude_keywords:
                continue
            # Check for qualified prefix (a.b or a::b or a->b)
            parts = [name]
            j = i - 1
            while j >= 1 and tokens[j].value in (".", "::", "->") and tokens[j - 1].kind == "IDENT":
                parts.append(tokens[j - 1].value)
                j -= 2
            qname = ".".join(reversed(parts))
            if qname not in seen:
                seen.add(qname)
                calls.append(qname)
    return calls


def iter_lines_slice(source: str, start_line: int, end_line: int) -> str:
    lines = source.splitlines()
    s = max(0, start_line - 1)
    e = min(len(lines), end_line)
    return "\n".join(lines[s:e])
