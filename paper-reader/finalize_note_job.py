#!/usr/bin/env python3
"""Validate and publish one prepared paper-reader note job."""

from __future__ import annotations

import argparse
import json
import sys

from note_workflow import NoteValidationError, WorkflowStateError, finalize_note_job


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("job_dir")
    args = parser.parse_args()
    try:
        result = finalize_note_job(args.job_dir)
    except (NoteValidationError, WorkflowStateError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
