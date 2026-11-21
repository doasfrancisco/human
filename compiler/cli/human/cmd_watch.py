import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath

from . import helpers, preprocessor, protocol

FOLDER = "server"
TEXT_KINDS = ("new", "edit", "create", "delete")
LOCK = threading.RLock()
HELD = {}


def folder(root):
    p = root / "human" / FOLDER
    p.mkdir(parents=True, exist_ok=True)
    return p


def events_path(root):
    return folder(root) / "events.jsonl"


def cursor_path(root):
    return folder(root) / "cursor.json"


def read_events(root):
    p = events_path(root)
    if not p.exists():
        return []
    out = []
    for l in protocol.read_text(p).splitlines():
        if not l.strip():
            continue
        try:
            e = json.loads(l)
        except ValueError:
            continue
        if isinstance(e, dict) and isinstance(e.get("seq"), int):
            out.append(e)
    return out


def read_cursor(root):
    p = cursor_path(root)
    try:
        c = json.loads(protocol.read_text(p))
    except (OSError, ValueError):
        return {"done": 0, "seen": 0}
    if not isinstance(c, dict):
        return {"done": 0, "seen": 0}
    return {"done": int(c.get("done") or 0), "seen": int(c.get("seen") or 0)}


def write_cursor(root, c):
    protocol.atomic_write(cursor_path(root), json.dumps(c) + "\n")


def append_event(root, event):
    events = read_events(root)
    event["seq"] = (events[-1]["seq"] if events else 0) + 1
    event["time"] = datetime.now().astimezone().isoformat(timespec="seconds")
    with events_path(root).open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
    return event["seq"]


def pending(root):
    c = read_cursor(root)
    out = [{"seq": e["seq"], "kind": e.get("kind"), "file": e.get("file") or e.get("name"),
            "id": str(e.get("id", e.get("entry")))}
           for e in read_events(root) if e["seq"] > c["done"]]
    saved = [{"file": m.get("file") or m.get("name"), "id": str(m.get("id", m.get("entry"))),
              "kind": m.get("kind"), "seq": m.get("seq")}
             for m in read_marks(root) if isinstance(m, dict)]
    return {"done": c["done"], "seen": c["seen"], "pending": out, "not_compiled": saved}


def run_cli(root, args, text=None):
    me = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-c", "from human import main; main()"]
    r = subprocess.run([*me, *args],
                       cwd=str(root), input=text, capture_output=True, text=True, encoding="utf-8",
                       stdin=None if text is not None else subprocess.DEVNULL,
                       creationflags=0x08000000 if os.name == "nt" else 0)
    return r.returncode, (r.stdout + r.stderr).strip()


def marks_path(root):
    return folder(root) / "not_compiled.json"


def read_marks(root):
    try:
        d = json.loads(protocol.read_text(marks_path(root)))
    except (OSError, ValueError):
        return []
    return d if isinstance(d, list) else []


@contextlib.contextmanager
def marks_lock(root):
    key = str(root)
    with LOCK:
        if HELD.get(key):
            HELD[key] += 1
            try:
                yield
            finally:
                HELD[key] -= 1
            return
        with protocol.file_lock(marks_path(root)):
            HELD[key] = 1
            try:
                yield
            finally:
                HELD.pop(key, None)


def write_marks(root, marks):
    with marks_lock(root):
        protocol.atomic_write(marks_path(root), json.dumps(marks, indent=1, ensure_ascii=False) + "\n")


def group(kind):
    return "link" if kind == "link changed" else "text"


def slot(m):
    return m.get("file"), m.get("id"), group(m.get("kind"))


def unsent(m):
    return not m.get("seq")


def change_marks(root, fn):
    with marks_lock(root):
        marks = read_marks(root)
        before = json.dumps(marks, sort_keys=True)
        out = fn([dict(m) if isinstance(m, dict) else m for m in marks])
        if json.dumps(out, sort_keys=True) != before:
            write_marks(root, out)
        return out


def mark_text(root, file, aid, kind, old_text, target=None):
    aid = str(aid)

    def fn(marks):
        here = [m for m in marks if isinstance(m, dict) and unsent(m) and m.get("file") == file
                and m.get("id") == aid]
        text = next((m for m in here if group(m.get("kind")) == "text"), None)
        if kind == "delete":
            kept = [m for m in marks if not any(m is h for h in here)]
            old = text.get("old_text") if text is not None and text.get("kind") in ("edit", "delete") else old_text
            kept.append({"kind": "delete", "file": file, "id": aid, "old_text": old})
            return kept
        if text is not None:
            if text.get("kind") == "delete":
                text["kind"] = "edit"
            return marks
        m = {"kind": kind, "file": file, "id": aid, "old_text": old_text}
        if kind == "create" and target is not None:
            m["target"] = target
        marks.append(m)
        return marks

    return change_marks(root, fn)


