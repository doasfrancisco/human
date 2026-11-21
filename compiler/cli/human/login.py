import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import credentials, helpers, preprocessor, protocol

CLIENT = "human"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
METADATA_RE = re.compile(r'resource_metadata="([^"]+)"')
NETWORK = (urllib.error.URLError, OSError, http.client.HTTPException, ValueError, TimeoutError)


class Failed(Exception):
    pass


def call(url, method="GET", data=None, headers=None, timeout=10):
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"User-Agent": "human", "Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except NETWORK:
            body = b""
        return e.code, e.headers, body


def as_json(body):
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def post_form(url, form):
    data = urllib.parse.urlencode(form).encode()
    code, _, body = call(url, "POST", data, {"Content-Type": "application/x-www-form-urlencoded"})
    return code, as_json(body)


def probe(url, iframe):
    if iframe:
        return call(url, "POST", b"{}", {"Content-Type": "application/json"})
    return call(url, "HEAD", headers=credentials.bearer(url))


def resource_metadata_url(url, headers):
    value = (headers.get("WWW-Authenticate") if headers is not None else None) or ""
    m = METADATA_RE.search(value)
    if m:
        return m.group(1)
    return f"{protocol.site_of(url)}/.well-known/oauth-protected-resource"


def get_json(url):
    code, _, body = call(url)
    if not 200 <= code < 300:
        return None
    return as_json(body)


def server_metadata(issuer):
    s = urllib.parse.urlsplit(issuer)
    tries = []
    path = s.path.rstrip("/")
    if path:
        tries.append(f"{s.scheme}://{s.netloc}/.well-known/oauth-authorization-server{path}")
    tries.append(issuer.rstrip("/") + "/.well-known/oauth-authorization-server")
    for url in tries:
        try:
            meta = get_json(url)
        except NETWORK:
            meta = None
        if meta and isinstance(meta.get("device_authorization_endpoint"), str) \
                and isinstance(meta.get("token_endpoint"), str):
            return meta
    raise Failed("the login server has no device flow")


def number(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def find_root():
    try:
        return helpers.find_root_or_none(Path.cwd())
    except OSError:
        return None


def read_rows(link):
    root = find_root()
    if root is None:
        return
    for rel, row in protocol.rows_for_link(root, link):
        try:
            preprocessor.read_link(root, rel, row.get("abstraction"), row.get("link"))
        except (OSError, ValueError):
            continue


def flow(url, iframe, emit):
    code, headers, _ = probe(url, iframe)
    if code != 401:
        emit({"state": "done", "note": "no login needed"})
        return {"state": "done", "note": "no login needed"}
    res = get_json(resource_metadata_url(url, headers)) or {}
    servers = res.get("authorization_servers")
    if not isinstance(servers, list) or not servers or not isinstance(servers[0], str):
        raise Failed("the source names no login server")
    meta = server_metadata(servers[0])
    status, dev = post_form(meta["device_authorization_endpoint"], {"client_id": CLIENT})
    if not 200 <= status < 300 or not isinstance(dev.get("device_code"), str) \
            or not isinstance(dev.get("user_code"), str) or not isinstance(dev.get("verification_uri"), str):
        raise Failed("the login server refused the device code")
    interval = number(dev.get("interval"), 5)
    expires_in = number(dev.get("expires_in"), 600)
    deadline = time.time() + expires_in
    emit({"state": "waiting", "code": dev["user_code"], "url": dev["verification_uri"],
          "url_complete": dev.get("verification_uri_complete"), "expires_in": int(expires_in)})
    form = {"grant_type": DEVICE_GRANT, "device_code": dev["device_code"], "client_id": CLIENT}
    while True:
        if time.time() + interval > deadline:
            time.sleep(max(0.0, deadline - time.time()))
        else:
            time.sleep(interval)
        if time.time() >= deadline:
            return {"state": "expired", "reason": "the code expired"}
        try:
            status, tok = post_form(meta["token_endpoint"], form)
        except NETWORK:
            continue
        if 200 <= status < 300 and isinstance(tok.get("access_token"), str):
            break
        err = tok.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        if err == "expired_token":
            return {"state": "expired", "reason": "the code expired"}
        if err == "access_denied":
            return {"state": "failed", "reason": "refused"}
        if status >= 500:
            continue
        raise Failed(err if isinstance(err, str) and err else f"the login server answered {status}")
    refresh = tok.get("refresh_token")
    credentials.save(protocol.site_of(url), {
        "access_token": tok["access_token"],
        "refresh_token": refresh if isinstance(refresh, str) and refresh else None,
        "expires_at": int(time.time() + number(tok.get("expires_in"), 3600)),
        "token_endpoint": meta["token_endpoint"],
        "client_id": CLIENT,
    })
    return {"state": "done"}


def target_of(link):
    link = (link or "").strip()
    return link[4:].strip() if link.startswith("abs:") else link


def login(link, iframe=False, emit=print):
    url = target_of(link)
    if not re.match(r"^https?://", url, re.I):
        out = {"state": "failed", "reason": "a login needs an http or https link"}
        emit(out)
        return out
    try:
        out = flow(url, iframe, emit)
    except Failed as e:
        out = {"state": "failed", "reason": str(e)}
    except NETWORK:
        out = {"state": "failed", "reason": "no answer"}
    if out.get("note"):
        return out
    if out["state"] == "done":
        out["site"] = protocol.site_of(url)
        if not iframe:
            read_rows(link)
    emit(out)
    return out


def text_emit(ev):
    state = ev.get("state")
    if state == "waiting":
        print(f"open {ev['url']} and write the code {ev['code']}", flush=True)
    elif ev.get("note"):
        print(ev["note"], flush=True)
    elif state == "done":
        print(f"logged in to {ev.get('site')}", flush=True)
    elif state == "expired":
        print("the code expired", flush=True)
    else:
        print(f"failed: {ev.get('reason') or ''}", flush=True)


def json_emit(ev):
    print(json.dumps(ev, ensure_ascii=False), flush=True)


def cmd_login(a):
    out = login(a.link, a.iframe, json_emit if a.json else text_emit)
    if out.get("state") in ("expired", "failed"):
        sys.exit(1)
