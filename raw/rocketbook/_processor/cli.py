"""CLI for the Rocketbook ingest: read one email as JSON, write notes.

Usage:
    python cli.py --vault-root VAULT [--input email.json] [--ocr-cmd "tesseract - -"]
                  [--workbench-tasks]

Reads JSON from --input or stdin, prints the result as JSON, and exits
0 for processed or duplicate, 1 for failed, 2 for bad input.
"""

import argparse
import json
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ingest  # noqa: E402  pylint: disable=wrong-import-position


def main(argv=None):
    """Parse args, run process_email, print the result."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vault-root", required=True,
                        help="Obsidian vault root (contains raw/rocketbook/)")
    parser.add_argument("--input", help="email JSON file (default: stdin)")
    parser.add_argument("--ocr-cmd",
                        help="OCR command; the scan path is appended, stdout is the text")
    parser.add_argument("--workbench-tasks", action="store_true",
                        help="add Workbench id and source fields to open checkbox lines")
    args = parser.parse_args(argv)

    try:
        if args.input:
            raw = Path(args.input).read_text(encoding="utf-8")
        else:
            raw = sys.stdin.read()
        email = json.loads(raw)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "failed", "error": f"bad input: {exc}"}))
        return 2

    ocr_cmd = shlex.split(args.ocr_cmd) if args.ocr_cmd else None
    result = ingest.process_email(email, args.vault_root, ocr_cmd=ocr_cmd,
                                  workbench_tasks=args.workbench_tasks)
    print(json.dumps(result, indent=2))
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
