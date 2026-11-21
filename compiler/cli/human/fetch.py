import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from . import cmd_watch, credentials, helpers, preprocessor, protocol

CHUNK = 64 * 1024
EVERY = 0.5
GIT_TIMEOUT = 600
HEX_RE = re.compile(r"^[0-9a-fA-F]{8,64}$")


class Stop(Exception):
    def __init__(self, state, reason=None):
        super().__init__(state)
        self.state = state
        self.reason = reason


def rel_of(root, path):
    try:
        return Path(path).relative_to(root).as_posix()
    except ValueError:
        return Path(path).as_posix()


def tmp_name(h):
    name = h if HEX_RE.match(h) else protocol.content_hash(h)
    return f"{name}-{os.getpid()}-{threading.get_ident()}"


def tmp_base(root):
    return Path(root) / "human" / "abs" / ".tmp"


def ensure_ignore(root):
    ignore = Path(root) / "human" / "abs" / ".gitignore"
    if not ignore.exists():
        protocol.atomic_write(ignore, "*\n")


def set_rows(root, link, **kw):
    return protocol.update_link_rows(root, link, lambda row: row.update(kw))


def bump_rows(root, link, state, reason=None):
    def fn(row):
        row.update(state=state, reason=reason, progress=None, since=None)
        if state == "failed":
            row["tries"] = (row.get("tries") or 0) + 1
        else:
            row["tries"] = 0
        if state == "muted":
            row.update(current=None, size=None)
    return protocol.update_link_rows(root, link, fn)


def cached(root, link, h, dest):
    rows = protocol.rows_for_link(root, link)
    return dest.exists() and all(r.get("downloaded") == h for _, r in rows)


def tree_size(folder):
    total = 0
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for f in filenames:
            try:
                total += (Path(dirpath) / f).stat().st_size
            except OSError:
                pass
    return total


def manifest_of(folder):
    try:
        return protocol.read_manifest(folder)
    except ValueError:
        return {}


def git_env():
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def run_git(args):
    try:
        r = subprocess.run(["git", *args], capture_output=True, env=git_env(), timeout=GIT_TIMEOUT,
                           stdin=subprocess.DEVNULL,
                           creationflags=0x08000000 if sys.platform == "win32" else 0)
    except subprocess.TimeoutExpired:
        return 1, "timeout"
    except (OSError, ValueError) as e:
        return 1, str(e)
    return r.returncode, r.stderr.decode("utf-8", errors="replace").lower()


def git_failure(err):
    if any(x in err for x in preprocessor.REFUSED_GIT):
        return Stop("failed", "refused")
    return Stop("failed", "download stopped")


def get_git(root, p, dest):
    if protocol.unsafe_git(p["url"], p["branch"]):
        raise Stop("failed", "refused")
    res = preprocessor.read_git(p["url"], p["branch"])
    if res.get("state") == "failed":
        raise Stop("failed", res.get("reason"))
    if res.get("state") == "muted":
        raise Stop("muted", "not found")
    h = res["current"]
    if cached(root, p["link"], h, dest):
        return h, True
    if not (dest / ".git").exists():
        tmp = tmp_base(root) / tmp_name(h)
        tmp.parent.mkdir(parents=True, exist_ok=True)
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        args = ["clone", "--depth", "1", "--single-branch"]
        if p["branch"]:
            args += ["--branch", p["branch"]]
        code, err = run_git([*args, "--", p["url"], str(tmp)])
        if code != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            raise git_failure(err)
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, dest)
        return h, False
    ref = f"refs/heads/{p['branch']}" if p["branch"] else "HEAD"
    code, err = run_git(["-C", str(dest), "fetch", "--depth", "1", "--", "origin", ref])
    if code == 0:
        code, err = run_git(["-C", str(dest), "reset", "--hard", "FETCH_HEAD"])
    if code != 0:
        raise git_failure(err)
    return h, False


def download(root, link, url, part):
    req = urllib.request.Request(url, headers={"User-Agent": "human", **credentials.bearer(url)})
    last = 0.0
    got = 0
    try:
        with preprocessor.OPENER.open(req, timeout=30) as r:
            try:
                length = int(r.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                length = 0
            part.parent.mkdir(parents=True, exist_ok=True)
            with open(part, "wb") as out:
                while True:
                    chunk = r.read(CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)
                    got += len(chunk)
                    now = time.time()
                    if length and now - last >= EVERY:
                        last = now
                        set_rows(root, link, progress=min(100, int(100 * got / length)))
            if length and got != length:
                raise http.client.IncompleteRead(b"", length - got)
    except urllib.error.HTTPError as e:
        part.unlink(missing_ok=True)
        if e.code == 401:
            raise Stop("locked")
        if e.code == 403:
            raise Stop("failed", "refused")
        if e.code in (404, 410):
            raise Stop("muted", "not found")
        raise Stop("failed", "download stopped")
    except KeyboardInterrupt:
        part.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError, TimeoutError):
        part.unlink(missing_ok=True)
        raise Stop("failed", "download stopped")


