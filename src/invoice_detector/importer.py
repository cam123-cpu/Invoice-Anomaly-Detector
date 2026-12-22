"""Read invoice exports from Excel (.xlsx) or CSV, suggest a column mapping, and turn
rows into clean invoices with a clear error for every row that can't be used.

Real exports are messy: title rows above the header, "Invoice #" instead of "id",
"$1,234.50" or "1.234,50", dates as Excel serial numbers or as 05/01/2026 (which could
be 5 January or May 1st). This module deals with that, and never guesses silently
where a wrong guess would corrupt data: an ambiguous date order is reported so the
user can choose.
"""
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .textnorm import clean_text

FIELDS = ("id", "vendor", "amount", "date", "bank_account", "kind", "reference")
REQUIRED = ("id", "vendor", "amount", "date")
FIELD_LABELS = {"id": "Invoice number", "vendor": "Vendor", "amount": "Amount",
                "date": "Invoice date", "bank_account": "Bank account (optional)",
                "kind": "Type: invoice or credit note (optional)",
                "reference": "Credit notes: the invoice they apply to (optional)"}
MAX_BYTES = 10 * 1024 * 1024
MAX_ROWS = 50_000
MAX_UNZIPPED = 100 * 1024 * 1024   # an .xlsx is a zip; refuse ones that expand to more than this
MAX_ZIP_ENTRIES = 2_000
# Across every sheet of a workbook, not just the one read: the annotated export opens the whole
# workbook to write it back, so a second sheet with millions of tiny rows must be refused too.
MAX_WORKBOOK_ROWS = 250_000
MAX_WORKBOOK_CELLS = 2_500_000
_ROW_TAG = re.compile(rb"<(?:\w+:)?row[\s>/]")
_CELL_TAG = re.compile(rb"<(?:\w+:)?c[\s>/]")
# Encodings in which the tags above can be found (UTF-16 once its zero bytes are dropped).
_XML_ENCODING = re.compile(rb"^[^<]{0,4}<\?xml[^>]*?encoding\s*=\s*[\"']([^\"']*)")
_PLAIN_ENCODING = re.compile(rb"(?i)utf-?8|utf-?16(?:[lb]e)?|us-ascii|ascii|iso-8859-\d+|windows-125\d")
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _./#:-]{0,63}$")

# Normalized header names (lowercase letters and digits only) for each field.
SYNONYMS = {
    "id": ["id", "invoice", "invoiceid", "invoiceno", "invoicenumber", "invoicenum", "invno", "num",
           "invnumber", "invoiceref", "invoicereference", "documentno", "documentnumber", "docno",
           "docnumber", "billno", "billnumber", "reference", "ref", "number", "no"],
    "vendor": ["vendor", "vendorname", "supplier", "suppliername", "payee", "payeename",
               "merchant", "creditor", "company", "companyname", "name", "seller"],
    "amount": ["amount", "total", "invoicetotal", "totalamount", "amountdue", "invoiceamount",
               "grossamount", "gross", "totalgross", "netamount", "amountpayable", "value",
               "totalinclvat", "totalincltax", "balance", "sum"],
    "date": ["date", "invoicedate", "billdate", "documentdate", "docdate", "issuedate",
             "dateissued", "postingdate", "transactiondate", "txndate", "invdate"],
    "bank_account": ["bankaccount", "bankaccountnumber", "bankacct", "iban", "payeeaccount",
                     "remittanceaccount", "vendorbankaccount", "supplierbankaccount",
                     "accountiban", "bankdetails"],
    "kind": ["type", "documenttype", "doctype", "invoicetype", "transactiontype", "txntype", "trantype",
             "recordtype", "kind"],
    # Only names that can't mean the row's own number: "Reference" alone often is.
    "reference": ["appliesto", "appliestoinvoice", "originalinvoice", "originalinvoiceno", "originalinvoicenumber",
                  "relatedinvoice", "creditedinvoice", "correctsinvoice", "creditforinvoice", "againstinvoice",
                  "bezugsrechnung", "ursprungsrechnung", "factureorigine", "facturedorigine", "oorspronkelijkefactuur"],
}

# What a "Type" column says when the row is a credit note.
_CREDIT_WORDS = re.compile(r"(?i)\b(credit|cn|cr|crn|credit ?note|credit ?memo|creditmemo|refund|gutschrift|avoir)\b")


# "Credit" as a way or time to pay, which says nothing about the document being a credit note.
_CREDIT_PAYMENT = re.compile(r"(?i)\b(?:letters? of credit|on credit|credit ?(?:cards?|cc|transfers?|terms?|limits?|lines?|"
                             r"facility|accounts?|period|days?|(?:net )?\d+(?: ?(?:days?|d))?))\b")


def is_credit_text(value) -> bool:
    text = " ".join(str(value or "").replace("_", " ").replace("-", " ").split())
    return bool(_CREDIT_WORDS.search(_CREDIT_PAYMENT.sub(" ", text)))


# A column whose name merely contains "type" describes the document only if it isn't about one of these.
_NOT_DOCUMENT_TYPE = re.compile(r"pay|vendor|supplier|account|bank|currency|tax|vat|expense|cost|card|terms|"
                                r"customer|entity|item|product|service")
