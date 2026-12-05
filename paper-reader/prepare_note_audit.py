#!/usr/bin/env python3
"""Freeze one note draft and issue a capability to a fresh auditor."""

from __future__ import annotations

import argparse
import json
import sys

from note_workflow import NoteValidationError, WorkflowStateError, prepare_note_audit


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("job_dir")
    parser.add_argument("--auditor-id", required=True)
    args = parser.parse_args()
    try:
        result = prepare_note_audit(args.job_dir, args.auditor_id)
    except (NoteValidationError, WorkflowStateError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
