"""Tests for the Rocketbook to Obsidian ingest processor.

Tests 1-10 follow the implementation plan. The extra tests at the end
cover spec cases the plan did not list (JPG embed, tag-only fallback,
filename safety, collisions, CLI).
"""

import base64
import json
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

PROCESSOR_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROCESSOR_DIR))

import ingest  # noqa: E402  pylint: disable=wrong-import-position

FIXTURES = Path(__file__).resolve().parent / "fixtures"
DATE = "Sun, 02 Aug 2026 10:30:10 +0000"


def make_email(tmp_path, subject, files=(), *, body="", date=DATE,  # pylint: disable=too-many-arguments
               message_id="<scan-1@getrocketbook.com>"):
    """Build an input dict. files is a list of (fixture, attachment name)."""
    staging = tmp_path / "staging" / message_id.strip("<>").replace("@", "_")
    staging.mkdir(parents=True, exist_ok=True)
    attachments = []
    for fixture, name in files:
        dest = staging / name
        shutil.copyfile(FIXTURES / fixture, dest)
        attachments.append({"filename": name, "path": str(dest)})
    return {
        "message_id": message_id,
        "subject": subject,
        "date": date,
        "from": "scans@getrocketbook.com",
        "body_text": body,
        "attachments": attachments,
    }


def read_note(path):
    """Return (frontmatter dict, body) for a note written by ingest."""
    text = Path(path).read_text(encoding="utf-8")
    assert text.startswith("---\n")
    _, fm_text, body = text.split("---\n", 2)
    return ingest.parse_frontmatter(fm_text), body


@pytest.fixture(name="vault")
def vault_fixture(tmp_path):
    """Empty vault root."""
    root = tmp_path / "vault"
    root.mkdir()
    return root


def rb(vault):
    """raw/rocketbook under the vault."""
    return vault / "raw" / "rocketbook"


# 1
def test_single_scan_with_transcription(tmp_path, vault):
    """PDF + TXT becomes a note in YYYY/MM with correct frontmatter."""
    email = make_email(tmp_path, "Water Table [Biology]", [
        ("sample.pdf", "Water Table [Biology].pdf"),
        ("sample.txt", "Water Table [Biology].txt"),
    ])
    result = ingest.process_email(email, vault)
    assert result["status"] == "processed"
    note = rb(vault) / "2026" / "08" / "Water-Table.md"
    asset = rb(vault) / "2026" / "08" / "Water-Table.pdf"
    assert note.exists() and asset.exists()
    assert asset.read_bytes() == (FIXTURES / "sample.pdf").read_bytes()
    fm, body = read_note(note)
    assert fm["title"] == "Water Table"
    assert fm["source"] == "rocketbook"
    assert fm["date"] == "2026-08-02T10:30:10Z"
    assert fm["file"] == "Water-Table.pdf"
    assert fm["transcribed"] is True
    assert fm["bundle"] is False
    assert fm["bundle_pages"] == 1
    assert fm["hash"].startswith("sha256:")
    assert fm["email_subject"] == "Water Table [Biology]"
    assert "![[Water-Table.pdf]]" in body
    assert "upper surface of saturated ground" in body


# 2
def test_originals_preserved_in_inbox(tmp_path, vault):
    """Originals land in _inbox/ unchanged and are never rewritten."""
    email = make_email(tmp_path, "Water Table [Biology]", [
        ("sample.pdf", "Water Table [Biology].pdf"),
        ("sample.txt", "Water Table [Biology].txt"),
    ])
    ingest.process_email(email, vault)
    inbox = rb(vault) / "_inbox"
    originals = sorted(p for p in inbox.iterdir() if p.name != "ingest-log.md")
    assert [p.suffix for p in originals] == [".pdf", ".txt"]
    for path in originals:
        assert path.name.startswith("2026-08-02T103010-")
    pdf = next(p for p in originals if p.suffix == ".pdf")
    txt = next(p for p in originals if p.suffix == ".txt")
    assert pdf.read_bytes() == (FIXTURES / "sample.pdf").read_bytes()
    assert txt.read_bytes() == (FIXTURES / "sample.txt").read_bytes()
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in originals}
    ingest.process_email(email, vault)  # re-run must not touch originals
    for path, (mtime, data) in before.items():
        assert path.stat().st_mtime_ns == mtime
        assert path.read_bytes() == data


