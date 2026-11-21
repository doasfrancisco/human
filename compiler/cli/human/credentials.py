import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import protocol, updater

LOCK = threading.RLock()
MARGIN = 30


def PATH():
    return updater.HOME / "credentials"


def site_of(url):
    return protocol.site_of(url)


def read_all():
    try:
        data = json.loads(protocol.read_text(PATH()))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_all(data):
    path = PATH()
    protocol.atomic_write(path, json.dumps(data, indent=1, sort_keys=True) + "\n", mode=0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def save(site, tok):
    with LOCK, protocol.file_lock(PATH()):
        data = read_all()
        entry = data.get(site)
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry.update(tok)
        data[site] = entry
        write_all(data)
    return entry


def drop(site):
    with LOCK, protocol.file_lock(PATH()):
        data = read_all()
        if site in data:
            del data[site]
            write_all(data)


def expired(entry):
    at = entry.get("expires_at")
    return isinstance(at, (int, float)) and at < time.time() + MARGIN


def refresh(site, entry):
    old = entry.get("access_token")
    form = urllib.parse.urlencode({"grant_type": "refresh_token",
                                   "refresh_token": entry["refresh_token"],
                                   "client_id": entry.get("client_id") or "human"}).encode()
    req = urllib.request.Request(entry["token_endpoint"], data=form, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Accept": "application/json", "User-Agent": "human"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            if r.status != 200:
                return old
            got = json.loads(r.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):
            drop(site)
            return None
        return old
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return old
    except Exception:
        return old
    if not isinstance(got, dict) or not isinstance(got.get("access_token"), str):
        return old
    try:
        expires_in = float(got.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600.0
    tok = {"access_token": got["access_token"], "expires_at": int(time.time() + expires_in)}
    if isinstance(got.get("refresh_token"), str) and got["refresh_token"]:
        tok["refresh_token"] = got["refresh_token"]
    save(site, tok)
    return tok["access_token"]


def token_for(url):
    site = site_of(url)
    entry = read_all().get(site)
    if not isinstance(entry, dict):
        return None
    if entry.get("refresh_token") and entry.get("token_endpoint") and expired(entry):
        with LOCK:
            entry = read_all().get(site)
            if not isinstance(entry, dict):
                return None
            if entry.get("refresh_token") and entry.get("token_endpoint") and expired(entry):
                return refresh(site, entry)
    tok = entry.get("access_token")
    return tok if isinstance(tok, str) and tok else None


def bearer(url):
    try:
        t = token_for(url)
    except Exception:
        t = None
    return {"Authorization": f"Bearer {t}"} if t else {}
