#!/usr/bin/env python3
"""Compatibility entrypoint for the structured review workflow.

Use `prepare RUN_DIR` followed by `finalize RUN_DIR`. The former percentage
bucket and TODO-Markdown implementation was removed intentionally.
"""

from review_workflow import main


if __name__ == "__main__":
    raise SystemExit(main())