# 3
def test_smart_title_parsing(tmp_path, vault):
    """## Title ## and subject text give the right title and filename."""
    assert ingest.parse_smart_title("## Water Table ##", "x.pdf") == "Water Table"
    assert ingest.parse_smart_title("Water Table [Biology]", "x.pdf") == "Water Table"
    assert ingest.parse_smart_title(
        "2026-08-02 10.30.10 Water Table [Biology]", "x.pdf") == "Water Table"
    assert ingest.parse_smart_title("", "Water Table [Biology].pdf") == "Water Table"
    assert ingest.parse_smart_title("", "2026-08-02 10.30.10.pdf") is None
    email = make_email(tmp_path, "## Water Table ##", [
        ("sample.pdf", "scan.pdf"), ("sample.txt", "scan.txt")])
    ingest.process_email(email, vault)
    note = rb(vault) / "2026" / "08" / "Water-Table.md"
    fm, _ = read_note(note)
    assert fm["title"] == "Water Table"


# 4
def test_smart_tag_parsing(tmp_path, vault):
    """[Tag] blocks become lowercase frontmatter tags."""
    assert ingest.parse_smart_tags(
        "Water Table [Biology]", "Water Table [Field Notes].pdf") == [
            "biology", "field-notes"]
    email = make_email(tmp_path, "Water Table [Biology]", [
        ("sample.pdf", "Water Table [Biology].pdf")])
    ingest.process_email(email, vault)
    fm, _ = read_note(rb(vault) / "2026" / "08" / "Water-Table.md")
    assert fm["tags"] == ["rocketbook", "biology"]


# 5
def test_duplicate_rejection(tmp_path, vault):
    """The same scan sent twice gives one note and a duplicate log line."""
    first = make_email(tmp_path, "Water Table [Biology]", [
        ("sample.pdf", "Water Table [Biology].pdf")])
    second = make_email(tmp_path, "Water Table again", [
        ("sample.pdf", "Water Table again.pdf")],
        message_id="<scan-2@getrocketbook.com>")
    assert ingest.process_email(first, vault)["status"] == "processed"
    result = ingest.process_email(second, vault)
    assert result["status"] == "duplicate"
    notes = list((rb(vault) / "2026" / "08").glob("*.md"))
    assert len(notes) == 1
    log = (rb(vault) / "_inbox" / "ingest-log.md").read_text(encoding="utf-8")
    assert "duplicate" in log


# 6
def test_no_transcription(tmp_path, vault):
    """No .txt, body or OCR gives transcribed: false and an embed-only body."""
    email = make_email(tmp_path, "Water Table", [("sample.pdf", "Water Table.pdf")])
    ingest.process_email(email, vault)  # no ocr_cmd: OCR not available
    fm, body = read_note(rb(vault) / "2026" / "08" / "Water-Table.md")
    assert fm["transcribed"] is False
    assert body.strip() == "![[Water-Table.pdf]]"
    # GIF never gets OCR, even when an OCR command is configured
    gif = make_email(tmp_path, "Doodle", [("sample.gif", "Doodle.gif")],
                     message_id="<scan-3@getrocketbook.com>")
    ingest.process_email(gif, vault, ocr_cmd=["false"])
    fm, body = read_note(rb(vault) / "2026" / "08" / "Doodle.md")
    assert fm["transcribed"] is False
    assert body.strip() == "![[Doodle.gif]]"


