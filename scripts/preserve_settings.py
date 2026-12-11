"""Keep settings the operator changed on the server when a release resets config/settings.yaml.

    preserve_settings.py save CHANGES   before the reset: what differs from the released file
    preserve_settings.py apply CHANGES  after the reset: put exactly those values back

Only values that were changed or added on the server are carried over, so new defaults in the
release still arrive. Lists count as one value.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

SETTINGS = Path("config/settings.yaml")


def changes(released: dict, live: dict, path: tuple = ()) -> list:
    out = []
    for key, value in live.items():
        if key not in released:
            out.append([[*path, key], value])
        elif isinstance(value, dict) and isinstance(released[key], dict):
            out += changes(released[key], value, (*path, key))
        elif value != released[key]:
            out.append([[*path, key], value])
    return out


def apply(settings: dict, saved: list) -> dict:
    for path, value in saved:
        node = settings
        for key in path[:-1]:
            if not isinstance(node.get(key), dict):
                node[key] = {}
            node = node[key]
        node[path[-1]] = value
    return settings


def main() -> None:
    action, file = sys.argv[1], Path(sys.argv[2])
    if action == "save":
        released = subprocess.run(["git", "-c", "safe.directory=*", "show", f"HEAD:{SETTINGS}"],
                                  check=True, capture_output=True, text=True).stdout
        found = changes(yaml.safe_load(released) or {}, yaml.safe_load(SETTINGS.read_text()) or {})
        file.write_text(yaml.safe_dump(found, allow_unicode=True))
    elif action == "apply":
        found = yaml.safe_load(file.read_text()) or []
        if found:
            settings = apply(yaml.safe_load(SETTINGS.read_text()) or {}, found)
            with tempfile.NamedTemporaryFile("w", dir=SETTINGS.parent, delete=False) as out:
                os.chmod(out.name, SETTINGS.stat().st_mode & 0o777)
                yaml.safe_dump(settings, out, allow_unicode=True, sort_keys=False)
            os.replace(out.name, SETTINGS)
    else:
        raise SystemExit(__doc__)
    print(f"settings {action}: " + (json.dumps(["/".join(map(str, p)) for p, _ in found], ensure_ascii=False)))


if __name__ == "__main__":
    main()
