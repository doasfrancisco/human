import http.client
import json
import os
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import cmd_watch, credentials, protocol

STAMPS = {}
STAMPS_LOCK = threading.RLock()
CYCLES = {}
CYCLES_LOCK = threading.Lock()
WORKERS = 8
COPY_HOLD = 600
GONE = {"exists": False, "hash": None, "size": None}
MUTED_GIT = ("not found", "does not exist", "does not appear to be a git repository")
REFUSED_GIT = ("authentication failed", "could not read username", "permission denied")


def stamps_path(root):
    return Path(root) / "human" / "server" / "stamps.json"


def load_stamps(root):
    key = str(Path(root))
    with STAMPS_LOCK:
        if key not in STAMPS:
            try:
                data = json.loads(protocol.read_text(stamps_path(root)))
            except (OSError, ValueError):
                data = {}
            STAMPS[key] = {"data": data if isinstance(data, dict) else {}, "dirty": set()}
        return STAMPS[key]


def flush_stamps(root):
    path = stamps_path(root)
    with STAMPS_LOCK:
        mirror = load_stamps(root)
        if not mirror["dirty"]:
            return
        try:
            with protocol.file_lock(path):
                try:
                    disk = json.loads(protocol.read_text(path))
                except (OSError, ValueError):
                    disk = {}
                if not isinstance(disk, dict):
                    disk = {}
                for rel in mirror["dirty"]:
                    if rel in mirror["data"]:
                        disk[rel] = mirror["data"][rel]
                protocol.atomic_write(path, json.dumps(disk, sort_keys=True) + "\n")
        except (OSError, TimeoutError):
            return
        for rel, entry in disk.items():
            if rel not in mirror["dirty"]:
                mirror["data"][rel] = entry
        mirror["dirty"].clear()


def part_key(p):
    kind = p["kind"]
    if kind == "file":
        return ""
    if kind == "piece":
        return "#" + (p.get("piece") or "")
    if kind == "abstraction":
        return "#" + (p.get("id") or "")
    return "~norm"


def same_stamp(entry, st):
    return isinstance(entry, dict) and entry.get("mtime_ns") == st.st_mtime_ns \
        and entry.get("size") == st.st_size and isinstance(entry.get("parts"), dict)


def local_current(root, p, save=True):
    f = protocol.local_path(root, p.get("path"))
    if f is None:
        return dict(GONE)
    try:
        st = f.stat()
    except OSError:
        return dict(GONE)
    if stat.S_ISDIR(st.st_mode):
        return protocol.current_local(root, p)
    rel = p["path"].replace("\\", "/")
    key = part_key(p)
    with STAMPS_LOCK:
        entry = load_stamps(root)["data"].get(rel)
        if same_stamp(entry, st):
            got = entry["parts"].get(key)
            if isinstance(got, list) and len(got) == 2:
                return {"exists": got[0] is not None, "hash": got[0], "size": got[1]}
    cur = protocol.current_local(root, p)
    with STAMPS_LOCK:
        mirror = load_stamps(root)
        entry = mirror["data"].get(rel)
        if not same_stamp(entry, st):
            entry = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "hash": None, "parts": {}}
        entry["parts"][key] = [cur["hash"], cur["size"]]
        if key == "":
            entry["hash"] = cur["hash"]
        mirror["data"][rel] = entry
        mirror["dirty"].add(rel)
    if save:
        flush_stamps(root)
    return cur


class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        new.method = req.get_method()
        if protocol.site_of(newurl) != protocol.site_of(req.full_url):
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
            for k, v in credentials.bearer(newurl).items():
                new.add_header(k, v)
        return new


OPENER = urllib.request.build_opener(Redirect)


def head(url):
    headers = {"User-Agent": "human", **credentials.bearer(url)}
    req = urllib.request.Request(url, method="HEAD", headers=headers)
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError, TimeoutError):
        return None, None
    except Exception:
        return None, None


def ls_remote(url, branch):
    if protocol.unsafe_git(url, branch):
        return "failed", "refused", None
    ref = f"refs/heads/{branch}" if branch else "HEAD"
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        r = subprocess.run(["git", "ls-remote", "--", url, ref], capture_output=True, env=env, timeout=20,
                           stdin=subprocess.DEVNULL,
                           creationflags=0x08000000 if sys.platform == "win32" else 0)
    except subprocess.TimeoutExpired:
        return "failed", "no answer", None
    except (OSError, ValueError):
        return "failed", "no answer", None
    out = r.stdout.decode("utf-8", errors="replace")
    err = r.stderr.decode("utf-8", errors="replace").lower()
    if r.returncode == 0:
        for line in out.splitlines():
            sha = line.split("\t", 1)[0].strip()
            if sha:
                return None, None, sha
        return "muted", None, None
    if any(x in err for x in MUTED_GIT):
        return "muted", None, None
    if any(x in err for x in REFUSED_GIT):
        return "failed", "refused", None
    return "failed", "no answer", None


