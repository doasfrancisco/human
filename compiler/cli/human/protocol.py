import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from . import pieces

OPEN_RE = re.compile(r"^:::[ \t]+(\S+)[ \t]*$")
CLOSE_RE = re.compile(r"^:::[ \t]*$")
LINK_RE = re.compile(r"\[([^\[\]\n]+)\][ \t]*\((abs:[^()<>\n]+?)[ \t]*\)")
GIT_START_RE = re.compile(r"^(git@|ssh://|git://)")
GIT_END_RE = re.compile(r"\.git(@[^/@#]+)?$")
DRIVE_RE = re.compile(r"^[A-Za-z]:")
STATES = ("lit", "changed", "copying", "muted", "locked", "failed")
REASONS = ("no answer", "refused", "no human hash", "unsafe zip", "no manifest", "download stopped", "cycle",
           "not found")
TYPES = ("file", "piece", "human", "abstraction", "url", "git")
SUFFIX = ".human"
META_KEYS = ("abstraction", "link", "address", "type", "file", "size", "state", "reason", "tries",
             "compiled", "downloaded", "current", "progress", "since", "name", "open", "iframe")
LOCAL_KINDS = ("file", "piece", "human", "abstraction")
REMOTE_KINDS = ("url", "git")
IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv",
               "build", "dist", ".idea", ".vscode"}
TRANSIENT_RE = re.compile(r"^\..+\.tmp$")
LOCK_RE = re.compile(r"\.lock$")
DROPPED_KEYS = ("humans", "code_file", "ignored", "explanations", "not_covered")
SNAP_INDEX = "index.json"
SNAP_KEEP = ("index.json", "index.json.lock", ".gitignore")
SNAP_FRESH = 120
WARNED = set()


