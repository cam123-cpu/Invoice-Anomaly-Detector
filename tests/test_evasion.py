"""Ways a fraudster got past the detector (red team, December 2026), each kept as a test.

Any flag makes an invoice wait for a person, so "caught" here means: the invoice that steals
the money carries a flag."""
import time
import unittest
from dataclasses import replace
from datetime import date, timedelta

from invoice_detector import detection
from invoice_detector.detection import DetectionConfig, Invoice, detect

CFG = DetectionConfig(today="2026-06-30", use_ml=False)


def inv(inv_id, vendor="Harlow Timber", amount=100.0, day="2026-03-02", bank="USUAL", **kw):
    return Invoice(str(inv_id), vendor, amount, day if isinstance(day, str) else day.isoformat(), bank, **kw)


def history(paid=True, vendor="Harlow Timber", bank="USUAL", n=9):
    """Ordinary bills with different amounts, about three weeks apart, on Tuesdays."""
    out = []
    for k in range(n):
        d = date(2025, 9, 2) + timedelta(days=21 * k)
        out.append(inv(f"HT-{2000 + 37 * k}", vendor, 731.17 + 88.13 * (k * 5 % 9), d, bank,
                       paid=(d + timedelta(days=30)).isoformat() if paid else None))
    return out


def rules(invoices, inv_id, cfg=CFG):
    return {a.rule for a in detect(invoices, cfg) if a.invoice_id == inv_id}


class BankAccountTests(unittest.TestCase):
    """EV-1"""

    def test_the_second_invoice_to_a_mule_account_waits_too(self):
        for paid in (True, False):
            data = history(paid) + [inv("M-1", amount=803.4, day="2026-04-21", bank="MULE"),
                                    inv("M-2", amount=911.9, day="2026-05-05", bank="MULE")]
            for i in ("M-1", "M-2"):
                self.assertIn("bank_account_change", rules(data, i), (paid, i))

    def test_a_backdated_seed_does_not_make_an_account_old(self):
        for kind in ("invoice", "credit"):
            data = history() + [inv("S", amount=3.0, day="2024-12-03", bank="MULE", kind=kind),
                                inv("M-1", amount=803.4, day="2026-04-21", bank="MULE")]
            self.assertIn("bank_account_change", rules(data, "M-1"), kind)

    def test_a_blank_account_waits_only_when_the_vendor_always_shows_one(self):
        self.assertIn("no_bank_account", rules(history() + [inv("M", amount=803.4, day="2026-04-21", bank=None)], "M"))
        never = [replace(i, bank_idx=None) for i in history()]
        self.assertEqual(rules(never + [inv("M", amount=803.4, day="2026-04-21", bank=None)], "M"), set())

    def test_an_account_is_trusted_once_paid_or_checked_and_never_after_fraud(self):
        new = inv("N-1", amount=803.4, day="2026-04-21", bank="NEW")
        later = inv("N-2", amount=911.9, day="2026-05-05", bank="NEW")
        self.assertEqual(rules(history() + [replace(new, paid="2026-05-01"), later], "N-2"), set())
        self.assertEqual(rules(history() + [replace(new, bank_review="ok"), later], "N-2"), set())
        fraud = replace(new, bank_review="fraud", paid="2026-05-01")
        self.assertIn("bank_account_change", rules(history() + [fraud, later], "N-2"))
        elsewhere = inv("Z-1", "Another Vendor", 55.5, "2026-05-05", "NEW")
        self.assertIn("bank_account_change", rules(history() + [fraud, elsewhere], "Z-1"))

    def test_a_genuine_old_change_is_quiet_without_payment_records(self):
        """Imported history says nothing about payments. A vendor that moved banks long ago and
        has mostly billed to the new account since is not flagged on either side."""
        old = history(False)[:4]
        new = [replace(i, bank_idx="NEW") for i in history(False)[4:]]
        self.assertEqual([a for a in detect(old + new, CFG) if a.rule == "bank_account_change"], [])