# 7
def test_bundle_handling(tmp_path, vault):
    """A multi-page PDF goes to _bundles/ with bundle: true and page count."""
    email = make_email(tmp_path, "Lab Week [Biology]", [
        ("sample-bundle.pdf", "Lab Week [Biology].pdf")])
    result = ingest.process_email(email, vault)
    assert result["status"] == "processed"
    note = rb(vault) / "_bundles" / "Lab-Week.md"
    assert note.exists()
    assert (rb(vault) / "_bundles" / "Lab-Week.pdf").exists()
    assert not (rb(vault) / "2026" / "08" / "Lab-Week.md").exists()
    fm, _ = read_note(note)
    assert fm["bundle"] is True
    assert fm["bundle_pages"] == 3
    assert ingest.get_pdf_page_count(FIXTURES / "sample-bundle.pdf") == 3


# 8
def test_failure_routing(tmp_path, vault):
    """No attachment or a bad date goes to _failed/ with .error.json."""
    email = make_email(tmp_path, "No scan here", [])
    result = ingest.process_email(email, vault)
    assert result["status"] == "failed"
    errors = list((rb(vault) / "_failed").glob("*.error.json"))
    assert len(errors) == 1
    data = json.loads(errors[0].read_text(encoding="utf-8"))
    assert "attachment" in data["error"]
    assert data["email_subject"] == "No scan here"
    assert data["timestamp"]
    bad_date = make_email(tmp_path, "Water Table", [("sample.pdf", "a.pdf")],
                          date="not a date",
                          message_id="<scan-4@getrocketbook.com>")
    assert ingest.process_email(bad_date, vault)["status"] == "failed"
    assert len(list((rb(vault) / "_failed").glob("*.error.json"))) == 2
    assert not (rb(vault) / "2026").exists()


# 9
def test_idempotency(tmp_path, vault):
    """Processing the same email twice changes nothing the second time."""
    email = make_email(tmp_path, "Water Table [Biology]", [
        ("sample.pdf", "Water Table [Biology].pdf"),
        ("sample.txt", "Water Table [Biology].txt")])
    ingest.process_email(email, vault)  # e.g. webhook
    snapshot = sorted(str(p.relative_to(vault)) for p in vault.rglob("*")
                      if p.is_file() and p.name != "ingest-log.md")
    result = ingest.process_email(email, vault)  # e.g. cron poll
    assert result["status"] == "duplicate"
    after = sorted(str(p.relative_to(vault)) for p in vault.rglob("*")
                   if p.is_file() and p.name != "ingest-log.md")
    assert after == snapshot
    store = ingest.load_hash_store(ingest.default_store_path(vault))
    assert len(store["hashes"]) == 1


# 10
def test_hash_store_rebuild(tmp_path, vault):
    """A missing or corrupt store is rebuilt from _inbox/."""
    email = make_email(tmp_path, "Water Table [Biology]", [
        ("sample.pdf", "Water Table [Biology].pdf")])
    ingest.process_email(email, vault)
    store_path = ingest.default_store_path(vault)
    original = ingest.load_hash_store(store_path)
    store_path.unlink()
    result = ingest.process_email(email, vault)
    assert result["status"] == "duplicate"
    rebuilt = ingest.load_hash_store(store_path)
    assert set(rebuilt["hashes"]) == set(original["hashes"])
    assert len(list((rb(vault) / "2026" / "08").glob("*.md"))) == 1
    # corrupt store is rebuilt the same way
    store_path.write_text("{not json", encoding="utf-8")
    assert ingest.process_email(email, vault)["status"] == "duplicate"
    log = (rb(vault) / "_inbox" / "ingest-log.md").read_text(encoding="utf-8")
    assert "rebuilt" in log


# Extra: spec test 8
def test_jpg_embeds_as_image(tmp_path, vault):
    """A JPG scan is embedded as an image."""
    email = make_email(tmp_path, "Sketch", [("sample.jpg", "Sketch.jpg")])
    ingest.process_email(email, vault)
    fm, body = read_note(rb(vault) / "2026" / "08" / "Sketch.md")
    assert fm["file"] == "Sketch.jpg"
    assert "![[Sketch.jpg]]" in body
    assert fm["bundle"] is False


