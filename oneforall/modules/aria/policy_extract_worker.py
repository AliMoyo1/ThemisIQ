"""Small subprocess entry point for bounded, local policy text extraction.

The parent passes only a server-created private file path. This process does
not receive service credentials or a database connection. It writes one JSON
result to stdout; parser diagnostics stay out of client responses.

An optional fourth argument names the operation ("parse", the default, or
"style_profile"), matching the socket protocol in policy_extract_protocol.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) not in (4, 5):
        return 2
    source, extension, filename = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    operation = sys.argv[4] if len(sys.argv) == 5 else "parse"
    if extension not in (".docx", ".pdf") or not source.is_file():
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from modules.aria.policy_extract_protocol import OPERATIONS, run_operation

    if operation not in OPERATIONS or (operation == "style_profile" and extension != ".docx"):
        return 2
    if source.stat().st_size > 25 * 1024 * 1024:
        return 2
    result = run_operation(source.read_bytes(), extension, filename, operation)
    payload = json.dumps(result, ensure_ascii=True)
    # The parent rejects responses above this size. Check before writing so a
    # large but valid source cannot fill the parent's stdout pipe first.
    if len(payload) > 1_500_000:
        return 3
    sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
