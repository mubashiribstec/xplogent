"""Contact lists for standalone (no CRM) campaigns: an Excel (.xlsx) or CSV file of names and
numbers becomes the campaign's queue.

Safe by construction: the file is read in memory only (never written to disk, never run),
capped at :data:`MAX_BYTES` and :data:`MAX_ROWS`, an .xlsx is checked as a zip before it is
opened (uncompressed size capped), and every problem is a :class:`UploadError` with a reason
the dashboard can show. Numbers follow the CRM's ``toE164`` rule (``app/Support/Xplogent.php``).
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from typing import Any

MAX_BYTES = 5 * 1024 * 1024          # the file
MAX_UNZIPPED = 50 * 1024 * 1024      # an .xlsx is a zip: what it may expand to
MAX_ROWS = 10_000                    # data rows (the header row not counted)
MAX_INVALID_SHOWN = 50
MAX_COLS = 50                        # columns read per row (name, phone and a few extras)
MAX_SCANNED_ROWS = MAX_ROWS * 5      # rows read, blank ones included
MAX_EXTRA = 10                       # extra columns kept per row
EMERGENCY = {"999", "112", "911", "000"}
_NAME_HEADERS = ("name", "full name", "full_name", "candidate", "candidate name", "contact", "contact name")
_PHONE_HEADERS = ("phone", "number", "phone number", "phone_number", "mobile", "mobile number", "telephone", "tel")


class UploadError(ValueError):
    """A file that can't be used: the message says why (shown to the person uploading)."""


def to_e164(raw: Any) -> str:
    """The CRM's rule: international E.164 passes through; UK numbers (07…, +44, 0044, 44…)
    become +44…; a short PBX extension (2–6 of 0-9 * #) passes through; else "" (invalid)."""
    text = str(raw if raw is not None else "").strip()
    if isinstance(raw, float) and raw.is_integer():      # Excel stores 7700900123 as a number
        text = str(int(raw))
    clean = re.sub(r"[\s\-().]", "", text)
    if not clean or clean in EMERGENCY:
        return ""
    if re.fullmatch(r"\+[1-9]\d{6,14}", clean) and not clean.startswith("+44"):
        return clean
    if re.fullmatch(r"[0-9*#]{2,6}", clean):
        return clean
    digits = re.sub(r"\D", "", clean)
    if not digits:
        return ""
    if digits.startswith("0044"):
        digits = "0" + digits[4:].lstrip("0")
    elif digits.startswith("44") and len(digits) >= 12:
        digits = "0" + digits[2:].lstrip("0")
    elif len(digits) == 10 and digits[0] in "1237" and not clean.startswith("+"):
        digits = "0" + digits                             # Excel dropped the leading 0 of 07…
    m = re.fullmatch(r"0([1237]\d{8,9})", digits)
    return "+44" + m.group(1) if m else ""


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).split())