def atomic_write(path, data, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        if not isinstance(data, bytes):
            data = data.encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        fd = os.open(str(tmp), flags, 0o666 if mode is None else mode)
        with os.fdopen(fd, "wb") as f:
            if mode is not None:
                os.chmod(tmp, mode)
            f.write(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@contextlib.contextmanager
def file_lock(path, timeout=10):
    path = Path(path)
    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 30:
                    lock.unlink()
                    continue
            except OSError:
                continue
            if time.monotonic() > end:
                raise TimeoutError(f"could not lock {path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def raw_lines(text):
    if not text:
        return []
    parts = text.split("\n")
    out = [p + "\n" for p in parts[:-1]]
    if parts[-1]:
        out.append(parts[-1])
    return out


def bare(raw):
    return raw.rstrip("\n").rstrip("\r")


def parse(text, name=""):
    raws = raw_lines(text)
    found, parts, seen = [], [], set()
    buf = []
    cur = None
    for i, raw in enumerate(raws):
        line = bare(raw)
        if cur is None:
            m = OPEN_RE.match(line)
            if m:
                aid = m.group(1)
                if aid in seen:
                    raise ValueError(f"{name}:{i + 1}: duplicate abstraction id {aid}")
                if buf:
                    parts.append({"kind": "text", "text": "".join(buf)})
                    buf = []
                cur = {"id": aid, "open": i, "raw": [raw], "body": []}
                continue
            if CLOSE_RE.match(line):
                raise ValueError(f"{name}:{i + 1}: ::: with no open abstraction")
            buf.append(raw)
            continue
        if OPEN_RE.match(line):
            raise ValueError(f"{name}:{i + 1}: abstraction opened inside abstraction {cur['id']}")
        cur["raw"].append(raw)
        if CLOSE_RE.match(line):
            block = {"id": cur["id"], "open": cur["open"], "close": i, "body": "\n".join(cur["body"])}
            seen.add(cur["id"])
            found.append(block)
            parts.append(dict(kind="block", text="".join(cur["raw"]), **block))
            cur = None
            continue
        cur["body"].append(line)
    if cur is not None:
        raise ValueError(f"{name}:{cur['open'] + 1}: abstraction {cur['id']} has no closing :::")
    if buf:
        parts.append({"kind": "text", "text": "".join(buf)})
    return {"blocks": found, "parts": parts}


def blocks(text):
    return {b["id"]: b["body"] for b in parse(text)["blocks"]}


def newline_of(text):
    return "\r\n" if "\r\n" in text else "\n"


def block_text(part, body):
    raws = raw_lines(part["text"])
    nl = "\r\n" if raws[0].endswith("\r\n") else "\n"
    body = body.replace("\r\n", "\n")
    inner = "".join(l + nl for l in body.split("\n")) if body else ""
    return raws[0] + inner + raws[-1]


def replace_bodies(text, bodies):
    out = []
    for part in parse(text)["parts"]:
        if part["kind"] == "block" and part["id"] in bodies and bodies[part["id"]] != part["body"]:
            out.append(block_text(part, bodies[part["id"]]))
        else:
            out.append(part["text"])
    return "".join(out)


def remove_block(text, aid):
    parts = parse(text)["parts"]
    out = []
    drop_blank = False
    for part in parts:
        if part["kind"] == "block" and part["id"] == aid:
            drop_blank = True
            continue
        if drop_blank and part["kind"] == "text":
            raws = raw_lines(part["text"])
            if raws and not bare(raws[0]):
                raws = raws[1:]
            out.append("".join(raws))
        else:
            out.append(part["text"])
        drop_blank = False
    return "".join(out)


def append_block(text, aid, body):
    if not re.fullmatch(r"\S+", str(aid)):
        raise ValueError(f"bad abstraction id {aid!r}")
    if aid in blocks(text):
        raise ValueError(f"duplicate abstraction id {aid}")
    nl = newline_of(text)
    body = body.replace("\r\n", "\n").rstrip("\n").replace("\n", nl)
    block = f"::: {aid}{nl}{body}{nl}:::{nl}"
    if not text:
        return block
    if not text.endswith("\n"):
        text += nl
    if not text.endswith("\n" + nl) and text != nl:
        text += nl
    return text + block


def render(items, head=""):
    return head + "\n\n".join(f"::: {aid}\n{body.rstrip(chr(10))}\n:::" for aid, body in items) + "\n"


def links(text):
    out = []
    for m in LINK_RE.finditer(text):
        target = m.group(2)[4:].strip()
        out.append({
            "words": m.group(1),
            "link": "abs:" + target,
            "target": target,
            "start": m.start(),
            "end": m.end(),
            "line": text.count("\n", 0, m.start()),
        })
    return out


def strip_links(text):
    return LINK_RE.sub(lambda m: m.group(1), text)


def norm(text):
    return strip_links(text).strip()


def site_of(url):
    s = urlsplit(url)
    host = (s.hostname or "").lower()
    try:
        port = s.port
    except ValueError:
        port = None
    if port is not None:
        host = f"{host}:{port}"
    return f"{s.scheme.lower()}://{host}"


def site_dir(site_or_host):
    s = site_or_host or ""
    if "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("/", 1)[0].rsplit("@", 1)[-1].lower().replace(":", "_")
    if s in ("", ".", "..") or "\\" in s or "/" in s:
        return "_"
    return "_" + s if s.startswith(".") else s


def inside(base, path):
    try:
        path.resolve().relative_to(base.resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    return path


def git_host(url):
    if url.startswith("git@"):
        return url[4:].split(":", 1)[0].lower()
    s = urlsplit(url)
    host = (s.hostname or "").lower()
    try:
        port = s.port
    except ValueError:
        port = None
    return f"{host}:{port}" if port is not None and host else host


def unsafe_git(url, branch=None):
    url = url or ""
    return url.startswith("-") or bool(branch and branch.startswith("-")) or git_host(url).startswith("-")


def parse_link(link):
    link = (link or "").strip()
    target = link[4:].strip() if link.startswith("abs:") else link
    p = {"link": "abs:" + target, "kind": None, "target": target, "path": None, "piece": None,
         "id": None, "url": None, "branch": None, "site": None, "address": None, "file": None,
         "repo": None}
    if GIT_START_RE.match(target) or GIT_END_RE.search(target):
        m = re.search(r"\.git@([^/@#]+)$", target)
        if m:
            url = target[:m.start() + 4]
            p["branch"] = m.group(1)
        else:
            url = target
        repo = re.split(r"[/:]", url.rstrip("/"))[-1]
        if repo.endswith(".git"):
            repo = repo[:-4]
        p.update(kind="git", url=url, repo=repo, site=git_host(url), address=url, file=repo,
                 unsafe=unsafe_git(url, p["branch"]))
        return p
    if re.match(r"^https?://", target, re.I):
        s = urlsplit(target)
        segs = [x for x in s.path.split("/") if x]
        p.update(kind="url", url=target, site=site_of(target), address=target,
                 file=unquote(segs[-1]) if segs else (s.hostname or ""))
        return p
    path, _, frag = target.partition("#")
    path = path.strip()
    frag = frag.strip()
    if path.endswith(SUFFIX):
        kind = "abstraction" if frag else "human"
        p["id"] = frag or None
    else:
        kind = "piece" if frag else "file"
        p["piece"] = frag or None
    p.update(kind=kind, path=path, address=path, file=PurePosixPath(path.replace("\\", "/")).name)
    return p


def local_path(root, path):
    if not path:
        return None
    norm_path = path.replace("\\", "/")
    if norm_path.startswith("/") or DRIVE_RE.match(norm_path):
        return None
    if ".." in norm_path.split("/"):
        return None
    root = Path(root)
    try:
        rr = root.resolve()
        rp = (root / norm_path).resolve()
        rel = rp.relative_to(rr)
    except (OSError, ValueError, RuntimeError):
        return None
    if rel.parts and rel.parts[0] == "human":
        return None
    return root / norm_path


def content_hash(data):
    if not isinstance(data, bytes):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()[:16]


def read_text(path):
    return Path(path).read_bytes().decode("utf-8", errors="replace")


def folder_hash(folder):
    entries = []
    for f in sorted(folder.rglob("*")):
        if f.is_file():
            entries.append(f"{f.relative_to(folder).as_posix()}\t{f.stat().st_size}")
    return content_hash("\n".join(entries))


def current_local(root, p):
    gone = {"exists": False, "hash": None, "size": None}
    f = local_path(root, p.get("path"))
    if f is None:
        return gone
    try:
        kind = p["kind"]
        if kind == "file":
            if f.is_dir():
                return {"exists": True, "hash": folder_hash(f), "size": None}
            if not f.is_file():
                return gone
            data = f.read_bytes()
            return {"exists": True, "hash": content_hash(data), "size": len(data)}
        if not f.is_file():
            return gone
        text = read_text(f)
        if kind == "piece":
            lines = pieces.lines_of(text)
            try:
                spans = pieces.piece_spans(f, lines)
            except ValueError:
                return gone
            span = spans.get(p.get("piece"))
            if span is None:
                return gone
            body = pieces.piece_text(lines, span)
            return {"exists": True, "hash": content_hash(body), "size": len(body.encode("utf-8"))}
        if kind == "human":
            return {"exists": True, "hash": content_hash(norm(text)), "size": len(text.encode("utf-8"))}
        if kind == "abstraction":
            try:
                found = blocks(text)
            except ValueError:
                return gone
            if p.get("id") not in found:
                return gone
            body = found[p["id"]]
            return {"exists": True, "hash": content_hash(norm(body)), "size": len(body.encode("utf-8"))}
    except OSError:
        return gone
    return gone


def meta_name(rel):
    stem = rel[:-len(SUFFIX)] if rel.endswith(SUFFIX) else rel
    return "human_" + stem.replace("/", "__") + ".json"


def meta_path(root, rel):
    return Path(root) / "human" / meta_name(rel)


def new_row(aid, p):
    row = {k: None for k in META_KEYS}
    row.update(abstraction=str(aid), link=p["link"], address=p["address"], type=p["kind"],
               file=p["file"], tries=0)
    return row


def old_format(text):
    try:
        whole = json.loads(text)
    except ValueError:
        whole = None
    if isinstance(whole, dict) and "explanations" in whole:
        return True
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            return False
        return isinstance(obj, dict) and "explanations" in obj
    return False


def is_old_meta(path):
    try:
        return old_format(read_text(path))
    except OSError:
        return False


def read_meta(root, rel):
    path = meta_path(root, rel)
    try:
        text = read_text(path)
    except OSError:
        return []
    if old_format(text):
        return []
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and "abstraction" in obj and "link" in obj:
            rows.append(obj)
    return rows


def write_meta(root, rel, rows):
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    atomic_write(meta_path(root, rel), text)


def update_meta(root, rel, fn):
    path = meta_path(root, rel)
    with file_lock(path):
        rows = read_meta(root, rel)
        before = json.dumps(rows, sort_keys=True)
        out = fn(rows)
        if out is None:
            out = rows
        if json.dumps(out, sort_keys=True) != before or (out and not path.exists()):
            if is_old_meta(path):
                if str(path) not in WARNED:
                    WARNED.add(str(path))
                    print(f"warning: {path} holds old abstraction text; human writes no metadata over it. "
                          f"Run human init to move it to human/old/", file=sys.stderr, flush=True)
                return out
            write_meta(root, rel, out)
        return out


def link_keys(text, name=""):
    keys = []
    seen = set()
    for b in parse(text, name)["blocks"]:
        for l in links(b["body"]):
            key = (b["id"], l["link"])
            if key not in seen:
                seen.add(key)
                keys.append(key)
    return keys


def sync_meta(root, rel, text=None):
    try:
        if text is None:
            text = read_text(Path(root) / rel)
        wanted = link_keys(text, rel)
    except (OSError, ValueError):
        return read_meta(root, rel)

    def fn(rows):
        have = {}
        for r in rows:
            have.setdefault((str(r.get("abstraction")), r.get("link")), r)
        out = []
        for aid, link in wanted:
            p = parse_link(link)
            row = have.get((aid, link))
            if row is None:
                row = new_row(aid, p)
            else:
                row = dict(row)
                for k in META_KEYS:
                    row.setdefault(k, None)
                row.update(address=p["address"], type=p["kind"], file=p["file"])
            out.append(row)
        return out

    return update_meta(root, rel, fn)


def listed_file(name):
    return not TRANSIENT_RE.match(name) and not LOCK_RE.search(name)


def listed_dir(d, root, name):
    return name not in IGNORE_DIRS and not (d == root and name == "human")


def scan_files(root):
    root = Path(root)
    out, folders = [], []
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        if d != root and (d / "human" / "human.json").is_file():
            dirnames[:] = []
            continue
        if d != root:
            folders.append(d.relative_to(root).as_posix())
        dirnames[:] = sorted(x for x in dirnames if listed_dir(d, root, x))
        for f in sorted(filenames):
            if listed_file(f):
                out.append((d / f).relative_to(root).as_posix())
    return out, folders


def is_ignored(rel, patterns):
    for p in patterns:
        q = (p["path"] if isinstance(p, dict) else p).rstrip("/")
        if rel == q or rel.startswith(q + "/") or fnmatch.fnmatch(rel, q):
            return True
    return False


def write_files(root, data=None):
    root = Path(root)
    map_path = root / "human" / "human.json"
    if data is None:
        data = json.loads(read_text(map_path))
    patterns = data.get("ignore") or []
    found, folders = scan_files(root)
    data["ignore"] = patterns
    data["files"] = [f for f in found if not is_ignored(f, patterns)]
    data["folders"] = [f for f in folders if not is_ignored(f, patterns)]
    for k in DROPPED_KEYS:
        data.pop(k, None)
    atomic_write(map_path, json.dumps(data, indent=2) + "\n")
    return found, data


def human_files(root):
    root = Path(root)
    try:
        data = json.loads(read_text(root / "human" / "human.json"))
    except (OSError, ValueError):
        return []
    files = data.get("files") if isinstance(data, dict) else None
    out = []
    for rel in files or []:
        if isinstance(rel, str) and rel.endswith(SUFFIX) and local_path(root, rel) is not None \
                and (root / rel).is_file():
            out.append(rel)
    return out


def holders(root, texts=None):
    texts = texts or {}
    rels = human_files(root)
    rels += [r for r in texts if r.endswith(SUFFIX) and r not in rels]
    out = []
    for rel in rels:
        try:
            text = texts[rel] if rel in texts else read_text(Path(root) / rel)
            keys = link_keys(text, rel)
        except (OSError, ValueError):
            continue
        for aid, link in keys:
            out.append({"file": rel, "id": aid, "link": link, "p": parse_link(link)})
    return out


def norm_link(link):
    return parse_link(link)["link"]


def rows_for_link(root, link):
    link = norm_link(link)
    out = []
    for rel in human_files(root):
        for row in read_meta(root, rel):
            if row.get("link") == link:
                out.append((rel, row))
    return out


def update_link_rows(root, link, fn):
    link = norm_link(link)
    out = []
    for rel in human_files(root):
        if not any(r.get("link") == link for r in read_meta(root, rel)):
            continue

        def apply(rows, rel=rel):
            for row in rows:
                if row.get("link") == link:
                    fn(row)
                    out.append((rel, row))
            return rows

        update_meta(root, rel, apply)
    return out


def safe_segments(path):
    segs = []
    for s in unquote(path).replace("\\", "/").split("/"):
        s = s.replace(":", "_")
        if s in ("", ".", ".."):
            continue
        segs.append(s)
    return segs


def url_segments(url):
    s = urlsplit(url)
    segs = safe_segments(s.path)
    if not segs:
        segs = ["_root"]
    if s.query:
        segs[-1] = segs[-1] + "_" + content_hash(s.query)[:8]
    return segs


def abs_location(root, p):
    base = Path(root) / "human" / "abs"
    if p["kind"] == "git":
        return inside(base, base / site_dir(p["site"]) / f"{p['repo']}@{p['branch'] or 'HEAD'}")
    if p["kind"] == "url":
        return inside(base, base.joinpath(site_dir(p["site"]), *url_segments(p["url"])))
    return None


def snapshot_path(root, p, h):
    base = Path(root) / "human" / "snapshots"
    kind = p["kind"]
    if kind in LOCAL_KINDS:
        if local_path(root, p["path"]) is None:
            return None
        return base / "local" / f"{p['path'].replace(chr(92), '/')}@{h}"
    if kind == "git":
        return inside(base, base / site_dir(p["site"]) / f"{p['repo']}@{p['branch'] or 'HEAD'}@{h}")
    if kind == "url":
        segs = url_segments(p["url"])
        segs[-1] = f"{segs[-1]}@{h}"
        return inside(base, base.joinpath(site_dir(p["site"]), *segs))
    return None


def ensure_snapshot_ignore(root):
    ignore = Path(root) / "human" / "snapshots" / ".gitignore"
    if not ignore.exists():
        atomic_write(ignore, "*\n")


def copy_any(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".git"))
    else:
        shutil.copy2(src, dest)


def snapshots_base(root):
    return Path(root) / "human" / "snapshots"


def snap_index_path(root):
    return snapshots_base(root) / SNAP_INDEX


def read_snap_index(root):
    try:
        data = json.loads(read_text(snap_index_path(root)))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    files = data.get("files") if isinstance(data.get("files"), dict) else {}
    same = data.get("same") if isinstance(data.get("same"), dict) else {}
    return {"files": files, "same": same}


def write_snap_index(root, idx):
    atomic_write(snap_index_path(root), json.dumps(idx, sort_keys=True, indent=0) + "\n")


def snap_rel(root, path):
    return path.relative_to(snapshots_base(root)).as_posix()


def snapshot_file(root, p, h):
    if h is None:
        return None
    dest = snapshot_path(root, p, h)
    if dest is None:
        return None
    if dest.exists():
        return dest
    stored = read_snap_index(root)["same"].get(snap_rel(root, dest))
    if isinstance(stored, str):
        found = inside(snapshots_base(root), snapshots_base(root) / stored)
        if found is not None and found.is_file():
            return found
    return None


def fresh_copy(src, dest):
    copy_any(src, dest)
    try:
        os.utime(dest, None)
    except OSError:
        pass


def write_local_snapshot(root, path_rel, src, dest):
    data = src.read_bytes()
    fh = content_hash(data)
    base = snapshots_base(root)
    rel = snap_rel(root, dest)
    head = "local/" + path_rel + "@"
    with file_lock(snap_index_path(root)):
        idx = read_snap_index(root)
        for stored, sh in idx["files"].items():
            if sh != fh or not stored.startswith(head) or "/" in stored[len(head):]:
                continue
            found = inside(base, base / stored)
            if found is not None and found.is_file():
                idx["same"][rel] = stored
                write_snap_index(root, idx)
                return found
        atomic_write(dest, data)
        idx["files"][rel] = fh
        idx["same"].pop(rel, None)
        write_snap_index(root, idx)
    return dest


def write_snapshot(root, p, h):
    if h is None:
        return None
    dest = snapshot_path(root, p, h)
    if dest is None or snapshot_file(root, p, h) is not None:
        return None
    if p["kind"] in LOCAL_KINDS:
        src = local_path(root, p["path"])
    else:
        src = abs_location(root, p)
    if src is None or not src.exists():
        return None
    if p["kind"] in LOCAL_KINDS and src.is_file():
        out = write_local_snapshot(root, p["path"].replace("\\", "/"), src, dest)
    else:
        fresh_copy(src, dest)
        out = dest
    ensure_snapshot_ignore(root)
    return out


def snapshot_refs(root, extra=()):
    root = Path(root)
    refs = set()
    for rel in human_files(root):
        for row in read_meta(root, rel):
            h = row.get("compiled")
            if not h:
                continue
            path = snapshot_path(root, parse_link(row.get("link")), h)
            if path is not None:
                refs.add(snap_rel(root, path))
    for x in extra:
        if isinstance(x, str) and x.startswith("human/snapshots/"):
            refs.add(x[len("human/snapshots/"):])
    return refs


def prune_snapshots(root, extra=()):
    root = Path(root)
    base = snapshots_base(root)
    if not base.is_dir():
        return []
    removed = []
    with file_lock(snap_index_path(root)):
        refs = snapshot_refs(root, extra)
        idx = read_snap_index(root)
        idx["same"] = {k: v for k, v in idx["same"].items() if k in refs and isinstance(v, str)}
        keep = refs | set(idx["same"].values())
        prefixes = set()
        for k in keep:
            parts = k.split("/")
            for i in range(1, len(parts)):
                prefixes.add("/".join(parts[:i]))
        now = time.time()
        stack = [base]
        while stack:
            d = stack.pop()
            try:
                entries = sorted(d.iterdir())
            except OSError:
                continue
            for e in entries:
                rel = snap_rel(root, e)
                if d == base and e.name in SNAP_KEEP:
                    continue
                if TRANSIENT_RE.match(e.name) or LOCK_RE.search(e.name) or rel in keep:
                    continue
                if rel in prefixes and e.is_dir() and not e.is_symlink():
                    stack.append(e)
                    continue
                try:
                    if now - e.lstat().st_mtime < SNAP_FRESH:
                        continue
                    if e.is_dir() and not e.is_symlink():
                        shutil.rmtree(e)
                    else:
                        e.unlink()
                except OSError:
                    continue
                removed.append(rel)
        idx["files"] = {k: v for k, v in idx["files"].items() if (base / k).is_file()}
        write_snap_index(root, idx)
    return removed


def git_head_text(root, rel):
    try:
        r = subprocess.run(["git", "-C", str(root), "show", f"HEAD:./{rel}"], capture_output=True,
                           creationflags=0x08000000 if sys.platform == "win32" else 0)
    except (OSError, ValueError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.decode("utf-8", errors="replace")


def baseline_text(root, rel, h):
    if h:
        snap = snapshot_file(root, parse_link(rel), h)
        if snap is not None and snap.is_file():
            try:
                return read_text(snap)
            except OSError:
                pass
    return git_head_text(root, rel)


def settle_rows(root, rel, keys):
    keys = {(str(a), norm_link(l)) for a, l in keys}
    settled = []

    def fn(rows):
        for row in rows:
            key = (str(row.get("abstraction")), row.get("link"))
            if key not in keys:
                continue
            p = parse_link(row["link"])
            if p["kind"] in LOCAL_KINDS:
                cur = current_local(root, p)
                row.update(current=cur["hash"], compiled=cur["hash"], size=cur["size"],
                           state="lit" if cur["exists"] else "muted", reason=None, tries=0)
                write_snapshot(root, p, cur["hash"])
            elif row.get("state") in ("lit", "changed") and row.get("current") is not None:
                row.update(compiled=row["current"], reason=None, tries=0, state="lit")
                if row.get("downloaded") == row["current"]:
                    write_snapshot(root, p, row["current"])
            settled.append(key)
        return rows

    update_meta(root, rel, fn)
    return settled


def read_manifest(folder):
    try:
        data = json.loads(read_text(Path(folder) / "manifest.json"))
    except (OSError, ValueError):
        raise ValueError("no manifest")
    if not isinstance(data, dict):
        raise ValueError("no manifest")
    if not isinstance(data.get("version"), str) or not isinstance(data.get("name"), str):
        raise ValueError("no manifest")
    if "open" in data:
        o = data["open"]
        if not isinstance(o, str) or not o or unsafe_name(o):
            raise ValueError("no manifest")
    if "iframe" in data:
        f = data["iframe"]
        if not isinstance(f, str) or not re.match(r"^https?://", f):
            raise ValueError("no manifest")
    return data


def unsafe_name(name):
    name = name.replace("\\", "/")
    return name.startswith("/") or bool(DRIVE_RE.match(name)) or ".." in name.split("/")


def unsafe_info(info):
    return unsafe_name(info.filename) or stat.S_ISLNK(info.external_attr >> 16)


def check_zip(zf):
    names = set()
    for info in zf.infolist():
        if unsafe_info(info):
            return "unsafe zip"
        names.add(info.filename.replace("\\", "/"))
    if "manifest.json" not in names:
        return "no manifest"
    return None


def safe_extract(zf, dest):
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if unsafe_info(info):
            raise ValueError(f"unsafe zip entry {info.filename}")
        target = dest / name
        try:
            target.resolve().relative_to(root)
        except ValueError:
            raise ValueError(f"unsafe zip entry {info.filename}")
        if name.endswith("/"):
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)