class DuplicateTests(unittest.TestCase):
    """EV-2. (EV-6, a copy sent weeks later, is still open: see find_near_duplicates.)"""

    def test_the_paid_invoice_is_the_original_whatever_the_dates_say(self):
        data = history()
        original = data[5]
        day = date.fromisoformat(original.date)
        copies = {"same day, number sorts first": inv("0A-1", amount=original.amount, day=day),
                  "dated earlier": inv("X-9", amount=original.amount, day=day - timedelta(days=3)),
                  "same number, dated earlier": inv(original.id.replace("-", ""), amount=original.amount * 1.02,
                                                    day=day - timedelta(days=3)),
                  "a cent more, number sorts first": inv("0A-2", amount=original.amount + 0.01, day=day)}
        for case, copy in copies.items():
            self.assertTrue(rules(data + [copy], copy.id), case)
            self.assertEqual(rules(data + [copy], original.id), set(), case)

    def test_a_vendors_ordinary_price_is_not_a_copy(self):
        prices = [40.0, 40.0, 65.0, 40.0, 65.0, 90.0, 40.0]
        data = [inv(f"P-{k * 31}", amount=a, day=date(2026, 1, 6) + timedelta(days=21 * k)) for k, a in enumerate(prices)]
        self.assertEqual([a for a in detect(data, CFG) if a.rule == "near_duplicate"], [])


class CreditNoteTests(unittest.TestCase):
    """EV-4"""

    def test_a_credit_note_does_not_launder_a_paid_invoice(self):
        data = history()
        original = data[5]
        day = date.fromisoformat(original.date)
        credit = inv("CN-1", amount=original.amount, day=day + timedelta(days=15), bank=None, kind="credit",
                     reference=original.id)
        for amount in (original.amount * 1.005, original.amount * 0.98):
            copy = inv("INV" + original.id.replace("HT-", ""), amount=amount, day=day + timedelta(days=20))
            self.assertLessEqual({"duplicate_number", "reissued_invoice"}, rules(data + [credit, copy], copy.id))
        # A copy whose number also fits the credit note makes the credit ambiguous: both wait.
        copy = inv(original.id.replace("-", ""), amount=original.amount * 1.005, day=day + timedelta(days=20))
        self.assertIn("duplicate_number", rules(data + [credit, copy], copy.id))
        decoy = inv("D-1", amount=original.amount, day=day + timedelta(days=16))
        copy = inv("D-2", amount=original.amount * 1.01, day=day + timedelta(days=40))
        self.assertIn("reissued_invoice", rules(data + [credit, decoy, copy], "D-2"))


class ScheduleTests(unittest.TestCase):
    """EV-5"""

    def fee(self, period, n, copies):
        start = date(2025, 9, 2)
        data = [inv(f"FE-{100 + 17 * k}", "Gridco", 1480.2, start + timedelta(days=period * k)) for k in range(n)]
        return data + [inv(f"C{d}", "Gridco", 1480.2, start + timedelta(days=d)) for d in copies]

    def test_copies_on_a_finer_grid_are_still_copies(self):
        for period, n, copies in ((14, 15, [14 * 9 + 7]), (28, 8, [28 * 5 + 7, 28 * 5 + 14, 28 * 5 + 21]), (28, 8, [28 * 5 + 14])):
            data = self.fee(period, n, copies)
            flagged = {a.invoice_id for a in detect(data, CFG) if a.rule == "near_duplicate"}
            self.assertEqual(flagged, {f"C{d}" for d in copies}, (period, copies))


class LittleHistoryTests(unittest.TestCase):
    """EV-7: schemes that only the machine-learning check held, and that unrelated invoices released."""

    def company(self):
        return [i for k, name in enumerate(("Bramley Foods", "Osgood Glass", "Tern Couriers")) for i in
                (replace(x, id=f"{k}{x.id}") for x in history(vendor=name, bank=f"B{k}"))]

    def test_a_renamed_vendor_is_noticed_by_the_rules(self):
        for name in ("Harlow Timber Group", "Harlow Timber Accounts Receivable", "Timber Harlow", "Harlow"):
            self.assertIn("similar_vendor_name",
                          rules(history() + [inv("X", name, 803.4, "2026-04-21", "MULE")], "X"), name)

    def test_other_companies_with_a_word_in_common_are_not(self):
        for name in ("Timber", "Harlow Catering", "Norwood Timber"):
            self.assertNotIn("similar_vendor_name",
                             rules(history() + [inv("X", name, 803.4, "2026-04-21", "OTHER")], "X"), name)

    def test_a_warmed_up_vendor_is_noticed_by_the_rules(self):
        for n in (2, 3, 6):
            small = [inv(f"W{k * 7}", "Meridian Works", 150 + 7.3 * k, date(2025, 11, 4) + timedelta(days=21 * k), "MW")
                     for k in range(n)]
            big = inv("BIG", "Meridian Works", 28400.55, "2026-04-21", "MW")
            self.assertIn("new_vendor_large", rules(self.company() + small + [big], "BIG"), n)


