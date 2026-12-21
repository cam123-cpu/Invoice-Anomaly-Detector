"""Attacks on the list importer (pen test, December 2026). The rule they all check: a row of the
file is either imported as it reads, or reported. It never vanishes and never changes value quietly."""
import io
import re
import unittest
import zipfile

from invoice_detector.importer import (FileProblem, Table, convert, detect_date_order, is_credit_text, preview,
                                       read_table, suggest_mapping)

HEAD = ["Invoice number", "Vendor", "Amount", "Invoice date", "Bank account"]
MAPPING = {"id": "Invoice number", "vendor": "Vendor", "amount": "Amount", "date": "Invoice date",
           "bank_account": "Bank account"}


def workbook(rows, change=None) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    for row in rows:
        wb.active.append(row)
    if change:
        change(wb, wb.active)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def rewrite(data: bytes, change, part="xl/worksheets/sheet1.xml") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as z, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as w:
        for entry in z.infolist():
            content = z.read(entry)
            w.writestr(entry.filename, change(content) if entry.filename == part else content)
    return out.getvalue()


def bills(n: int) -> list[list]:
    return [[f"INV-{i}", f"Vendor {i}", 100.0 + i, f"2026-01-{i:02d}"] for i in range(1, n + 1)]


def read_csv(text: str, **kw):
    table = read_table("a.csv", text.encode())
    return convert(table, preview(table)["mapping"], **kw)


def ids(result) -> list[str]:
    return [i["id"] for i in result.invoices]


class WorkbookRowsTests(unittest.TestCase):
    """PA-1: rows the workbook doesn't declare, or that lie far down, were dropped without a word."""

    def test_the_declared_size_of_a_sheet_is_not_believed(self):
        for declared in (b"A1:E3", b"A1:B99", b"A1"):
            data = rewrite(workbook([HEAD] + bills(6)),
                           lambda s: re.sub(rb'<dimension ref="[^"]*"', b'<dimension ref="' + declared + b'"', s))
            table = read_table("a.xlsx", data)
            result = convert(table, MAPPING)
            self.assertEqual((ids(result), result.errors), ([f"INV-{i}" for i in range(1, 7)], []), declared)

    def test_an_invoice_below_the_row_limit_is_an_error(self):
        def far_down(wb, ws):
            for column, value in enumerate(["INV-LOST", "Lost", 3.0, "2026-01-03"], start=1):
                ws.cell(row=50_100, column=column, value=value)
        with self.assertRaisesRegex(FileProblem, "below row 50,020"):
            read_table("a.xlsx", workbook([HEAD] + bills(2), far_down))

    def test_formatted_but_empty_rows_far_down_are_fine(self):
        def formatted(wb, ws):
            from openpyxl.styles import Font
            ws.cell(row=60_000, column=1).font = Font(bold=True)
            ws.cell(row=60_001, column=2, value="   ")
        table = read_table("a.xlsx", workbook([HEAD] + bills(2), formatted))
        self.assertEqual(len(table.rows), 2)

    def test_another_sheet_that_is_too_long_only_blocks_itself(self):
        def second(wb, ws):
            wb.create_sheet("Archive").cell(row=50_100, column=1, value="x")
        data = workbook([HEAD] + bills(2), second)
        table = read_table("a.xlsx", data)
        self.assertEqual((len(table.rows), table.sheets), (2, ["Sheet", "Archive"]))
        with self.assertRaises(FileProblem):
            read_table("a.xlsx", data, "Archive")

    def test_rows_with_repeated_or_backward_numbers_are_refused(self):
        for number in (b"3", b"2"):
            data = rewrite(workbook([HEAD] + bills(3)),
                           lambda s: re.sub(rb'<row r="4"', b'<row r="' + number + b'"', s))
            with self.assertRaisesRegex(FileProblem, "not in order"):
                read_table("a.xlsx", data)

    def test_row_numbers_survive_gaps(self):
        table = read_table("a.xlsx", workbook([HEAD, bills(1)[0]], lambda wb, ws: [
            ws.cell(row=9, column=c, value=v) for c, v in enumerate(["INV-9", "Nine", 9.0, "2026-01-09"], start=1)]))
        self.assertEqual(convert(table, MAPPING).lines, {"INV-1": 2, "INV-9": 9})

    def test_very_wide_rows_are_refused(self):
        rows = b"".join(b'<row r="%d"><c r="XFD%d"><v>1</v></c></row>' % (i, i) for i in range(10, 400))
        data = rewrite(workbook([HEAD] + bills(2)), lambda s: s.replace(b"</sheetData>", rows + b"</sheetData>"))
        with self.assertRaisesRegex(FileProblem, "too wide"):
            read_table("a.xlsx", data)

    def test_hidden_rows_columns_and_sheets_are_pointed_out(self):
        def hide(wb, ws):
            ws.row_dimensions[3].hidden = True
            ws.column_dimensions["C"].hidden = True
        table = read_table("a.xlsx", workbook([HEAD] + bills(2), hide))
        result = convert(table, MAPPING)
        self.assertEqual(ids(result), ["INV-1", "INV-2"])
        self.assertEqual(len(result.warnings), 2)
        self.assertIn("row 3", result.warnings[0])
        self.assertIn("Amount", result.warnings[1])
        plain = read_table("a.xlsx", workbook([HEAD] + bills(2)))
        self.assertEqual(convert(plain, MAPPING).warnings, [])


