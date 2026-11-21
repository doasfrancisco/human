import difflib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import cmd_watch, helpers, pieces, preprocessor, protocol

SYNC_PROMPT = """Abstractions in .human files link to code pieces and to other abstractions. Some targets changed. Decide for each stale abstraction if the change makes its words wrong, and update only those.

The project is at <root>. Read a whole file when a diff is not enough.

The changed targets, each with its old text, its new text or 'deleted', and the unified diff:

<changes>

The pieces of each changed code file now:
<pieces>

The abstraction ids of each changed .human file now:
<ids>

The stale abstractions, each with its full text and the links that made it stale:

<stale>

Links look like [words](abs:<file>#<piece>), [words](abs:<file.human>#<abstraction id>), [words](abs:<url>), [words](abs:<git url>@<branch>). A piece is a function or class name in code and a heading in .md. The rules:
- You decide if a stale abstraction needs an update. Update it only when a change makes its words wrong or adds a behaviour its reader must know.
- If you update it: make the smallest edit and keep the text style: vocabulary, layout, indentation, and every link whose target still exists.
- A stale abstraction that links to a deleted abstraction or piece must be updated: remove the link and keep its words as text, or point it at the new abstraction or piece that took its place.
- Do not write a line ':::' or '::: <id>'.
- An abstraction you do not update gets no key.

Return one JSON object and nothing else:

{"abstractions": {"<file>#<abstraction id>": "<the full new text of the abstraction>"}}"""

DELETED = "deleted"
TIMEOUT = 600
SLOT_RE = re.compile(r"<(root|changes|pieces|ids|stale)>")


class Retry(Exception):
    pass


def ask_claude(prompt, root):
    try:
        r = subprocess.run(["claude", "-p", "--output-format", "json"], input=prompt,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=TIMEOUT, cwd=str(root))
    except FileNotFoundError:
        sys.exit("claude was not found; install Claude Code and put claude on PATH to run human sync")
    except subprocess.TimeoutExpired:
        raise Retry(f"claude gave no answer in {TIMEOUT} seconds")
    except OSError as e:
        sys.exit(f"claude did not start: {e}")
    try:
        out = json.loads(r.stdout)
    except ValueError:
        out = None
    if not isinstance(out, dict):
        out = {}
        if r.returncode == 0:
            raise Retry("claude gave no JSON output")
    if r.returncode != 0 or out.get("is_error"):
        reason = str(out.get("result") or r.stderr or r.stdout or f"exit code {r.returncode}").strip()
        raise Retry(f"claude failed: {reason[-500:]}")
    raw = out.get("result")
    if not isinstance(raw, str):
        raise Retry("claude gave no result")
    return json.loads(raw[raw.index("{"):raw.rindex("}") + 1])


def ask(prompt, root, tries, check):
    last = ""
    suffix = ""
    for _ in range(max(1, tries)):
        try:
            m = ask_claude(prompt + suffix, root)
        except Retry as e:
            last = str(e)
            continue
        except (ValueError, KeyError) as e:
            last = f"the answer was not one JSON object: {e}"
            suffix = "\n\nYour previous answer was not one JSON object. Return only the JSON."
            continue
        try:
            return check(m)
        except AssertionError as e:
            last = str(e)
            suffix = f"\n\nYour previous answer:\n{json.dumps(m)}\n\n" \
                     f"It broke this rule: {last}\nReturn the full corrected JSON object."
    sys.exit(f"the sync failed after {tries} tries, last error: {last}")


def listed_files(root):
    try:
        data = json.loads(protocol.read_text(Path(root) / "human" / "human.json"))
    except (OSError, ValueError):
        return []
    files = data.get("files") if isinstance(data, dict) else None
    return [f for f in files or [] if isinstance(f, str)]


def clean_path(path):
    return cmd_watch.clean_rel(path or "")


def rel_of(root, name):
    p = Path(os.path.abspath(name))
    for base in (Path(root), Path(root).resolve()):
        try:
            return p.relative_to(base).as_posix()
        except ValueError:
            continue
    try:
        return p.resolve().relative_to(Path(root).resolve()).as_posix()
    except (OSError, ValueError):
        return None


def unified(old, new, a="old", b="new"):
    return "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), a, b, lineterm=""))


def read_now(root, rel):
    f = Path(root) / rel
    if not f.is_file():
        return None
    try:
        return protocol.read_text(f)
    except OSError:
        return None


def piece_of(path, text, name):
    if text is None:
        return None
    lines = pieces.lines_of(text)
    try:
        spans = pieces.piece_spans(path, lines)
    except ValueError:
        return None
    span = spans.get(name)
    if span is None:
        return None
    return pieces.piece_text(lines, span)


def body_of(text, aid):
    if text is None:
        return None
    try:
        return protocol.blocks(text).get(aid)
    except ValueError:
        return None


