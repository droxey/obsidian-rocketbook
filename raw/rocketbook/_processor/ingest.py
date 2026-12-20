"""Rocketbook to Obsidian ingest: turn one scan email into Markdown notes.

One-way and local only. Input is a JSON description of an email whose
attachments are already on disk (or inline as base64). Output is files
under ``<vault>/raw/rocketbook/``:

- ``_inbox/``    write-once originals plus ``ingest-log.md``
- ``YYYY/MM/``   one note per scan, with the scan asset beside it
- ``_bundles/``  notes and assets for multi-page PDF bundles
- ``_failed/``   inputs that could not be processed, with ``.error.json``

Python standard library only.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections import namedtuple
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

SCAN_EXTS = (".pdf", ".jpg", ".jpeg", ".gif")
OCR_EXTS = (".pdf", ".jpg", ".jpeg")
TRANSCRIPT_EXT = ".txt"
TRANSCRIPT_SUFFIX = "-transcription-beta"
MAX_NAME = 80
STORE_VERSION = 1

TAG_RE = re.compile(r"\[(.+?)\]")
SMART_TITLE_RE = re.compile(r"##\s*(.+?)\s*##")
TIMESTAMP_PREFIX_RE = re.compile(
    r"^\s*(?:rocketbook\s*)?"
    r"\d{4}-\d{2}-\d{2}"
    r"(?:[ T_]\d{1,2}[.:]?\d{2}(?:[.:]?\d{2})?)?"
    r"\s*[-_]?\s*",
    re.IGNORECASE,
)
FOOTER_RE = re.compile(
    r"^\s*(?:--\s*|sent (?:from|via|with) .*rocketbook.*|.*getrocketbook\.com.*)$",
    re.IGNORECASE,
)

# An open checkbox line: optional indent and list marker, then "[ ]" or a
# ballot box, then the task text. Checked boxes are left alone.
OPEN_CHECKBOX_RE = re.compile(r"^(\s*)(?:[-*+]\s+)?(?:\[ \]|[\u2610\u25a1])\s+(\S.*)$")


Ctx = namedtuple("Ctx", "vault_root email when ocr_cmd single workbench_tasks")


class IngestError(Exception):
    """An input that cannot be processed and goes to _failed/."""


# --------------------------------------------------------------------------
# Paths and small helpers
# --------------------------------------------------------------------------

def rocketbook_root(vault_root):
    """Return <vault>/raw/rocketbook."""
    return Path(vault_root) / "raw" / "rocketbook"


def default_store_path(vault_root):
    """Return the path of the SHA256 dedup store."""
    return rocketbook_root(vault_root) / "_processor" / "processed-hashes.json"


def _utc_now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ensure_inside(path, root):
    """Raise IngestError if path resolves outside root."""
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(Path(root).resolve()):
        raise IngestError(f"refusing to write outside {root}: {path}")
    return resolved


def append_log(vault_root, action, detail):
    """Append one line to _inbox/ingest-log.md."""
    log_path = rocketbook_root(vault_root) / "_inbox" / "ingest-log.md"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    new = not log_path.exists()
    with open(log_path, "a", encoding="utf-8") as handle:
        if new:
            handle.write("# Rocketbook ingest log\n\n")
        handle.write(f"- {_iso(_utc_now())} | {action} | {detail}\n")


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def sanitize_filename(title, dest_dir=None, exts=(".md",)):
    """Kebab-case a title for use as a file stem.

    Keeps letters, digits and hyphens, caps length at 80, and, when
    dest_dir is given, adds -1, -2, ... until no file with any of exts
    exists. Returns "" when nothing usable is left.
    """
    if isinstance(exts, str):
        exts = (exts,)
    name = re.sub(r"[\s_/\\.]+", "-", title or "")
    name = re.sub(r"[^A-Za-z0-9-]", "", name)
    name = re.sub(r"-{2,}", "-", name).strip("-")
    name = name[:MAX_NAME].rstrip("-")
    if not name or dest_dir is None:
        return name
    dest_dir = Path(dest_dir)
    candidate, counter = name, 0
    while any((dest_dir / f"{candidate}{ext}").exists() for ext in exts):
        counter += 1
        suffix = f"-{counter}"
        candidate = name[:MAX_NAME - len(suffix)].rstrip("-") + suffix
    return candidate


def _clean_title(text):
    if not text:
        return None
    smart = SMART_TITLE_RE.search(text)
    if smart:
        text = smart.group(1)
    text = TAG_RE.sub(" ", text)
    text = text.replace("#", " ")
    text = TIMESTAMP_PREFIX_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" -_")
    return text or None


def parse_smart_title(subject, filename):
    """Return the Smart Title from the subject, else the filename stem.

    Strips ``## ##`` markers, ``[Tag]`` blocks and a leading timestamp.
    Returns None when neither source has a title left.
    """
    title = _clean_title(subject)
    if title:
        return title
    stem = Path(filename).stem if filename else ""
    return _clean_title(stem)


def parse_smart_tags(subject, filename):
    """Return lowercase tags from [Tag] blocks in subject and filename.

    Whitespace inside a tag becomes a hyphen so Obsidian reads it as one
    tag. Order is kept; duplicates and "rocketbook" are dropped.
    """
    tags = []
    for text in (subject or "", Path(filename).stem if filename else ""):
        for raw in TAG_RE.findall(text):
            tag = re.sub(r"\s+", "-", raw.strip().lower()).replace("#", "")
            if tag and tag != "rocketbook" and tag not in tags:
                tags.append(tag)
    return tags


def parse_email_date(value):
    """Parse an RFC 2822 or ISO 8601 date into an aware UTC datetime."""
    if not value or not isinstance(value, str):
        raise IngestError("missing email date")
    parsed = None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise IngestError(f"unparseable email date: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_frontmatter(text):
    """Parse the flat frontmatter that write_note produces."""
    data = {}
    for line in text.splitlines():
        if not line.strip() or ":" not in line:
            continue
        key, _, raw = line.partition(":")
        raw = raw.strip()
        try:
            data[key.strip()] = json.loads(raw)
        except ValueError:
            data[key.strip()] = raw
    return data


# --------------------------------------------------------------------------
# Hashing and the dedup store
# --------------------------------------------------------------------------

def compute_file_hash(path):
    """Return "sha256:<hex>" for a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def load_hash_store(path):
    """Load the store. Raises OSError or ValueError if missing or bad."""
    with open(path, encoding="utf-8") as handle:
        store = json.load(handle)
    if not isinstance(store, dict) or not isinstance(store.get("hashes"), dict):
        raise ValueError("hash store has no 'hashes' object")
    return store


