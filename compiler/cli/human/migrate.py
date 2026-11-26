import contextlib
import io
import json
import re
from pathlib import Path

from . import pieces, protocol

OLD_RE = re.compile(r"\[([^\[\]]+)\]\(([^()]+)\)")
CROSS_RE = re.compile(r"^(.+?):e(\d+):(.+)$")
SELF_RE = re.compile(r"^e(\d+):(.+)$")
NAME_RE = re.compile(r'[\\/:*?"<>|]')
LEGACY = ("server/drafts.json", "feed.html", "web.html", "shiki.js", "trees.js")
KIND_MAP = {"retext": "edit", "map": "new", "expand": "edit", "delete": "delete", "create": "create"}
DROP_KEYS = ("name", "entry", "words", "map", "pins")
PATH_RE = re.compile(r"^[^\s:]*[./][^\s:]*$")
NEW_KINDS = ("new", "edit", "create", "delete", "link changed")
HALF_RE = re.compile(r"[\ud800-\udfff]")
BROKEN_RE = re.compile(r"[\ud800-\udfff]|[\u00c2\u00c3\u00e2][\u0080-\u00bf\u0152-\u2122]")


def mend(text, count):
    if not BROKEN_RE.search(text):
        return text
    try:
        text = text.encode("cp1252", "surrogateescape").decode("utf-8")
        count["fixed"] += 1
        return text
    except UnicodeError:
        count["replaced"] += len(HALF_RE.findall(text))
        return HALF_RE.sub("?", text)


def mend_all(data, count):
    if isinstance(data, str):
        return mend(data, count)
    if isinstance(data, list):
        return [mend_all(x, count) for x in data]
    if isinstance(data, dict):
        return {k: mend_all(v, count) for k, v in data.items()}
    return data


def read_json(path):
    try:
        data = json.loads(protocol.read_text(path))
    except (OSError, ValueError):
        return None
    count = {"fixed": 0, "replaced": 0}
    data = mend_all(data, count)
    if count["fixed"]:
        print(f"warning: fixed broken characters in {path.name}")
    if count["replaced"]:
        print(f"warning: {count['replaced']} broken characters in {path.name} became ?; correct them in the reader")
    return data


def has_explanations(data):
    return isinstance(data, dict) and isinstance(data.get("explanations"), list)


def id_key(e):
    aid = e.get("id")
    if isinstance(aid, int):
        return (0, aid, "")
    try:
        return (0, int(str(aid)), "")
    except ValueError:
        return (1, 0, str(aid))


