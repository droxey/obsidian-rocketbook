# Rocketbook ingest processor

Turns one Rocketbook scan email into Markdown notes under
`raw/rocketbook/` in the Obsidian vault. It is one-way and local: it
reads files you give it and writes files in `raw/rocketbook/` only. It
does not read a mailbox, send anything, or commit to git.

Python 3.11+ standard library only. Tests need `pytest`.

## Output layout

```text
raw/rocketbook/
  _inbox/          write-once originals + ingest-log.md
  YYYY/MM/         Title.md + Title.pdf|jpg|gif (single-page scans)
  _bundles/        Title.md + Title.pdf (multi-page PDFs)
  _failed/         <stamp>-<id>.error.json + .input.json + copies of attachments
  _processor/      this code + processed-hashes.json (SHA256 dedup store)
```

Note frontmatter:

```yaml
---
title: "Water Table"
source: "rocketbook"
date: 2026-08-02T10:30:10Z
tags: ["rocketbook", "biology"]
file: "Water-Table.pdf"
transcribed: true
bundle: false
bundle_pages: 1
hash: "sha256:4028af37..."
email_subject: "Water Table [Biology]"
---
```

The body is `![[Water-Table.pdf]]` followed by the transcription, if any.

## Input contract

One JSON object per email:

```json
{
  "message_id": "<abc123@getrocketbook.com>",
  "subject": "Water Table [Biology]",
  "date": "Sun, 02 Aug 2026 10:30:10 +0000",
  "from": "scans@getrocketbook.com",
  "body_text": "",
  "attachments": [
    {"filename": "Water Table [Biology].pdf", "path": "/tmp/scan/Water Table [Biology].pdf"},
    {"filename": "Water Table [Biology].txt", "content_base64": "IyMgV2F0ZXIgVGFibGUgIyMK..."}
  ]
}
```

| Field | Required | Notes |
| --- | --- | --- |
| `date` | yes | RFC 2822 (email `Date` header) or ISO 8601. Authoritative note date, stored in UTC. |
| `attachments` | yes | Each has `filename` and either `path` or `content_base64`. |
| `subject` | no | Smart Title and `[Tags]` source. |
| `body_text` | no | Used as the transcription when there is no `.txt`. |
| `message_id` | no | Stored in the hash store and failure sidecar. |

Scan types: `.pdf`, `.jpg`, `.jpeg`, `.gif`. A `.txt` is the OCR
transcription. Other attachments are ignored.

A `.txt` pairs with the scan that has the same stem:
`Notes-transcription-beta.txt` or `Notes.txt` pairs with `Notes.pdf`.
This works for each scan in an email with more than one scan. If the
email has one scan and one `.txt`, they pair whatever the names are.

## Usage

```bash
cd /home/nebula/projects/droxey/obsidian

# From a file
python raw/rocketbook/_processor/cli.py --vault-root . --input email.json

# From stdin
cat email.json | python raw/rocketbook/_processor/cli.py --vault-root .

# Optional OCR fallback: {} is replaced by the scan path (else it is
# appended); stdout is the text. Tesseract reads images, not PDFs.
python raw/rocketbook/_processor/cli.py --vault-root . --input email.json \
  --ocr-cmd "tesseract {} stdout"

# Optional Workbench tasks: open checkbox lines get id and source fields
python raw/rocketbook/_processor/cli.py --vault-root . --input email.json \
  --workbench-tasks
```

The CLI prints a JSON result. Exit codes: `0` processed or duplicate,
`1` failed (routed to `_failed/`), `2` unreadable input JSON.

From Python:

```python
import ingest
result = ingest.process_email(email_dict, "/path/to/vault")
result = ingest.process_email(email_dict, "/path/to/vault", workbench_tasks=True)
```

## Rules

- **Title:** Smart Title from the subject (`## Title ##`, `[Tags]` and a
  leading timestamp removed), else the attachment name, else
  `rocketbook-scan-YYYY-MM-DD-HHMM`.
- **Filename:** kebab-case, letters, digits and hyphens only, 80 chars
  max, `-1`, `-2` on collision.
- **Tags:** `rocketbook` plus every `[Tag]` in subject and filename,
  lowercased, spaces turned into hyphens.
- **Transcription:** `.txt` attachment, then `body_text`, then
  `--ocr-cmd` (PDF and JPG only, never GIF). Text from the first footer
  line (`--`, `Sent from ... Rocketbook`, `getrocketbook.com`) on is
  dropped. No text gives `transcribed: false`.
- **Workbench tasks (off by default):** with `--workbench-tasks` (or
  `process_email(..., workbench_tasks=True)`), each open checkbox line in
  the transcription (`- [ ]`, `* [ ]`, `[ ]`, `☐`, with any indent) becomes
  `- [ ] <text> [id:: <uuidv7>] [source:: rocketbook] [source-ref:: YYYY-MM-DD]`.
  The date is the scan's UTC date. The id is a UUIDv7 with the scan time
  as its timestamp and the other bits from SHA256 of the scan hash and the
  task's number in the scan, so each task has its own id and a re-ingest
  of the same scan gives the same ids. Checked boxes, empty boxes and
  lines that already have `[source::` are not changed. The other Workbench
  fields (`status`, `priority`, `area`, `owner`, dates, `rollovers`) are
  set at triage, not here.
- **Bundles:** a PDF with more than one page goes to `_bundles/`.
- **Dedup:** SHA256 of the scan file. A known hash is skipped and
  logged as `duplicate`. If `processed-hashes.json` is missing or bad,
  it is rebuilt by hashing the scans in `_inbox/`.
- **Failures:** no scan attachment, a missing file, or a bad date go to
  `_failed/` with an `.error.json` sidecar. A half-written note is moved
  to `_failed/` and its hash is not recorded, so a re-run retries it.

## Tests

```bash
python -m pytest raw/rocketbook/_processor/tests/test_ingest.py -v
```

## Not included

- Mail triggers, polling, cursors, and git commits from the spec. A
  caller (for example a mail agent or a script) must build the JSON
  above and call the CLI.
- Page counts use a byte scan, so PDFs whose page tree sits in a
  compressed object stream can count low.
