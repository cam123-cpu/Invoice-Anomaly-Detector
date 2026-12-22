"""EV-3: an invoice no detection run has looked at used to be shown as ready to pay."""
import io
import unittest

from openpyxl import load_workbook
from support import DbTestCase, forget_cookies, make_settings

from invoice_detector.importer import convert, read_table

PW = "alice-password-123"
MAP = {"id": "Invoice", "vendor": "Vendor", "amount": "Amount", "date": "Date", "bank_account": "Bank"}


class UncheckedInvoiceTests(DbTestCase):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient

        from invoice_detector.api import create_app
        self.client = forget_cookies(TestClient(create_app(make_settings(), db=self.app)))
        self.app.create_user(self.a, "alice", PW, "admin")
        token = self.client.post("/login", json={"username": "alice", "password": PW}).json()["access_token"]
        self.h = {"Authorization": f"Bearer {token}"}

    def bulk(self, *ids):
        rows = [{"id": i, "vendor": "Acme", "amount": 9000.55, "date": "2026-01-06", "bank_account": "EVIL"} for i in ids]
        return self.client.post("/invoices/bulk", json=rows, headers=self.h)

    def pay(self, *ids):
        return self.client.post("/payments", json={"invoice_ids": list(ids)}, headers=self.h)

    def test_an_unchecked_invoice_is_not_payable_anywhere(self):
        self.bulk("N1")
        r = self.pay("N1")
        self.assertEqual(r.status_code, 409)
        self.assertIn("Run detection first", r.json()["detail"])
        self.assertEqual([i["decision"] for i in self.client.get("/invoices", headers=self.h).json()], ["review"])
        s = self.client.get("/summary", headers=self.h).json()
        self.assertEqual((s["not_checked"], s["decisions"]["pay"], s["decisions"]["review"]), (1, 0, 1))
        book = load_workbook(io.BytesIO(self.client.get("/export/payment-file.xlsx", headers=self.h).content))
        self.assertEqual(book["Review first"].cell(2, 1).value, "N1")
        self.assertNotIn("N1", [c.value for c in book["Ready to pay"]["A"]])
        self.assertEqual(self.client.get("/review-queue", headers=self.h).json(), [])   # nothing to review yet

    def test_one_run_clears_what_it_saw_and_nothing_added_later(self):
        self.bulk("N1")
        self.client.post("/detect", headers=self.h)
        flagged = {i["invoice_id"] for i in self.client.get("/review-queue", headers=self.h).json()}
        self.assertEqual(self.client.get("/summary", headers=self.h).json()["not_checked"], 0)
        if "N1" not in flagged:
            self.assertEqual(self.pay("N1").status_code, 200)
        self.bulk("N2")
        self.assertEqual(self.pay("N2").status_code, 409)

    def test_companies_keep_separate_records(self):
        self.app.add_invoice(self.b, "N1", "Acme", 5.0, "2026-01-06", None, "bob")
        self.bulk("N1")
        self.client.post("/detect", headers=self.h)
        self.assertEqual((self.app.unchecked_invoices(self.a), self.app.unchecked_invoices(self.b)), (set(), {"N1"}))


class MoneyMeaningTests(unittest.TestCase):
    def load(self, *rows, headers="Invoice;Vendor;Amount;Date;Bank"):
        text = "\n".join([headers, *rows])
        return convert(read_table("a.csv", text.encode()), MAP, "MDY")

    def test_a_second_currency_is_refused_not_added_up(self):
        out = self.load("A1;Acme;$100.00;2026-01-05;1", "A2;Acme;$120.00;2026-01-06;1", "A3;Kaito;¥100000;2026-01-07;2")
        self.assertEqual([i["id"] for i in out.invoices], ["A1", "A2"])
        self.assertIn("JPY", out.errors[0]["message"])

    def test_a_currency_column_counts_too_and_a_dollar_sign_fits_any_dollar(self):
        head = "Invoice;Vendor;Amount;Date;Bank;Currency"
        out = self.load("A1;Acme;$100.00;2026-01-05;1;CAD", "A2;Acme;$120.00;2026-01-06;1;", "A3;B;5.00;2026-01-07;2;EUR",
                        headers=head)
        self.assertEqual([i["id"] for i in out.invoices], ["A1", "A2"])
        self.assertEqual(len(out.errors), 1)
        self.assertEqual(self.load("A1;Acme;100.00;2026-01-05;1", "A2;Acme;€5.00;2026-01-05;1").errors, [])

    def test_an_account_excel_shortened_is_refused(self):
        out = self.load("A1;Acme;100.00;2026-01-05;1.23457E+15", "A2;Acme;100.00;2026-01-06;GB33BUKB20201555555555",
                        "A3;Acme;100.00;2026-01-07;12345678")
        self.assertEqual([i["id"] for i in out.invoices], ["A2", "A3"])
        self.assertIn("shortened", out.errors[0]["message"])
        from openpyxl import Workbook
        wb, buf = Workbook(), io.BytesIO()
        wb.active.append(["Invoice", "Vendor", "Amount", "Date", "Bank"])
        wb.active.append(["A1", "Acme", 5, "2026-01-05", 1234567890123456789])
        wb.active.append(["A2", "Acme", 5, "2026-01-05", 12345678])
        wb.save(buf)
        out = convert(read_table("a.xlsx", buf.getvalue()), MAP, "MDY")
        self.assertEqual([i["bank_account"] for i in out.invoices], ["12345678"])


if __name__ == "__main__":
    unittest.main()
