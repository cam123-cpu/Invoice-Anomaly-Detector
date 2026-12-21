"""Fifth pen-test round: attacks on the readers, the audit trail and the deployment, kept as tests."""
import os
import re
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from invoice_detector import isolation
from invoice_detector.importer import FileProblem
from invoice_detector.isolation import CompanyGate, TooManyFiles, deadline_after, run_isolated

ROOT = Path(__file__).resolve().parents[1]


class CompanyGateTests(unittest.TestCase):
    """One company's uploads used to take every reader and every request thread."""

    def test_one_company_always_leaves_a_reader_for_the_others(self):
        gate, inside, release = CompanyGate(slots=2), [], threading.Event()

        def upload(org):
            with gate.enter(org, deadline_after(5)):
                inside.append(org)
                release.wait(5)

        threads = [threading.Thread(target=upload, args=("greedy",)) for _ in range(5)]
        for t in threads:
            t.start()
        time.sleep(0.3)
        self.assertEqual(inside, ["greedy"])      # one of the two readers, not both
        other = threading.Thread(target=upload, args=("other",))
        other.start()
        time.sleep(0.3)
        self.assertIn("other", inside)
        release.set()
        for t in [*threads, other]:
            t.join(5)
        self.assertEqual(gate._companies, {})     # nothing is left behind
        self.assertEqual(gate._in_progress, 0)

    def test_a_queue_is_refused_at_once_instead_of_holding_threads(self):
        gate = CompanyGate(slots=4, per_company=2, total=3)
        with gate.enter("a", deadline_after(1)), gate.enter("a", deadline_after(1)):
            start = time.monotonic()
            with self.assertRaises(TooManyFiles), gate.enter("a", deadline_after(5)):
                pass
            self.assertLess(time.monotonic() - start, 1)
            with gate.enter("b", deadline_after(1)):
                with self.assertRaises(TooManyFiles), gate.enter("c", deadline_after(5)):
                    pass
        self.assertEqual((gate._companies, gate._in_progress), ({}, 0))

    def test_the_default_is_at_least_two_readers(self):
        with mock.patch.dict(os.environ, {"ISOLATION_MAX_PROCESSES": ""}), mock.patch("os.cpu_count", return_value=1):
            self.assertEqual(isolation._max_processes(), 2)


class ReaderProcessTests(unittest.TestCase):
    def test_the_reader_does_not_see_the_servers_secrets(self):
        with mock.patch.dict(os.environ, {"SECRET_KEY": "s3cret", "DATABASE_URL": "postgresql://x"}):
            names = run_isolated("slow_target:environment")
        self.assertNotIn("SECRET_KEY", names)
        self.assertNotIn("DATABASE_URL", names)
        self.assertIn("PATH", {n.upper() for n in names})

    @unittest.skipIf(sys.platform == "darwin", "macOS has no per-process memory limit")
    def test_a_memory_bomb_is_stopped(self):
        with self.assertRaises(FileProblem) as ctx:
            run_isolated("slow_target:hog", memory_mb=600)
        self.assertNotIn("took longer", str(ctx.exception))


class MissingModelTests(unittest.TestCase):
    """scikit-learn that can't be loaded used to look like a clean ledger."""

    def test_a_check_that_did_not_run_is_reported(self):
        from invoice_detector.detection import ml_available
        self.assertTrue(ml_available())
        with mock.patch.dict(sys.modules, {"sklearn.ensemble": None}):
            self.assertFalse(ml_available())


class DeploymentTests(unittest.TestCase):
    """The web app container used to be handed the PostgreSQL superuser's password."""

    def service(self, name):
        text = (ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
        return re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  \w[\w-]*:\n|^\w)", text).group(1)

    def test_the_web_app_never_gets_the_owner_login(self):
        app = self.service("app")
        self.assertNotRegex(app, r"(?i)admin_url|app_db_password|postgres_password")
        self.assertIn("service_completed_successfully", app)
        self.assertIn("database_admin_url", self.service("admin"))
        for name in ("app", "admin"):
            self.assertIn("no-new-privileges", self.service(name))
            self.assertIn("cap_drop: [ALL]", self.service(name))


class WorkbookBombTests(unittest.TestCase):
    """Two ways round the workbook caps, found when the first fixes were attacked again."""

    SHEET = "xl/worksheets/sheet1.xml"

    def workbook(self):
        import io

        from openpyxl import Workbook
        wb, buf = Workbook(), io.BytesIO()
        wb.active.append(["Invoice number", "Vendor", "Amount", "Invoice date"])
        wb.active.append(["I1", "Acme", 5, "2026-01-05"])
        wb.save(buf)
        return buf.getvalue()

    def patched(self, change, rename=None, sheet_only=True):
        import io
        import zipfile
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(self.workbook())) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
            for name in src.namelist():
                data = src.read(name)
                if name == self.SHEET:
                    data = change(data)
                    name = rename or name
                elif rename and name.endswith((".rels", "[Content_Types].xml")):
                    data = data.replace(b"sheet1.xml", rename.rsplit("/", 1)[1].encode())
                dst.writestr(name, data)
        return out.getvalue()

    def test_the_row_cap_counts_oddly_named_and_utf16_sheets(self):
        from invoice_detector import importer
        rows = b"".join(b'<row r="%d"/>' % i for i in range(10, 400))

        def more(data):
            return data.replace(b"</sheetData>", rows + b"</sheetData>")

        def utf16(data):
            text = re.sub(r"<\?xml.*?\?>", "", more(data).decode())
            return ('<?xml version="1.0" encoding="UTF-16"?>' + text).encode("utf-16")

        with mock.patch.object(importer, "MAX_WORKBOOK_ROWS", 300):
            for data in (self.patched(more), self.patched(more, "xl/worksheets/sheet1.dat"), self.patched(utf16)):
                with self.assertRaisesRegex(FileProblem, "too many to read safely"):
                    importer._check_xlsx(data)
            importer._check_xlsx(self.workbook())

    def test_a_sheet_in_an_encoding_the_counter_cannot_read_is_refused(self):
        from invoice_detector import importer
        odd = self.patched(lambda d: b'<?xml version="1.0" encoding="cp037"?>' + re.sub(rb"<\?xml.*?\?>", b"", d))
        with self.assertRaisesRegex(FileProblem, "unusual text encoding"):
            importer._check_xlsx(odd)

    def test_a_merge_bomb_is_refused_by_the_annotated_export_too(self):
        from invoice_detector.excel_out import annotate
        from invoice_detector.importer import read_table
        merge = b'</sheetData><mergeCells count="1"><mergeCell ref="A5:XFD1048576"/></mergeCells>'
        bomb = self.patched(lambda d: d.replace(b"</sheetData>", merge))
        table = read_table("a.xlsx", self.workbook())
        start = time.monotonic()
        with self.assertRaises(Exception):   # openpyxl wraps the refusal; the API answers 422 either way
            annotate("a.xlsx", bomb, table, {"I1": 2}, [], {}, "Acme")
        self.assertLess(time.monotonic() - start, 5)