class CsvRowsTests(unittest.TestCase):
    """PA-9: quoting was guessed, and a stray quotation mark swallowed the invoices after it."""
    HEADER = "Invoice number,Vendor,Amount,Invoice date\n"

    def test_an_unclosed_quote_costs_one_reported_row(self):
        result = read_csv(self.HEADER + 'INV-1,Alpha,10,2026-01-01\nINV-2,"Beta,20,2026-01-02\n'
                          "INV-3,Gamma,30,2026-01-03\nINV-4,Delta,40,2026-01-04\n")
        self.assertEqual(ids(result), ["INV-1", "INV-3", "INV-4"])
        self.assertEqual([e["row"] for e in result.errors], [3])
        self.assertIn("quotation mark", result.errors[0]["message"])

    def test_two_stray_quotes_do_not_swallow_the_rows_between(self):
        for closing in ('INV-4,Delta" Ltd,40,2026-01-04', 'INV-4,Delta",40,2026-01-04'):
            result = read_csv(self.HEADER + 'INV-1,Alpha,10,2026-01-01\nINV-2,"Beta,20,2026-01-02\n'
                              f"INV-3,Gamma,30,2026-01-03\n{closing}\nINV-5,Eps,50,2026-01-05\n")
            self.assertTrue({"INV-1", "INV-3", "INV-5"} <= set(ids(result)), closing)
            self.assertIn(3, [e["row"] for e in result.errors], closing)
            self.assertEqual(len(result.invoices) + len(result.errors), 5, closing)

    def test_a_quote_in_the_last_column_can_swallow_nothing_either(self):
        result = read_csv(self.HEADER + 'INV-1,Alpha,10,"2026-01-01\nINV-2,Beta,20,2026-01-02"\n')
        self.assertEqual(len(result.invoices) + len(result.errors), 2)
        self.assertEqual(result.errors[0]["row"], 2)

    def test_an_apostrophe_is_never_a_quote(self):
        result = read_csv("Invoice number,Vendor,Amount,Invoice date,Bank account\nINV-1,'Bolt',10,2026-01-01,1\n"
                          "INV-3,'Nut',10,2026-01-01,1\n"
                          'INV-2,"Acme, 12.50,2026-01-02,x",9999,2026-01-02,2\n')
        self.assertEqual([(i["id"], i["amount"]) for i in result.invoices],
                         [("INV-1", 10.0), ("INV-3", 10.0), ("INV-2", 9999.0)])

    def test_a_row_with_too_many_values_is_reported(self):
        result = read_csv(self.HEADER + "INV-1,Alpha,1,250.00,2026-01-01\nINV-2,Beta,20,2026-01-02,,\n"
                          "INV-3,Gamma,30,2026-01-03\n")
        self.assertEqual(ids(result), ["INV-2", "INV-3"])
        self.assertEqual(result.errors[0]["row"], 2)
        self.assertIn("5 values", result.errors[0]["message"])

    def test_proper_quoting_still_works(self):
        result = read_csv('Invoice number,Vendor,Memo,Amount,Invoice date,Bank account\r\n'
                          'INV-1,"Acme, Inc.","He said ""hi"", twice","1,250.00",2026-01-01,\r\n'
                          'INV-2,Beta,"first line\r\nsecond, line",20.00,2026-01-02\r\n'
                          'INV-3, "Gamma, Ltd" ,12" pipe,30.00,2026-01-03,GB33\r\n')
        self.assertEqual(result.errors, [])
        self.assertEqual([(i["vendor"], i["amount"]) for i in result.invoices],
                         [("Acme, Inc.", 1250.0), ("Beta", 20.0), ("Gamma, Ltd", 30.0)])

    def test_each_separator_is_recognised(self):
        for d in ",;\t|":
            text = d.join(HEAD[:4]) + "\n" + d.join(["INV-1", "Acme", "10.5", "2026-01-01"]) + "\n"
            self.assertEqual(ids(read_csv(text)), ["INV-1"], repr(d))
        text = "Rechnung;Lieferant;Datum;Betrag\nR-1;A, B, C;05.03.2026;1.234,50\nR-2;D, E, F;06.03.2026;2,50\n"
        self.assertEqual(read_table("a.csv", text.encode()).headers[1], "Lieferant")

    def test_a_file_of_quotes_is_read_quickly(self):
        import time
        start = time.perf_counter()
        read_table("a.csv", (self.HEADER + '"x\n""\n"""\n' * 40_000)[:400_000].encode())
        self.assertLess(time.perf_counter() - start, 5)


