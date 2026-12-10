#!/usr/bin/env python3
"""Apply the Voxy app1.py asset-path fix safely and idempotently."""

from pathlib import Path
import sys

OLD = 'Path(__file__).resolve().parent / "voxy_v2" / "assets"'
NEW = 'Path(__file__).resolve().parent / "system integration" / "assets"'


def main() -> int:
    if len(sys.argv) > 1:
        target = Path(sys.argv[1]).expanduser().resolve()
    else:
        target = (Path(__file__).resolve().parent.parent / "app1.py").resolve()

    if not target.is_file():
        print(f"ERROR: app file not found: {target}", file=sys.stderr)
        return 1

    source = target.read_text(encoding="utf-8")

    if NEW in source:
        print(f"Already patched: {target}")
        return 0

    count = source.count(OLD)
    if count != 1:
        print(
            f"ERROR: expected exactly one old asset path in {target}, found {count}. "
            "No changes made.",
            file=sys.stderr,
        )
        return 1

    backup = target.with_suffix(target.suffix + ".bak")
    if not backup.exists():
        backup.write_text(source, encoding="utf-8")

    updated = source.replace(OLD, NEW, 1)
    target.write_text(updated, encoding="utf-8")
    print(f"Patched asset path in: {target}")
    print(f"Backup created at: {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

