import json
import sys
from pathlib import Path


def find_root_or_none(path):
    d = path if path.is_dir() else path.parent
    while True:
        if (d / "human" / "human.json").is_file():
            return d
        if d.parent == d:
            return None
        d = d.parent


def find_root(path):
    root = find_root_or_none(path)
    if root is None:
        sys.exit(f"no human/ folder at or above {path}; run human init at the project root")
    return root


def rel_name(code_path, root=None):
    root = root or find_root(code_path)
    if code_path == root:
        return root.name
    return code_path.relative_to(root).as_posix()


def project_id(root):
    try:
        pid = json.loads((Path(root) / "human" / "human.json").read_text()).get("project")
    except (OSError, ValueError):
        pid = None
    if not isinstance(pid, str) or not pid:
        raise ValueError("no project id in human/human.json; run human init once at the root")
    return pid