_ALL_SYNONYMS = {s for names in SYNONYMS.values() for s in names}


class FileProblem(ValueError):
    """The file can't be read at all. The message is safe to show to users."""


@dataclass
class Table:
    headers: list[str]
    rows: list[list]                     # raw cell values: str, int, float, datetime or None
    first_row_number: int = 2            # spreadsheet row number of rows[0], for messages
    sheet: str | None = None
    sheets: list[str] = field(default_factory=list)  # every sheet that has data (Excel only)
    problems: dict[int, str] = field(default_factory=dict)  # row number -> why the row can't be trusted
    hidden_rows: list[int] = field(default_factory=list)    # row numbers hidden in the workbook
    hidden_columns: list[str] = field(default_factory=list)  # headers of hidden columns
    notes: list[str] = field(default_factory=list)          # about the file as a whole; shown as warnings


@dataclass
class Converted:
    invoices: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)  # {"row": n, "message": "..."}
    blank_rows: int = 0
    lines: dict[str, int] = field(default_factory=dict)  # invoice id -> spreadsheet row number
    warnings: list[str] = field(default_factory=list)    # read, but worth a person's check


def normalize_header(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


# ------------------------------------------------------------------ reading files
def _decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")  # older Windows Excel CSV exports


CSV_DELIMITERS = ",;\t|"
_QUOTE_PROBLEM = ('a quotation mark (") on this row is not closed properly, so its columns can\'t be told apart. '
                  "Correct the row and upload the file again")


def _csv_record(text: str, pos: int, delimiter: str, field_end: re.Pattern, width: int | None):
    """One CSV record starting at pos: (fields, where the next record starts). fields is None if
    its quotation marks don't add up: one is never closed, text follows a closing one, or a
    quoted value has swallowed the line after it (then the line it starts on, or a line inside
    it, has exactly the `width` columns of a complete row)."""
    fields: list[str] = []
    end = len(text)
    while True:
        start = pos
        while pos < end and text[pos] == " ":
            pos += 1
        if pos < end and text[pos] == '"':
            opened = pos = pos + 1
            parts = []
            while True:
                close = text.find('"', pos)
                if close < 0:
                    return None, end
                parts.append(text[pos:close])
                pos = close + 1
                if pos < end and text[pos] == '"':     # "" inside quotes is one quotation mark
                    parts.append('"')
                    pos += 1
                    continue
                break
            while pos < end and text[pos] == " ":
                pos += 1
            if pos < end and text[pos] != delimiter and text[pos] != "\n":
                return None, end
            value = "".join(parts)
            if width and "\n" in value:
                first, *others = text[opened:close].split("\n")
                inside = first.count(delimiter)
                if (inside and len(fields) + inside + 1 == width) or \
                        any(line.count(delimiter) == width - 1 for line in others):
                    return None, end
            fields.append(value)
        else:
            m = field_end.search(text, pos)
            pos = m.start() if m else end
            fields.append(text[start:pos])
        if pos >= end or text[pos] == "\n":
            return fields, pos + 1
        pos += 1


def _csv_rows(text: str, delimiter: str, width: int | None = None,
              limit: int | None = None) -> tuple[list[list], dict[int, str]]:
    """Every record of the text, and {index: problem} for lines whose quotes don't add up.
    Such a line is kept as one cell and reading resumes on the very next line, so one stray
    quote costs one row, reported, and never the rows after it."""
    field_end = re.compile("[\n" + re.escape(delimiter) + "]")
    rows: list[list] = []
    problems: dict[int, str] = {}
    pos = 0
    while pos < len(text) and (limit is None or len(rows) < limit):
        stop = text.find("\n", pos)
        stop = len(text) if stop < 0 else stop
        if text.find('"', pos, stop) < 0:
            line = text[pos:stop]
            rows.append(line.split(delimiter) if line else [])
            pos = stop + 1
            continue
        fields, after = _csv_record(text, pos, delimiter, field_end, width)
        if fields is None:
            problems[len(rows)] = _QUOTE_PROBLEM
            rows.append([text[pos:stop]])
            pos = stop + 1
        else:
            rows.append(fields)
            pos = after
    return rows, problems


def _csv_delimiter(text: str) -> str:
    """The delimiter that gives recognisable column names, then the most regular table."""
    best, best_key = ",", (0, 0, 0)
    for delimiter in CSV_DELIMITERS:
        rows, _ = _csv_rows(text, delimiter, limit=60)
        names = max((sum(normalize_header(v) in _ALL_SYNONYMS for v in r) for r in rows[:15] if len(r) > 1), default=0)
        widths = [len(r) for r in rows if len(r) > 1]
        common = max(set(widths), key=lambda w: (widths.count(w), w)) if widths else 0
        key = (names if names >= 2 else 0, widths.count(common), common)
        if key > best_key:
            best, best_key = delimiter, key
    return best


def _read_csv(data: bytes) -> tuple[list[list], dict[int, str]]:
    text = _decode(data).replace("\r\n", "\n").replace("\r", "\n")
    delimiter = _csv_delimiter(text)
    rows, problems = _csv_rows(text, delimiter)
    if '"' not in text:
        return rows, problems
    try:                      # with the table's width known, a quote that swallowed whole rows shows
        width = len(rows[_find_header(rows)])
    except FileProblem:
        return rows, problems
    return _csv_rows(text, delimiter, width if width > 1 else None)


@dataclass
class _Sheet:
    rows: list[list] = field(default_factory=list)   # rows[i] is spreadsheet row i + 1
    hidden_rows: list[int] = field(default_factory=list)
    hidden_columns: list[tuple[int, int]] = field(default_factory=list)   # first and last column number
    too_long: bool = False


def _is_zero(value) -> bool:
    try:
        return float(value) == 0
    except (TypeError, ValueError):
        return False


def _is_hidden(attrs: dict, size: str) -> bool:
    return str(attrs.get("hidden", "")).lower() in ("1", "true") or _is_zero(attrs.get(size))


def _sheet_rows(ws) -> _Sheet:
    """Every row that is really in the sheet. openpyxl's own reader believes the size the file
    declares for itself (<dimension>) and stops there, and skips a row whose number repeats or
    goes back. Both would lose invoices without a word, so the rows are taken from its parser.

    Blank rows are kept, so positions stay spreadsheet row numbers, but only up to the last row
    with something in it. Data below the row limit sets too_long instead of being left out."""
    from openpyxl.worksheet._reader import WorkSheetParser

    out = _Sheet()
    book = ws.parent
    held = 0
    damaged = FileProblem(f"The sheet '{ws.title}' is damaged: its rows are not in order. "
                          "Open the file in Excel and save it again.")
    with ws._get_source() as src:
        parser = WorkSheetParser(src, ws._shared_strings, data_only=True, epoch=book.epoch,
                                 date_formats=book._date_formats, timedelta_formats=book._timedelta_formats)
        previous = 0
        for number, cells in parser.parse():
            if number <= previous:
                raise damaged
            previous = number
            cells = [c for c in cells if _present(c["value"])]
            if not cells:
                continue
            if number > MAX_ROWS + 20:
                out.too_long = True
                break
            columns = [c["column"] for c in cells]
            if len(set(columns)) != len(columns):
                raise damaged
            row = [None] * max(columns)
            held += len(row)
            if held > MAX_WORKBOOK_CELLS:
                raise FileProblem(f"The sheet '{ws.title}' is too wide to read safely. Copy the invoice table into a "
                                  "new workbook (or save it as .csv) and upload that.")
            for c in cells:
                row[c["column"] - 1] = c["value"]
            out.rows.extend([] for _ in range(number - 1 - len(out.rows)))
            out.rows.append(row)
        out.hidden_rows = [int(n) for n, attrs in parser.row_dimensions.items() if _is_hidden(attrs, "ht")]
        for attrs in parser.column_dimensions.values():
            if _is_hidden(attrs, "width"):
                first = int(attrs.get("min") or 0)
                out.hidden_columns.append((first, int(attrs.get("max") or first)))
    return out


def _has_data(rows: list[list]) -> bool:
    return sum(1 for r in rows if sum(_present(v) for v in r) >= 2) >= 2


def _check_xlsx(data: bytes) -> None:
    """An .xlsx file is a zip archive. Check that before handing it to the Excel library, and
    refuse 'zip bombs': small files that expand to gigabytes and exhaust memory."""
    import zipfile
    if not data.startswith(b"PK\x03\x04"):
        raise FileProblem("This file is named .xlsx but isn't an Excel workbook. "
                          "Open it in Excel and save it as .xlsx or .csv.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            entries = z.infolist()
    except zipfile.BadZipFile:
        raise FileProblem("This Excel file is damaged. Re-save it as .xlsx or .csv.") from None
    if len(entries) > MAX_ZIP_ENTRIES or sum(e.file_size for e in entries) > MAX_UNZIPPED:
        raise FileProblem("This Excel file is too large to read safely. Split it into smaller files.")
    if not any(e.filename == "xl/workbook.xml" for e in entries):
        raise FileProblem("This file is named .xlsx but isn't an Excel workbook.")
    rows, cells = _count_cells(data, entries)
    if rows > MAX_WORKBOOK_ROWS or cells > MAX_WORKBOOK_CELLS:
        raise FileProblem(f"This workbook has more than {MAX_WORKBOOK_ROWS:,} rows or {MAX_WORKBOOK_CELLS:,} cells "
                          "across its sheets, too many to read safely. Copy the invoice table into a new "
                          "workbook (or save it as .csv) and upload that.")


def _count_cells(data: bytes, entries) -> tuple[int, int]:
    """Rows and cells in every part of the workbook, whatever it is named, counted by streaming the zip:
    nothing is parsed or kept, so a file built to exhaust memory can't. Counts every part,
    not only xl/worksheets/, because a workbook may keep its sheets anywhere."""
    import zipfile
    import zlib
    rows = cells = 0
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for entry in entries:
            carry, first = b"", True
            try:
                with z.open(entry) as f:
                    while chunk := f.read(1 << 20):
                        # UTF-16 puts a zero byte beside every letter; without them the tags match.
                        chunk = chunk.replace(b"\x00", b"")
                        if first:
                            first = False
                            named = _XML_ENCODING.search(chunk[:300])
                            if named and not _PLAIN_ENCODING.fullmatch(named.group(1)):
                                raise FileProblem("This Excel file is written in an unusual text encoding. "
                                                  "Open it in Excel and save it as a new .xlsx file.")
                        buf = carry + chunk
                        # Count up to the last "<": a tag cut in two by the chunk boundary is
                        # counted next time, whole.
                        cut = buf.rfind(b"<")
                        if cut < 0 or len(buf) - cut > 64:
                            cut = len(buf)
                        rows += len(_ROW_TAG.findall(buf, 0, cut))
                        cells += len(_CELL_TAG.findall(buf, 0, cut))
                        carry = buf[cut:]
                        if rows > MAX_WORKBOOK_ROWS or cells > MAX_WORKBOOK_CELLS:
                            return rows, cells
                rows += len(_ROW_TAG.findall(carry))
                cells += len(_CELL_TAG.findall(carry))
            except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, OSError):
                raise FileProblem("This Excel file is damaged. Re-save it as .xlsx or .csv.") from None
    return rows, cells


def _check_text(data: bytes) -> None:
    """A CSV file is text. Refuse binary files (images, programs, renamed workbooks)."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):  # UTF-16 text has zero bytes; that's fine
        return
    if b"\x00" in data[:65536] or data.startswith(b"PK\x03\x04"):
        raise FileProblem("This file is named .csv but isn't text. If it's an Excel file, "
                          "give it the .xlsx ending or save it as CSV from Excel.")


def _read_xlsx(data: bytes, sheet: str | None = None) -> tuple[_Sheet, str | None, list[str], list[str]]:
    """The chosen sheet (or the first sheet with a table, active sheet first),
    its name, the names of all sheets that contain a table, and notes about the workbook."""
    from openpyxl import load_workbook

    _check_xlsx(data)

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # corrupt file, wrong format, password protected
        raise FileProblem("This Excel file could not be opened. If it is password-protected, "
                          "remove the password; otherwise re-save it as .xlsx or .csv.") from exc
    try:
        ordered = ([wb.active] if wb.active in wb.worksheets else []) + \
            [ws for ws in wb.worksheets if ws is not wb.active]
        if sheet is not None and sheet not in [ws.title for ws in ordered]:
            raise FileProblem(f"There is no sheet called '{sheet}' in this workbook.")
        found = {}
        for ws in ordered:
            content = _sheet_rows(ws)
            if ws.title == sheet or content.too_long or _has_data(content.rows):
                found[ws.title] = content
        tables = [name for name, content in found.items() if content.too_long or _has_data(content.rows)]
        name = sheet if sheet is not None else next(iter(tables), None)
        if name is None:
            return _Sheet(), None, [], []
        if found[name].too_long:
            raise FileProblem(f"The sheet '{name}' has data below row {MAX_ROWS + 20:,}, more than can be read at "
                              "once, so nothing was read. Split it into smaller files (or delete what is far below "
                              "the table).")
        notes = [f"The sheet '{name}' is hidden in the workbook. Check that it is the one you meant."] \
            if wb[name].sheet_state != "visible" else []
        return found[name], name, tables, notes
    except FileProblem:
        raise
    except Exception as exc:   # malformed sheet XML: an error, never a partly read sheet
        raise FileProblem("This Excel file is damaged. Re-save it as .xlsx or .csv.") from exc
    finally:
        wb.close()


def _present(value) -> bool:
    return value is not None and str(value).strip() != ""


def _find_header(rows: list[list]) -> int:
    """Index of the header row: among the first 15 rows, the one whose cells best match
    known column names. Skips report titles and blank lines above the real header."""
    best, best_score = None, 0
    for i, row in enumerate(rows[:15]):
        score = sum(normalize_header(v) in _ALL_SYNONYMS for v in row if _present(v))
        if score > best_score:
            best, best_score = i, score
    if best is not None and best_score >= 2:
        return best
    for i, row in enumerate(rows):
        if sum(_present(v) for v in row) >= 2:
            return i
    raise FileProblem("No header row found. The file needs a row of column names, "
                      "such as Invoice number, Vendor, Amount and Date.")


def read_table(filename: str, data: bytes, sheet: str | None = None) -> Table:
    if not data:
        raise FileProblem("The file is empty.")
    if len(data) > MAX_BYTES:
        raise FileProblem(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB. Split it into smaller files.")
    name = (filename or "").lower()
    sheets: list[str] = []
    notes: list[str] = []
    bad_lines: dict[int, str] = {}
    content = _Sheet()
    if name.endswith((".xlsx", ".xlsm")):
        content, sheet, sheets, notes = _read_xlsx(data, sheet)
        rows = content.rows
    elif name.endswith(".xls"):
        raise FileProblem("Old .xls files aren't supported. In Excel, use File > Save As and "
                          "choose .xlsx or .csv.")
    elif name.endswith((".csv", ".txt", ".tsv")):
        _check_text(data)
        (rows, bad_lines), sheet = _read_csv(data), None
    else:
        raise FileProblem("Upload an Excel (.xlsx) or CSV (.csv) file.")

    header_at = _find_header(rows)
    raw_headers = rows[header_at]
    width = max(i + 1 for i, v in enumerate(raw_headers) if _present(v))
    headers, seen = [], {}
    for i in range(width):
        label = str(raw_headers[i]).strip() if i < len(raw_headers) and _present(raw_headers[i]) \
            else f"Column {i + 1}"
        count = seen.get(label, 0)
        seen[label] = count + 1
        headers.append(label if count == 0 else f"{label} ({count + 1})")

    first = header_at + 2
    problems = {i + 1: why for i, why in bad_lines.items() if i > header_at}
    if sheet is None:       # CSV: a value beyond the last column means the row's columns have shifted
        for i, row in enumerate(rows[header_at + 1:], start=first):
            if len(row) > len(raw_headers) and any(_present(v) for v in row[len(raw_headers):]):
                problems.setdefault(i, f"this row has {len(row)} values but the table has {len(raw_headers)} columns. "
                                       "A value containing the separator, such as 1,250.00, needs quotation marks")
    body = [list(r[:width]) + [None] * (width - len(r[:width])) for r in rows[header_at + 1:]]
    while body and not any(_present(v) for v in body[-1]):
        body.pop()
    if len(body) > MAX_ROWS:
        raise FileProblem(f"The file has more than {MAX_ROWS:,} rows. Split it into smaller files.")
    hidden = [h for i, h in enumerate(headers, start=1) if any(a <= i <= b for a, b in content.hidden_columns)]
    return Table(headers, body, first_row_number=first, sheet=sheet, sheets=sheets, problems=problems,
                 hidden_rows=[n for n in content.hidden_rows if first <= n < first + len(body)],
                 hidden_columns=hidden, notes=notes)


# ------------------------------------------------------------------ column mapping
def suggest_mapping(headers: list[str]) -> dict[str, str | None]:
    """Best-guess header for each field. Exact name matches win; then containment
    (e.g. 'Supplier Name (legal)'). Each header is used at most once."""
    normalized = {h: normalize_header(h) for h in headers}
    mapping: dict[str, str | None] = {f: None for f in FIELDS}
    used: set[str] = set()

    for field_name in FIELDS:                       # pass 1: exact, in synonym priority order
        for synonym in SYNONYMS[field_name]:
            match = next((h for h in headers if h not in used and normalized[h] == synonym), None)
            if match:
                mapping[field_name] = match
                used.add(match)
                break
    for field_name in FIELDS:                       # pass 2: containment, longer synonyms first
        if mapping[field_name]:
            continue
        for synonym in sorted(SYNONYMS[field_name], key=len, reverse=True):
            if len(synonym) < 4:
                continue
            match = next((h for h in headers if h not in used and synonym in normalized[h]
                          and not (field_name == "kind" and _NOT_DOCUMENT_TYPE.search(normalized[h]))), None)
            if match:
                mapping[field_name] = match
                used.add(match)
                break
    return mapping


# ------------------------------------------------------------------ values
_CURRENCY = re.compile(r"(?i)(us\$|usd|eur|gbp|cad|aud|chf|jpy|inr|[$€£¥₹])")
_NUMERIC_DATE = re.compile(r"^\s*(\d{1,4})[./-](\d{1,2})[./-](\d{1,4})\s*$")
_TEXT_DATE_FORMATS = ("%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y",
                      "%d-%b-%Y", "%d-%b-%y", "%d %b %y")


def _amount_text(text: str) -> str:
    return _CURRENCY.sub("", text).replace(" ", "").replace(" ", "").replace("'", "").strip("()+-")


def detect_decimal_style(values) -> tuple[str, bool]:
    """('point' or 'comma', ambiguous) for a column of amounts, like detect_date_order.

    "12,50" or "1.234,56" or "1.234.567" prove a decimal comma; "12.50", "1,234.56" or
    "1,234,567" prove a decimal point. "1.250" and "1,250" prove nothing: one thousand two
    hundred and fifty, or one and a quarter. A column with only those (or with proof both
    ways) is ambiguous, and the caller must say so rather than guess."""
    point = comma = unsure = False
    for value in values:
        if not isinstance(value, str):
            continue             # a number cell from Excel has no formatting to misread
        t = _amount_text(value)
        if "," in t and "." in t:
            point |= t.rfind(".") > t.rfind(",")
            comma |= t.rfind(",") > t.rfind(".")
        elif "," in t:
            if re.fullmatch(r"\d{1,3}(,\d{3})+", t):
                point |= t.count(",") > 1
                unsure |= t.count(",") == 1
            elif re.fullmatch(r"\d+,\d+", t):
                comma = True
        elif "." in t:
            if re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
                comma |= t.count(".") > 1
                unsure |= t.count(".") == 1
            elif re.fullmatch(r"\d+\.\d+", t):
                point = True
    if comma and not point:
        return "comma", False
    if point and not comma:
        return "point", False
    return "point", unsure or (point and comma)


def parse_amount(value, signed: bool = False, decimal: str | None = None) -> float:
    """A positive amount. With signed=True a negative amount is allowed and returned as
    negative: that's how most systems export credit notes (-120.00, (120.00), 120.00-).

    decimal is the column's style from detect_decimal_style ("point" or "comma"); then
    "1.250" and "1,250" are read the column's way, and a value written the other way is an
    error, not a silent misreading. Without it each value is judged on its own."""
    if isinstance(value, bool):
        raise ValueError("amount is not a number")
    if isinstance(value, (int, float)):
        amount = float(value)
    else:
        text = str(value or "").strip()
        if not text:
            raise ValueError("amount is missing")
        text = _CURRENCY.sub("", text).replace(" ", "").replace(" ", "").replace("'", "")
        negative = text.startswith("(") and text.endswith(")") or text.endswith("-") \
            or text.startswith("-")   # after the currency sign is gone: $-5 and -$5 both count
        text = text.strip("()+-")
        if "," in text and "." in text:
            mark = "," if text.rfind(",") > text.rfind(".") else "."
            if decimal and mark != {"comma": ",", "point": "."}[decimal]:
                raise ValueError(f"amount '{value}' is written differently from the rest of the column")
            text = text.replace("." if mark == "," else ",", "").replace(",", ".")
        elif decimal == "comma" and ("," in text or "." in text):
            if "." in text and not re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", text):
                raise ValueError(f"amount '{value}' is written differently from the rest of the column")
            text = text.replace(".", "").replace(",", ".")
        elif decimal == "point" and "," in text:
            if not re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", text):
                raise ValueError(f"amount '{value}' is written differently from the rest of the column")
            text = text.replace(",", "")
        elif decimal == "point":
            pass
        elif "," in text:
            text = text.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", text) \
                else text.replace(",", ".")
        elif re.fullmatch(r"\d{1,3}(\.\d{3}){2,}", text):
            text = text.replace(".", "")  # 1.234.567 (European thousands)
        try:
            amount = float(text)
        except ValueError:
            raise ValueError(f"amount '{value}' is not a number") from None
        if negative:
            amount = -amount
    if amount != amount or amount in (float("inf"), float("-inf")):
        raise ValueError("amount is not a number")
    if amount == 0 or (amount < 0 and not signed):
        raise ValueError("amount must be greater than zero" if not signed else "amount is zero")
    if abs(amount) >= 1e12:
        raise ValueError("amount is unrealistically large")
    return round(amount, 2)


def detect_date_order(values) -> tuple[str, bool]:
    """('MDY' or 'DMY', ambiguous). Looks at every numeric date like 05/01/2026:
    a first number over 12 proves day-first, a second number over 12 proves month-first.
    Proof both ways settles nothing, so that is ambiguous too."""
    day_first = month_first = False
    for value in values:
        if not isinstance(value, str):
            continue
        m = _NUMERIC_DATE.match(value)
        if not m or len(m.group(1)) == 4:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        day_first |= a > 12
        month_first |= b > 12
    if day_first and not month_first:
        return "DMY", False
    if month_first and not day_first:
        return "MDY", False
    ambiguous = any(
        isinstance(v, str) and _NUMERIC_DATE.match(v) and len(_NUMERIC_DATE.match(v).group(1)) != 4
        for v in values)
    return "MDY", ambiguous


def _year(y: int) -> int:
    return y + 2000 if y < 100 else y


def parse_date(value, order: str = "MDY") -> str:
    if isinstance(value, datetime):
        d = value.date()
    elif isinstance(value, date):
        d = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not 20_000 <= value <= 80_000:
            raise ValueError(f"date '{value}' is not a date")
        d = date(1899, 12, 30) + timedelta(days=int(value))  # Excel serial number
    else:
        text = str(value or "").strip()
        if not text:
            raise ValueError("date is missing")
        text = re.split(r"[T ]\d{1,2}:\d{2}", text)[0].strip()  # drop a time part
        m = _NUMERIC_DATE.match(text)
        try:
            if m:
                a, b, c = (int(x) for x in m.groups())
                if len(m.group(1)) == 4:
                    d = date(a, b, c)
                elif order == "DMY":
                    d = date(_year(c), b, a)
                else:
                    d = date(_year(c), a, b)
            else:
                for fmt in _TEXT_DATE_FORMATS:
                    try:
                        d = datetime.strptime(text, fmt).date()
                        break
                    except ValueError:
                        continue
                else:
                    raise ValueError
        except ValueError:
            raise ValueError(f"date '{value}' is not a recognised date") from None
    if not 1990 <= d.year <= 2100:
        raise ValueError(f"date '{value}' is outside 1990-2100")
    return d.isoformat()


_SCIENTIFIC = re.compile(r"^\d(?:[.,]\d+)?[eE]\+?\d+$")


def _bank_text(value) -> str:
    """The account as written. Excel keeps only 15 digits of a number and shows long ones as
    1.23457E+15, so an account stored as a number may be missing its last digits: two
    accounts could look like one. Refused, not guessed."""
    if isinstance(value, bool):
        raise ValueError("bank account is not an account number")
    text = _text(value)
    if _SCIENTIFIC.match(text) or (isinstance(value, (int, float)) and (abs(value) >= 1e15 or value != int(value))):
        raise ValueError(f"Excel has shortened the bank account ({text[:30]}). Format that column as Text in the "
                         "original file, enter the full number and upload it again")
    return text


_DOLLARS = ("USD", "CAD", "AUD")
_CURRENCY_CODE = {"us$": "USD", "$": "$", "€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR"}
_CURRENCY_HEADERS = {"currency", "ccy", "curr", "currency code", "cur"}


def _row_currencies(table: Table, amount_index: int) -> list[str | None]:
    """Each row's currency, from the sign on its amount or else a currency column."""
    column = next((i for i, h in enumerate(table.headers) if normalize_header(h) in _CURRENCY_HEADERS), None)
    found: list[str | None] = []
    for row in table.rows:
        value, code = row[amount_index], None
        if isinstance(value, str) and (m := _CURRENCY.search(value)):
            code = _CURRENCY_CODE.get(m.group(1).lower(), m.group(1).upper())
        if column is not None and code in (None, "$"):
            written = _text(row[column]).upper()
            code = _CURRENCY_CODE.get(written.lower(), written) or code
        found.append(code)
    # "$" is whichever dollar the file names; if it names none, or several, it stands for itself.
    named = {c for c in found if c in _DOLLARS}
    dollar = named.pop() if len(named) == 1 else "$"
    return [dollar if c == "$" else c for c in found]


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))  # 1001.0 from Excel -> "1001"
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == datetime.min.time() else value.isoformat(" ")
    if isinstance(value, date):
        return value.isoformat()
    return " ".join(str(value).split())


