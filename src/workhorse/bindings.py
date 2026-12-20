"""Conservative Python binding identities from the standard-library symbol table."""

import ast
import re
import symtable

_WORD_RE = re.compile(r"\b\w+\b")
_DECL_RE = re.compile(r"(?:def|class)\s+([A-Za-z_]\w*)\b")
_AST = ast.AST


def python_bindings(source: str) -> dict[tuple[int, int], str]:
    """Map identifier positions to scope-local identities; preserve external names."""
    try:
        tree = ast.parse(source)
        root = symtable.symtable(source, "<submission>", "exec")
    except SyntaxError as exc:
        raise ValueError(f"Cannot parse Python bindings: {exc.msg}") from exc
    scope_ids, parents, slots, tables, symbols, shadow_sets, children_map = {}, {}, {}, {}, {}, {}, {}

    def register(table, parent=None):
        tid = id(table)
        tables[tid], scope_ids[tid], parents[tid] = table, len(scope_ids), parent
        bound, syms, shadow = {}, {}, set()
        for name in table.get_identifiers():
            sym = table.lookup(name)
            syms[name] = sym
            if (sym.is_assigned() or sym.is_parameter() or sym.is_namespace()) and not sym.is_imported():
                bound[name] = len(bound)
            if sym.is_local() or sym.is_global():
                shadow.add(name)
        slots[tid], symbols[tid], shadow_sets[tid] = bound, syms, shadow
        cmap = {}
        for ch in table.get_children():
            cmap.setdefault((ch.get_name(), ch.get_lineno()), []).append(ch)
            register(ch, table)
        children_map[tid] = cmap

    register(root)
    result, used, vscope, lines, ascii_ok, root_id = {}, set(), len(scope_ids), source.splitlines(), {}, id(root)

    def pos(node):
        ln, col = node.lineno, node.col_offset
        ok = ascii_ok.get(ln)
        if ok is None:
            ok = ascii_ok[ln] = lines[ln - 1].isascii()
        return ln, col if ok else len(lines[ln - 1].encode()[:col].decode())

    def ident(table, name):
        tid = id(table)
        sym = symbols[tid].get(name)
        if sym is None or sym.is_imported():
            return name
        owner = root if (tid != root_id and sym.is_global()) else table
        if tid == root_id or not sym.is_global():
            if sym.is_free() or sym.is_nonlocal():
                owner = parents[tid]
                while owner is not None and not (name in slots[id(owner)] and owner.get_type() != "class"):
                    owner = parents[id(owner)]
        if owner is not None and name in slots[id(owner)]:
            return f"S{scope_ids[id(owner)]}:V{slots[id(owner)][name]}"
        return name

    def pick(table, lineno, name):
        matches = [c for c in children_map[id(table)].get((name, lineno), ()) if id(c) not in used]
        if len(matches) != 1:
            raise ValueError("Ambiguous Python scope; binding comparison declined")
        used.add(id(matches[0]))
        return matches[0]

    cur, ov = root, {}

    def enter_call(node, name, args, body, is_lam=False):
        nonlocal cur, ov
        for item in args.defaults + [d for d in args.kw_defaults if d]:
            visit(item)
        params = args.posonlyargs + args.args + args.kwonlyargs + [a for a in (args.vararg, args.kwarg) if a]
        if not is_lam:
            if node.returns:
                visit(node.returns)
            for p in params:
                if p.annotation:
                    visit(p.annotation)
        prev_t, prev_o = cur, ov
        cur = pick(prev_t, node.lineno, name)
        if prev_o:
            sh = shadow_sets[id(cur)]
            ov = {k: v for k, v in prev_o.items() if k not in sh}
        for p in params:
            result[pos(p)] = ident(cur, p.arg)
        if is_lam:
            visit(body)
        else:
            for stmt in body:
                visit(stmt)
        cur, ov = prev_t, prev_o

    def v_name(node):
        result[pos(node)] = ov.get(node.id) or ident(cur, node.id)

    def v_scope_stmt(node):
        ln, col = pos(node)
        names = set(node.names)
        for m in _WORD_RE.finditer(lines[ln - 1][col:]):
            if m.group() in names:
                result[(ln, col + m.start())] = ident(cur, m.group())

    def decl(node, name):
        ln, col = pos(node)
        m = _DECL_RE.search(lines[ln - 1][col:])
        if m and m.group(1) == name:
            result[(ln, col + m.start(1))] = ident(cur, name)

    def v_func(node):
        decl(node, node.name)
        for d in node.decorator_list:
            visit(d)
        enter_call(node, node.name, node.args, node.body)

    def v_class(node):
        nonlocal cur
        decl(node, node.name)
        for item in node.decorator_list + node.bases + [k.value for k in node.keywords]:
            visit(item)
        prev = cur
        cur = pick(prev, node.lineno, node.name)
        for stmt in node.body:
            visit(stmt)
        cur = prev

    def v_comp(node, name):
        nonlocal cur, ov, vscope
        if any(type(n) is ast.NamedExpr for n in ast.walk(node)):
            raise ValueError("Assignment expressions inside comprehensions need manual review")
        visit(node.generators[0].iter)
        prev_t, prev_o = cur, ov
        if children_map[id(prev_t)].get((name, node.lineno)):
            cur = pick(prev_t, node.lineno, name)
        sc, names, seen = vscope, [], set()
        vscope += 1
        for gen in node.generators:
            for t in ast.walk(gen.target):
                if type(t) is ast.Name and t.id not in seen:
                    seen.add(t.id)
                    names.append(t.id)
        ov = {**prev_o, **{n: f"C{sc}:V{i}" for i, n in enumerate(names)}}
        for i, gen in enumerate(node.generators):
            if i:
                visit(gen.iter)
            visit(gen.target)
            for cond in gen.ifs:
                visit(cond)
        if type(node) is ast.DictComp:
            visit(node.key)
            visit(node.value)
        else:
            visit(node.elt)
        cur, ov = prev_t, prev_o

    handlers = {
        ast.Name: v_name, ast.Global: v_scope_stmt, ast.Nonlocal: v_scope_stmt,
        ast.FunctionDef: v_func, ast.AsyncFunctionDef: v_func, ast.ClassDef: v_class,
        ast.Lambda: lambda n: enter_call(n, "lambda", n.args, n.body, True),
        ast.ListComp: lambda n: v_comp(n, "listcomp"), ast.SetComp: lambda n: v_comp(n, "setcomp"),
        ast.DictComp: lambda n: v_comp(n, "dictcomp"), ast.GeneratorExp: lambda n: v_comp(n, "genexpr"),
    }

    def visit(node):
        h = handlers.get(type(node))
        if h is not None:
            h(node)
            return
        for val in node.__dict__.values():
            if isinstance(val, _AST):
                visit(val)
            elif type(val) is list:
                for item in val:
                    if isinstance(item, _AST):
                        visit(item)

    visit(tree)
    return result