def failed(reason):
    return {"state": "failed", "reason": reason}


def read_url(url):
    code, headers = head(url)
    if code is None:
        code, headers = head(url)
    if code is None:
        return failed("no answer")
    if code == 401:
        return {"state": "locked"}
    if code == 403:
        return failed("refused")
    if code in (404, 410):
        return {"state": "muted", "current": None, "size": None}
    if code >= 500:
        return failed("no answer")
    if not 200 <= code < 300:
        return failed("refused")
    value = (headers.get("Human-Hash") if headers is not None else None) or ""
    value = value.strip().strip('"').strip()
    if not value:
        return failed("no human hash")
    size = None
    try:
        if headers.get("Content-Length") is not None:
            size = int(headers.get("Content-Length"))
    except (TypeError, ValueError):
        size = None
    return {"current": value, "size": size}


def read_git(url, branch):
    if protocol.unsafe_git(url, branch):
        return failed("refused")
    state, reason, sha = ls_remote(url, branch)
    if state == "failed" and reason == "no answer":
        state, reason, sha = ls_remote(url, branch)
    if state == "failed":
        return failed(reason)
    if state == "muted":
        return {"state": "muted", "current": None, "size": None}
    return {"current": sha, "size": None}


def remote_result(p):
    try:
        if p["kind"] == "url":
            return read_url(p["url"])
        if p["kind"] == "git":
            return read_git(p["url"], p["branch"])
    except Exception:
        return failed("no answer")
    return None


def evaluate(root, rel, row, remote, cycles, cache=None, save=True):
    p = protocol.parse_link(row.get("link"))
    if (rel, str(row.get("abstraction")), p["link"]) in cycles:
        return failed("cycle")
    if p["kind"] in protocol.LOCAL_KINDS:
        cur = local_current(root, p, save)
        if not cur["exists"]:
            return {"state": "muted", "current": None, "size": None}
        return {"current": cur["hash"], "size": cur["size"]}
    if not remote or p["kind"] not in protocol.REMOTE_KINDS:
        return None
    if cache is not None and p["link"] in cache:
        return cache[p["link"]]
    res = remote_result(p)
    if cache is not None:
        cache[p["link"]] = res
    return res


def copying(row):
    since = row.get("since")
    return row.get("state") == "copying" and isinstance(since, (int, float)) \
        and time.time() - since < COPY_HOLD


def apply(row, res):
    if res is None:
        return None, None
    prev = row.get("current")
    is_failed = res.get("state") == "failed"
    row["tries"] = (row.get("tries") or 0) + 1 if is_failed else 0
    if "current" in res:
        row["current"] = res["current"]
        row["size"] = res["size"]
    if copying(row):
        return None, None
    if is_failed:
        row["state"] = "failed"
        row["reason"] = res["reason"]
        return None, None
    row["reason"] = None
    if res.get("state") in ("muted", "locked"):
        row["state"] = res["state"]
        return None, None
    cur = row.get("current")
    if row.get("compiled") is None:
        row["compiled"] = cur
        row["state"] = "lit"
        return None, cur
    if cur != row["compiled"]:
        row["state"] = "changed"
        if cur != prev:
            return {"link": row["link"], "compiled": row["compiled"], "current": cur}, None
        return None, None
    row["state"] = "lit"
    return None, None


def snapshot(root, row, h):
    p = protocol.parse_link(row["link"])
    if p["kind"] not in protocol.LOCAL_KINDS and row.get("downloaded") != h:
        return
    try:
        protocol.write_snapshot(root, p, h)
    except OSError:
        pass


def settle(root, rel, results, marks=True):
    found = []
    todo = []

    def fn(rows):
        for row in rows:
            key = (str(row.get("abstraction")), row.get("link"))
            if key not in results:
                continue
            rec, snap = apply(row, results[key])
            todo.append((row, rec, snap))
            found.append(row)
        return rows

    rows = protocol.update_meta(root, rel, fn)
    for row, rec, snap in todo:
        if snap is not None:
            snapshot(root, row, snap)
        if rec is not None and marks:
            cmd_watch.mark_link(root, rel, str(row.get("abstraction")), rec)
    return rows, found


def read_link(root, rel, aid, link, remote=True, marks=True, cycles=None):
    root = Path(root)
    aid = str(aid)
    link = protocol.norm_link(link)
    row = next((r for r in protocol.read_meta(root, rel)
                if str(r.get("abstraction")) == aid and r.get("link") == link), None)
    if row is None:
        return None
    if cycles is None:
        cycles = find_cycles(root)
    res = evaluate(root, rel, row, remote, cycles)
    if res is None:
        return row
    rows, found = settle(root, rel, {(aid, link): res}, marks)
    return found[0] if found else next((r for r in rows if str(r.get("abstraction")) == aid
                                        and r.get("link") == link), None)