# ------------------------------------------------------------------ conversion
def validate_mapping(mapping: dict, headers: list[str]) -> dict[str, str | None]:
    clean = {}
    for field_name in FIELDS:
        header = mapping.get(field_name) or None
        if header is not None and header not in headers:
            raise FileProblem(f"Column '{header}' is not in the file.")
        if header is None and field_name in REQUIRED:
            raise FileProblem(f"Choose the column that holds: {FIELD_LABELS[field_name]}.")
        clean[field_name] = header
    chosen = [h for h in clean.values() if h]
    if len(chosen) != len(set(chosen)):
        raise FileProblem("Each column can only be used once.")
    return clean


DECIMAL_WARNING = ("Amounts like 1.250 or 1,250 could mean one thousand two hundred and fifty or one and a "
                   "quarter, and nothing else in the amount column settles it. They were read as 1,250 = 1250 "
                   "and 1.250 = 1.25. If that's wrong, choose the number format and check these invoices.")


DATE_WARNING = ("Some dates in this file can only be month first and others only day first, so dates like 03/04/2026 "
                "may have been read wrongly. Check the date of every invoice from this file.")
_STYLE_NAME = {"point": "a decimal point (1,234.50)", "comma": "a decimal comma (1.234,50)"}
_ORDER_NAME = {"MDY": "month first", "DMY": "day first"}
_TOTAL_WORDS = re.compile(r"(?i)^(?:(?:grand|sub|report|overall|invoice|page|column)[ -]?)?totals?"
                          r"(?:\s*[:=].*|\s+(?:for|of|due|amount|outstanding|payable|open|balance)\b.*|\s*)$"
                          r"|^(?:sum|summe|gesamt|gesamtsumme|zwischensumme|totaal|totale|sous-total)\s*:?$")


