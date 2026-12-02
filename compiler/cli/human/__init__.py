import argparse
import gzip
import hashlib
import html
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import cmd_watch, credentials, fetch, helpers, login, migrate, pieces, preprocessor, protocol, sync, updater
from .protocol import IGNORE_DIRS, is_ignored, write_files

PKG = Path(__file__).parent
READER = ("web.html", "home.html", "trees.js", "shiki.js", "protocol.js")

DESTINATIONS = {
    "claude": Path.home() / ".claude" / "skills",
    "droid": Path.home() / ".factory" / "skills",
    "shared": Path.home() / ".agents" / "skills",
}


def cmd_init(a):
    folder = Path(a.folder).resolve()
    root = helpers.find_root_or_none(folder) or folder
    root.mkdir(parents=True, exist_ok=True)
    h = root / "human"
    h.mkdir(exist_ok=True)
    migrate.migrate(root)
    map_path = h / "human.json"
    try:
        data = json.loads(protocol.read_text(map_path)) if map_path.is_file() else {}
    except ValueError as e:
        sys.exit(f"{map_path} is not JSON: {e}")
    if not isinstance(data, dict):
        sys.exit(f"{map_path} holds no JSON object")
    if not data.get("project"):
        data["project"] = secrets.token_hex(4)
    ignore = h / "abs" / ".gitignore"
    if not ignore.is_file():
        protocol.atomic_write(ignore, "*\n")
    found, data = write_files(root, data)
    if not any(f.endswith(protocol.SUFFIX) for f in data["files"]):
        name = re.sub(r'[\\/:*?"<>|]', "_", root.name) or "project"
        first = root / f"{name}{protocol.SUFFIX}"
        if not first.exists():
            first.touch()
            print(f"made the first human file {first.name}")
        found, data = write_files(root, data)
    hidden = len(found) - len(data["files"])
    tail = f", {hidden} ignored" if hidden else ""
    print(f"project {root.name}: {len(data['files'])} files{tail}, id {data['project']}")
    print(f"wrote {map_path}", flush=True)
    serve_away(root, a.port)


def serve_away(root, port):
    pid = helpers.project_id(root)
    port = running_port() or port
    if not hand_over(root, port):
        me = [sys.executable] if updater.frozen() else [sys.executable, "-c", "from human import main; main()"]
        log = cmd_watch.folder(root) / "serve.log"
        away = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
        with open(log, "ab") as out:
            subprocess.Popen([*me, "serve", str(root), "--port", str(port)], cwd=str(root),
                             stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                             env={**os.environ, "HUMAN_SERVE_LOG": "1"}, **away)
        for _ in range(50):
            if hand_over(root, port):
                break
            time.sleep(0.2)
        else:
            try:
                last = log.read_bytes().decode("utf-8", errors="replace").splitlines()[-40:]
            except OSError:
                last = []
            print("\n".join(last), file=sys.stderr, flush=True)
            sys.exit(f"the human server did not start on port {port}; the log is above")
    print_links(pid, port)


class Sweep:
    def __init__(self, root):
        self.root = root
        self.dirs = {}
        self.lock = threading.Lock()

    def files(self):
        with self.lock:
            out, folders, seen = [], [], set()
            self.visit(self.root, out, folders, seen)
            for d in set(self.dirs) - seen:
                del self.dirs[d]
            return out, folders

    def visit(self, d, out, folders, seen):
        seen.add(d)
        if d != self.root and (d / "human" / "human.json").is_file():
            return
        try:
            stamp = d.stat().st_mtime_ns
        except OSError:
            return
        held = self.dirs.get(d)
        if held is None or held[0] is None or held[0] != stamp:
            held = (stamp if time.time_ns() - stamp > 2_000_000_000 else None, *self.listing(d))
            self.dirs[d] = held
        if d != self.root:
            folders.append(d.relative_to(self.root).as_posix())
        out.extend(held[2])
        for sub in held[1]:
            self.visit(sub, out, folders, seen)

    def listing(self, d):
        subs, names = [], []
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir():
                        if not e.is_symlink():
                            subs.append(e.name)
                    else:
                        names.append(e.name)
        except OSError:
            return [], []
        subs = [d / x for x in sorted(subs) if protocol.listed_dir(d, self.root, x)]
        files = [(d / f).relative_to(self.root).as_posix() for f in sorted(names)
                 if protocol.listed_file(f)]
        return subs, files


