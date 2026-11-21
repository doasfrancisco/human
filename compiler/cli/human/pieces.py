import ast
import json
import re
from pathlib import PurePath

JS_FUNC_RE = re.compile(r"\s*function\s+([A-Za-z_$][\w$]*)\s*\(")
JS_CLASS_RE = re.compile(r"^\s*(export\s+)?(default\s+)?class\s+([A-Za-z_$][\w$]*)")
JS_SUFFIXES = (".js", ".mjs", ".cjs", ".ts")
HTML_SUFFIXES = (".html", ".htm")


def lines_of(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text:
        return []
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return lines


def suffix_of(path):
    return PurePath(str(path)).suffix.lower()


def md_spans(lines):
    spans = {}
    stack = []
    fence = None
    for i, l in enumerate(lines, 1):
        t = l.strip()
        if fence:
            if t.startswith(fence):
                fence = None
            continue
        if t.startswith("```") or t.startswith("~~~"):
            fence = t[:3]
            continue
        m = re.match(r"(#{1,6})\s+(.+?)\s*#*\s*$", l)
        if not m:
            continue
        level, name = len(m.group(1)), m.group(2)
        while stack and stack[-1][0] >= level:
            lv, nm, st = stack.pop()
            spans[nm] = (st, i - 1)
        if name in spans or any(nm == name for lv, nm, st in stack):
            continue
        stack.append((level, name, i))
    for lv, nm, st in stack:
        spans[nm] = (st, len(lines))
    return spans


def tag_spans(lines):
    first, count = {}, {}
    for i, l in enumerate(lines, 1):
        m = re.match(r"\s*<([a-zA-Z][\w-]*)", l)
        if not m:
            continue
        name = m.group(1)
        count[name] = count.get(name, 0) + 1
        first.setdefault(name, i)
    spans = {}
    for name, i in first.items():
        if count[name] != 1:
            continue
        if re.search(rf"</{name}\s*>", lines[i - 1]):
            spans[name] = (i, i)
            continue
        for j in range(i + 1, len(lines) + 1):
            if re.match(rf"\s*</{name}\s*>", lines[j - 1]):
                spans[name] = (i, j)
                break
    return spans


def brace_delta(line):
    depth, quote, i = 0, None, 0
    while i < len(line):
        c = line[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "\"'`":
            quote = c
        elif c == "/" and line[i:i + 2] == "//":
            break
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        i += 1
    return depth


def script_regions(lines):
    regions, start = [], None
    for i, l in enumerate(lines, 1):
        if start is None and re.search(r"<script\b", l):
            start = i
            if re.search(r"</script\s*>", l):
                regions.append((i, i))
                start = None
            continue
        if start is not None and re.search(r"</script\s*>", l):
            regions.append((start, i))
            start = None
    if start is not None:
        regions.append((start, len(lines)))
    return regions


def keep_first(spans, name, span):
    if name not in spans or span[0] < spans[name][0]:
        spans[name] = span


def js_spans(lines, regions, classes=False):
    spans = {}
    for lo, hi in regions:
        depth, stack = 0, []
        for i in range(lo, hi + 1):
            line = lines[i - 1]
            m = JS_FUNC_RE.match(line)
            if m:
                stack.append((m.group(1), i, depth))
            elif classes:
                m = JS_CLASS_RE.match(line)
                if m:
                    stack.append((m.group(3), i, depth))
            depth += brace_delta(line)
            while stack and depth <= stack[-1][2]:
                name, start, _ = stack.pop()
                keep_first(spans, name, (start, i))
        for name, start, _ in stack:
            keep_first(spans, name, (start, hi))
    return spans


def html_spans(lines):
    spans = tag_spans(lines)
    spans.update(js_spans(lines, script_regions(lines)))
    return spans


def py_spans(path, lines):
    try:
        tree = ast.parse("\n".join(lines))
    except SyntaxError as e:
        raise ValueError(f"{path}: line {e.lineno}: {e.msg}")
    found = []

    def walk(node, depth, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                qual = f"{prefix}.{child.name}" if prefix else child.name
                found.append((child.name, qual, depth, start, child.end_lineno))
                walk(child, depth + 1, qual)
            else:
                walk(child, depth, prefix)

    walk(tree, 0, "")
    best = {}
    quals = {}
    for name, qual, depth, start, end in found:
        if name not in best or (depth, start) < best[name][0]:
            best[name] = ((depth, start), (start, end))
        if "." in qual:
            quals.setdefault(qual, []).append((start, end))
    spans = {name: v[1] for name, v in best.items()}
    for qual, found_spans in quals.items():
        if len(found_spans) == 1 and qual not in spans:
            spans[qual] = found_spans[0]
    return spans


def block_spans(path, lines):
    suffix = suffix_of(path)
    if suffix == ".py":
        return py_spans(path, lines)
    if suffix == ".md":
        return md_spans(lines)
    if suffix in HTML_SUFFIXES:
        return html_spans(lines)
    if suffix in JS_SUFFIXES:
        return js_spans(lines, [(1, len(lines))], classes=True)
    return {}


def piece_spans(path, lines):
    return block_spans(path, lines)


def piece_text(lines, span):
    lo, hi = span
    return "\n".join(lines[lo - 1:hi])


def parse_error(path, text):
    suffix = suffix_of(path)
    if suffix == ".py":
        try:
            ast.parse(text)
        except SyntaxError as e:
            return f"line {e.lineno}: {e.msg}"
        except ValueError as e:
            return str(e)
        return None
    if suffix == ".json":
        try:
            json.loads(text)
        except ValueError as e:
            return str(e)
        return None
    return None