def mark_link(root, file, aid, rec):
    aid = str(aid)
    rec = {"link": rec.get("link"), "compiled": rec.get("compiled"), "current": rec.get("current")}

    def fn(marks):
        for m in marks:
            if isinstance(m, dict) and unsent(m) and slot(m) == (file, aid, "link"):
                links = [l for l in (m.get("links") or []) if isinstance(l, dict)]
                for i, l in enumerate(links):
                    if l.get("link") == rec["link"]:
                        links[i] = rec
                        break
                else:
                    links.append(rec)
                m["links"] = links
                return marks
        marks.append({"kind": "link changed", "file": file, "id": aid, "old_text": None, "links": [rec]})
        return marks

    return change_marks(root, fn)


def unmark_links(root, file, aid, links):
    aid = str(aid)
    gone = set(links)

    def fn(marks):
        out = []
        for m in marks:
            if isinstance(m, dict) and unsent(m) and slot(m) == (file, aid, "link"):
                m["links"] = [l for l in (m.get("links") or [])
                              if not (isinstance(l, dict) and l.get("link") in gone)]
                if not m["links"]:
                    continue
            out.append(m)
        return out

    return change_marks(root, fn)


def drop_marks(root, file, aid, group=None):
    aid = str(aid)

    def fn(marks):
        return [m for m in marks if not (isinstance(m, dict) and unsent(m) and m.get("file") == file
                                         and m.get("id") == aid and (group is None or slot(m)[2] == group))]

    return change_marks(root, fn)


def clean_rel(name):
    rel = name.strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def refuse_path(root, rel):
    if not rel:
        return "no file name"
    pure = PurePosixPath(rel)
    if rel.startswith("/") or protocol.DRIVE_RE.match(rel) or pure.is_absolute():
        return f"{rel} leaves the project; name a path from the root, like src/app.py"
    if ".." in pure.parts:
        return f"{rel} leaves the project; name a path from the root, like src/app.py"
    if pure.parts and pure.parts[0] == "human":
        return f"{rel} is in human/; the reader writes no file there"
    if protocol.local_path(root, rel) is None:
        return f"{rel} leaves the project; name a path from the root, like src/app.py"
    if (root / rel).is_dir():
        return f"{rel} is a folder; the reader writes files only"
    return None


def listed(root, rel):
    try:
        data = json.loads(protocol.read_text(root / "human" / "human.json"))
    except (OSError, ValueError):
        return True
    files = data.get("files") if isinstance(data, dict) else None
    return isinstance(files, list) and rel in files


def existing_ids(root, rel, cache):
    if rel in cache:
        return cache[rel]
    found = set()
    f = protocol.local_path(root, rel) if rel.endswith(protocol.SUFFIX) else None
    if f is not None and f.is_file():
        try:
            found = set(protocol.blocks(protocol.read_text(f)))
        except (OSError, ValueError):
            found = set()
    cache[rel] = found
    return found


def create_target(root, rel, body, old_blocks):
    cache = {rel: set(old_blocks)}
    for l in protocol.links(body):
        p = protocol.parse_link(l["link"])
        if p["kind"] != "abstraction":
            continue
        path = (p["path"] or "").replace("\\", "/")
        if p["id"] in existing_ids(root, path, cache):
            return f"{path}#{p['id']}"
    return None


def save_human(root, rel, text):
    try:
        new_blocks = {b["id"]: b["body"] for b in protocol.parse(text, rel)["blocks"]}
    except ValueError as e:
        return 400, str(e)
    f = root / rel
    existed = f.is_file()
    try:
        old = protocol.read_text(f) if existed else ""
    except OSError:
        old = ""
    try:
        old_blocks = protocol.blocks(old)
    except ValueError:
        old_blocks = {}
    deleted = [aid for aid in old_blocks if aid not in new_blocks]
    if deleted:
        gone = set(deleted)
        for h in protocol.holders(root, texts={rel: text}):
            p = h["p"]
            if p["kind"] == "abstraction" and (p["path"] or "").replace("\\", "/") == rel and p["id"] in gone:
                return 400, f"{p['id']} is linked by {h['file']}#{h['id']}; unlink it first"
    protocol.atomic_write(f, text if text.endswith("\n") or not text else text + "\n")
    if not existed or not listed(root, rel):
        protocol.write_files(root)
    marks = []
    for aid, body in new_blocks.items():
        if aid not in old_blocks:
            target = create_target(root, rel, body, old_blocks)
            kind = "create" if target else "new"
            mark_text(root, rel, aid, kind, None, target)
            marks.append({"file": rel, "id": aid, "kind": kind})
        elif protocol.norm(old_blocks[aid]) != protocol.norm(body):
            mark_text(root, rel, aid, "edit", old_blocks[aid])
            marks.append({"file": rel, "id": aid, "kind": "edit"})
    for aid in deleted:
        mark_text(root, rel, aid, "delete", old_blocks[aid])
        marks.append({"file": rel, "id": aid, "kind": "delete"})
    protocol.sync_meta(root, rel, text)
    preprocessor.read_file(root, rel, remote=False)
    preprocessor.read_targets(root, rel)
    return 200, {"output": f"{rel} saved", "marks": marks}