class Migration:
    def __init__(self, root):
        self.root = Path(root)
        self.h = self.root / "human"
        self.old_humans = {}
        self.maps = {}
        self.project = None
        self.humans_place = {}
        self.sources = {}
        self.spans = {}
        self.changed = False

    def load(self):
        for p in sorted(self.h.glob("human_*.json")):
            data = read_json(p)
            if has_explanations(data):
                self.old_humans[p.stem[6:]] = (p, data)
        found = {}
        for prefix, rank in (("abstraction_", 0), ("explanation_", 1)):
            for p in sorted(self.h.glob(f"{prefix}*.json")):
                data = read_json(p)
                if not has_explanations(data) or not isinstance(data.get("code_file"), str):
                    continue
                found.setdefault(data["code_file"], []).append((rank, p, data))
        for code, items in found.items():
            items.sort(key=lambda x: (x[0], x[1].name))
            self.maps[code] = (items[0][1], items[0][2], [x[1] for x in items[1:]])
        pj = self.h / "project.json"
        if pj.is_file():
            data = read_json(pj)
            if isinstance(data, dict) and data.get("explanations") and has_explanations(data):
                self.project = (pj, data)
            elif isinstance(data, dict):
                pj.unlink()
                self.changed = True
        whole = read_json(self.h / "human.json")
        humans = whole.get("humans") if isinstance(whole, dict) else None
        for x in humans if isinstance(humans, list) else []:
            if isinstance(x, dict) and isinstance(x.get("name"), str):
                self.humans_place[x["name"]] = x.get("place") or ""

    def human_dest(self, n, data=None):
        place = (data or {}).get("place") or self.humans_place.get(n) or ""
        place = place.strip("/") if isinstance(place, str) else ""
        dest = f"{place}/{n}.human" if place else f"{n}.human"
        if protocol.local_path(self.root, dest) is None:
            dest = f"{n}.human"
        return dest

    def plan(self):
        for n, (p, data) in self.old_humans.items():
            self.sources[("human", n)] = {"path": p, "data": data, "dest": self.human_dest(n, data)}
        for code, (p, data, shadowed) in self.maps.items():
            self.sources[("code", code)] = {"path": p, "data": data, "dest": code + ".human",
                                            "shadowed": shadowed}
        if self.project:
            name = NAME_RE.sub("_", self.root.name) or "project"
            dest = f"{name}.human"
            taken = {s["dest"] for s in self.sources.values()}
            if dest in taken:
                dest = f"{name}_project.human"
            self.sources[("project",)] = {"path": self.project[0], "data": self.project[1], "dest": dest}

    def key_of(self, ref):
        if not isinstance(ref, str):
            return None
        if ("code", ref) in self.sources:
            return ("code", ref)
        if ("human", ref) in self.sources:
            return ("human", ref)
        if ref == "project" and ("project",) in self.sources:
            return ("project",)
        return None

    def dest_of_name(self, name):
        key = self.key_of(name)
        if key and key[0] != "code":
            return self.sources[key]["dest"]
        return None

    def whole(self, key):
        if key[0] == "code":
            return key[1]
        return self.sources[key]["dest"]

    def entry(self, key, n):
        for e in self.sources[key]["data"]["explanations"]:
            if isinstance(e, dict) and str(e.get("id")) == str(n):
                return e
        return None

    def spans_of(self, code):
        if code not in self.spans:
            path = protocol.local_path(self.root, code)
            try:
                lines = pieces.lines_of(protocol.read_text(path)) if path and path.is_file() else []
                self.spans[code] = pieces.piece_spans(code, lines)
            except (OSError, ValueError):
                self.spans[code] = {}
        return self.spans[code]

    def is_file(self, rel):
        path = protocol.local_path(self.root, rel)
        return path is not None and path.is_file()

    def exists(self, rel):
        path = protocol.local_path(self.root, rel)
        return path is not None and path.exists()

    def from_anchor(self, key, a, ctx, seen):
        f = a.get("file")
        if "explanation" in a and "anchor" in a:
            return self.resolve(key, a["explanation"], a["anchor"], ctx, seen)
        if isinstance(f, str) and "entry" in a and "anchor" in a:
            return self.resolve(self.key_of(f), a["entry"], a["anchor"], ctx, seen, f)
        if isinstance(f, str) and a.get("block"):
            human = self.dest_of_name(f)
            return human if human else f"{f}#{a['block']}"
        if isinstance(f, str) and f:
            return self.dest_of_name(f) or f
        if a.get("block") and key[0] == "code":
            return f"{key[1]}#{a['block']}"
        return None

    def from_raw(self, key, raw, ctx, seen):
        m = CROSS_RE.match(raw)
        if m:
            return self.resolve(self.key_of(m.group(1)), int(m.group(2)), m.group(3), ctx, seen, m.group(1))
        m = SELF_RE.match(raw)
        if m:
            return self.resolve(key, int(m.group(1)), m.group(2), ctx, seen)
        f, sep, piece = raw.partition(":")
        if sep and piece and self.is_file(f):
            return f"{f}#{piece}"
        if self.exists(raw):
            return raw
        if key[0] == "code" and raw in self.spans_of(key[1]):
            return f"{key[1]}#{raw}"
        human = self.dest_of_name(raw)
        if human:
            return human
        if sep and piece and PATH_RE.match(f):
            return f"{f}#{piece}"
        if key[0] == "code" and raw.strip() and "/" not in raw and "\\" not in raw:
            return f"{key[1]}#{raw}"
        return None

    def resolve(self, key, n, aw, ctx, seen, ref=None):
        if key is None:
            if seen:
                return None
            print(f"warning: {ctx[0]}#{ctx[1]}: [{ctx[2]}] points at {aw}, not found in entry {n}; "
                  f"linked to the whole file")
            return ref if isinstance(ref, str) and ref else None
        top = not seen
        mark = (key, str(n), aw)
        if mark in seen:
            return None
        seen = seen | {mark}
        e = self.entry(key, n)
        if e is not None:
            for a in e.get("anchors") or []:
                if isinstance(a, dict) and a.get("words") == aw:
                    found = self.from_anchor(key, a, ctx, seen)
                    if found:
                        return found
                    break
            for m in OLD_RE.finditer(e.get("text") or ""):
                if m.group(1) != aw:
                    continue
                raw = m.group(2)
                found = raw[4:].strip() if raw.startswith("abs:") else self.from_raw(key, raw, ctx, seen)
                if found:
                    return found
                break
        if not top:
            return None
        print(f"warning: {ctx[0]}#{ctx[1]}: [{ctx[2]}] points at {aw}, not found in entry {n}; "
              f"linked to the whole file")
        return self.whole(key)

    def pin_pass(self, key, e, aid):
        dest = self.sources[key]["dest"]
        anchors = [a for a in e.get("anchors") or [] if isinstance(a, dict)]

        def swap(m):
            w, raw = m.group(1), m.group(2)
            if raw.startswith("abs:"):
                return m.group(0)
            ctx = (dest, aid, w)
            target = None
            a = next((x for x in anchors if x.get("words") == w), None)
            if a is not None:
                target = self.from_anchor(key, a, ctx, frozenset())
            if not target:
                target = self.from_raw(key, raw, ctx, frozenset())
            if not target:
                print(f"warning: {dest}#{aid}: [{w}]({raw}) kept, no target found")
                return m.group(0)
            return f"[{w}](abs:{target})"

        return OLD_RE.sub(swap, e.get("text") or "")

    def items(self, key):
        out, used = [], set()
        entries = [e for e in self.sources[key]["data"]["explanations"] if isinstance(e, dict)]
        for e in sorted(entries, key=id_key):
            aid = str(e.get("id"))
            if aid in used or not re.fullmatch(r"\S+", aid):
                nxt = 1
                while str(nxt) in used:
                    nxt += 1
                print(f"warning: {self.sources[key]['dest']}: entry {aid} became abstraction {nxt}")
                aid = str(nxt)
            used.add(aid)
            out.append((aid, self.pin_pass(key, e, aid)))
        return out

    def write(self):
        ready = []
        for key in sorted(self.sources, key=lambda k: self.sources[k]["dest"]):
            src = self.sources[key]
            dest = src["dest"]
            if (self.root / dest).exists():
                self.keep_old(src, dest)
                continue
            try:
                text = protocol.render(self.items(key))
                text.encode("utf-8")
            except (ValueError, UnicodeError) as e:
                print(f"warning: {src['path'].name} kept, not migrated: {e}")
                continue
            try:
                protocol.parse(text, dest)
            except ValueError as e:
                print(f"warning: {e}")
            ready.append((key, text))
        done = []
        for key, text in ready:
            src = self.sources[key]
            try:
                protocol.atomic_write(self.root / src["dest"], text)
            except OSError as e:
                print(f"warning: {src['path'].name} kept, not migrated: {e}")
                continue
            src["text"] = text
            done.append(key)
        for key in done:
            src = self.sources[key]
            meta = protocol.meta_path(self.root, src["dest"])
            if meta.resolve() == src["path"].resolve():
                src["path"].unlink()
        for key in done:
            src = self.sources[key]
            rows = protocol.sync_meta(self.root, src["dest"], src["text"])
            protocol.settle_rows(self.root, src["dest"], [(r["abstraction"], r["link"]) for r in rows])
        return done

    def keep_old(self, src, dest):
        path = src["path"]
        if not path.name.startswith("human_") or path.parent != self.h:
            print(f"warning: {dest} exists; {path.name} kept")
            return
        folder = self.h / "old"
        target = folder / path.name
        n = 1
        while target.exists():
            target = folder / f"{path.stem}.{n}{path.suffix}"
            n += 1
        folder.mkdir(parents=True, exist_ok=True)
        path.replace(target)
        self.changed = True
        print(f"warning: {dest} exists; {path.name} moved to {target.relative_to(self.root).as_posix()}")

    def clean(self, done):
        for key in done:
            src = self.sources[key]
            if src["path"].exists() and src["path"].resolve() != protocol.meta_path(self.root, src["dest"]).resolve():
                src["path"].unlink()
            for p in src.get("shadowed") or []:
                p.unlink(missing_ok=True)

    def mark_file(self, name):
        key = self.key_of(name)
        if key:
            return self.sources[key]["dest"] if key[0] != "code" else name + ".human"
        if name in self.humans_place:
            return self.human_dest(name)
        if name == "project":
            return None
        return name + ".human"

    def convert_marks(self):
        path = self.h / "server" / "not_compiled.json"
        marks = read_json(path)
        if not isinstance(marks, list):
            return False
        if not any(isinstance(m, dict) and "name" in m and "file" not in m for m in marks):
            return False
        out = []
        for m in marks:
            if not isinstance(m, dict):
                continue
            if "file" in m or "name" not in m:
                out.append(m)
                continue
            if m.get("kind") == "code" or not isinstance(m.get("name"), str) or m.get("entry") is None:
                continue
            file = self.mark_file(m["name"])
            if file is None:
                continue
            n = {k: v for k, v in m.items() if k not in DROP_KEYS}
            n["kind"] = KIND_MAP.get(m.get("kind"), m.get("kind"))
            n["file"] = file
            n["id"] = str(m["entry"])
            n.setdefault("old_text", None)
            key = self.key_of(m["name"])
            for field in ("old_text", "new_text"):
                if key is not None and isinstance(n.get(field), str):
                    n[field] = self.pin_text(key, n[field], n["id"], m["entry"])
            if n["kind"] == "create":
                n["target"] = f"{file}#{m.get('target')}"
            else:
                n.pop("target", None)
            out.append(n)
        protocol.atomic_write(path, json.dumps(out, indent=1, ensure_ascii=False) + "\n")
        return True

    def pin_text(self, key, text, aid, entry):
        e = self.entry(key, entry) or {}
        with contextlib.redirect_stdout(io.StringIO()):
            return self.pin_pass(key, {"text": text, "anchors": e.get("anchors")}, aid)

    def convert_events(self):
        server = self.h / "server"
        events_p = server / "events.jsonl"
        if not events_p.is_file():
            return False
        events = []
        try:
            lines = protocol.read_text(events_p).splitlines()
        except OSError:
            return False
        for l in lines:
            try:
                e = json.loads(l)
            except ValueError:
                continue
            if isinstance(e, dict) and isinstance(e.get("seq"), int):
                events.append(e)
        cur = read_json(server / "cursor.json")
        cur = cur if isinstance(cur, dict) else {}
        try:
            done, seen = int(cur.get("done") or 0), int(cur.get("seen") or 0)
        except (TypeError, ValueError):
            done, seen = 0, 0
        last = done
        for e in sorted(events, key=lambda x: x["seq"]):
            if e["seq"] <= done:
                continue
            if isinstance(e.get("file"), str) and e.get("kind") in NEW_KINDS:
                break
            last = e["seq"]
        if last == done:
            return False
        marks_p = server / "not_compiled.json"
        marks = read_json(marks_p)
        if isinstance(marks, list):
            opened = []
            for m in marks:
                if isinstance(m, dict) and isinstance(m.get("seq"), int) and done < m["seq"] <= last:
                    m = dict(m)
                    m["first"] = m.pop("seq")
                opened.append(m)
            out, slots = [], {}
            order = sorted(range(len(opened)), key=lambda i: (
                0 if isinstance(opened[i], dict) and "first" in opened[i] else 1,
                opened[i].get("first", 0) if isinstance(opened[i], dict) else 0, i))
            for i in order:
                m = opened[i]
                if not isinstance(m, dict) or m.get("seq"):
                    out.append((i, m))
                    continue
                slot = (m.get("file"), m.get("id"), "link" if m.get("kind") == "link changed" else "text")
                if slot not in slots:
                    slots[slot] = m
                    out.append((i, m))
                    continue
                kept = slots[slot]
                if m.get("kind") == "delete" and kept.get("kind") in ("edit", "delete"):
                    kept["kind"] = "delete"
                elif m.get("kind") == "delete":
                    kept["gone"] = True
                elif kept.get("kind") == "delete" or kept.get("gone"):
                    kept.pop("gone", None)
                    kept["kind"] = "edit" if kept.get("kind") == "delete" else kept.get("kind")
            fixed = []
            for _, m in sorted(out, key=lambda x: x[0]):
                if isinstance(m, dict):
                    if m.pop("gone", False):
                        continue
                    m.pop("first", None)
                fixed.append(m)
            protocol.atomic_write(marks_p, json.dumps(fixed, indent=1, ensure_ascii=False) + "\n")
        protocol.atomic_write(server / "cursor.json", json.dumps({"done": last, "seen": max(seen, last)}) + "\n")
        print(f"closed {sum(1 for e in events if done < e['seq'] <= last)} old events in human/server/events.jsonl; "
              f"their marks wait for the next compile")
        return True

    def drop_legacy(self):
        hit = False
        for rel in LEGACY:
            p = self.h / rel
            if p.is_file():
                p.unlink()
                hit = True
        return hit


def migrate(root):
    m = Migration(root)
    if not m.h.is_dir():
        return False
    m.load()
    m.plan()
    done = m.write()
    m.clean(done)
    changed = m.changed or bool(done)
    if m.convert_marks():
        changed = True
    if m.convert_events():
        changed = True
    if m.drop_legacy():
        changed = True
    if done:
        dests = ", ".join(m.sources[k]["dest"] for k in done)
        print(f"migrated {len(done)} old files into .human files: {dests}")
    return changed
