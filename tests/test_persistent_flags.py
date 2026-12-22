"""A flag or a verdict on a bank account can't be washed away by adding more invoices."""
import unittest

from support import DbTestCase

from invoice_detector.detection import DetectionConfig, detect

CFG = DetectionConfig(use_ml=False)


class PersistentFlagTests(DbTestCase):
    def add(self, n, bank, prefix, start=0, vendor="Acme Supplies"):
        for i in range(start, start + n):
            self.app.add_invoice(self.a, f"{prefix}{i}", vendor, 900.0 + 37 * i, f"2026-0{1 + i // 28}-{1 + i % 28:02d}",
                                 bank, "alice")

    def run_detection(self):
        inputs = self.app.detection_inputs(self.a)
        found = detect(inputs, CFG)
        self.app.save_flags(self.a, found, checked=[i.id for i in inputs])
        return {(a.invoice_id, a.rule) for a in found}

    def stored(self, invoice_id):
        return {a["rule"] for a in self.app.list_anomalies(self.a, None) if a["invoice_id"] == invoice_id}

    def test_flooding_invoices_does_not_lift_the_first_flag(self):
        self.add(9, "GOOD-1", "G")
        self.add(1, "MULE-9", "M", start=10)
        self.run_detection()
        self.assertIn("bank_account_change", self.stored("M10"))
        self.add(14, "MULE-9", "M", start=11)
        found = self.run_detection()
        self.assertNotIn(("M10", "bank_account_change"), found)   # the detector alone is fooled ...
        self.assertIn("bank_account_change", self.stored("M10"))  # ... the stored flag is not

    def test_a_reviewed_or_paid_invoice_can_lose_its_flag(self):
        self.add(9, "GOOD-1", "G")
        self.add(1, "MULE-9", "M", start=10)
        self.run_detection()
        self.app.set_review(self.a, "M10", "dismissed", "alice")
        self.app.save_flags(self.a, [])
        self.assertEqual(self.stored("M10"), set())

    def test_an_account_confirmed_as_fraud_stays_untrusted(self):
        self.add(9, "GOOD-1", "G")
        self.add(1, "MULE-9", "M", start=10)
        self.run_detection()
        self.app.set_review(self.a, "M10", "confirmed", "alice")
        reviews = {i.id: i.bank_review for i in self.app.detection_inputs(self.a)}
        self.assertEqual((reviews["M10"], reviews["G1"]), ("fraud", None))
        self.add(14, "MULE-9", "M", start=11)
        self.assertIn(("M20", "bank_account_change"), self.run_detection())

    def test_a_real_vendor_quoted_in_a_fraud_is_cleared_with_one_decision(self):
        """Otherwise a fake invoice quoting a competitor's account would freeze that competitor for good."""
        self.add(9, "GOOD-1", "G")
        self.add(6, "BEE-2", "B", vendor="Bee Logistics")
        self.add(1, "BEE-2", "M", start=10)             # "Acme" asks for money to Bee's account
        self.run_detection()
        self.assertNotIn("bank_account_change", self.stored("B1"))
        self.app.set_review(self.a, "M10", "confirmed", "alice")
        self.run_detection()
        self.assertTrue(all("bank_account_change" in self.stored(f"B{i}") for i in range(6)))
        self.app.set_review(self.a, "B1", "dismissed", "alice", because="bank_account_change")
        self.run_detection()
        self.assertFalse(any("bank_account_change" in self.stored(f"B{i}") for i in range(6)))
        self.add(1, "BEE-2", "M", start=11)             # still never trusted for Acme
        self.run_detection()
        self.assertIn("bank_account_change", self.stored("M11"))

    def test_confirming_fraud_for_another_reason_still_marks_the_account(self):
        """Round 2, F1: choosing "shared bank account" as the reason used to skip the fraud mark."""
        self.add(9, "GOOD-1", "G")
        self.add(1, "MULE-9", "M", start=10)
        self.app.add_invoice(self.a, "W1", "Widgets W", 800.0, "2026-04-05", "MULE-9", "bob")
        self.run_detection()
        rules = self.stored("M10")
        self.assertIn("bank_account_change", rules)
        other = sorted(rules - {"bank_account_change"})[0]
        self.app.set_review(self.a, "M10", "confirmed", "alice", because=other)
        reviews = {i.id: i.bank_review for i in self.app.detection_inputs(self.a)}
        self.assertEqual(reviews["M10"], "fraud")
        self.assertIn(("W1", "bank_account_change"), self.run_detection())

    def test_a_payment_does_not_overrule_a_review_changed_meanwhile(self):
        """Round 2, F2: the payment re-reads the review inside its transaction."""
        from invoice_detector.db import FlagsChanged
        self.add(9, "GOOD-1", "G")
        self.add(1, "MULE-9", "M", start=10)
        self.run_detection()
        self.app.set_review(self.a, "M10", "dismissed", "alice")
        flags = {i: frozenset(self.stored(i)) for i in ("M10",)}
        before = self.app.review_states(self.a)
        self.app.set_review(self.a, "M10", "confirmed", "bob", action="do_not_pay")   # lands in between
        with self.assertRaises(FlagsChanged):
            self.app.mark_paid(self.a, ["M10"], "carol", expected_flags=flags,
                               expected_reviews={"M10": before.get("M10")})
        self.assertEqual(self.app.mark_paid(self.a, ["M10"], "carol", expected_flags=flags,
                                            expected_reviews={"M10": self.app.review_states(self.a)["M10"]}), ["M10"])

    def test_accepting_a_large_change_counts_only_after_the_second_approval(self):
        self.app.create_user(self.a, "alice", "alice-password-123", "admin")
        self.app.create_user(self.a, "bob", "bob-password-1234", "accountant")
        self.add(9, "GOOD-1", "G")
        self.app.add_invoice(self.a, "BIG", "Acme Supplies", 50_000.0, "2026-02-02", "NEW-2", "carol")
        self.run_detection()
        self.app.set_review(self.a, "BIG", "dismissed", "alice", because="bank_account_change")
        def verdict():
            return next(i.bank_review for i in self.app.detection_inputs(self.a) if i.id == "BIG")
        self.assertIsNone(verdict())
        self.app.approve_review(self.a, "BIG", "bob")
        self.assertEqual(verdict(), "ok")


if __name__ == "__main__":
    unittest.main()