def save_hash_store(path, store):
    """Write the store atomically (temp file in same dir, then replace)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hashes-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(store, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def rebuild_hash_store(inbox_dir):
    """Rebuild the store by hashing every scan original in _inbox/."""
    store = {"version": STORE_VERSION, "hashes": {}}
    inbox_dir = Path(inbox_dir)
    if not inbox_dir.is_dir():
        return store
    for path in sorted(inbox_dir.iterdir()):
        if path.is_file() and path.suffix.lower() in SCAN_EXTS:
            store["hashes"].setdefault(compute_file_hash(path), {
                "inbox": path.name,
                "rebuilt": True,
            })
    return store


def load_or_rebuild_store(vault_root):
    """Load the store, rebuilding from _inbox/ if missing or unreadable."""
    path = default_store_path(vault_root)
    try:
        return load_hash_store(path)
    except (OSError, ValueError) as exc:
        store = rebuild_hash_store(rocketbook_root(vault_root) / "_inbox")
        save_hash_store(path, store)
        if isinstance(exc, FileNotFoundError) and not store["hashes"]:
            append_log(vault_root, "store created", path.name)
        else:
            append_log(vault_root, "store rebuilt",
                       f"{len(store['hashes'])} hashes from _inbox ({type(exc).__name__})")
        return store


# --------------------------------------------------------------------------
# Transcription and PDF pages
# --------------------------------------------------------------------------

def _clean_transcript(text):
    """Drop boilerplate: everything from the first footer line on."""
    kept = []
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        if FOOTER_RE.match(line):
            break
        kept.append(line.rstrip())
    cleaned = "\n".join(kept).strip()
    return cleaned or None


def stable_uuid7(when, scan_hash, number):
    """Return a UUIDv7 that is the same for the same scan and task number.

    The 48-bit time is the scan time in Unix milliseconds. The 74 other
    bits come from SHA256 of the scan hash and the task number, so a
    re-ingest of the same scan gives the same ids.
    """
    millis = int(when.timestamp() * 1000) & ((1 << 48) - 1)
    digest = hashlib.sha256(f"{scan_hash}:{number}".encode()).digest()
    rand = int.from_bytes(digest[:10], "big")
    rand_a = rand >> 68 & 0xFFF
    rand_b = rand & ((1 << 62) - 1)
    value = millis << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    return str(uuid.UUID(int=value))


def to_workbench_tasks(text, when, scan_hash):
    """Turn open checkbox lines into Workbench capture lines.

    ``- [ ] Call Sam`` becomes
    ``- [ ] Call Sam [id:: <uuidv7>] [source:: rocketbook] [source-ref:: <date>]``.
    The id comes from ``stable_uuid7`` (scan time, scan hash, task number)
    and the date is the scan's UTC date. Checked boxes, empty boxes, lines
    that already have ``[source::`` and all other lines are kept as they
    are. Returns None for no text.
    """
    if text is None:
        return None
    ref = f"[source:: rocketbook] [source-ref:: {when:%Y-%m-%d}]"
    lines = []
    number = 0
    for line in text.split("\n"):
        match = OPEN_CHECKBOX_RE.match(line)
        if match and "[source::" not in line:
            indent, task = match.groups()
            task_id = stable_uuid7(when, scan_hash, number)
            number += 1
            line = f"{indent}- [ ] {task.rstrip()} [id:: {task_id}] {ref}"
        lines.append(line)
    return "\n".join(lines)


def _ocr_argv(ocr_cmd, scan_path):
    """Put the scan path where ``{}`` is, or at the end."""
    argv = [str(scan_path) if arg == "{}" else arg for arg in ocr_cmd]
    return argv if "{}" in ocr_cmd else argv + [str(scan_path)]


def extract_transcription(txt_path, body_text, ocr_cmd=None, scan_path=None):
    """Return transcription text, or None.

    Order: .txt attachment, then email body, then OCR on the scan
    (PDF/JPG only). ``ocr_cmd`` is an argv list; a ``{}`` item is replaced
    by the scan path, else the path is appended. Its stdout is the text.
    """
    if txt_path:
        text = Path(txt_path).read_text(encoding="utf-8", errors="replace")
        cleaned = _clean_transcript(text)
        if cleaned:
            return cleaned
    cleaned = _clean_transcript(body_text)
    if cleaned:
        return cleaned
    if ocr_cmd and scan_path and Path(scan_path).suffix.lower() in OCR_EXTS:
        try:
            proc = subprocess.run(
                _ocr_argv(ocr_cmd, scan_path),
                capture_output=True, text=True, timeout=120, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode == 0:
            return _clean_transcript(proc.stdout)
    return None


def get_pdf_page_count(path):
    """Count pages in a PDF with the standard library only.

    Counts ``/Type /Page`` objects; falls back to the largest ``/Count``.
    Returns at least 1. PDFs whose page tree sits in compressed object
    streams can undercount.
    """
    data = Path(path).read_bytes()
    pages = len(re.findall(rb"/Type\s*/Page(?![A-Za-z])", data))
    if pages:
        return pages
    counts = [int(c) for c in re.findall(rb"/Count\s+(\d+)", data)]
    return max(counts) if counts else 1


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

def _copy_exclusive(src, dest):
    """Copy src to dest; fail if dest exists (write-once)."""
    with open(src, "rb") as reader, open(dest, "xb") as writer:
        shutil.copyfileobj(reader, writer)


def save_to_inbox(attachments, inbox_dir, date_str):
    """Copy originals into _inbox/ as ``<date_str>-<name><ext>``.

    Write-once: an existing file with the same content is reused, never
    rewritten. Returns the inbox paths in input order.
    """
    inbox_dir = Path(inbox_dir)
    inbox_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for item in attachments:
        src = Path(item["path"])
        ext = Path(item["filename"]).suffix.lower()
        stem = sanitize_filename(Path(item["filename"]).stem) or "scan"
        base = f"{date_str}-{stem}"
        src_hash = compute_file_hash(src)
        candidate, counter = base, 0
        while True:
            dest = inbox_dir / f"{candidate}{ext}"
            if not dest.exists():
                _ensure_inside(dest, inbox_dir)
                _copy_exclusive(src, dest)
                break
            if compute_file_hash(dest) == src_hash:
                break
            counter += 1
            candidate = f"{base}-{counter}"
        saved.append(dest)
    return saved


def _frontmatter(data):
    lines = ["---"]
    for key, value in data.items():
        if key == "date":
            lines.append(f"date: {value}")
        else:
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def write_note(parsed_data, dest_dir, vault_root):
    """Copy the scan asset and write the note into dest_dir.

    On error, anything this call wrote is moved to _failed/ and the
    error is re-raised as IngestError. Returns the note path.
    """
    root = rocketbook_root(vault_root)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    _ensure_inside(dest_dir, root)
    ext = parsed_data["ext"]
    stem = sanitize_filename(parsed_data["title"], dest_dir, (".md", ext))
    if not stem:
        stem = sanitize_filename(parsed_data["fallback_title"], dest_dir, (".md", ext))
    asset = dest_dir / f"{stem}{ext}"
    note = dest_dir / f"{stem}.md"
    written = []
    try:
        _copy_exclusive(parsed_data["scan_path"], asset)
        written.append(asset)
        front = _frontmatter({
            "title": parsed_data["title"],
            "source": "rocketbook",
            "date": parsed_data["date"],
            "tags": ["rocketbook"] + parsed_data["tags"],
            "file": asset.name,
            "transcribed": bool(parsed_data["transcription"]),
            "bundle": parsed_data["bundle"],
            "bundle_pages": parsed_data["bundle_pages"],
            "hash": parsed_data["hash"],
            "email_subject": parsed_data["subject"],
        })
        body = f"![[{asset.name}]]\n"
        if parsed_data["transcription"]:
            body += f"\n{parsed_data['transcription']}\n"
        with open(note, "x", encoding="utf-8") as handle:
            handle.write(front + "\n" + body)
        written.append(note)
    except (OSError, ValueError) as exc:
        failed = root / "_failed"
        failed.mkdir(parents=True, exist_ok=True)
        for path in written:
            if path.exists():
                shutil.move(str(path), failed / path.name)
        raise IngestError(f"partial write of {stem}: {exc}") from exc
    return note


def handle_failure(input_data, error_msg, failed_dir):
    """Copy what we have into _failed/ and write an .error.json sidecar."""
    failed_dir = Path(failed_dir)
    failed_dir.mkdir(parents=True, exist_ok=True)
    now = _utc_now()
    label = sanitize_filename(str(input_data.get("message_id") or "")) \
        or sanitize_filename(str(input_data.get("subject") or "")) or "email"
    base = f"{now:%Y-%m-%dT%H%M%S}-{label[:40]}"
    stem = sanitize_filename(base, failed_dir, (".error.json",)) or "email"
    artifacts = []
    for item in input_data.get("attachments") or []:
        src = Path(str(item.get("path", "")))
        if src.is_file():
            name = sanitize_filename(Path(str(item.get("filename", src.name))).stem) or "file"
            dest = failed_dir / f"{stem}-{name}{src.suffix.lower()}"
            if not dest.exists():
                shutil.copyfile(src, dest)
                artifacts.append(dest.name)
    with open(failed_dir / f"{stem}.input.json", "w", encoding="utf-8") as handle:
        json.dump(input_data, handle, indent=2, default=str)
    error_path = failed_dir / f"{stem}.error.json"
    with open(error_path, "w", encoding="utf-8") as handle:
        json.dump({
            "error": error_msg,
            "timestamp": _iso(now),
            "email_subject": input_data.get("subject"),
            "message_id": input_data.get("message_id"),
            "artifacts": artifacts,
        }, handle, indent=2)
    return error_path


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

def _materialize(attachments, workdir):
    """Return attachments with a real ``path``; decode base64 into workdir."""
    out = []
    for item in attachments:
        if not isinstance(item, dict) or not item.get("filename"):
            raise IngestError("attachment without a filename")
        if item.get("path"):
            path = Path(item["path"])
            if not path.is_file():
                raise IngestError(f"attachment file not found: {path}")
        elif item.get("content_base64"):
            safe = sanitize_filename(Path(item["filename"]).stem) or "file"
            path = Path(workdir) / f"{len(out)}-{safe}{Path(item['filename']).suffix.lower()}"
            path.write_bytes(base64.b64decode(item["content_base64"]))
        else:
            raise IngestError(f"attachment {item['filename']!r} has no path or content")
        out.append({"filename": item["filename"], "path": str(path)})
    return out


def _transcript_stem(filename):
    """Return the scan stem a .txt belongs to.

    Rocketbook names it ``<stem>-transcription-beta.txt``; ``<stem>.txt``
    also pairs.
    """
    stem = Path(filename).stem
    if stem.lower().endswith(TRANSCRIPT_SUFFIX):
        return stem[:-len(TRANSCRIPT_SUFFIX)]
    return stem


def _pair_transcripts(scans, txts):
    """Map each scan to a .txt: same stem first, else the only .txt."""
    by_stem = {_transcript_stem(t["filename"]): t for t in txts}
    pairs = []
    for scan in scans:
        txt = by_stem.get(Path(scan["filename"]).stem)
        if txt is None and len(scans) == 1 and len(txts) == 1:
            txt = txts[0]
        pairs.append((scan, txt))
    return pairs


def _note_data(ctx, scan, scan_hash, originals, has_txt):
    """Build the dict that write_note needs for one scan."""
    email, when = ctx.email, ctx.when
    ext = Path(scan["filename"]).suffix.lower()
    fallback = f"rocketbook-scan-{when:%Y-%m-%d-%H%M}"
    pages = get_pdf_page_count(originals[0]) if ext == ".pdf" else 1
    root = rocketbook_root(ctx.vault_root)
    dest = root / "_bundles" if pages > 1 else root / f"{when:%Y}" / f"{when:%m}"
    transcription = extract_transcription(
        originals[1] if has_txt else None,
        email.get("body_text") if ctx.single else None,
        ctx.ocr_cmd, originals[0])
    if ctx.workbench_tasks:
        transcription = to_workbench_tasks(transcription, when, scan_hash)
    data = {
        "title": parse_smart_title(email.get("subject"), scan["filename"]) or fallback,
        "fallback_title": fallback,
        "date": _iso(when),
        "tags": parse_smart_tags(email.get("subject"), scan["filename"]),
        "ext": ext,
        "scan_path": originals[0],
        "transcription": transcription,
        "bundle": pages > 1,
        "bundle_pages": pages,
        "hash": scan_hash,
        "subject": email.get("subject") or "",
    }
    return data, dest


def _process_scan(ctx, scan, txt, store):
    """Process one scan attachment. Returns a result dict."""
    vault_root, email, when = ctx.vault_root, ctx.email, ctx.when
    root = rocketbook_root(vault_root)
    scan_hash = compute_file_hash(scan["path"])
    if scan_hash in store["hashes"]:
        append_log(vault_root, "duplicate", f"{scan_hash} | {scan['filename']}")
        return {"status": "duplicate", "hash": scan_hash, "filename": scan["filename"]}

    originals = save_to_inbox([scan] + ([txt] if txt else []),
                              root / "_inbox", when.strftime("%Y-%m-%dT%H%M%S"))
    data, dest = _note_data(ctx, scan, scan_hash, originals, bool(txt))
    note = write_note(data, dest, vault_root)
    rel = note.relative_to(root).as_posix()
    store["hashes"][scan_hash] = {
        "note": rel,
        "inbox": originals[0].name,
        "message_id": email.get("message_id"),
        "processed_at": _iso(_utc_now()),
    }
    save_hash_store(default_store_path(vault_root), store)
    append_log(vault_root, "processed", f"{scan_hash} | {rel}")
    return {"status": "processed", "hash": scan_hash, "note": rel,
            "transcribed": bool(data["transcription"]), "bundle": data["bundle"]}


def _prepare(email, workdir):
    """Validate the email. Returns (date, scans, txts) or raises IngestError."""
    when = parse_email_date(email.get("date"))
    attachments = _materialize(email.get("attachments") or [], workdir)
    scans = [a for a in attachments if Path(a["filename"]).suffix.lower() in SCAN_EXTS]
    txts = [a for a in attachments if Path(a["filename"]).suffix.lower() == TRANSCRIPT_EXT]
    if not scans:
        raise IngestError("no scan attachment (PDF, JPG or GIF)")
    return when, scans, txts


def _fail(vault_root, email, exc):
    """Route an email to _failed/ and log it. Returns the error path."""
    root = rocketbook_root(vault_root)
    error_path = handle_failure(email, str(exc), root / "_failed")
    append_log(vault_root, "failed", f"{exc} | {error_path.name}")
    return error_path.relative_to(root).as_posix()


def _ensure_dirs(vault_root):
    """Create the raw/rocketbook/ working folders."""
    for sub in ("_inbox", "_failed", "_bundles", "_processor"):
        (rocketbook_root(vault_root) / sub).mkdir(parents=True, exist_ok=True)


def _overall_status(items):
    """processed if any scan was processed, duplicate if all were, else failed."""
    statuses = {item["status"] for item in items}
    if "processed" in statuses:
        return "processed"
    if statuses == {"duplicate"}:
        return "duplicate"
    return "failed"


def process_email(input_json, vault_root, ocr_cmd=None, workbench_tasks=False):
    """Process one scan email. Returns a result dict with a ``status``.

    status is "processed" if any scan became a note, "duplicate" if every
    scan was already ingested, "failed" otherwise. With
    ``workbench_tasks=True``, open checkbox lines in the transcription get
    Workbench provenance (see ``to_workbench_tasks``).
    """
    email = json.loads(input_json) if isinstance(input_json, str) else dict(input_json)
    _ensure_dirs(vault_root)

    with tempfile.TemporaryDirectory(prefix="rb-ingest-") as workdir:
        try:
            when, scans, txts = _prepare(email, workdir)
        except (IngestError, ValueError) as exc:
            return {"status": "failed", "error": str(exc),
                    "error_file": _fail(vault_root, email, exc)}

        store = load_or_rebuild_store(vault_root)
        ctx = Ctx(vault_root, email, when, ocr_cmd, len(scans) == 1, workbench_tasks)
        items = []
        for scan, txt in _pair_transcripts(scans, txts):
            try:
                items.append(_process_scan(ctx, scan, txt, store))
            except IngestError as exc:
                _fail(vault_root, email, exc)
                items.append({"status": "failed", "error": str(exc),
                              "filename": scan["filename"]})

    return {"status": _overall_status(items), "items": items}