def read_file(root, rel, remote=True, cache=None):
    root = Path(root)
    rows = protocol.sync_meta(root, rel)
    cycles = find_cycles(root)
    cache = {} if cache is None else cache
    if remote:
        todo = {}
        for row in rows:
            p = protocol.parse_link(row.get("link"))
            if p["kind"] in protocol.REMOTE_KINDS and p["link"] not in cache \
                    and (rel, str(row.get("abstraction")), p["link"]) not in cycles:
                todo[p["link"]] = p
        if todo:
            with ThreadPoolExecutor(WORKERS) as ex:
                for link, res in zip(list(todo), ex.map(remote_result, list(todo.values()))):
                    cache[link] = res
    results = {}
    for row in rows:
        key = (str(row.get("abstraction")), row.get("link"))
        results[key] = evaluate(root, rel, row, remote, cycles, cache, save=False)
    flush_stamps(root)
    out, _ = settle(root, rel, results)
    return out


def read_project(root, remote=True):
    root = Path(root)
    cache = {}
    out = {}
    for rel in protocol.human_files(root):
        out[rel] = read_file(root, rel, remote, cache)
    return out


def read_targets(root, path):
    root = Path(root)
    path = (path or "").strip().replace("\\", "/")
    out = []
    synced = set()
    cycles = None
    for h in protocol.holders(root):
        p = h["p"]
        if p["kind"] not in protocol.LOCAL_KINDS or (p["path"] or "").replace("\\", "/") != path:
            continue
        if h["file"] not in synced:
            protocol.sync_meta(root, h["file"])
            synced.add(h["file"])
        if cycles is None:
            cycles = find_cycles(root)
        row = read_link(root, h["file"], h["id"], h["link"], remote=False, cycles=cycles)
        if row is not None:
            out.append(row)
    return out


def strong_parts(nodes, adj):
    index, low, comp = {}, {}, {}
    on, stack = set(), []
    n = c = 0
    for start in nodes:
        if start in index:
            continue
        index[start] = low[start] = n
        n += 1
        stack.append(start)
        on.add(start)
        work = [(start, 0)]
        while work:
            v, i = work[-1]
            succ = adj.get(v, ())
            if i < len(succ):
                work[-1] = (v, i + 1)
                w = succ[i]
                if w not in index:
                    index[w] = low[w] = n
                    n += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, 0))
                elif w in on:
                    low[v] = min(low[v], index[w])
                continue
            work.pop()
            if work:
                u = work[-1][0]
                low[u] = min(low[u], low[v])
            if low[v] == index[v]:
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp[w] = c
                    if w == v:
                        break
                c += 1
    return comp


def cycle_stamp(root, rels):
    out = []
    for rel in rels:
        try:
            out.append((rel, (root / rel).stat().st_mtime_ns))
        except OSError:
            out.append((rel, None))
    return tuple(out)


def find_cycles(root):
    root = Path(root)
    rels = protocol.human_files(root)
    stamp = cycle_stamp(root, rels)
    key = str(root)
    with CYCLES_LOCK:
        hit = CYCLES.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]
    found = {}
    for rel in rels:
        try:
            found[rel] = protocol.parse(protocol.read_text(root / rel), rel)["blocks"]
        except (OSError, ValueError):
            continue
    ids = {rel: [b["id"] for b in bs] for rel, bs in found.items()}
    edges = {}
    for rel, bs in found.items():
        for b in bs:
            out = edges.setdefault((rel, b["id"]), [])
            for l in protocol.links(b["body"]):
                p = protocol.parse_link(l["link"])
                tp = (p["path"] or "").replace("\\", "/")
                if p["kind"] == "abstraction" and p["id"] in ids.get(tp, ()):
                    out.append(((tp, p["id"]), p["link"]))
                elif p["kind"] == "human":
                    for i in ids.get(tp, ()):
                        out.append(((tp, i), p["link"]))
    adj = {v: [t for t, _ in out] for v, out in edges.items()}
    comp = strong_parts(list(edges), adj)
    size = {}
    for c in comp.values():
        size[c] = size.get(c, 0) + 1
    cycles = set()
    for v, out in edges.items():
        for t, link in out:
            if t == v or (comp.get(v) == comp.get(t) and size.get(comp.get(v), 0) > 1):
                cycles.add((v[0], v[1], link))
    cycles = frozenset(cycles)
    with CYCLES_LOCK:
        CYCLES[key] = (stamp, cycles)
    return cycles