def _rows_xlsx(data: bytes) -> list[list[Any]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise UploadError("this .xlsx file is damaged (it is not a valid Excel file)") from None
    with zf:
        names = zf.namelist()
        if not any(n.startswith("xl/worksheets/") for n in names):
            raise UploadError("this file has no worksheet (is it really an Excel .xlsx file?)")
        if sum(i.file_size for i in zf.infolist()) > MAX_UNZIPPED:
            raise UploadError("this Excel file is too large once unpacked")
    try:
        import openpyxl
    except ImportError:
        raise UploadError("Excel files need the 'openpyxl' package on the server; upload a CSV instead") from None
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - any parse problem is the file's, not ours
        raise UploadError(f"this Excel file could not be read ({type(exc).__name__})") from None
    try:
        ws = wb.worksheets[0]
        # The file's declared size is not trusted: a tiny sheet can claim 16,384 columns by
        # a million rows ("dimension bomb"), which openpyxl would pad every row out to.
        ws.reset_dimensions()
        rows: list[list[Any]] = []
        seen = 0
        for row in ws.iter_rows(values_only=True, max_col=MAX_COLS):
            seen += 1
            if seen > MAX_SCANNED_ROWS:
                raise UploadError(f"too many rows: at most {MAX_ROWS:,} contacts per upload")
            if not any(c is not None and str(c).strip() for c in row):
                continue                                          # blank lines don't count
            rows.append(list(row))
            if len(rows) > MAX_ROWS + 1:
                raise UploadError(f"too many rows: at most {MAX_ROWS:,} contacts per upload")
        return rows
    finally:
        wb.close()


def _rows_csv(data: bytes) -> list[list[Any]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("cp1252")                  # Excel's "CSV" on Windows
        except UnicodeDecodeError:
            raise UploadError("this file is not text (save it as CSV, UTF-8, or as .xlsx)") from None
    if "\x00" in text:
        raise UploadError("this file is not a CSV (save it as CSV, UTF-8, or as .xlsx)")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows: list[list[Any]] = []
    try:
        for row in csv.reader(io.StringIO(text), dialect):
            rows.append(row)
            if len(rows) > MAX_ROWS + 1:
                raise UploadError(f"too many rows: at most {MAX_ROWS:,} contacts per upload")
    except csv.Error as exc:
        raise UploadError(f"this CSV could not be read ({exc})") from None
    return rows


def _header_index(header: list[Any]) -> tuple[int, int]:
    names = [_cell(h).lower().strip(" :*") for h in header]

    def find(options: tuple[str, ...]) -> int:
        for i, n in enumerate(names):
            if n in options:
                return i
        return -1

    phone, name = find(_PHONE_HEADERS), find(_NAME_HEADERS)
    if phone < 0:
        raise UploadError("no Phone column: the first row must name the columns, e.g. Name, Phone")
    if name < 0:
        raise UploadError("no Name column: the first row must name the columns, e.g. Name, Phone")
    return name, phone


def parse_contacts(filename: str, data: bytes) -> dict[str, Any]:
    """The contacts in an uploaded file: ``{rows: [{row, name, phone, extra}], invalid: [{row,
    reason}], invalid_total, duplicates_in_file}``. Raises :class:`UploadError`."""
    if not data:
        raise UploadError("the file is empty")
    if len(data) > MAX_BYTES:
        raise UploadError(f"the file is too large (at most {MAX_BYTES // (1024 * 1024)} MB)")
    ext = (filename or "").lower().rsplit(".", 1)[-1] if "." in (filename or "") else ""
    is_zip = data[:4] == b"PK\x03\x04"
    if ext == "xlsx" or is_zip:
        if ext not in ("xlsx", ""):
            raise UploadError("only .xlsx and .csv files are accepted")
        rows = _rows_xlsx(data)
    elif ext in ("csv", "txt", ""):
        rows = _rows_csv(data)
    else:
        raise UploadError("only .xlsx and .csv files are accepted (an old .xls: save it as .xlsx)")
    rows = [r for r in rows if any(_cell(c) for c in r)]          # blank lines don't count
    if not rows:
        raise UploadError("the file has no rows")
    header, body = rows[0], rows[1:]
    name_i, phone_i = _header_index(header)
    extra_cols = [(i, _cell(h)[:40]) for i, h in enumerate(header)
                  if i not in (name_i, phone_i) and _cell(h)][:MAX_EXTRA]
    out: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    seen: set[str] = set()
    dup = 0
    for n, row in enumerate(body, start=2):                       # row 1 is the header
        raw_phone = row[phone_i] if phone_i < len(row) else ""
        name = _cell(row[name_i] if name_i < len(row) else "")[:100]
        phone = to_e164(raw_phone)
        if not phone:
            shown = _cell(raw_phone)[:30]
            invalid.append({"row": n, "reason": f"not a valid phone number ({shown or 'empty'})"})
            continue
        if phone in seen:
            dup += 1
            continue
        seen.add(phone)
        extra = {label: _cell(row[i])[:200] for i, label in extra_cols if i < len(row) and _cell(row[i])}
        out.append({"row": n, "name": name, "phone": phone, "extra": extra})
    return {"rows": out, "invalid": invalid[:MAX_INVALID_SHOWN], "invalid_total": len(invalid),
            "duplicates_in_file": dup}


def is_extension(phone: str) -> bool:
    """A short PBX extension (2–6 of 0-9 * #), not a public number."""
    return bool(re.fullmatch(r"[0-9*#]{2,6}", phone or ""))


def queue_contacts(store: Any, campaign_id: int, parsed: dict[str, Any], line: str = "extension", *,
                   requeue: bool = False, filename: str = "") -> dict[str, Any]:
    """Add parsed contacts to an upload campaign. A number already on the list is skipped, or,
    with ``requeue`` (the owner's "call again"), put back in the queue as new; never one on the
    do-not-call list, nor one being called right now. A short extension number is only kept for
    a campaign on the PBX extension line: through a trunk it would dial a public short code
    (118118, 1471…). Each upload is recorded (Uploads, on the campaign card)."""
    upload_id = store.add_upload(campaign_id, filename or "upload")
    existing = store.items_by_phone(campaign_id)
    items, dup, requeued, dnc = [], int(parsed.get("duplicates_in_file") or 0), 0, 0
    invalid, invalid_total = list(parsed["invalid"]), int(parsed["invalid_total"])
    for r in parsed["rows"]:
        if line != "extension" and is_extension(r["phone"]):
            invalid_total += 1
            if len(invalid) < MAX_INVALID_SHOWN:
                invalid.append({"row": r["row"], "reason": f"a short extension number ({r['phone']}): "
                                "only for a campaign on the PBX extension line"})
            continue
        first = r["name"].split()[0] if r["name"] else ""
        brief = {"source": "upload", "no_crm": True, "candidate": {"name": r["name"], "first_name": first},
                 "extra": r["extra"]}
        old = existing.get(r["phone"])
        if old is not None:
            if requeue and old["state"] not in store.LIVE_ITEM_STATES and not store.is_dnc(r["phone"]):
                store.requeue_item(old["id"], r["name"] or old.get("name") or "", brief, upload_id)
                requeued += 1
            elif requeue and store.is_dnc(r["phone"]):
                dnc += 1
            else:
                dup += 1
            continue
        existing[r["phone"]] = {"state": "queued"}
        items.append({"applicant_id": None, "phone": r["phone"], "name": r["name"], "brief": brief,
                      "upload_id": upload_id})
    added = store.add_campaign_items(campaign_id, items)
    store.finish_upload(upload_id, added, requeued, dup + dnc, invalid_total)
    return {"ok": True, "added": added, "requeued": requeued, "duplicates_skipped": dup,
            "dnc_skipped": dnc, "invalid": invalid, "invalid_total": invalid_total, "upload_id": upload_id}
