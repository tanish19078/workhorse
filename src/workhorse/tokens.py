"""Lexical normalization with provenance, stdlib preservation, and cached BLAKE2b winnowing."""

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
C_STDLIB_ALWAYS = frozenset(
    "std cin cout cerr clog endl vector deque unordered_map unordered_set multimap multiset "
    "priority_queue bitset stringstream istringstream ostringstream ifstream ofstream pair tuple "
    "unique_ptr shared_ptr make_pair make_tuple push_back pop_back emplace_back push_front pop_front "
    "lower_bound upper_bound binary_search stable_sort nth_element next_permutation prev_permutation "
    "partial_sum iota accumulate printf scanf fprintf fscanf sprintf snprintf sscanf puts fgets "
    "getchar putchar malloc calloc realloc free memcpy memmove memset memcmp strlen strcpy strncpy "
    "strcmp strncmp strcat qsort bsearch atoi atol atoll strtol strtoll size_t ptrdiff_t "
    "int8_t int16_t int32_t int64_t uint8_t uint16_t uint32_t uint64_t "
    "INT_MAX INT_MIN UINT_MAX LONG_MAX LONG_MIN LLONG_MAX LLONG_MIN DBL_MAX EOF NULL "
    "ios ios_base sync_with_stdio fixed setprecision setw getline to_string stoi stol stoll stod "
    "fabs sqrt cbrt hypot floor ceil round log2 log10 exp gcd lcm "
    "System String StringBuilder StringBuffer Integer Long Double Float Short Byte Boolean Character "
    "Object Number BigInteger BigDecimal Math Arrays Collections Comparator Comparable Iterable "
    "Iterator Collection List ArrayList LinkedList Vector Stack Queue Deque ArrayDeque PriorityQueue "
    "Set HashSet LinkedHashSet TreeSet Map HashMap LinkedHashMap TreeMap Scanner BufferedReader "
    "BufferedWriter InputStreamReader OutputStreamWriter StringTokenizer PrintWriter PrintStream "
    "IOException Exception RuntimeException IllegalArgumentException IndexOutOfBoundsException "
    "NullPointerException Optional Stream Collectors Objects Random Locale Pattern Matcher File "
    "Path Paths Files println nextInt nextLong nextDouble nextLine readLine parseInt parseLong "
    "parseDouble valueOf toCharArray charAt substring indexOf lastIndexOf equalsIgnoreCase compareTo "
    "hashCode isEmpty containsKey containsValue getOrDefault putIfAbsent entrySet keySet".split()
)
C_STDLIB_CALL_OR_TYPE = frozenset(
    "queue stack set map list array string min max abs count find sort reverse swap print".split()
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
_IGNORED_PY = frozenset((tokenize.COMMENT, tokenize.NL, tokenize.ENCODING, tokenize.ENDMARKER))
_MEMBER_OPS = frozenset((".", "::", "->"))
_OPEN_BRACKETS = frozenset(("(", "[", "{"))
_CLOSE_BRACKETS = frozenset((")", "]", "}"))
_CACHE_MAX = 250_000
_TOK_BYTES: dict[str, bytes] = {}
_SHINGLE_CACHE: dict[bytes, int] = {}


class Token(NamedTuple):
    value: str
    line: int


def _filter_c_imports(raw_tokens: list[tuple[str, str, int]]) -> list[tuple[str, str, int]]:
    """Strip #include/#pragma lines, using namespace ...;, and Java package/import ...;."""
    out: list[tuple[str, str, int]] = []
    n = len(raw_tokens)
    i = 0
    prev_val = ""
    prev_line = 0
    while i < n:
        kind, val, line = raw_tokens[i]
        # Skip #include / #pragma preprocessor directives starting a line.
        if val == "#" and line != prev_line and i + 1 < n and raw_tokens[i + 1][1] in ("include", "pragma"):
            skip_line = line
            while i < n and raw_tokens[i][2] == skip_line:
                i += 1
            prev_line = skip_line
            continue
        at_stmt = prev_val in ("", ";", "{", "}")
        # Skip C++ `using namespace ...;`
        if at_stmt and val == "using" and i + 1 < n and raw_tokens[i + 1][1] == "namespace":
            while i < n and raw_tokens[i][1] != ";":
                prev_line = raw_tokens[i][2]
                i += 1
            if i < n:
                prev_line = raw_tokens[i][2]
                i += 1
            continue
        # Skip Java `package ...;` and `import ...;`
        if at_stmt and val in ("package", "import"):
            while i < n and raw_tokens[i][1] != ";":
                prev_line = raw_tokens[i][2]
                i += 1
            if i < n:
                prev_line = raw_tokens[i][2]
                i += 1
            continue
        out.append((kind, val, line))
        prev_val = val
        prev_line = line
        i += 1
    return out


def tokenize_views(
    source: str,
    language: str,
    *,
    need_relationships: bool = True,
    need_legacy: bool = True,
    ignore_imports: bool = False,
):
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
        name_t, indent_t, dedent_t, nl_t = tokenize.NAME, tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE
        paren_depth = 0
        at_stmt_start = True
        in_import = False
        try:
            for item in tokenize.generate_tokens(io.StringIO(source).readline):
                tt = item.type
                if tt in ignored:
                    continue
                if ignore_imports:
                    if in_import:
                        if tt == nl_t and paren_depth == 0:
                            in_import = False
                            at_stmt_start = True
                        elif item.string == ";" and paren_depth == 0:
                            in_import = False
                            at_stmt_start = True
                        elif item.string in _OPEN_BRACKETS:
                            paren_depth += 1
                        elif item.string in _CLOSE_BRACKETS and paren_depth > 0:
                            paren_depth -= 1
                        continue
                    if at_stmt_start and paren_depth == 0 and tt == name_t and item.string in ("import", "from"):
                        in_import = True
                        continue
                if tt == nl_t:
                    at_stmt_start = True
                    continue
                if tt in (indent_t, dedent_t):
                    at_stmt_start = True
                    val = "INDENT" if tt == indent_t else "DEDENT"
                else:
                    val = item.string
                    if val in _OPEN_BRACKETS:
                        paren_depth += 1
                        at_stmt_start = False
                    elif val in _CLOSE_BRACKETS and paren_depth > 0:
                        paren_depth -= 1
                        at_stmt_start = False
                    elif val == ";" and paren_depth == 0:
                        at_stmt_start = True
                    else:
                        at_stmt_start = False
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
        nl_len, nl_idx = len(nls), 0
        collected: list[tuple[str, str, int]] = []
        for match in C_LEXER.finditer(source):
            kind = match.lastgroup
            if kind == "comment" or kind == "space":
                continue
            start = match.start()
            while nl_idx < nl_len and nls[nl_idx] < start:
                nl_idx += 1
            collected.append((kind, match.group(), nl_idx + 1))
        if ignore_imports:
            collected = _filter_c_imports(collected)
        ids, prev, n_tok = {}, "", len(collected)
        for idx, (kind, val, line) in enumerate(collected):
            raw_vals.append(val)
            lines.append(line)
            if kind == "word" and val not in C_WORDS:
                if need_legacy:
                    leg_vals.append("NAME")
                if need_relationships:
                    if prev in _MEMBER_OPS or val in C_STDLIB_ALWAYS:
                        rel_vals.append(val)
                    elif val in C_STDLIB_CALL_OR_TYPE and idx + 1 < n_tok and collected[idx + 1][1] in ("(", "<"):
                        rel_vals.append(val)
                    else:
                        rel_vals.append(ids.setdefault(val, f"V{len(ids)}"))
            else:
                if need_legacy:
                    leg_vals.append(val)
                if need_relationships:
                    rel_vals.append(val)
            prev = val
    return rel_vals, leg_vals, raw_vals, lines, declined


def normalize(source: str, language: str, mode: str = "relationships", *, ignore_imports: bool = False) -> list[Token]:
    """Preserve name relationships by default; raw and legacy modes aid evaluation."""
    if mode not in ("relationships", "raw", "legacy"):
        raise ValueError("Unknown normalization mode")
    rel, leg, raw, lines, declined = tokenize_views(
        source, language,
        need_relationships=(mode == "relationships"),
        need_legacy=(mode == "legacy"),
        ignore_imports=ignore_imports,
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