def target_texts(p, base, now):
    kind = p["kind"]
    if kind in ("file", "human"):
        return (base or ""), (DELETED if now is None else now)
    if kind == "piece":
        old = piece_of(p["path"], base, p["piece"])
        new = piece_of(p["path"], now, p["piece"])
    else:
        old = body_of(base, p["id"])
        new = body_of(now, p["id"])
    return (old or ""), (DELETED if new is None else new)


def differs(kind, old, new):
    if new == DELETED:
        return True
    if kind in ("human", "abstraction"):
        return protocol.norm(old) != protocol.norm(new)
    return old != new


def parse_sources(root, values):
    known = set(protocol.human_files(root))
    out = set()
    for v in values:
        file, sep, aid = v.rpartition("#")
        file = clean_path(file)
        if not sep or not file or not aid:
            sys.exit(f"--source {v} is not <file>.human#<abstraction id>")
        if file not in known:
            if file.endswith(protocol.SUFFIX) and not (Path(root) / file).exists():
                print(f"--source {v}: {file} is gone; skipped", file=sys.stderr)
                continue
            sys.exit(f"--source {v}: {file} is not a .human file of the project")
        try:
            found = protocol.blocks(protocol.read_text(Path(root) / file))
        except (OSError, ValueError) as e:
            sys.exit(f"--source {v}: {file} does not parse: {e}")
        if aid not in found:
            print(f"--source {v}: {file} has no abstraction {aid} (deleted); skipped", file=sys.stderr)
            continue
        out.add((file, aid))
    return out


def check_parse(root, rels):
    for rel in rels:
        text = read_now(root, rel)
        if text is None:
            continue
        if rel.endswith(protocol.SUFFIX):
            try:
                protocol.parse(text, rel)
            except ValueError as e:
                sys.exit(f"{rel} does not parse: {e}")
            continue
        err = pieces.parse_error(rel, text)
        if err:
            sys.exit(f"{rel} does not parse: {err}")


def meta_rows(root, cache, rel):
    if rel not in cache:
        cache[rel] = {(str(r.get("abstraction")), r.get("link")): r for r in protocol.read_meta(root, rel)}
    return cache[rel]


def find_stale(root, rels, sources):
    wanted = set(rels)
    metas, bases, nows = {}, {}, {}
    stale, bodies, changes, seen = {}, {}, [], set()
    texts = {}
    for h in protocol.holders(root):
        p = h["p"]
        if p["kind"] not in protocol.LOCAL_KINDS:
            continue
        path = clean_path(p["path"])
        if path not in wanted:
            continue
        row = meta_rows(root, metas, h["file"]).get((h["id"], h["link"]))
        cur = protocol.current_local(root, p)
        compiled = row.get("compiled") if row else None
        if row and compiled == cur["hash"]:
            continue
        if (path, compiled) not in bases:
            bases[(path, compiled)] = protocol.baseline_text(root, path, compiled)
        if path not in nows:
            nows[path] = read_now(root, path)
        old, new = target_texts(p, bases[(path, compiled)], nows[path])
        if not differs(p["kind"], old, new):
            continue
        key = (h["file"], h["id"])
        stale.setdefault(key, [])
        if h["link"] not in stale[key]:
            stale[key].append(h["link"])
        if key not in bodies:
            if h["file"] not in texts:
                texts[h["file"]] = protocol.blocks(protocol.read_text(Path(root) / h["file"]))
            bodies[key] = texts[h["file"]].get(h["id"], "")
        mark = (p["target"], compiled)
        if mark in seen:
            continue
        seen.add(mark)
        changes.append({"link": p["link"], "kind": p["kind"], "path": path, "old": old, "new": new,
                        "diff": unified(old, "" if new == DELETED else new)})
    for key in sources:
        stale.pop(key, None)
    return stale, bodies, changes


def change_text(c):
    return (f"=== {c['link']} ({c['kind']}) ===\nold:\n---\n{c['old']}\n---\nnew:\n---\n{c['new']}\n---\n"
            f"diff:\n{c['diff']}")


def outline(root, changes):
    code, ids = [], []
    done = set()
    for c in changes:
        path = c["path"]
        if path in done:
            continue
        done.add(path)
        text = read_now(root, path)
        if path.endswith(protocol.SUFFIX):
            names = list(protocol.blocks(text)) if text is not None else []
            ids.append(f"{path}: {', '.join(names) if names else DELETED}")
            continue
        names = []
        if text is not None:
            try:
                names = list(pieces.piece_spans(path, pieces.lines_of(text)))
            except ValueError:
                names = []
        code.append(f"{path}: {', '.join(names) if names else ('no pieces' if text is not None else DELETED)}")
    return "\n".join(code) or "(none)", "\n".join(ids) or "(none)"


def build_prompt(root, stale, bodies, changes):
    code, ids = outline(root, changes)
    entries = []
    for key, ls in stale.items():
        entries.append(f"=== {key[0]}#{key[1]}, stale through: {', '.join(ls)} ===\n{bodies[key]}")
    slots = {"root": str(root), "changes": "\n\n".join(change_text(c) for c in changes),
             "pieces": code, "ids": ids, "stale": "\n\n".join(entries)}
    return SLOT_RE.sub(lambda m: slots[m.group(1)], SYNC_PROMPT)


