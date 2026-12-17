# AGENTS.md

Instructions for coding agents that work in this repo.

## What this is

A Python processor that turns one Rocketbook scan email (JSON) into
Markdown notes under `<vault>/raw/rocketbook/`. All code is in
`raw/rocketbook/_processor/`. Read its `README.md` before you change
behavior. It is the reference for the input contract and the rules.

## Rules

- Use the Python standard library only in `ingest.py` and `cli.py`. Do
  not add runtime dependencies. `pytest` is the only test dependency.
- Keep the processor one-way and local. Do not add network calls, mail
  access, or git commands.
- Write only inside `<vault>/raw/rocketbook/`. Keep the
  `_ensure_inside` check on every path you write.
- Work test-first. Add or change a test in `tests/test_ingest.py`, see it
  fail, then change the code.
- Make the smallest change that fixes the root cause. No unrelated
  refactors.
- Update `raw/rocketbook/_processor/README.md` when you change behavior,
  the input contract, or the output.

## Contracts you must not break

Other tools and the vault depend on these. A change to any of them is a
breaking change. Ask the owner first.

- **Frontmatter fields and order:** `title`, `source` (`"rocketbook"`),
  `date` (UTC ISO 8601), `tags` (always has `rocketbook`), `file`,
  `transcribed`, `bundle`, `bundle_pages`, `hash` (`sha256:<hex>`),
  `email_subject`.
- **Note body:** `![[<scan file>]]`, then the transcription if there is
  one.
- **Routing folders:** `_inbox/` (write-once originals and
  `ingest-log.md`), `YYYY/MM/` (single-page scans), `_bundles/`
  (multi-page PDFs), `_failed/` (input, attachment copies and
  `.error.json`), `_processor/` (code and `processed-hashes.json`).
- **Dedup:** SHA256 of the scan file. The store is rebuilt from
  `_inbox/` if it is missing or bad.
- **CLI exit codes:** `0` processed or duplicate, `1` failed, `2` bad
  input JSON.
- **Filenames:** kebab-case, letters, digits and hyphens, 80 characters
  max, `-1`, `-2` on collision.

## Run the checks

From the repo root:

```bash
python -m pytest raw/rocketbook/_processor/tests -v
python -m pylint raw/rocketbook/_processor
npx markdownlint-cli2 "**/*.md"
```

All tests must pass before you commit. CI
(`.github/workflows/ci.yml`) runs the same checks on every push and pull
request to `main`.

## Commits

- Use Conventional Commits (`feat:`, `fix:`, `test:`, `docs:`).
- Do not force-push, rewrite history, or delete branches.