def save_other(root, rel, text):
    f = root / rel
    existed = f.is_file()
    protocol.atomic_write(f, text if text.endswith("\n") or not text else text + "\n")
    if not existed:
        protocol.write_files(root)
    preprocessor.read_targets(root, rel)
    return 200, {"output": f"{rel} saved", "marks": []}


def etag_of(path):
    try:
        st = Path(path).stat()
    except OSError:
        return None
    return f'"{st.st_mtime_ns:x}-{st.st_size:x}"'


def save_writing(root, name, text, base=None):
    if not isinstance(name, str) or not isinstance(text, str):
        return 400, "a save takes a file name and its text, both strings"
    root = Path(root)
    rel = clean_rel(name)
    said = refuse_path(root, rel)
    if said:
        return 400, said
    with LOCK:
        if isinstance(base, str) and base and etag_of(root / rel) != base:
            return 409, f"{rel} changed on disk after the reader read it; the reader reads it again, then save again"
        before = link_marks(root)
        if rel.endswith(protocol.SUFFIX):
            status, out = save_human(root, rel, text)
        else:
            status, out = save_other(root, rel, text)
        if status == 200:
            for key, links in link_marks(root).items():
                if before.get(key) != links:
                    out["marks"].append({"file": key[0], "id": key[1], "kind": "link changed"})
            out["etag"] = etag_of(root / rel)
    return status, out


def link_marks(root):
    return {(m.get("file"), m.get("id")): json.dumps(m.get("links"), sort_keys=True)
            for m in read_marks(root) if isinstance(m, dict) and unsent(m) and m.get("kind") == "link changed"}


def current_body(root, file):
    try:
        text = protocol.read_text(root / file)
    except OSError:
        return {}
    return protocol.blocks(text)


def link_source(root, p):
    if p["kind"] in protocol.LOCAL_KINDS:
        return (p["path"] or "").replace("\\", "/")
    loc = protocol.abs_location(root, p)
    return loc.relative_to(root).as_posix() if loc is not None else None


def event_of(root, m):
    root = Path(root)
    kind = m.get("kind")
    file = m.get("file")
    aid = str(m.get("id"))
    if not isinstance(file, str) or protocol.local_path(root, file) is None:
        return None
    found = current_body(root, file)
    body = found.get(aid)
    event = {"kind": kind, "file": file, "path": str(root / file), "id": aid,
             "old_text": m.get("old_text"), "new_text": None if kind == "delete" else (body or None)}
    if kind in TEXT_KINDS:
        if kind != "delete" and event["new_text"] is None:
            return None
        if kind == "edit" and protocol.norm(event["new_text"]) == protocol.norm(m.get("old_text") or ""):
            return None
        if kind == "create":
            event["target"] = m.get("target")
        return event
    if kind != "link changed":
        return None
    rows = {(str(r.get("abstraction")), r.get("link")): r for r in protocol.read_meta(root, file)}
    out = []
    for rec in m.get("links") or []:
        if not isinstance(rec, dict):
            continue
        link = protocol.norm_link(rec.get("link"))
        row = rows.get((aid, link))
        if row is None or row.get("compiled") == row.get("current"):
            continue
        p = protocol.parse_link(link)
        snap = None
        if row.get("compiled"):
            snap = protocol.snapshot_file(root, p, row["compiled"])
        out.append({"link": link, "compiled": row.get("compiled"), "current": row.get("current"),
                    "snapshot": snap.relative_to(root).as_posix() if snap is not None else None,
                    "source": link_source(root, p)})
    if not out:
        return None
    event["old_text"] = None
    event["links"] = out
    return event