def _is_total_row(row: list, vendors: set[str]) -> bool:
    """A totals or subtotal line: "TOTAL", "Subtotal:", "Total for Acme", or "Total Acme" when
    Acme is a vendor in the same file."""
    for value in row:
        if isinstance(value, str):
            text = " ".join(value.split())
            if _TOTAL_WORDS.match(text) or (text.lower().startswith("total ") and text[6:].lower() in vendors):
                return True
    return False


def _good_rows(table: Table) -> list[list]:
    """Rows to judge number and date formats from: not the ones already known to be broken."""
    return [r for n, r in enumerate(table.rows, start=table.first_row_number) if n not in table.problems]


def _has_text_amounts(values) -> bool:
    return any(isinstance(v, str) and re.search(r"[.,]", _amount_text(v)) for v in values)


def _numbered(lines: list[int]) -> str:
    return ", ".join(map(str, lines[:10])) + (f" and {len(lines) - 10} more" if len(lines) > 10 else "")


def convert(table: Table, mapping: dict, date_order: str = "MDY", decimal_style: str | None = None) -> Converted:
    """decimal_style: "point", "comma", or None to work it out from the amount column.

    A chosen style or date order settles what the file leaves open. It can't overrule what the
    file proves: "12,50" is not twelve hundred and fifty because an earlier file used points."""
    mapping = validate_mapping(mapping, table.headers)
    index = {f: table.headers.index(h) for f, h in mapping.items() if h}
    out = Converted(warnings=list(table.notes))
    good = _good_rows(table)
    amounts = [row[index["amount"]] for row in good]
    style, ambiguous = detect_decimal_style(amounts)
    if decimal_style is None:
        decimal_style = None if ambiguous else style
        if ambiguous:
            out.warnings.append(DECIMAL_WARNING)
    elif not ambiguous and style != decimal_style and _has_text_amounts(amounts):
        out.warnings.append(f"You chose {_STYLE_NAME[decimal_style]}, but the amounts in this file are written with "
                            f"{_STYLE_NAME[style]}. They were read the way the file writes them.")
        decimal_style = style
    dates = [row[index["date"]] for row in good]
    order, ambiguous = detect_date_order(dates)
    numeric = any(isinstance(v, str) and (m := _NUMERIC_DATE.match(v)) and len(m.group(1)) != 4 for v in dates)
    if numeric and not ambiguous and order != date_order:
        out.warnings.append(f"You chose dates written {_ORDER_NAME[date_order]}, but this file has dates that can "
                            f"only be {_ORDER_NAME[order]}. They were all read {_ORDER_NAME[order]}.")
        date_order = order
    proven = {detect_date_order([v]) for v in dates if isinstance(v, str)
              and (m := _NUMERIC_DATE.match(v)) and len(m.group(1)) != 4}
    if {("MDY", False), ("DMY", False)} <= proven:
        out.warnings.append(DATE_WARNING)
    # Amounts are stored without a currency, so one import can hold only one: 100,000 yen beside
    # 100 dollars would be compared, totalled and paid as if they were the same money.
    currencies = _row_currencies(table, index["amount"])
    counted = Counter(c for c in currencies if c)
    main_currency = counted.most_common(1)[0][0] if counted else None
    vendors = {_text(row[index["vendor"]]).lower() for row in good if _present(row[index["id"]])} - {""}
    seen: dict[str, int] = {}
    for offset, row in enumerate(table.rows):
        line = table.first_row_number + offset
        cell = {f: row[i] for f, i in index.items()}
        if not _present(cell.get("id")) and not _present(cell.get("date")):
            looks_real = (_present(cell["vendor"]) and _present(cell["amount"])) or _present(cell.get("bank_account"))
            if line not in table.problems and (not looks_real or _is_total_row(row, vendors)):
                out.blank_rows += 1  # blank line, a group heading, or a totals / subtotal row
                continue
        try:
            if line in table.problems:
                raise ValueError(table.problems[line])
            inv_id = _text(cell["id"])
            if not inv_id and not _present(cell["date"]):
                raise ValueError("invoice number and date are missing (if they are formulas, open the file in Excel "
                                 "and save it, so their results are stored)")
            if not inv_id:
                raise ValueError("invoice number is missing")
            if not ID_PATTERN.match(inv_id):
                raise ValueError(f"invoice number '{inv_id[:40]}' has unsupported characters "
                                 "(use letters, digits, spaces and _ . / # : -)")
            if inv_id in seen:
                raise ValueError(f"invoice number '{inv_id}' already appears on row {seen[inv_id]}")
            vendor = clean_text(_text(cell["vendor"]))   # no invisible characters, no fullwidth letters
            if not vendor:
                raise ValueError("vendor is missing")
            if currencies[offset] and currencies[offset] != main_currency:
                raise ValueError(f"amount is in {currencies[offset][:12]}, but most of this file is in {main_currency[:12]}. "
                                 "Import each currency from its own file")
            # A credit note is a negative amount, or a row whose Type column says so. It is
            # stored as its own kind with a positive amount.
            amount = parse_amount(cell["amount"], signed=True, decimal=decimal_style)
            credit = amount < 0 or is_credit_text(cell.get("kind"))
            invoice = {"id": inv_id, "vendor": vendor[:120],
                       "amount": abs(amount),
                       "date": parse_date(cell["date"], date_order),
                       "bank_account": _bank_text(cell.get("bank_account"))[:64] or None,
                       "kind": "credit" if credit else "invoice"}
            ref = _text(cell.get("reference"))[:64] if credit else ""
            if ref and ID_PATTERN.match(ref):
                invoice["reference"] = ref
        except ValueError as exc:
            out.errors.append({"row": line, "message": str(exc)})
            continue
        seen[inv_id] = line
        out.lines[inv_id] = line
        out.invoices.append(invoice)
    imported = set(out.lines.values())
    hidden = [n for n in table.hidden_rows if n in imported]
    if hidden:
        out.warnings.append(f"{len(hidden)} invoice{'s' if len(hidden) > 1 else ''} came from rows that are hidden (or "
                            f"filtered out) in the workbook: row{'s' if len(hidden) > 1 else ''} {_numbered(hidden)}. "
                            "Check that they belong in this import.")
    columns = [h for h in table.hidden_columns if h in mapping.values()]
    if columns:
        out.warnings.append(f"Read from hidden columns: {', '.join(columns)}. Unhide them in Excel to check the values.")
    return out


def preview(table: Table, sample: int = 8) -> dict:
    mapping = suggest_mapping(table.headers)
    date_values = []
    if mapping["date"]:
        i = table.headers.index(mapping["date"])
        date_values = [r[i] for r in _good_rows(table)]
    order, ambiguous = detect_date_order(date_values)
    amounts = [r[table.headers.index(mapping["amount"])] for r in _good_rows(table)] \
        if mapping["amount"] else []
    decimal, decimal_ambiguous = detect_decimal_style(amounts)
    return {
        "sheet": table.sheet,
        "sheets": table.sheets,
        "headers": table.headers,
        "total_rows": len(table.rows),
        "mapping": mapping,
        "date_order": order,
        "date_order_ambiguous": ambiguous,
        "decimal_style": decimal,
        "decimal_style_ambiguous": decimal_ambiguous,
        "sample_rows": [[_text(v) for v in r] for r in table.rows[:sample]],
        "fields": [{"name": f, "label": FIELD_LABELS[f], "required": f in REQUIRED} for f in FIELDS],
    }