class WorkLimitTests(unittest.TestCase):
    """EV-8, EV-9: noise must not switch checks off, and nothing may take minutes."""

    def test_one_vendors_flood_does_not_hide_anothers_copy(self):
        victim = [inv("V-1041", "Zeta Supplies", 5000.0), inv("V-1041A", "Zeta Supplies", 5000.4, "2026-03-04")]
        flood = [inv(f"P-{k}", "Alpha Junk", 100 + (k % 90) / 100, "1990-01-01") for k in range(3000)]
        crowd = [inv(f"K-{k * 13}", "Zeta Supplies", 1 + k / 10, "2026-03-03") for k in range(400)]
        found = detect(flood + crowd + victim, CFG)
        self.assertIn("near_duplicate", {a.rule for a in found if a.invoice_id == "V-1041A"})
        unchecked = {a.invoice_id for a in found if a.rule == "not_checked"}
        self.assertTrue(unchecked and all(i.startswith("P-") for i in unchecked))
        self.assertEqual(detection.incomplete_checks(found, CFG), [f"not_checked: {len(unchecked)} invoice(s)"])
        self.assertEqual(detection.incomplete_checks(detect(victim, CFG), CFG), [])

    def test_junk_names_do_not_hide_a_look_alike(self):
        real = [inv(f"L{k}", "Zeta Supplies International", 100 + 9.7 * k, f"2026-02-{3 + k:02d}") for k in range(4)]
        fake = inv("LX", "Zeta Suppiles International", 111.1, "2026-03-04", "OTHER")
        letters = "abcdefghjk"
        junk = [inv(f"N{k}", "Zq" + "".join(letters[int(c)] for c in f"{k * 7919 % 10**6:06d}"), 5.0 + k / 100, "2026-01-06", f"B{k}")
                for k in range(3000)]
        self.assertIn("similar_vendor_name",
                      {a.rule for a in detection.find_similar_vendor_names(junk + real + [fake]) if a.invoice_id == "LX"})

    def test_large_ledgers_stay_quick(self):
        start = date(2025, 1, 6)
        busy = [inv(f"Q-{k * 7}", "Busy", 20 + (k * 37 % 20000) / 7, start + timedelta(days=k % 400)) for k in range(20_000)]
        bills = [inv(f"R-{k}", f"V{k % 50}xx{k % 50}", 20 + k / 7, start + timedelta(days=k % 400), None) for k in range(8000)]
        credits = [replace(b, id=f"C-{k}", kind="credit", reference=b.id) for k, b in enumerate(bills)]
        one_day = [inv(f"D-{k}", "Daily", 6000.0 + k, "2026-03-03") for k in range(8000)]
        alike = [inv(f"A-{k}", f"Company {k * 7919 % 99991} Trading", 9.5 + k, "2026-03-03", f"B{k}") for k in range(8000)]
        for name, data in (("one vendor", busy), ("credits", bills + credits), ("one day", one_day), ("alike", alike)):
            began = time.perf_counter()
            detect(data, CFG)
            self.assertLess(time.perf_counter() - began, 15, name)   # seconds on a laptop; was minutes

    def test_an_amount_that_is_not_a_number_waits_and_stops_nothing(self):
        for bad in (float("nan"), float("inf"), 0.0, -5.0, 1e308):
            data = history() + [inv("BAD", amount=bad, day="2026-04-21"), inv("M", amount=803.4, day="2026-04-21", bank="MULE")]
            self.assertEqual(rules(data, "BAD"), {"not_checked"}, bad)
            self.assertIn("bank_account_change", rules(data, "M"))


if __name__ == "__main__":
    unittest.main()