SWEEPS = {}


def fresh_map(root):
    data = json.loads(protocol.read_text(root / "human" / "human.json"))
    patterns = data.get("ignore") or []
    sweep = SWEEPS.setdefault(root, Sweep(root))
    files, folders = sweep.files()
    files = [f for f in files if not is_ignored(f, patterns)]
    return {"files": files,
            "folders": [f for f in folders if not is_ignored(f, patterns)],
            "ignore": patterns,
            "project": data.get("project"),
            "name": root.name,
            "stamps": map_stamps(root),
            "meta": {rel: "human/" + protocol.meta_name(rel) for rel in files
                     if rel.endswith(protocol.SUFFIX)}}


def map_stamps(root):
    out = {}
    for p in (root / "human").glob("human_*.json"):
        try:
            out[p.name] = p.stat().st_mtime_ns
        except OSError:
            pass
    return out


def new_file(root, name):
    if not isinstance(name, str) or not name.strip():
        return 400, "no file name"
    rel = Path(name.strip().replace("\\", "/"))
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        return 400, f"{name} leaves the project; name a path from the root, like src/app.py"
    shown = rel.as_posix()
    if rel.parts[0] == "human":
        return 400, f"{shown} is in the human folder; the maps take no file"
    said = cmd_watch.refuse_path(root, cmd_watch.clean_rel(shown))
    if said:
        return 400, said
    for part in rel.parts[:-1]:
        if part in IGNORE_DIRS:
            return 400, f"{shown} is in {part}, a folder the file tree skips"
    for i in range(1, len(rel.parts)):
        d = root.joinpath(*rel.parts[:i])
        if (d / "human" / "human.json").is_file():
            return 400, f"{shown} is in {d.relative_to(root).as_posix()}, a project of its own"
    data = json.loads(protocol.read_text(root / "human" / "human.json"))
    if is_ignored(shown, data.get("ignore") or []):
        return 400, f"{shown} is ignored by human/human.json"
    p = root / rel
    if p.exists():
        return 400, f"{shown} exists"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    write_files(root, data)
    return 200, {"name": shown, "output": f"{shown} made, empty"}


def tip_path(root):
    return cmd_watch.folder(root) / "tip.json"


def read_tip(root):
    try:
        d = json.loads(tip_path(root).read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def cmd_tip(a):
    root = helpers.find_root(Path.cwd())
    if a.clear:
        tip_path(root).unlink(missing_ok=True)
        print("tip cleared")
        return
    if not a.file or not a.id or not a.words or not a.say:
        sys.exit("a tip takes a .human file, --id <abstraction id>, --words <words in it> "
                 "and --say <the words the reader shows>")
    path = Path(a.file)
    path = (path if path.is_absolute() else Path.cwd() / path).resolve()
    try:
        rel = path.relative_to(root.resolve()).as_posix()
    except ValueError:
        sys.exit(f"{a.file} is not in the project {root}")
    if not rel.endswith(protocol.SUFFIX):
        sys.exit(f"{rel} is not a .human file; a tip goes on a .human file")
    if protocol.local_path(root, rel) is None or not path.is_file():
        sys.exit(f"{rel} is not a .human file of the project")
    try:
        parsed = protocol.parse(protocol.read_text(path), rel)
    except (OSError, ValueError) as e:
        sys.exit(str(e))
    block = next((b for b in parsed["blocks"] if b["id"] == a.id), None)
    if block is None:
        sys.exit(f"{rel} has no abstraction {a.id}")
    if a.words not in block["body"]:
        sys.exit(f"--words must be found in abstraction {a.id} of {rel}, as it is written there")
    tip = {"file": rel, "id": a.id, "words": a.words, "say": a.say, "compile": True}
    out = tip_path(root)
    protocol.atomic_write(out, json.dumps(tip, indent=1, ensure_ascii=False) + "\n")
    print(f"tip kept in {out}; the reader shows it on its next open")


PROJECTS_LOCK = threading.Lock()
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))
STATIC_TEXT_LIMIT = 5 * 1024 * 1024
MEDIA_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico", ".avif", ".pdf", ".mp4", ".mov",
                  ".webm", ".m4v", ".ogv", ".mp3", ".wav", ".ogg", ".oga", ".m4a", ".flac", ".aac", ".opus"}
