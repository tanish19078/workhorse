"""Lexical normalization with source provenance and shingle-cached BLAKE2b winnowing."""

from collections import deque
import hashlib
import io
import keyword
import re
import tokenize
from typing import NamedTuple

from .bindings import python_bindings

C_WORDS = frozenset(
    "alignas alignof asm auto bool break case catch char class const constexpr continue default "
    "delete do double else enum explicit extern false final float for friend goto if inline int "
    "interface long namespace new noexcept null nullptr operator package private protected public "
    "return short signed sizeof static strictfp struct super switch synchronized template this "
    "throw throws true try typedef typename union unsigned using virtual void volatile while "
    "import implements extends abstract assert instanceof native transient record var yield".split()
)
C_LEXER = re.compile(
    r"(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)"
    r'|(?P<raw>R"(?P<delimiter>[^ ()\\\t\r\n]{0,16})\([\s\S]*?\)(?P=delimiter)")'
    r'|(?P<string>"""[\s\S]*?"""|"(?:\\[\s\S]|[^"\\])*"|\'(?:\\[\s\S]|[^\'\\])*\')'
    r"|(?P<word>[A-Za-z_$][\w$]*)"
    r"|(?P<number>0[xX][\da-fA-F]+|\d+(?:\.\d*)?(?:[eE][+-]?\d+)?[uUlLfF]*)"
    r"|(?P<space>\s+)"
    r"|(?P<operator>>>?=?|<<=?|==|!=|<=|>=|&&|\|\||\+\+|--|->|::|[+*/%&|^!~=-]=?|[^\s])"
)
_NL_RE = re.compile(r"\n")
_IGNORED_PY = frozenset((tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.ENCODING, tokenize.ENDMARKER))
_MEMBER_OPS = frozenset((".", "::", "->"))
_CACHE_MAX = 250_000
_TOK_BYTES: dict[str, bytes] = {}
_SHINGLE_CACHE: dict[bytes, int] = {}


class Token(NamedTuple):
    value: str
    line: int


def tokenize_views(source: str, language: str, *, need_relationships: bool = True, need_legacy: bool = True):
    """Single-pass tokenization returning (rel_vals, leg_vals, raw_vals, lines, declined_error)."""
    raw_vals, rel_vals, leg_vals, lines, declined = [], [], [], [], ""
    if language == "python":
        bindings = {}
        if need_relationships:
            try:
                bindings = python_bindings(source)
            except ValueError as exc:
                declined = str(exc)
        is_kw, ignored = keyword.iskeyword, _IGNORED_PY
        name_t, indent_t, dedent_t = tokenize.NAME, tokenize.INDENT, tokenize.DEDENT
        try:
            for item in tokenize.generate_tokens(io.StringIO(source).readline):
                tt = item.type
                if tt in ignored:
                    continue
                val = "INDENT" if tt == indent_t else "DEDENT" if tt == dedent_t else item.string
                raw_vals.append(val)
                lines.append(item.start[0])
                is_id = tt == name_t and not is_kw(val)
                if need_legacy:
                    leg_vals.append("NAME" if is_id else val)
                if need_relationships and not declined:
                    rel_vals.append(bindings.get(item.start, val) if (is_id and bindings) else val)
        except (tokenize.TokenError, IndentationError) as exc:
            return [], [], [], [], f"Cannot tokenize Python source: {exc}"
    else:
        nls = [m.start() for m in _NL_RE.finditer(source)]
        nl_len, nl_idx, ids, prev = len(nls), 0, {}, ""
        for match in C_LEXER.finditer(source):
            kind = match.lastgroup
            if kind == "comment" or kind == "space":
                continue
            start = match.start()
            while nl_idx < nl_len and nls[nl_idx] < start:
                nl_idx += 1
            val = match.group()
            raw_vals.append(val)
            lines.append(nl_idx + 1)
            if kind == "word" and val not in C_WORDS:
                if need_legacy:
                    leg_vals.append("NAME")
                if need_relationships:
                    rel_vals.append(val if prev in _MEMBER_OPS else ids.setdefault(val, f"V{len(ids)}"))
            else:
                if need_legacy:
                    leg_vals.append(val)
                if need_relationships:
                    rel_vals.append(val)
            prev = val
    return rel_vals, leg_vals, raw_vals, lines, declined


def normalize(source: str, language: str, mode: str = "relationships") -> list[Token]:
    """Preserve name relationships by default; raw and legacy modes aid evaluation."""
    if mode not in ("relationships", "raw", "legacy"):
        raise ValueError("Unknown normalization mode")
    rel, leg, raw, lines, declined = tokenize_views(
        source, language, need_relationships=(mode == "relationships"), need_legacy=(mode == "legacy"),
    )
    if declined:
        raise ValueError(declined)
    vals = rel if mode == "relationships" else (leg if mode == "legacy" else raw)
    return [Token(v, ln) for v, ln in zip(vals, lines)]


def fingerprints_from_values(values: list[str], k: int = 9, window: int = 4) -> dict[int, int]:
    """Exact BLAKE2b k-shingle hashes (cached) with O(N) monotonic-deque winnowing."""
    if k < 1 or window < 1:
        raise ValueError("Fingerprint dimensions must be positive")
    n = len(values)
    if n < k:
        return {}
    tcache, scache = _TOK_BYTES, _SHINGLE_CACHE
    if len(tcache) > _CACHE_MAX:
        tcache.clear()
    if len(scache) > _CACHE_MAX:
        scache.clear()
    bvals = [tcache[v] if v in tcache else tcache.setdefault(v, v.encode("utf-8")) for v in values]
    bjoin, blake2b, from_bytes = b"\0".join, hashlib.blake2b, int.from_bytes
    hashes = []
    append_h = hashes.append
    for s in range(n - k + 1):
        key = bjoin(bvals[s:s + k])
        h = scache.get(key)
        if h is None:
            h = from_bytes(blake2b(key, digest_size=8).digest(), "big")
            scache[key] = h
        append_h(h)
    width = min(window, len(hashes))
    dq: deque[int] = deque()
    result: dict[int, int] = {}
    last_min = -1
    for i, val in enumerate(hashes):
        while dq and hashes[dq[-1]] >= val:
            dq.pop()
        dq.append(i)
        start = i - width + 1
        if start >= 0:
            if dq[0] < start:
                dq.popleft()
            m = dq[0]
            if m != last_min:
                result.setdefault(hashes[m], m)
                last_min = m
    return result


def fingerprints(tokens: list[Token], k: int = 9, window: int = 4) -> dict[int, int]:
    """Winnow k-token shingles, keeping the rightmost minimum in each window."""
    if k < 1 or window < 1:
        raise ValueError("Fingerprint dimensions must be positive")
    return fingerprints_from_values([t.value for t in tokens], k, window) if len(tokens) >= k else {}