class StyleTests(unittest.TestCase):
    """PA-8: a number or date style remembered from another file overruled what this one proves."""

    def test_a_chosen_style_cannot_overrule_the_file(self):
        result = read_csv("Invoice number;Vendor;Amount;Invoice date\nINV-1;A;1.250;03/04/2026\n"
                          "INV-2;B;12,50;13/02/2026\n", date_order="MDY", decimal_style="point")
        self.assertEqual([(i["amount"], i["date"]) for i in result.invoices],
                         [(1250.0, "2026-04-03"), (12.5, "2026-02-13")])
        self.assertEqual(len(result.warnings), 2)

    def test_a_chosen_style_settles_an_open_question(self):
        result = read_csv("Invoice number;Vendor;Amount;Invoice date\nINV-1;A;1.250;03/04/2026\n",
                          date_order="DMY", decimal_style="comma")
        self.assertEqual([(i["amount"], i["date"]) for i in result.invoices], [(1250.0, "2026-04-03")])
        self.assertEqual(result.warnings, [])

    def test_dates_proving_both_orders_are_ambiguous_and_warned_about(self):
        self.assertEqual(detect_date_order(["13/02/2026", "02/13/2026"]), ("MDY", True))
        result = read_csv("Invoice number,Vendor,Amount,Invoice date\nINV-1,A,10,03/04/2026\n"
                          "INV-2,B,20,13/02/2026\nINV-3,C,30,02/13/2026\n")
        self.assertEqual((len(result.errors), len(result.warnings)), (1, 1))

    def test_the_page_uses_a_saved_style_only_for_an_open_question(self):
        from importlib.resources import files
        js = files("invoice_detector").joinpath("web/app.js").read_text(encoding="utf-8")
        self.assertIn("(info.date_order_ambiguous && saved && saved.date_order) || info.date_order", js)
        self.assertIn("(info.decimal_style_ambiguous && saved && saved.decimal_style) || info.decimal_style", js)
        self.assertNotIn("date_order_ambiguous && !saved", js)


class QuietlySkippedRowsTests(unittest.TestCase):
    def convert(self, *rows):
        return convert(Table(HEAD, [list(r) + [None] * (5 - len(r)) for r in rows]), MAPPING)

    def test_a_row_without_number_and_date_is_reported_not_blank(self):
        result = self.convert(["INV-1", "A", 1.0, "2026-01-01"], [None, "Real Vendor", 98000.0, None, "GB33"],
                              [None, "Real Vendor", None, None, "GB33"])
        self.assertEqual((ids(result), result.blank_rows), (["INV-1"], 0))
        self.assertEqual([e["row"] for e in result.errors], [3, 4])

    def test_totals_headings_and_blank_lines_are_still_skipped(self):
        result = self.convert(["INV-1", "Acme", 1.0, "2026-01-01"], [None] * 5, [None, "TOTAL", 1.0],
                              [None, "Total for Acme", 1.0], [None, "Total Acme", 1.0], [None, "Grand total:", 1.0],
                              [None, "Globex"], [None, None, 55.0])
        self.assertEqual((result.errors, result.blank_rows), ([], 7))

    def test_a_vendor_whose_name_starts_with_total_is_not_a_total(self):
        result = self.convert([None, "Total Energies", 5000.0], [None, "TotalEnergies SE", 5000.0])
        self.assertEqual((len(result.errors), result.blank_rows), (2, 0))


class CreditWordTests(unittest.TestCase):
    def test_paying_by_credit_card_does_not_make_a_credit_note(self):
        for text in ("Credit card", "credit-card", "Credit 30 days", "On credit", "Credit transfer", "Bill (Credit Card)",
                     "Credit terms"):
            self.assertFalse(is_credit_text(text), text)
        for text in ("Credit", "Credit note", "Vendor Credit", "CREDIT_MEMO", "Credit Card Credit", "Refund"):
            self.assertTrue(is_credit_text(text), text)

    def test_a_payment_type_column_is_not_the_document_type(self):
        for header in ("Payment type", "Vendor Type", "Account type"):
            self.assertIsNone(suggest_mapping(HEAD + [header])["kind"], header)
        self.assertEqual(suggest_mapping(HEAD + ["AP Document Type"])["kind"], "AP Document Type")


if __name__ == "__main__":
    unittest.main()