SERVED = {}
BUSY = [0]
BUSY_LOCK = threading.Lock()


def projects_path():
    return updater.HOME / "projects.json"


def read_projects():
    try:
        d = json.loads(projects_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    return {k: Path(v) for k, v in d.items() if isinstance(k, str) and isinstance(v, str)}


def add_project(root):
    pid = helpers.project_id(root)
    with PROJECTS_LOCK:
        d = read_projects()
        d[pid] = root
        updater.HOME.mkdir(parents=True, exist_ok=True)
        p = projects_path()
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({k: str(v) for k, v in sorted(d.items())}, indent=2) + "\n")
        tmp.replace(p)
        SERVED.update(d)
    return pid


def bg_read(root):
    try:
        preprocessor.read_project(root)
    except Exception as e:
        when = datetime.now().astimezone().isoformat(timespec="seconds")
        print(f"{when} preprocessor stopped on {root}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def start_read(root):
    threading.Thread(target=bg_read, args=(root,), daemon=True).start()


RUNNING = set()
RUNNING_LOCK = threading.Lock()


def bg_read_file(root, rel):
    key = (str(root), rel)
    try:
        preprocessor.read_file(root, rel)
    except Exception as e:
        when = datetime.now().astimezone().isoformat(timespec="seconds")
        print(f"{when} preprocessor stopped on {rel}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    finally:
        with RUNNING_LOCK:
            RUNNING.discard(key)


def start_read_file(root, rel):
    key = (str(root), rel)
    with RUNNING_LOCK:
        if key in RUNNING:
            return False
        RUNNING.add(key)
    try:
        threading.Thread(target=bg_read_file, args=(root, rel), daemon=True).start()
    except RuntimeError:
        with RUNNING_LOCK:
            RUNNING.discard(key)
        return False
    return True


def human_rel(root, name):
    if not isinstance(name, str):
        return None
    rel = cmd_watch.clean_rel(name)
    if not rel.endswith(protocol.SUFFIX) or cmd_watch.refuse_path(root, rel):
        return None
    return rel


def project_root(pid):
    root = SERVED.get(pid)
    if root is None:
        with PROJECTS_LOCK:
            SERVED.update(read_projects())
        root = SERVED.get(pid)
    if root is None or not (root / "human" / "human.json").is_file():
        return None
    return root


def project_rows():
    home = str(Path.home())
    rows = []
    for pid, root in read_projects().items():
        if not (root / "human" / "human.json").is_file():
            continue
        try:
            m = fresh_map(root)
        except (OSError, ValueError):
            continue
        if m.get("project") not in (None, pid):
            continue
        files = m["files"]
        q = cmd_watch.pending(root)
        where = str(root)
        rows.append({"id": pid, "name": root.name,
                     "root": "~" + where[len(home):] if where.startswith(home + os.sep) else where,
                     "human": sum(1 for f in files if f.endswith(protocol.SUFFIX)),
                     "not_compiled": len(q["not_compiled"]), "waiting": len(q["pending"]), "done": q["done"]})
    rows.sort(key=lambda r: (r["name"].lower(), r["id"]))
    return rows


def queues(ids):
    out = {}
    for pid in ids:
        root = project_root(pid)
        if root is not None:
            out[pid] = cmd_watch.pending(root)
    return out


def deploy_reader():
    updater.HOME.mkdir(parents=True, exist_ok=True)
    for name in READER:
        src, dst = PKG / "reader" / name, updater.HOME / name
        body = src.read_bytes()
        if not dst.is_file() or dst.read_bytes() != body:
            tmp = dst.with_name(f"{name}.{os.getpid()}.tmp")
            tmp.write_bytes(body)
            tmp.replace(dst)


def server_path():
    return updater.HOME / "server.json"


def write_server(port):
    protocol.atomic_write(server_path(), json.dumps(
        {"port": port, "pid": os.getpid(), "version": updater.version()}) + "\n")


def clear_server():
    p = server_path()
    try:
        d = json.loads(protocol.read_text(p))
    except (OSError, ValueError):
        return
    if isinstance(d, dict) and d.get("pid") == os.getpid():
        p.unlink(missing_ok=True)


def running_port():
    try:
        d = json.loads(protocol.read_text(server_path()))
        port, pid = int(d["port"]), int(d["pid"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if port <= 0:
        return None
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except PermissionError:
            pass
        except (ProcessLookupError, OSError, OverflowError):
            return None
    try:
        with LOCAL.open(f"http://127.0.0.1:{port}/human/hello", timeout=1) as r:
            said = json.loads(r.read())
    except (OSError, ValueError):
        return None
    return port if isinstance(said, dict) and "human" in said else None


def idle():
    with BUSY_LOCK:
        if BUSY[0]:
            return False
    for root in list(SERVED.values()):
        if (root / "human" / "human.json").is_file() and cmd_watch.pending(root)["pending"]:
            return False
    return True


LOGINS = {}
LOGINS_ENDED = {}
LOGINS_LOCK = threading.Lock()
LOGIN_KEEP = 600
LOGIN_FIRST = 15
LOGIN_FINAL = ("done", "expired", "failed")


def cli_me():
    return [sys.executable] if updater.frozen() else [sys.executable, "-c", "from human import main; main()"]


def prune_logins():
    now = time.time()
    with LOGINS_LOCK:
        for lid, ended in list(LOGINS_ENDED.items()):
            if now - ended > LOGIN_KEEP:
                LOGINS_ENDED.pop(lid, None)
                LOGINS.pop(lid, None)


def fold_login(entry, ev):
    state = ev.get("state")
    if state == "waiting":
        try:
            left = float(ev.get("expires_in") or 0)
        except (TypeError, ValueError):
            left = 0.0
        entry.update(state="waiting", code=ev.get("code"), url=ev.get("url"),
                     url_complete=ev.get("url_complete"), expires_at=int(time.time() + left), reason=None)
    elif state in LOGIN_FINAL:
        entry.update(state=state, reason=ev.get("reason") or ev.get("note"))


def watch_login(lid, proc, first):
    last = ""
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                last = line
                continue
            if isinstance(ev, dict):
                with LOGINS_LOCK:
                    fold_login(LOGINS[lid], ev)
                first.set()
    except (OSError, ValueError):
        pass
    code = proc.wait()
    with LOGINS_LOCK:
        entry = LOGINS[lid]
        if entry["state"] not in LOGIN_FINAL:
            if code != 0:
                entry.update(state="failed", reason=last or "the login stopped")
            else:
                entry.update(state="done")
        LOGINS_ENDED[lid] = time.time()
    first.set()


def start_login(root, link, iframe):
    prune_logins()
    lid = secrets.token_hex(6)
    args = cli_me() + ["login", link, "--json"] + (["--iframe"] if iframe else [])
    proc = subprocess.Popen(args, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                            creationflags=0x08000000 if os.name == "nt" else 0)
    first = threading.Event()
    with LOGINS_LOCK:
        LOGINS[lid] = {"state": "starting", "code": None, "url": None, "url_complete": None,
                       "expires_at": None, "reason": None}
    threading.Thread(target=watch_login, args=(lid, proc, first), daemon=True).start()
    first.wait(LOGIN_FIRST)
    with LOGINS_LOCK:
        return {"id": lid, **LOGINS[lid]}


def get_login(lid):
    prune_logins()
    with LOGINS_LOCK:
        entry = LOGINS.get(lid)
        return dict(entry) if entry is not None else None


def need_link(body):
    link = body.get("link")
    if not isinstance(link, str) or not link.strip():
        raise ValueError("name the link with {\"link\": ...}")
    return link.strip()


def fetch_link(root, link):
    code, out = cmd_watch.run_cli(root, ["fetch", link, "--json"])
    lines = [x for x in out.splitlines() if x.strip()]
    res = None
    for line in reversed(lines):
        try:
            res = json.loads(line)
        except ValueError:
            continue
        if isinstance(res, dict):
            break
    if not isinstance(res, dict):
        res = {"link": link, "state": "failed", "reason": (lines[-1] if lines else "no answer")}
    return 200, {**res, "ok": code == 0}


def iframe_url(link):
    url = login.target_of(link)
    if not re.match(r"^https?://", url, re.I):
        return 400, {"error": "an iframe link is an http or https url"}
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "human"}
    try:
        t = credentials.token_for(url)
    except Exception:
        t = None
    if t:
        headers["Authorization"] = f"Bearer {t}"
    req = urllib.request.Request(url, data=b"{}", method="POST", headers=headers)
    try:
        with preprocessor.OPENER.open(req, timeout=10) as r:
            status, body = r.status, r.read()
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return 401, {"error": "login needed", "site": credentials.site_of(url)}
        return 502, {"error": f"the iframe link answered {e.code}"}
    except Exception:
        return 502, {"error": "the iframe link gave no answer"}
    try:
        got = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        got = None
    signed = got.get("url") if isinstance(got, dict) else None
    if 200 <= status < 300 and isinstance(signed, str) and re.match(r"^https?://", signed, re.I):
        return 200, {"url": signed}
    return 502, {"error": "the iframe link gave no signed url"}


TREE_LIMIT = 5000


def project_rel(root, name):
    if not isinstance(name, str):
        return None
    rel = name.strip().replace("\\", "/")
    if rel.startswith("/") or protocol.DRIVE_RE.match(rel):
        return None
    rel = rel.rstrip("/")
    if not rel or ".." in rel.split("/"):
        return None
    root = Path(root)
    try:
        rr = root.resolve()
        rp = (root / rel).resolve()
        parts = rp.relative_to(rr).parts
    except (OSError, ValueError, RuntimeError):
        return None
    if not parts:
        return None
    if parts[0] == "human" and not (len(parts) > 2 and parts[1] == "abs"):
        return None
    return "/".join(parts)


def piece_lines(root, name, piece):
    rel = project_rel(root, name)
    f = protocol.local_path(root, rel) if rel else None
    if f is None or not f.is_file():
        return 404, {"error": f"no file {name} in the project"}
    if not isinstance(piece, str) or not piece.strip():
        return 400, {"error": "name a piece with &piece="}
    piece = piece.strip()
    try:
        lines = pieces.lines_of(protocol.read_text(f))
    except (OSError, UnicodeDecodeError):
        return 404, {"error": f"no piece {piece} in {rel}"}
    span = pieces.piece_spans(rel, lines).get(piece)
    if not span:
        return 404, {"error": f"no piece {piece} in {rel}"}
    return 200, {"lines": [span[0], span[1]]}


def tree_of(root, name):
    rel = project_rel(root, name)
    if rel is None:
        return 400, {"error": "the tree root is not a folder or file of the project"}
    base = Path(root) / rel
    if base.is_symlink() or not base.exists():
        return 404, {"error": f"no {rel} in the project"}
    if base.is_file():
        return 200, {"root": rel, "kind": "file", "files": [rel], "folders": [], "manifest": None}
    files, folders = [], []
    for here, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d != ".git" and not (Path(here) / d).is_symlink())
        at = Path(here).relative_to(base).as_posix()
        for d in dirs:
            folders.append(d if at == "." else f"{at}/{d}")
        for n in sorted(names):
            if (Path(here) / n).is_symlink():
                continue
            files.append(n if at == "." else f"{at}/{n}")
        if len(files) > TREE_LIMIT:
            break
    try:
        manifest = protocol.read_manifest(base)
    except ValueError:
        manifest = None
    return 200, {"root": rel, "kind": "folder", "files": files[:TREE_LIMIT], "folders": folders, "manifest": manifest}


class FreshHandler(SimpleHTTPRequestHandler):
    verbose = False
    protocol_version = "HTTP/1.1"
    timeout = 30
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map,
                      ".human": "text/plain; charset=utf-8", ".jsonl": "application/json"}

    def send_body(self, status, body, ctype, etag=None, modified=None):
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        zipped = len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if zipped:
            body = gzip.compress(body, 6)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Vary", "Accept-Encoding")
        if zipped:
            self.send_header("Content-Encoding", "gzip")
        if etag:
            self.send_header("ETag", etag)
        if modified:
            self.send_header("Last-Modified", modified)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, payload, versioned=False):
        body = json.dumps(payload).encode()
        etag = f'"{hashlib.sha1(body).hexdigest()[:16]}"' if versioned else None
        self.send_body(status, body, "application/json", etag)

    def send_unknown(self, path):
        m = re.fullmatch(r"/([^/]+)(?:/|/human/web\.html)?", path)
        if not m:
            self.send_json(404, {"error": f"no project at {path}"})
            return
        pid = html.escape(m.group(1))
        page = ('<!doctype html><html><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                f'<title>no project {pid}</title></head>'
                '<body style="margin:0;padding:24px;background:#000;color:#fff;'
                'font:16px/1.5 -apple-system,BlinkMacSystemFont,\'Courier New\',monospace">'
                f'<p>no project {pid} in ~/.human/projects.json; run human serve in the project</p>'
                '</body></html>')
        self.send_body(404, page.encode("utf-8"), "text/html; charset=utf-8")

    def send_static(self, p):
        if not p.is_file():
            return super().do_GET()
        ctype = self.guess_type(str(p))
        try:
            st = p.stat()
            if p.suffix.lower() in MEDIA_SUFFIXES:
                return super().do_GET()
            if not (ctype.startswith("text/") or ctype.endswith(("javascript", "json"))):
                if st.st_size >= STATIC_TEXT_LIMIT:
                    return super().do_GET()
                body = p.read_bytes()
                body.decode("utf-8")
                ctype = "text/plain; charset=utf-8"
            else:
                body = p.read_bytes()
        except (OSError, UnicodeDecodeError):
            return super().do_GET()
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        since = self.headers.get("If-Modified-Since")
        if since and not self.headers.get("If-None-Match"):
            try:
                t = parsedate_to_datetime(since)
                if t.tzinfo is None:
                    t = t.replace(tzinfo=timezone.utc)
                if int(st.st_mtime) <= t.timestamp():
                    self.send_response(304)
                    self.end_headers()
                    return
            except (TypeError, ValueError, IndexError, OverflowError):
                pass
        self.send_body(200, body, ctype, etag=etag, modified=self.date_time_string(st.st_mtime))

    def project(self):
        path = self.path.split("?")[0]
        m = re.fullmatch(r"/([^/]+)(/.*)?", path)
        root = project_root(m.group(1)) if m else None
        if root is None:
            return None, None, path
        self.directory = str(root)
        return m.group(1), root, m.group(2) or "/"

    def do_GET(self):
        self.raw_path = self.path
        bare = self.path.split("?")[0]
        if bare == "/human/hello":
            self.send_json(200, {"human": updater.version()})
            return
        if bare == "/":
            self.send_static(updater.HOME / "home.html")
            return
        if bare == "/human/projects":
            self.send_json(200, {"projects": project_rows()})
            return
        if bare == "/human/queue":
            ids = (parse_qs(urlsplit(self.path).query).get("ids") or [""])[0]
            self.send_json(200, queues([i for i in ids.split(",") if i][:64]))
            return
        pid, root, path = self.project()
        if root is None:
            self.send_unknown(path)
            return
        if path == "/":
            self.send_response(302)
            self.send_header("Location", f"/{pid}/human/web.html")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in {f"/human/{n}" for n in READER}:
            self.send_static(updater.HOME / path.rsplit("/", 1)[1])
            return
        self.path = path
        if path == "/human/human.json":
            try:
                self.send_json(200, fresh_map(root), versioned=True)
            except (OSError, ValueError):
                self.send_static(Path(self.translate_path(path)))
            return
        if path == "/human/server/update":
            self.send_json(200, updater.status())
            return
        if path == "/human/server/queue":
            self.send_json(200, cmd_watch.pending(root))
            return
        if path == "/human/server/tip":
            self.send_json(200, read_tip(root))
            return
        if path in ("/human/links", "/human/link"):
            self.links(root, path)
            return
        if path == "/human/piece":
            q = parse_qs(urlsplit(self.raw_path).query, keep_blank_values=True)
            status, out = piece_lines(root, (q.get("file") or [None])[0], (q.get("piece") or [None])[0])
            self.send_json(status, out)
            return
        if path == "/human/tree":
            q = parse_qs(urlsplit(self.raw_path).query, keep_blank_values=True)
            status, out = tree_of(root, (q.get("root") or [None])[0])
            self.send_json(status, out)
            return
        if path == "/human/login":
            lid = (parse_qs(urlsplit(self.raw_path).query).get("id") or [""])[0]
            entry = get_login(lid)
            if entry is None:
                self.send_json(404, {"error": f"no login {lid}"})
            else:
                self.send_json(200, {"id": lid, **entry})
            return
        self.send_static(Path(self.translate_path(path)))

    def links(self, root, path):
        q = parse_qs(urlsplit(self.raw_path).query, keep_blank_values=True)
        rel = human_rel(root, (q.get("file") or [None])[0])
        if rel is None:
            self.send_json(400, {"error": "name a .human file of the project with ?file="})
            return
        if path == "/human/links":
            self.send_json(202, {"started": start_read_file(root, rel)})
            return
        aid = (q.get("id") or [""])[0]
        link = (q.get("link") or [""])[0]
        if not aid or not link:
            self.send_json(400, {"error": "a link read takes ?file=, &id= and &link="})
            return
        try:
            row = preprocessor.read_link(root, rel, aid, link)
        except (OSError, ValueError) as e:
            self.send_json(400, {"error": str(e)})
            return
        if row is None:
            self.send_json(404, {"error": f"{rel}#{aid} has no link {link}"})
            return
        self.send_json(200, row)

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_POST(self):
        if self.path.split("?")[0] == "/human/projects":
            self.take_project()
            return
        pid, root, path = self.project()
        if root is None:
            self.send_json(404, {"error": f"no project at {path}"})
            return
        if path == "/human/server/update":
            updater.restart_when(idle, self.server.server_close)
            self.send_json(200, updater.status())
            return
        with BUSY_LOCK:
            BUSY[0] += 1
        try:
            self.write(root, path)
        finally:
            with BUSY_LOCK:
                BUSY[0] -= 1

    def take_project(self):
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            self.send_json(403, {"error": "a project is given from this machine only"})
            return
        try:
            root = Path(self.read_body().get("root") or "")
            root = root.resolve()
            pid = add_project(root)
        except (ValueError, OSError) as e:
            self.send_json(400, {"error": str(e)})
            return
        start_read(root)
        self.send_json(200, {"id": pid})

    def write(self, root, path):
        body = {}
        try:
            got = self.read_body()
            if not isinstance(got, dict):
                raise ValueError("the request body is not a JSON object")
            body = got
            if path == "/human/save":
                status, out = cmd_watch.save_writing(root, body.get("name"), body.get("text"), body.get("base"))
            elif path == "/human/compile":
                status, out = cmd_watch.compile_saved(root, body.get("name"))
            elif path == "/human/file":
                status, out = new_file(root, body.get("name"))
            elif path == "/human/server/tip":
                tip_path(root).unlink(missing_ok=True)
                status, out = 200, {}
            elif path == "/human/fetch":
                status, out = fetch_link(root, need_link(body))
            elif path == "/human/login":
                status, out = 200, start_login(root, need_link(body), bool(body.get("iframe")))
            elif path == "/human/iframe":
                status, out = iframe_url(need_link(body))
            else:
                status, out = 404, "not found"
        except (ValueError, OSError) as e:
            status, out = 400, str(e)
        if path == "/human/save" and status != 200:
            when = datetime.now().astimezone().isoformat(timespec="seconds")
            print(f"{when} save refused: {body.get('name')}: {out}", file=sys.stderr, flush=True)
        self.send_json(status, out if status == 200 or isinstance(out, dict) else {"error": out})

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        if self.path.split("?")[0].lower().endswith((".svg", ".svgz")):
            self.send_header("Content-Security-Policy", "sandbox")
            self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def log_message(self, format, *args):
        if self.verbose:
            super().log_message(format, *args)


