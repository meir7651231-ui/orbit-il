#!/usr/bin/env python3
"""Check that merge fields in 01-legal/*.md and fields.json match exactly.

Usage:  python3 01-legal/check_fields.py
Exit code 0 = all checks passed, 1 = at least one check failed.

Checks:
  1. Every {{field}} used in a document is declared in fields.json.
  2. Every field declared in fields.json is used in at least one document.
  3. No malformed merge markers (e.g. "{{ field }" or names with illegal chars).
  4. Every db/derived field points at a table and column that exist in the
     data model table of section 5.3 of 00-master-plan.md.
  5. No duplicate field names in fields.json.
Standard library only.
"""
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLAN = HERE.parent / "00-master-plan.md"
FIELD_RE = re.compile(r"\{\{([^{}]*)\}\}")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
IMPLICIT_COLUMNS = {"id", "created_at", "updated_at"}


def load_data_model():
    """Parse the 5.3 table of the master plan into {table: set(columns)}."""
    text = PLAN.read_text(encoding="utf-8")
    start = text.index("### 5.3")
    end = text.index("### 5.4")
    model = {}
    for line in text[start:end].splitlines():
        m = re.match(r"^\|\s*`([a-z_]+)`\s*\|(.*)\|\s*$", line)
        if not m:
            continue
        cols = set(re.findall(r"[a-z][a-z0-9_]*", m.group(2)))
        model[m.group(1)] = cols | IMPLICIT_COLUMNS
    return model


def main():
    errors = []
    spec = json.loads((HERE / "fields.json").read_text(encoding="utf-8"))
    declared = {}
    for f in spec["fields"]:
        if f["name"] in declared:
            errors.append(f"duplicate field in fields.json: {f['name']}")
        declared[f["name"]] = f

    used = {}
    for md in sorted(HERE.glob("*.md")):
        text = md.read_text(encoding="utf-8")
        for raw in FIELD_RE.findall(text):
            name = raw.strip()
            if not NAME_RE.match(name):
                errors.append(f"{md.name}: malformed merge field '{{{{{raw}}}}}'")
                continue
            used.setdefault(name, set()).add(md.name)
        stripped = FIELD_RE.sub("", text)
        if "{{" in stripped or "}}" in stripped:
            errors.append(f"{md.name}: unbalanced '{{{{' or '}}}}'")

    for name in sorted(set(used) - set(declared)):
        errors.append(f"used but not in fields.json: {name} ({', '.join(sorted(used[name]))})")
    for name in sorted(set(declared) - set(used)):
        errors.append(f"in fields.json but not used in any document: {name}")

    model = load_data_model()
    for name, f in declared.items():
        kind = f.get("kind")
        if kind in ("config", "runtime"):
            continue
        if kind not in ("db", "derived"):
            errors.append(f"{name}: unknown kind '{kind}'")
            continue
        sources = [{"table": f.get("table"), "field": f.get("field")}] + f.get("extra_sources", [])
        for s in sources:
            t, c = s.get("table"), s.get("field")
            if t not in model:
                errors.append(f"{name}: table '{t}' not in data model 5.3")
            elif c not in model[t]:
                errors.append(f"{name}: column '{t}.{c}' not in data model 5.3")

    print(f"documents scanned: {len(list(HERE.glob('*.md')))}")
    print(f"fields declared:   {len(declared)}")
    print(f"fields used:       {len(used)}")
    for name in sorted(used):
        print(f"  {name:28s} {', '.join(sorted(used[name]))}")
    if errors:
        print("\nFAILED:")
        for e in errors:
            print("  - " + e)
        return 1
    print("\nOK: documents and fields.json match, and all sources exist in the data model.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