def get_url(root, p, dest):
    res = preprocessor.read_url(p["url"])
    if res.get("state") == "locked":
        raise Stop("locked")
    if res.get("state") == "failed":
        raise Stop("failed", res.get("reason"))
    if res.get("state") == "muted":
        raise Stop("muted", "not found")
    h = res["current"]
    if cached(root, p["link"], h, dest):
        return h, True
    base = tmp_base(root)
    name = tmp_name(h)
    part = base / f"{name}.zip.part"
    tmp = base / name
    download(root, p["link"], p["url"], part)
    try:
        try:
            zf = zipfile.ZipFile(part)
        except (zipfile.BadZipFile, OSError):
            raise Stop("failed", "download stopped")
        with zf:
            reason = protocol.check_zip(zf)
            if reason:
                raise Stop("failed", reason)
            if tmp.exists():
                shutil.rmtree(tmp)
            try:
                protocol.safe_extract(zf, tmp)
            except ValueError:
                shutil.rmtree(tmp, ignore_errors=True)
                raise Stop("failed", "unsafe zip")
            except (OSError, zipfile.BadZipFile, EOFError):
                shutil.rmtree(tmp, ignore_errors=True)
                raise Stop("failed", "download stopped")
        try:
            protocol.read_manifest(tmp)
        except ValueError:
            shutil.rmtree(tmp, ignore_errors=True)
            raise Stop("failed", "no manifest")
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, dest)
    finally:
        part.unlink(missing_ok=True)
    return h, False


def finish(root, link, h, dest):
    man = manifest_of(dest)
    size = tree_size(dest)
    p = protocol.parse_link(link)
    found = []

    def fn(row):
        prev = row.get("current")
        if row.get("compiled") is None:
            row["compiled"] = h
        row.update(downloaded=h, current=h, size=size, progress=None, reason=None, tries=0, since=None,
                   state="lit" if row["compiled"] == h else "changed",
                   name=man.get("name") if isinstance(man.get("name"), str) else None,
                   open=man.get("open") if isinstance(man.get("open"), str) else None,
                   iframe=man.get("iframe") if isinstance(man.get("iframe"), str) else None)
        found.append((dict(row), prev))

    rows = protocol.update_link_rows(root, link, fn)
    for (rel, row), (snap, prev) in zip(rows, found):
        if snap["compiled"] == h:
            try:
                protocol.write_snapshot(root, p, h)
            except OSError:
                pass
        elif prev != h:
            cmd_watch.mark_link(root, rel, str(snap.get("abstraction")),
                                {"link": snap["link"], "compiled": snap["compiled"], "current": h})
    return man, size


def result(link, path, state, reason=None, is_cached=False, **extra):
    return {"link": link, "path": path, "cached": is_cached, "state": state, "reason": reason, **extra}


def fetch_local(root, p):
    f = protocol.local_path(root, p["path"])
    path = (p["path"] or "").replace("\\", "/")
    if f is None or not f.exists():
        return result(p["link"], path, "muted", "not found")
    rows = protocol.rows_for_link(root, p["link"])
    state = rows[0][1].get("state") if rows and rows[0][1].get("state") else "lit"
    reason = rows[0][1].get("reason") if rows else None
    return result(p["link"], path, state, reason, type=p["kind"])


def fetch(root, link):
    root = Path(root)
    p = protocol.parse_link(link)
    link = p["link"]
    if p["kind"] in protocol.LOCAL_KINDS:
        return fetch_local(root, p)
    if p["kind"] not in protocol.REMOTE_KINDS:
        return result(link, None, "failed", "no answer")
    dest = protocol.abs_location(root, p)
    if dest is None:
        bump_rows(root, link, "failed", "refused")
        return result(link, None, "failed", "refused", type=p["kind"])
    path = rel_of(root, dest)
    ensure_ignore(root)
    set_rows(root, link, state="copying", progress=0, since=time.time())
    try:
        if p["kind"] == "git":
            h, hit = get_git(root, p, dest)
        else:
            h, hit = get_url(root, p, dest)
    except Stop as s:
        bump_rows(root, link, s.state, s.reason)
        return result(link, path, s.state, s.reason, type=p["kind"])
    except KeyboardInterrupt:
        bump_rows(root, link, "failed", "download stopped")
        raise
    except Exception:
        bump_rows(root, link, "failed", "download stopped")
        return result(link, path, "failed", "download stopped", type=p["kind"])
    finally:
        try:
            tmp_base(root).rmdir()
        except OSError:
            pass
    man, size = finish(root, link, h, dest)
    state = "lit"
    for _, row in protocol.rows_for_link(root, link):
        if row.get("state") == "changed":
            state = "changed"
    return result(link, path, state, None, hit, type=p["kind"], current=h, size=size,
                  name=man.get("name"), open=man.get("open"), iframe=man.get("iframe"))


def ok(res):
    return res.get("state") not in ("locked", "failed", "muted")


def cmd_fetch(a):
    root = helpers.find_root(Path.cwd())
    res = fetch(root, a.link)
    if a.json:
        print(json.dumps(res, ensure_ascii=False), flush=True)
        sys.exit(0 if ok(res) else 1)
    if not ok(res):
        sys.exit(f"{res['state']}: {res.get('reason') or ''}")
    print(f"{res['path']} cached" if res["cached"] else res["path"])