def tailnet_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("100.100.100.100", 1))
            ip = s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None
    if ipaddress.ip_address(ip) in ipaddress.ip_network("100.64.0.0/10"):
        return ip
    return None


def hand_over(root, port):
    ask = urllib.request.Request(f"http://127.0.0.1:{port}/human/projects", method="POST",
                                 data=json.dumps({"root": str(root)}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with LOCAL.open(ask, timeout=5) as r:
            return json.loads(r.read()).get("id")
    except urllib.error.HTTPError as e:
        try:
            said = json.loads(e.read()).get("error")
        except ValueError:
            said = None
        if e.code == 400 and said:
            sys.exit(said)
        return None
    except (OSError, ValueError):
        return None


def print_links(pid, port):
    print(f"Click http://localhost:{port}/{pid}/human/web.html to read your human code!", flush=True)
    tip = tailnet_ip()
    if tip and os.name != "nt":
        print(f"This is the tailnet http://{tip}:{port}/{pid}/human/web.html in case you need it : )", flush=True)


class Both:
    def __init__(self, *outs):
        self.outs = [o for o in outs if o is not None]

    def write(self, text):
        for o in self.outs:
            o.write(text)
            o.flush()
        return len(text)

    def flush(self):
        for o in self.outs:
            o.flush()


def cmd_serve(a):
    root = helpers.find_root(Path(a.folder).resolve())
    if migrate.migrate(root):
        write_files(root)
    try:
        pid = helpers.project_id(root)
    except ValueError as e:
        sys.exit(str(e))
    port = running_port() or a.port
    if hand_over(root, port):
        print_links(pid, port)
        return
    if not os.environ.get("HUMAN_SERVE_LOG"):
        log = open(cmd_watch.folder(root) / "serve.log", "a", encoding="utf-8")
        sys.stdout = Both(sys.stdout, log)
        sys.stderr = Both(sys.stderr, log)
    add_project(root)
    deploy_reader()
    FreshHandler.verbose = a.log
    handler = partial(FreshHandler, directory=str(root))
    try:
        srv = ThreadingHTTPServer(("127.0.0.1" if os.name == "nt" else "0.0.0.0", a.port), handler)
    except OSError as e:
        sys.exit(f"port {a.port} is held by another program, or by a human server older than this one: {e.strerror}")
    write_server(srv.server_port)
    start_read(root)
    print_links(pid, srv.server_port)
    updater.start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        clear_server()


def cmd_skills(a):
    dests = list(DESTINATIONS) if a.dest == "all" else [a.dest]
    skills = sorted(p.name for p in (PKG / "skills").iterdir() if p.is_dir())
    for dest in dests:
        base = DESTINATIONS[dest]
        base.mkdir(parents=True, exist_ok=True)
        for name in skills:
            dst = base / name
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(PKG / "skills" / name, dst)
            print(f"installed {name} -> {dst}")


def cmd_update(a):
    if not updater.frozen() or not updater.place():
        sys.exit("human update works only on the built human program")
    try:
        updater.settle()
        updater.check()
    except (OSError, ValueError) as e:
        sys.exit(f"human update failed: {e}")
    updater.prune()
    v = updater.STATE["ready"]
    if not v:
        print(f"human {updater.version()} is the newest")
        return
    print(f"human {v} installed")


def cmd_uninstall(a):
    if not updater.frozen():
        sys.exit("human uninstall works only on the built human program")
    for base in DESTINATIONS.values():
        for name in sorted(p.name for p in (PKG / "skills").iterdir() if p.is_dir()):
            if (base / name).exists():
                shutil.rmtree(base / name, ignore_errors=True)
                print(f"deleted {base / name}")
    updater.remove()
    print(f"deleted {updater.HOME}; human is uninstalled")


def main():
    ap = argparse.ArgumentParser(prog="human")
    ap.add_argument("--version", action="version", version=f"human {updater.version()}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("folder", nargs="?", default=".")
    i.add_argument("--port", type=int, default=8010)
    v = sub.add_parser("serve")
    v.add_argument("folder", nargs="?", default=".")
    v.add_argument("--port", type=int, default=8010)
    v.add_argument("--log", action="store_true")
    k = sub.add_parser("skills")
    k.add_argument("--dest", choices=list(DESTINATIONS) + ["all"], default="claude")
    sub.add_parser("update")
    sub.add_parser("uninstall")
    y = sub.add_parser("sync")
    y.add_argument("files", nargs="+")
    y.add_argument("--source", action="append", default=[])
    y.add_argument("--tries", type=int, default=4)
    w = sub.add_parser("watch")
    w.add_argument("--once", action="store_true")
    c = sub.add_parser("ack")
    c.add_argument("seq", type=int)
    f = sub.add_parser("fetch")
    f.add_argument("link")
    f.add_argument("--json", action="store_true")
    g = sub.add_parser("login")
    g.add_argument("link")
    g.add_argument("--iframe", action="store_true")
    g.add_argument("--json", action="store_true")
    n = sub.add_parser("tip")
    n.add_argument("file", nargs="?")
    n.add_argument("--id")
    n.add_argument("--words")
    n.add_argument("--say")
    n.add_argument("--clear", action="store_true")
    if updater.from_pypi():
        print(updater.MOVED, file=sys.stderr)
    a = ap.parse_args()
    {"init": cmd_init, "serve": cmd_serve, "skills": cmd_skills,
     "update": cmd_update, "uninstall": cmd_uninstall, "sync": sync.cmd_sync,
     "watch": cmd_watch.cmd_watch, "ack": cmd_watch.cmd_ack, "tip": cmd_tip,
     "fetch": fetch.cmd_fetch, "login": login.cmd_login}[a.cmd](a)


if __name__ == "__main__":
    main()
