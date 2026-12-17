# obsidian-rocketbook

Turns Rocketbook scan emails into Markdown notes in an Obsidian vault.

The processor reads one email (as JSON) and writes notes, scan files and
a log under `raw/rocketbook/` in the vault. It is one-way and local. It
does not read a mailbox, send anything, or commit to git.

- Python 3.11+ standard library only.
- Tests need `pytest`.

## How it works

```mermaid
flowchart LR
    A[Email JSON] --> B[cli.py / ingest.process_email]
    B --> C{Scan OK?}
    C -- duplicate hash --> D[Skip, log duplicate]
    C -- 1-page scan --> E[YYYY/MM/Title.md + scan]
    C -- multi-page PDF --> F[_bundles/Title.md + PDF]
    C -- error --> G[_failed/ + .error.json]
    B --> H[_inbox/ originals + ingest-log.md]
```

## Repo layout

The repo mirrors the vault path, so you can copy `raw/` into a vault.

```text
raw/rocketbook/_processor/
  ingest.py        core logic (process_email and helpers)
  cli.py           command-line wrapper
  README.md        full reference: input contract, rules, output
  tests/
    test_ingest.py 16 pytest tests
    fixtures/      sample PDF, JPG, GIF and TXT files
```

## Install into a vault

```bash
VAULT=/path/to/obsidian-vault
mkdir -p "$VAULT/raw/rocketbook"
cp -R raw/rocketbook/_processor "$VAULT/raw/rocketbook/"
```

The processor creates `_inbox/`, `_bundles/`, `_failed/` and the
`YYYY/MM/` folders on the first run.

## Usage

```bash
cd "$VAULT"

# From a file
python raw/rocketbook/_processor/cli.py --vault-root . --input email.json

# From stdin
cat email.json | python raw/rocketbook/_processor/cli.py --vault-root .

# Optional OCR fallback. {} is replaced by the scan path.
python raw/rocketbook/_processor/cli.py --vault-root . --input email.json \
  --ocr-cmd "tesseract {} stdout"
```

The CLI prints a JSON result. Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | Processed, or skipped as a duplicate |
| `1` | Failed; input routed to `_failed/` |
| `2` | Input JSON could not be read |

From Python:

```python
import ingest
result = ingest.process_email(email_dict, "/path/to/vault")
```

The input JSON contract, frontmatter fields and naming rules are in
[raw/rocketbook/_processor/README.md](raw/rocketbook/_processor/README.md).

## Tests

```bash
python -m pip install pytest
python -m pytest raw/rocketbook/_processor/tests -v
```

## Limits

- No mail trigger, polling or git commit. A caller must build the email
  JSON and run the CLI.
- PDF page counts use a byte scan. A PDF whose page tree is in a
  compressed object stream can count low.
- The footer cut in transcriptions is a best guess at Rocketbook's
  email format.