# Extra: spec test 7
def test_tag_only_falls_back_to_timestamp_title(tmp_path, vault):
    """Timestamp-only name with a tag uses the fallback title."""
    email = make_email(tmp_path, "2026-08-02 10.30.10 [Work]", [
        ("sample.pdf", "2026-08-02 10.30.10 [Work].pdf")])
    ingest.process_email(email, vault)
    note = rb(vault) / "2026" / "08" / "rocketbook-scan-2026-08-02-1030.md"
    fm, _ = read_note(note)
    assert fm["title"] == "rocketbook-scan-2026-08-02-1030"
    assert fm["tags"] == ["rocketbook", "work"]


def test_body_transcription_used_when_no_txt(tmp_path, vault):
    """Email body is the transcription when there is no .txt."""
    body = ("Notes from the field trip.\nSoil was wet.\n\n"
            "--\nSent from the Rocketbook app\nhttps://getrocketbook.com\n")
    email = make_email(tmp_path, "Field Trip", [("sample.pdf", "Field Trip.pdf")],
                       body=body)
    ingest.process_email(email, vault)
    fm, note_body = read_note(rb(vault) / "2026" / "08" / "Field-Trip.md")
    assert fm["transcribed"] is True
    assert "Soil was wet." in note_body
    assert "getrocketbook.com" not in note_body


def test_sanitize_filename_and_collisions(tmp_path, vault):
    """Names are kebab-case, safe, capped, and get -N on collision."""
    assert ingest.sanitize_filename("Water Table") == "Water-Table"
    assert ingest.sanitize_filename("../../etc/passwd") == "etc-passwd"
    assert ingest.sanitize_filename("  !!  ") == ""
    assert len(ingest.sanitize_filename("a" * 200)) == 80
    (tmp_path / "Water-Table.md").write_text("x", encoding="utf-8")
    assert ingest.sanitize_filename("Water Table", tmp_path, ".md") == "Water-Table-1"
    first = make_email(tmp_path, "Water Table", [("sample.pdf", "a.pdf")])
    second = make_email(tmp_path, "Water Table", [("sample.jpg", "b.jpg")],
                        message_id="<scan-5@getrocketbook.com>")
    ingest.process_email(first, vault)
    ingest.process_email(second, vault)
    month = rb(vault) / "2026" / "08"
    assert (month / "Water-Table.md").exists()
    assert (month / "Water-Table-1.md").exists()
    fm, _ = read_note(month / "Water-Table-1.md")
    assert fm["file"] == "Water-Table-1.jpg"