def exists_now(root, p):
    return protocol.current_local(root, p)["exists"]


def local_links(text):
    out = []
    for l in protocol.links(text):
        p = protocol.parse_link(l["link"])
        if p["kind"] in protocol.LOCAL_KINDS:
            out.append(p)
    return out


def split_key(key):
    file, sep, aid = key.rpartition("#")
    return (file, aid) if sep else None


def make_check(root, stale, bodies, deleted):
    def check(m):
        assert isinstance(m, dict) and isinstance(m.get("abstractions"), dict), \
            "[SYNC-SHAPE] abstractions is an object keyed by <file>#<id>"
        out = {}
        for key, body in m["abstractions"].items():
            assert isinstance(body, str), f"[SYNC-SHAPE] the text of {key} is not a string"
            k = split_key(key)
            assert k in stale, f"[SYNC-STALE] {key} was not stale"
            body = body.replace("\r\n", "\n").rstrip("\n")
            assert body.strip(), f"[SYNC-EMPTY] the text of {key} is empty"
            for line in body.split("\n"):
                assert not (protocol.OPEN_RE.match(line) or protocol.CLOSE_RE.match(line)), \
                    f"[SYNC-FENCE] {key} has a ::: line"
            before = {p["link"] for p in local_links(bodies[k])}
            for p in local_links(body):
                if p["link"] in before:
                    continue
                assert exists_now(root, p), f"[SYNC-LINK] {key} links to {p['link']}, which does not exist"
            out[k] = body
        for k in stale:
            final = out.get(k, bodies[k])
            for p in local_links(final):
                assert p["link"] not in deleted, \
                    f"[SYNC-DELETED] {k[0]}#{k[1]} still links to {p['link']}, which was deleted; " \
                    f"remove the link or point it at the new piece"
        return out
    return check


def write_answers(root, answers, bodies):
    by_file = {}
    for (file, aid), body in answers.items():
        if body != bodies[(file, aid)]:
            by_file.setdefault(file, {})[aid] = body
    for file, new in by_file.items():
        path = Path(root) / file
        try:
            text = protocol.read_text(path)
            now = protocol.blocks(text)
        except (OSError, ValueError):
            sys.exit(f"{file} changed during the sync; run human sync again")
        for aid in new:
            if now.get(aid) != bodies[(file, aid)]:
                sys.exit(f"{file} changed during the sync; run human sync again")
    for file, new in by_file.items():
        path = Path(root) / file
        protocol.atomic_write(path, protocol.replace_bodies(protocol.read_text(path), new))
    return by_file


def settle(root, targets):
    for rel in protocol.human_files(root):
        rows = protocol.sync_meta(root, rel)
        keys = [(str(r.get("abstraction")), r.get("link")) for r in rows if r.get("link") in targets]
        if not keys:
            continue
        settled = protocol.settle_rows(root, rel, keys)
        by_id = {}
        for aid, link in settled:
            by_id.setdefault(aid, []).append(link)
        for aid, ls in by_id.items():
            cmd_watch.unmark_links(root, rel, aid, ls)


def cmd_sync(a):
    root = helpers.find_root(Path.cwd())
    before = set(listed_files(root))
    protocol.write_files(root)
    preprocessor.read_project(root)
    allowed = before | set(listed_files(root))
    rels = []
    for name in a.files:
        rel = rel_of(root, name)
        if rel is None or rel not in allowed:
            sys.exit(f"not in human/human.json: {name}; run human init")
        if rel not in rels:
            rels.append(rel)
    sources = parse_sources(root, a.source)
    check_parse(root, rels)
    stale, bodies, changes = find_stale(root, rels, sources)
    targets = {c["link"] for c in changes}
    if not stale:
        print("changed: " + (", ".join(sorted(targets)) or "none"))
        print("no stale abstraction; no claude call")
        settle(root, targets)
        return
    deleted = {c["link"] for c in changes if c["new"] == DELETED}
    prompt = build_prompt(root, stale, bodies, changes)
    answers = ask(prompt, root, a.tries, make_check(root, stale, bodies, deleted))
    by_file = write_answers(root, answers, bodies)
    added = set()
    for k, body in answers.items():
        before_links = {p["link"] for p in local_links(bodies[k])}
        added |= {p["link"] for p in local_links(body) if p["link"] not in before_links}
    settle(root, targets | added)
    for k in stale:
        key = f"{k[0]}#{k[1]}"
        if k not in answers:
            print(f"{key}: kept")
            continue
        if answers[k] == bodies[k]:
            print(f"{key}: no word changed")
            continue
        print(f"--- {key}")
        print(unified(bodies[k], answers[k], f"a/{key}", f"b/{key}"))
    for file in by_file:
        print(f"human sync {file}")