def compile_saved(root, name):
    root = Path(root)
    if not isinstance(name, str) or not clean_rel(name).endswith(protocol.SUFFIX):
        return 400, f"{name} is not a .human file; compile a .human file"
    rel = clean_rel(name)
    said = refuse_path(root, rel)
    if said:
        return 400, said
    try:
        current_body(root, rel)
    except ValueError as e:
        return 400, f"{rel} does not parse: {e}"
    rows = preprocessor.read_file(root, rel)
    bad = [r for r in rows if r.get("state") in ("muted", "locked", "failed")]
    if bad:
        return 409, {"error": f"{len(bad)} links of {rel} are not ready", "links": bad}
    seqs = []
    with marks_lock(root):
        kept = []
        for m in read_marks(root):
            if isinstance(m, dict) and unsent(m) and m.get("file") == rel:
                try:
                    event = event_of(root, m)
                except ValueError:
                    kept.append(m)
                    continue
                if event is None:
                    continue
                m["seq"] = append_event(root, event)
                seqs.append(m["seq"])
            kept.append(m)
        write_marks(root, kept)
    if not seqs:
        return 200, {"seqs": [], "output": f"{rel}: nothing saved waits for a compile"}
    return 200, {"seqs": seqs, "output": f"{rel}: {len(seqs)} sent to the ai harness"}


def read_all(root):
    try:
        preprocessor.read_project(root)
    except Exception as e:
        print(f"the preprocessor stopped: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def cmd_watch(a):
    root = helpers.find_root(Path.cwd())
    printed = 0
    print("read human watch with no pipe after it: a filter can hold back the last event", file=sys.stderr, flush=True)
    if a.once:
        read_all(root)
    else:
        threading.Thread(target=read_all, args=(root,), daemon=True).start()
    while True:
        c = read_cursor(root)
        events = [e for e in read_events(root) if e["seq"] > max(c["done"], printed)]
        for e in events:
            printed = e["seq"]
            if not isinstance(e.get("file"), str):
                continue
            e["maybe_started"] = e["seq"] <= c["seen"]
            print(json.dumps(e, ensure_ascii=False), flush=True)
        if events:
            c = read_cursor(root)
            c["seen"] = max(c["seen"], printed)
            write_cursor(root, c)
        if a.once:
            return
        time.sleep(1)


def ack_keys(root, e):
    kind = e.get("kind")
    file = e.get("file")
    aid = str(e.get("id"))
    if not isinstance(file, str) or protocol.local_path(root, file) is None:
        return None, []
    if kind == "link changed":
        return file, [(aid, l.get("link")) for l in e.get("links") or [] if isinstance(l, dict)]
    if kind in ("new", "edit", "create"):
        rows = protocol.sync_meta(root, file)
        return file, [(aid, r.get("link")) for r in rows if str(r.get("abstraction")) == aid]
    return file, []


def cmd_ack(a):
    root = helpers.find_root(Path.cwd())
    c = read_cursor(root)
    events = read_events(root)
    last = max((e["seq"] for e in events), default=0)
    if a.seq <= c["done"] or a.seq > last:
        sys.exit(f"nothing to ack at {a.seq}; done up to {c['done']}, last event {last}")
    prior = c["done"]
    for e in events:
        if not prior < e["seq"] <= a.seq:
            continue
        file, keys = ack_keys(root, e)
        if not keys:
            continue
        settled = protocol.settle_rows(root, file, keys)
        by_id = {}
        for aid, link in settled:
            by_id.setdefault(aid, []).append(link)
        for aid, ls in by_id.items():
            unmark_links(root, file, aid, ls)
        done_keys = set(settled)
        for r in protocol.read_meta(root, file):
            if (str(r.get("abstraction")), r.get("link")) in done_keys and r.get("state") == "muted":
                print(f"muted: {file}#{r.get('abstraction')} {r.get('link')}")
    c["done"] = a.seq
    c["seen"] = max(c["seen"], a.seq)
    write_cursor(root, c)
    with marks_lock(root):
        marks = read_marks(root)
        kept = [m for m in marks if not (isinstance(m, dict) and m.get("seq") and m["seq"] <= a.seq)]
        if kept != marks:
            write_marks(root, kept)
    waiting = [l.get("snapshot") for e in events if e["seq"] > a.seq
               for l in e.get("links") or [] if isinstance(l, dict)]
    try:
        protocol.prune_snapshots(root, waiting)
    except (OSError, TimeoutError) as e:
        print(f"warning: old snapshots not removed: {e}", file=sys.stderr)
    left = last - a.seq
    print(f"event {a.seq} done; {left} waiting" if left else f"event {a.seq} done; the queue is empty")