def test_cli_reads_json_file(tmp_path, vault):
    """The CLI reads a file or stdin and sets the exit code."""
    email = make_email(tmp_path, "Water Table [Biology]", [
        ("sample.pdf", "Water Table [Biology].pdf")])
    input_path = tmp_path / "email.json"
    input_path.write_text(json.dumps(email), encoding="utf-8")
    cli = PROCESSOR_DIR / "cli.py"
    proc = subprocess.run(
        [sys.executable, str(cli), "--vault-root", str(vault),
         "--input", str(input_path)],
        capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["status"] == "processed"
    proc = subprocess.run(
        [sys.executable, str(cli), "--vault-root", str(vault)],
        input='{"subject": "x", "date": "' + DATE + '", "attachments": []}',
        capture_output=True, text=True, check=False)
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["status"] == "failed"


def test_base64_attachment_and_ocr_placeholder(tmp_path, vault):
    """content_base64 attachments work and OCR runs with {} replaced."""
    ocr = tmp_path / "fake_ocr.py"
    ocr.write_text("import sys\nprint('OCR of', sys.argv[1].rsplit('.', 1)[-1])\n",
                   encoding="utf-8")
    data = base64.b64encode((FIXTURES / "sample.jpg").read_bytes()).decode()
    email = {"subject": "Whiteboard", "date": DATE,
             "attachments": [{"filename": "Whiteboard.jpg", "content_base64": data}]}
    result = ingest.process_email(email, vault,
                                  ocr_cmd=[sys.executable, str(ocr), "{}"])
    assert result["status"] == "processed"
    fm, body = read_note(rb(vault) / "2026" / "08" / "Whiteboard.md")
    assert fm["transcribed"] is True
    assert "OCR of jpg" in body


# Workbench tasks (opt-in)

TASK_TEXT = ("Errands\n"
             "- [ ] Call Sam about the lease\n"
             "  [ ] Buy soil\n"
             "☐ Email the class\n"
             "* [ ] Fix bike\n"
             "- [x] Paid rent\n"
             "- [ ]\n"
             "- [ ] Already tagged [source:: rocketbook] [source-ref:: 2026-08-01]\n"
             "Plain line with [ ] inside\n")
REF = "[source:: rocketbook] [source-ref:: 2026-08-02]"
WHEN = datetime(2026, 8, 2, 10, 30, 10, tzinfo=timezone.utc)
SCAN_HASH = "sha256:" + "ab" * 32
TASK_RE = re.compile(r"^(\s*)- \[ \] (.+) \[id:: ([0-9a-f-]{36})\] "
                     + re.escape(REF) + "$")


def task_ids(text):
    """Return {task text: id} for every Workbench task line in text."""
    found = {}
    for line in text.splitlines():
        match = TASK_RE.match(line)
        if match:
            found[match.group(2)] = match.group(3)
    return found


def test_to_workbench_tasks_converts_open_checkboxes():
    """Open checkbox lines get an id and provenance; others stay as is."""
    out = ingest.to_workbench_tasks(TASK_TEXT, WHEN, SCAN_HASH).splitlines()
    ids = task_ids("\n".join(out))
    assert list(ids) == ["Call Sam about the lease", "Buy soil",
                         "Email the class", "Fix bike"]
    assert out == [
        "Errands",
        f"- [ ] Call Sam about the lease [id:: {ids['Call Sam about the lease']}] {REF}",
        f"  - [ ] Buy soil [id:: {ids['Buy soil']}] {REF}",
        f"- [ ] Email the class [id:: {ids['Email the class']}] {REF}",
        f"- [ ] Fix bike [id:: {ids['Fix bike']}] {REF}",
        "- [x] Paid rent",
        "- [ ]",
        "- [ ] Already tagged [source:: rocketbook] [source-ref:: 2026-08-01]",
        "Plain line with [ ] inside",
    ]
    assert ingest.to_workbench_tasks(None, WHEN, SCAN_HASH) is None


def test_workbench_task_ids_are_stable_uuidv7():
    """Ids are UUIDv7, unique per line, and the same on every run."""
    first = task_ids(ingest.to_workbench_tasks(TASK_TEXT, WHEN, SCAN_HASH))
    again = task_ids(ingest.to_workbench_tasks(TASK_TEXT, WHEN, SCAN_HASH))
    other = task_ids(ingest.to_workbench_tasks(TASK_TEXT, WHEN, "sha256:" + "cd" * 32))
    assert first == again
    assert len(set(first.values())) == len(first)
    assert not set(first.values()) & set(other.values())
    for value in first.values():
        parsed = uuid.UUID(value)
        assert str(parsed) == value
        assert parsed.version == 7
        assert parsed.variant == uuid.RFC_4122
        assert parsed.int >> 80 == int(WHEN.timestamp() * 1000)


def test_workbench_tasks_off_by_default(tmp_path, vault):
    """Without the option the transcription is written unchanged."""
    email = make_email(tmp_path, "Errands", [("sample.pdf", "Errands.pdf")],
                       body=TASK_TEXT)
    ingest.process_email(email, vault)
    _, body = read_note(rb(vault) / "2026" / "08" / "Errands.md")
    assert body == f"\n![[Errands.pdf]]\n\n{TASK_TEXT}"
    assert "[source::" not in body.split("Already tagged")[0]


def test_workbench_tasks_in_note_body(tmp_path, vault):
    """With the option, task lines use the scan date as source-ref."""
    email = make_email(tmp_path, "Errands", [("sample.pdf", "Errands.pdf")],
                       body=TASK_TEXT)
    result = ingest.process_email(email, vault, workbench_tasks=True)
    assert result["status"] == "processed"
    fm, body = read_note(rb(vault) / "2026" / "08" / "Errands.md")
    assert fm["transcribed"] is True
    assert body.startswith("\n![[Errands.pdf]]\n\nErrands\n")
    assert "Call Sam about the lease" in task_ids(body)
    assert "- [x] Paid rent\n" in body
    again = tmp_path / "vault2"
    again.mkdir()
    ingest.process_email(email, again, workbench_tasks=True)
    _, body2 = read_note(rb(again) / "2026" / "08" / "Errands.md")
    assert body2 == body


def test_cli_workbench_tasks_flag(tmp_path, vault):
    """--workbench-tasks turns the option on from the CLI."""
    email = make_email(tmp_path, "Errands", [("sample.pdf", "Errands.pdf")],
                       body=TASK_TEXT)
    input_path = tmp_path / "email.json"
    input_path.write_text(json.dumps(email), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(PROCESSOR_DIR / "cli.py"), "--vault-root", str(vault),
         "--input", str(input_path), "--workbench-tasks"],
        capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    _, body = read_note(rb(vault) / "2026" / "08" / "Errands.md")
    assert "Fix bike" in task_ids(body)


# Transcription pairing. Rocketbook may name the transcription
# "<scan stem>-transcription-beta.txt" (seen in open-source parsers).

def add_text(email, name, text):
    """Add a .txt attachment with the given text to the email."""
    staging = Path(email["attachments"][0]["path"]).parent
    path = staging / name
    path.write_text(text, encoding="utf-8")
    email["attachments"].append({"filename": name, "path": str(path)})


def test_single_scan_pairs_transcription_beta_name(tmp_path, vault):
    """A scan pairs with its <stem>-transcription-beta.txt."""
    email = make_email(tmp_path, "", [("sample.pdf", "Notes.pdf")])
    add_text(email, "Notes-transcription-beta.txt", "Notes text\n")
    ingest.process_email(email, vault)
    fm, body = read_note(rb(vault) / "2026" / "08" / "Notes.md")
    assert fm["transcribed"] is True
    assert "Notes text" in body


def test_multi_scan_pairs_transcription_beta_names(tmp_path, vault):
    """Each scan in a multi-scan email gets its own -transcription-beta text."""
    email = make_email(tmp_path, "", [("sample.pdf", "Notes.pdf"),
                                      ("sample.jpg", "Sketch.jpg")])
    add_text(email, "Notes-transcription-beta.txt", "Notes text\n")
    add_text(email, "Sketch-transcription-beta.txt", "Sketch text\n")
    result = ingest.process_email(email, vault)
    assert [item["transcribed"] for item in result["items"]] == [True, True]
    _, notes = read_note(rb(vault) / "2026" / "08" / "Notes.md")
    _, sketch = read_note(rb(vault) / "2026" / "08" / "Sketch.md")
    assert "Notes text" in notes and "Sketch text" not in notes
    assert "Sketch text" in sketch and "Notes text" not in sketch


def test_multi_scan_pairs_exact_txt_names(tmp_path, vault):
    """The exact <stem>.txt name still pairs in a multi-scan email."""
    email = make_email(tmp_path, "", [("sample.pdf", "Notes.pdf"),
                                      ("sample.jpg", "Sketch.jpg")])
    add_text(email, "Notes.txt", "Notes text\n")
    add_text(email, "Sketch.txt", "Sketch text\n")
    ingest.process_email(email, vault)
    _, notes = read_note(rb(vault) / "2026" / "08" / "Notes.md")
    _, sketch = read_note(rb(vault) / "2026" / "08" / "Sketch.md")
    assert "Notes text" in notes and "Sketch text" not in notes
    assert "Sketch text" in sketch and "Notes text" not in sketch
