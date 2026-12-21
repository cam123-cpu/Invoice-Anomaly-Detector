"""Anomaly detection: transparent rules, an Isolation Forest, and a combined risk score.

Rules are explainable and auditable; the ML model catches unusual combinations the rules
don't anticipate. Output is a ranked list of signals for HUMAN review, not proof of fraud.
"""
import math
import re
from bisect import bisect_left, bisect_right, insort
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date as Date
from difflib import SequenceMatcher
from itertools import combinations
from statistics import median

from .textnorm import mixed_script_words, skeleton, spelling


@dataclass(frozen=True)
class Invoice:
    id: str
    vendor: str
    amount: float
    date: str  # ISO yyyy-mm-dd
    bank_idx: str | None = None  # blind index of the bank account, never the account itself
    totals_issue: str | None = None  # read from the invoice document: its own arithmetic doesn't add up
    kind: str = "invoice"            # "invoice", or "credit" for a credit note (amount stays positive)
    reference: str | None = None     # on a credit note: the invoice number it says it applies to
    paid: str | None = None          # date it was marked paid, if it has been
    bank_issue: str | None = None    # what is wrong with the bank account as written (a bad IBAN check)
    bank_review: str | None = None   # a person's verdict on this invoice's bank account: "ok" or "fraud"


@dataclass(frozen=True)
class Anomaly:
    invoice_id: str
    rule: str
    severity: str  # "high" | "medium" | "low"
    detail: str


@dataclass(frozen=True)
class DetectionConfig:
    approval_threshold: float = 10_000.0  # amounts at/above this need extra sign-off
    below_threshold_pct: float = 0.05     # "just under" = within 5% below the threshold
    near_duplicate_days: int = 10
    split_window_days: int = 3
    outlier_z: float = 4.0                # robust z-score on log amounts
    min_history: int = 8                  # invoices a vendor needs before outlier checks
    name_similarity: float = 0.85
    new_vendor_max_invoices: int = 2
    new_vendor_multiple: float = 5.0      # x the overall median amount
    use_ml: bool = True
    ml_min_rows: int = 50
    ml_sensitivity: float = 6.0           # lower = more ML flags
    future_days: int = 7                  # an invoice dated further ahead than this is flagged
    today: str | None = None              # ISO date to measure "future" from; None = the real today
    sequential_run: int = 4               # this many gap-free invoice numbers = a captive vendor


DEFAULT_CONFIG = DetectionConfig()
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}

# How strongly each rule suggests a problem (0-1). Combined with a noisy-OR in risk_scores.
RULE_WEIGHT = {
    "duplicate": 0.80,
    "bank_account_change": 0.80,
    "shared_bank_account": 0.70,
    "amount_outlier": 0.55,
    "totals_mismatch": 0.45,
    "credited_invoice": 0.65,
    "matched_credit": 0.65,
    "unmatched_credit": 0.45,
    "duplicate_credit": 0.5,
    "duplicate_number": 0.7,
    "future_date": 0.4,
    "sequential_numbers": 0.3,
    "reissued_invoice": 0.35,
    "split_invoice": 0.50,
    "near_duplicate": 0.50,
    "similar_vendor_name": 0.50,
    "confusable_vendor_name": 0.75,
    "mixed_script_name": 0.50,
    "invalid_bank_account": 0.45,
    "no_bank_account": 0.35,
    "not_checked": 0.35,
    "new_vendor_large": 0.40,
    "ml_outlier": 0.35,
    "below_threshold": 0.20,
    "round_amount": 0.15,
    "weekend_invoice": 0.10,
}

# Plain-English name and explanation of each rule, for people (web app, Excel output).
RULE_INFO = {
    "duplicate": ("Duplicate", "Same vendor, amount and date as an earlier invoice"),
    "bank_account_change": ("New bank account", "Goes to a bank account this established vendor has never been paid on"),
    "shared_bank_account": ("Shared bank account", "The same bank account is used by another vendor"),
    "amount_outlier": ("Unusual amount", "Far above this vendor's normal invoice amount"),
    "split_invoice": ("Possible split", "Several invoices in a few days that together pass the approval limit"),
    "near_duplicate": ("Near-duplicate", "Same vendor and (almost) the same amount a few days apart"),
    "similar_vendor_name": ("Look-alike vendor", "Vendor name is almost identical to another vendor's"),
    "confusable_vendor_name": ("Look-alike characters",
                               "Vendor name looks exactly like an existing vendor's but uses different characters"),
    "mixed_script_name": ("Mixed alphabets", "Vendor name mixes letters from different alphabets in one word"),
    "invalid_bank_account": ("Bad IBAN", "The bank account is written as an IBAN but its check digits are wrong"),
    "no_bank_account": ("No bank account", "This vendor's invoices always show a bank account, and this one doesn't"),
    "not_checked": ("Not fully checked", "A check could not be completed for this invoice, so look at it by hand"),
    "new_vendor_large": ("Large invoice, little history", "Large invoice from a vendor with little history"),
    "ml_outlier": ("Unusual pattern", "Statistical model found an unusual mix of amount, timing and vendor history"),
    "below_threshold": ("Just under limit", "Amount is just below the approval threshold"),
    "round_amount": ("Round amount", "Suspiciously round figure"),
    "weekend_invoice": ("Weekend date", "Invoice is dated on a weekend"),
    "totals_mismatch": ("Totals don't add up", "The invoice's line items, subtotal, tax and total don't agree"),
    "credited_invoice": ("Cancelled by a credit note", "A credit note for the same vendor and amount cancels this invoice"),
    "matched_credit": ("Cancels an invoice", "This credit note cancels a specific invoice in full"),
    "unmatched_credit": ("Credit with no matching invoices", "Credit note from a vendor with nothing, or less, billed"),
    "duplicate_credit": ("Duplicate credit note", "Same vendor, amount and date as another credit note"),
    "duplicate_number": ("Same invoice number", "The vendor already sent an invoice with this number, written slightly differently"),
    "future_date": ("Future date", "Invoice is dated well after today"),
    "sequential_numbers": ("No gaps in numbering", "This vendor's invoice numbers to you run without gaps: you may be their only customer"),
    "reissued_invoice": ("Replaces a cancelled invoice",
                         "Same vendor and amount as an invoice a credit note cancelled: pay it once the credit is confirmed"),
}


def _day(inv: Invoice) -> Date:
    return Date.fromisoformat(inv.date)


def _cents(amount: float) -> int:
    """Money as integer cents. Float equality misses a second copy of the same bill
    (1003.4 and 1003.4000000000001) and misses a round thousand that is one ulp off."""
    return round(amount * 100)


def _vendor_key(name: str) -> str:
    """Same vendor for detection when the names look the same: case, spacing, invisible
    characters, fullwidth forms, accents, and letters from other alphabets that look like
    Latin ones (the Unicode confusable skeleton, see textnorm.py). "Асmе Соrр" typed with
    Cyrillic letters is grouped with "Acme Corp", so a new bank account, a duplicate or a
    near-duplicate is still seen; find_confusable_vendors flags the odd spelling itself.

    Letter differences stay different on purpose: "Acme Suppiles" must still look
    like a different vendor. Legal suffixes and punctuation are not stripped here;
    that would hide a look-alike. Document intake folds those separately, and only
    after a person can see the warning."""
    return skeleton(name)


def _by_vendor(invoices: list[Invoice]) -> dict[str, list[Invoice]]:
    groups: dict[str, list[Invoice]] = defaultdict(list)
    for inv in sorted(invoices, key=lambda i: (i.date, i.id)):
        groups[_vendor_key(inv.vendor)].append(inv)
    return groups


def _original_first(inv: Invoice) -> tuple:
    """Sort order for "which of these is the original?". The one that was paid is, whatever
    the dates and numbers say: both are chosen by whoever sends the copy."""
    return (inv.paid is None, inv.date, inv.id)


def _log_scale(log_amounts: list[float]) -> tuple[float, float]:
    """Median and MAD of a vendor's log amounts, for the robust z-score below. The MAD is floored at 5% so very consistent vendors don't trigger on tiny changes,
    and one huge invoice can't hide itself by inflating the baseline."""
    med = median(log_amounts)
    return med, max(median(abs(x - med) for x in log_amounts), 0.05)


def _robust_log_z(amount: float, scale: tuple[float, float]) -> float:
    """Robust z-score of log(amount) against a vendor's history."""
    med, mad = scale
    return 0.6745 * (math.log(amount) - med) / mad


# ---------------------------------------------------------------- rules
def find_duplicates(invoices: list[Invoice]) -> list[Anomaly]:
    """Same vendor + amount + date as another invoice. The paid one is the original."""
    seen: dict[tuple, Invoice] = {}
    out = []
    for inv in sorted(invoices, key=_original_first):
        key = (_vendor_key(inv.vendor), _cents(inv.amount), inv.date)
        if key in seen:
            out.append(Anomaly(inv.id, "duplicate", "high", f"duplicate of {seen[key].id}{_paid_note(seen[key])}"))
        else:
            seen[key] = inv
    return out


def _paid_note(inv: Invoice) -> str:
    return f", which was already paid on {inv.paid}" if inv.paid else ""


def find_near_duplicates(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG,
                         incomplete: dict[str, str] | None = None) -> list[Anomaly]:
    """Same vendor + amount a few days apart (a re-submitted invoice with a new date).
    Monthly fixed-price subscriptions are further apart than the window, so they pass.

    Two passes: the exact amount inside the window (or off a fixed fee's schedule), then almost
    the same amount (_close_amount_copies). At most one flag per invoice.

    Known gap: a copy sent weeks later under a new number, from a vendor without a schedule,
    is not flagged. A rule for it held 2.9% more of the genuine unpaid invoices when measured.
    `incomplete` collects {invoice id: why} for invoices a pass could not finish."""
    groups: dict[tuple, list[Invoice]] = defaultdict(list)
    for inv in sorted(invoices, key=lambda i: (i.date, i.id)):
        groups[(_vendor_key(inv.vendor), _cents(inv.amount))].append(inv)
    out: dict[str, Anomaly] = {}

    def flag(cur: Invoice, original: Invoice, detail: str) -> None:
        # If only the later one was paid, the unpaid one is the copy, however early it is dated.
        if cur.paid and not original.paid:
            cur, original = original, cur
        out.setdefault(cur.id, Anomaly(cur.id, "near_duplicate", "medium",
                                       f"same vendor and amount as {original.id}, {detail}{_paid_note(original)}"))

    for group in groups.values():
        rhythm = _rhythm(group)
        on_grid: set[int] = set()
        if rhythm:
            start = _day(group[0])
            slots: dict[int, list[tuple]] = defaultdict(list)
            for idx, inv in enumerate(group):
                delta = (_day(inv) - start).days
                slot = (delta + rhythm // 2) // rhythm
                dist = abs(delta - slot * rhythm)
                if slot >= 0 and dist <= 1:
                    slots[slot].append((inv.paid is None, dist, inv.date, inv.id, idx))
                    on_grid.add(idx)
            for members in slots.values():
                # The bill that was paid, or else the one closest to the grid date, is the
                # scheduled one. Another bill in the same slot is a copy, even when it arrived
                # a day earlier and would otherwise become the new "schedule".
                members.sort()
                keeper = group[members[0][-1]]
                for *_, idx in members[1:]:
                    cur = group[idx]
                    if cur.date == keeper.date:
                        continue
                    gap = abs((_day(cur) - _day(keeper)).days)
                    flag(cur, keeper, f"{gap} day(s) from the regular billing date")
        # Between two scheduled bills there is nothing to pay, so on a schedule longer than the
        # window an extra bill counts as a copy until most of the period has passed.
        window = max(cfg.near_duplicate_days, int(0.75 * rhythm)) if rhythm else cfg.near_duplicate_days
        for idx in range(1, len(group)):
            if idx in on_grid:
                continue
            prev, cur = group[idx - 1], group[idx]
            gap = (_day(cur) - _day(prev)).days
            if 0 < gap <= window:
                flag(cur, prev, f"{gap} day(s) apart")
    for a in _close_amount_copies(invoices, cfg, incomplete):
        out.setdefault(a.invoice_id, a)
    return list(out.values())


VENDOR_COMPARE_BUDGET = 100_000   # comparisons per vendor and check. Each vendor has its own, so a flood of
                                  # invoices from one can't switch a check off for the others.


def _close_amounts(a: Invoice, b: Invoice) -> bool:
    """Within 1% or 1.00 of each other (whichever is wider), but not the same to the cent:
    exactly equal amounts are the duplicate and near-duplicate checks' business."""
    ca, cb = _cents(a.amount), _cents(b.amount)
    return 0 < abs(ca - cb) <= max(100, round(0.01 * max(ca, cb)))


def _similar_numbers(a: str, b: str) -> bool:
    """Invoice numbers that look like one edited into the other, not like the next number:
    a short suffix or prefix added (1041 / 1041A / 1041-2), two neighbouring characters
    swapped (1041 / 1014), or one digit changed so that it is not a nearby number
    (1041 / 1941; but 1041 / 1042 is the vendor's next invoice). Numbers that are the same
    once formatting is gone are duplicate_number's business."""
    (ka, na), (kb, nb) = _number_key(a), _number_key(b)
    if ka == kb or not ka or not kb:
        return False
    short, long_ = sorted((ka, kb), key=len)
    if len(long_) - len(short) <= 3 and len(short) >= 3 and (long_.startswith(short) or long_.endswith(short)):
        return True
    if len(ka) != len(kb):
        return False
    diff = [i for i in range(len(ka)) if ka[i] != kb[i]]
    if len(diff) == 2 and diff[1] == diff[0] + 1 and ka[diff[0]] == kb[diff[1]] and ka[diff[1]] == kb[diff[0]]:
        return True
    return len(diff) == 1 and na is not None and nb is not None and abs(na - nb) >= 10


def _close_amount_copies(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG,
                         incomplete: dict[str, str] | None = None) -> list[Anomaly]:
    """near_duplicate, second pass: the same bill sent again with the amount nudged by a cent
    or a rounding difference, so the exact checks miss it. Same vendor (look-alike spellings
    included), amounts within 1% or 1.00 (whichever is wider), inside the near-duplicate
    window, and either on the same day or with an invoice number that looks edited from the
    first one's.

    The window is kept sorted by amount, so bills for other amounts cost nothing however many
    there are. A vendor with hundreds of near-equal bills in ten days can still run out of
    budget: its remaining invoices are then reported in `incomplete`, never silently passed."""
    out = []
    for group in _by_vendor(invoices).values():
        budget = VENDOR_COMPARE_BUDGET
        window: list[tuple[int, int]] = []   # (cents, position in group), by amount
        oldest = 0
        for idx, cur in enumerate(group):
            day, cents = _day(cur), _cents(cur.amount)
            while (day - _day(group[oldest])).days > cfg.near_duplicate_days:
                del window[bisect_left(window, (_cents(group[oldest].amount), oldest))]
                oldest += 1
            reach = max(100, round(0.0102 * cents))   # a little wide; _close_amounts decides
            near = window[bisect_left(window, (cents - reach, -1)):bisect_right(window, (cents + reach, idx))]
            insort(window, (cents, idx))
            budget -= len(near)
            if budget < 0:
                if incomplete is not None:
                    for inv in group[idx:]:
                        incomplete.setdefault(inv.id, "this vendor has too many almost identical invoices to compare "
                                                      "them all for near-duplicates")
                break
            for _, pos in sorted(near, key=lambda e: -e[1]):
                prev = group[pos]
                gap = (day - _day(prev)).days
                if _close_amounts(prev, cur) and (gap == 0 or _similar_numbers(prev.id, cur.id)):
                    copy, original = (prev, cur) if cur.paid and not prev.paid else (cur, prev)
                    when = "the same day" if gap == 0 else f"{gap} day(s) apart"
                    out.append(Anomaly(copy.id, "near_duplicate", "medium",
                                       f"almost the same amount as {original.id} ({copy.amount:,.2f} vs "
                                       f"{original.amount:,.2f}) from the same vendor, {when}{_paid_note(original)}"))
                    break
    return out


def _rhythm(group: list[Invoice]) -> int | None:
    """The interval, in days, at which a vendor bills the same amount, if it has one.

    A weekly fee lands on a calendar grid: first date + 7, 14, 21... days (within a day).
    If at least 4 invoices, and 60% of them, sit on one grid, that is the vendor's schedule.
    Measured on the grid rather than between neighbours, so an extra copy sent off the
    schedule doesn't hide the schedule, and is itself still a near duplicate.

    The longest interval that explains nearly as many bills as the best one wins. Every
    fortnightly bill also sits on a weekly grid, so with "best score" alone, one copy placed
    exactly halfway made the fee look weekly and the copy look scheduled."""
    if len(group) < 4:
        return None
    start = _day(group[0])
    offsets = [(_day(i) - start).days for i in group]
    fits: dict[int, float] = {}
    for period in {b - a for a, b in zip(offsets, offsets[1:]) if b - a >= 5}:   # +-1 day means nothing below weekly
        misses = [min(o % period, period - o % period) for o in offsets]
        hits = sum(1 for m in misses if m <= 1)
        if hits >= 4 and hits >= 0.6 * len(group):
            fits[period] = sum(1.0 if m == 0 else 0.5 for m in misses if m <= 1)   # on the day counts double
    if not fits:
        return None
    best = max(fits.values())
    return max(period for period, score in fits.items() if score >= 0.7 * best)


def _usual_ids(invoices: list[Invoice], test, min_count: int = 4, share: float = 0.6) -> set[str]:
    """Invoice ids whose trait is already this vendor's habit, judged without that invoice.

    The vendor needs at least `min_count` invoices. The share is taken on the others, so one
    new pile of round bills or Saturday dates cannot tip itself over the line."""
    out = set()
    for group in _by_vendor(invoices).values():
        if len(group) < min_count:
            continue
        traits = [bool(test(inv)) for inv in group]
        total = sum(traits)
        out.update(inv.id for inv, trait in zip(group, traits) if total - trait >= share * (len(group) - 1))
    return out


def find_amount_outliers(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[Anomaly]:
    """Amount far above the vendor's own history."""
    out = []
    for group in _by_vendor(invoices).values():
        if len(group) < cfg.min_history:
            continue
        logs = [math.log(i.amount) for i in group]
        scale = _log_scale(logs)
        typical = math.exp(scale[0])
        for inv in group:
            z = _robust_log_z(inv.amount, scale)
            if z > cfg.outlier_z:
                sev = "high" if z > 2 * cfg.outlier_z else "medium"
                out.append(Anomaly(inv.id, "amount_outlier", sev,
                                   f"amount {inv.amount:,.2f} is {inv.amount / typical:.1f}x the "
                                   f"vendor's typical {typical:,.2f} (robust z = {z:.1f})"))
    return out


def find_bank_account_changes(invoices: list[Invoice]) -> list[Anomaly]:
    """Every unpaid invoice from an established vendor that asks for money to an account the
    vendor hasn't been paid on: the classic 'we changed our bank details' email scam.

    Not only the first such invoice: the second one to the same account is the same scam, and
    an earlier invoice to it proves nothing, because whoever sends invoices also chooses their
    dates. An account becomes trusted when money has gone to it (an invoice to it was paid) or
    when a person checked it (bank_review "ok"). If nothing from this vendor has been marked
    paid, its main account is trusted: the one on most invoices, and an older one it clearly
    used before that. An account a person called fraud is held for every vendor that uses it.
    Another vendor may really own it (a fake invoice can quote a real supplier's account, which
    would otherwise freeze that supplier), so for that vendor alone one "ok" from a person
    clears it. Having been paid on it is not enough: a fraudster's shell company may have been.
    Credit notes don't count: nobody is paid by one."""
    bills = [i for i in invoices if i.kind == "invoice"]
    called_fraud = {i.bank_idx: i.id for i in bills if i.bank_idx and i.bank_review == "fraud"}
    out = []
    for group in _by_vendor(bills).values():
        own = {i.bank_idx for i in group if i.bank_review == "fraud"}
        fraud = set(called_fraud) - ({i.bank_idx for i in group if i.bank_review == "ok"} - own)
        used = Counter(i.bank_idx for i in group if i.bank_idx)
        trusted = {i.bank_idx for i in group if i.bank_idx and (i.paid or i.bank_review == "ok")} - fraud
        if used and not trusted:
            main = max(used, key=lambda b: (b not in fraud, used[b]))   # ties: the first one seen
            began = next(i.date for i in group if i.bank_idx == main)
            before = Counter(i.bank_idx for i in group if i.bank_idx and i.date < began)
            trusted = ({main} | {b for b, n in before.items() if n >= 3 and n >= used[main] / 4}) - fraud
        for inv in group:
            if not inv.bank_idx or inv.paid:
                continue
            others = used.total() - used[inv.bank_idx]
            if inv.bank_idx in fraud:
                out.append(Anomaly(inv.id, "bank_account_change", "high",
                                   "asks for payment to a bank account a reviewer confirmed as fraud" +
                                   ("" if inv.bank_idx in own else
                                    f" on {called_fraud[inv.bank_idx]}, from another vendor. If it really is this "
                                    "vendor's account, dismiss one of these and the rest clear")))
            elif inv.bank_idx not in trusted and others >= 3:
                out.append(Anomaly(inv.id, "bank_account_change", "high",
                                   f"a bank account this vendor has never been paid on; {others} other invoice(s) "
                                   "use the usual one(s)"))
    return out


def find_missing_bank_accounts(invoices: list[Invoice]) -> list[Anomaly]:
    """no_bank_account: a vendor whose invoices always show their account sends one without it.
    Leaving it blank would otherwise be a way around the bank-change check, with the "new
    details" following by email."""
    out = []
    for group in _by_vendor([i for i in invoices if i.kind == "invoice"]).values():
        paid = [i for i in group if i.paid]
        usual = paid if len(paid) >= 3 else group
        shown = sum(1 for i in usual if i.bank_idx)
        if shown < 3 or shown < 0.8 * len(usual):
            continue
        out += [Anomaly(i.id, "no_bank_account", "medium",
                        f"no bank account on this invoice; {shown} of this vendor's {len(usual)} usual ones show it")
                for i in group if not i.bank_idx and not i.paid]
    return out


def find_shared_bank_accounts(invoices: list[Invoice]) -> list[Anomaly]:
    """One bank account paid out to several vendors: a fake-vendor signal.
    Only the minority vendor's invoices are flagged, to limit noise."""
    by_bank: dict[str, dict[str, list[Invoice]]] = defaultdict(lambda: defaultdict(list))
    for inv in invoices:
        if inv.bank_idx:
            by_bank[inv.bank_idx][_vendor_key(inv.vendor)].append(inv)
    out = []
    for vendors in by_bank.values():
        if len(vendors) < 2:
            continue
        top = max(len(v) for v in vendors.values())
        primaries = [name for name, invs in vendors.items() if len(invs) == top]
        for name, invs in vendors.items():
            if len(primaries) == 1 and name == primaries[0]:
                continue
            for inv in invs:
                out.append(Anomaly(inv.id, "shared_bank_account", "high",
                                   f"bank account also used by {len(vendors) - 1} other vendor(s)"))
    return out


def find_split_invoices(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[Anomaly]:
    """Several invoices from one vendor within a few days, each under the approval
    threshold but together over it (splitting a bill to dodge sign-off)."""
    limit = cfg.approval_threshold
    flagged: dict[str, str] = {}
    for group in _by_vendor(invoices).values():
        small = [i for i in group if i.amount < limit]
        start, total, windows = 0, 0, []
        for end, inv in enumerate(small):
            total += _cents(inv.amount)
            while (_day(inv) - _day(small[start])).days > cfg.split_window_days:
                total -= _cents(small[start].amount)
                start += 1
            if end > start and total >= _cents(limit):
                windows.append((start, end, total))
        done = len(small)   # latest window first: each invoice shows the last window it is in
        for start, end, total in reversed(windows):
            for pos in range(start, min(end + 1, done)):
                flagged[small[pos].id] = (f"{end - start + 1} invoices within {cfg.split_window_days} days "
                                          f"total {total / 100:,.2f}, over the {limit:,.0f} approval threshold")
            done = min(done, start)
    return [Anomaly(inv_id, "split_invoice", "medium", detail) for inv_id, detail in flagged.items()]


def find_below_threshold(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[Anomaly]:
    floor = cfg.approval_threshold * (1 - cfg.below_threshold_pct)
    return [Anomaly(i.id, "below_threshold", "low",
                    f"amount {i.amount:,.2f} is just under the {cfg.approval_threshold:,.0f} approval threshold")
            for i in invoices if floor <= i.amount < cfg.approval_threshold]


def _normalize_name(name: str) -> str:
    """A name for the look-alike comparison: its skeleton (textnorm.py) without spaces or
    punctuation. Letters of every alphabet are kept, so two Russian or Japanese names are
    compared by their letters instead of both becoming "" and matching each other.
    A capital I and a small l are the same shape in many fonts; once case is folded that
    is "i" against "l", so here they count as one letter ("PayPaI" looks like "PayPal")."""
    return re.sub(r"[\W_]", "", skeleton(name)).replace("i", "l")


EXACT_NAME_COMPARE_LIMIT = 2000   # vendors; above this, each name is compared with its nearest neighbours only
NAME_COMPARE_BUDGET = 1_000_000    # cheap comparisons per run above that limit, shared equally between the names


def _look_alikes(norm: dict[str, str], size: dict[str, int], threshold: float) -> dict[str, str]:
    """{vendor: the vendor it looks like}, for vendors with almost the same name as another.
    Of two alike, the one with fewer invoices is the look-alike. One partner is enough to flag
    a vendor, so once it has one it isn't compared as the smaller side again; that also keeps
    thousands of names that all resemble each other from producing millions of pairs.

    Comparing every name with every other takes minutes for a few thousand vendors and would
    let one large upload freeze the server, so cheap tests rule most pairs out first:
    - length: two names can't be 85% alike if one is much longer than the other;
    - letters: an upper bound from the letters they share (quick_ratio).
    Above EXACT_NAME_COMPARE_LIMIT vendors, names are put in alphabetical order, forwards and
    then spelled backwards, and each is compared with the names next to it. A look-alike with
    one change shares at least half its letters with the original at one end, so it lands
    beside it in one of the two. Every name gets the same number of comparisons, so thousands
    of junk names can't use them up for the rest."""
    reach = (2 - threshold) / threshold
    if len(norm) <= EXACT_NAME_COMPARE_LIMIT:
        orders, each = [sorted(norm, key=lambda n: (len(norm[n]), n))], len(norm)
    else:
        orders = [sorted(norm, key=lambda n: (norm[n], n)), sorted(norm, key=lambda n: (norm[n][::-1], n))]
        each = max(20, NAME_COMPARE_BUDGET // (2 * len(norm)))
    found: dict[str, str] = {}
    for order in orders:
        for i, a in enumerate(order):
            length, rank = len(norm[a]), (size[a], a)
            matcher = SequenceMatcher(None, "", norm[a])
            for b in order[i + 1:i + 1 + each]:
                other = len(norm[b])
                if other > length * reach or length > other * reach:
                    if len(orders) == 1:
                        break       # sorted by length: every later name is longer still
                    continue
                minor, major = (a, b) if rank <= (size[b], b) else (b, a)
                if minor in found:
                    continue
                matcher.set_seq1(norm[b])
                if (matcher.real_quick_ratio() >= threshold and matcher.quick_ratio() >= threshold
                        and SequenceMatcher(None, *sorted((norm[a], norm[b]))).ratio() >= threshold):
                    found[minor] = major
    return found


# Words that say what kind of company it is, not which one.
_FILLER_WORDS = frozenset(skeleton(w) for w in (
    "inc llc ltd limited corp corporation co company plc gmbh ag sa bv nv srl sarl spa ab oy pty "
    "group holdings services accounts receivable payable billing the").split())


def _core_words(key: str) -> tuple[str, ...]:
    words = re.sub(r"[^\w ]", " ", key).split()
    return tuple(dict.fromkeys(w for w in words if w not in _FILLER_WORDS))[:8]


def _renamed_pairs(keys: list[str]) -> list[tuple[str, str]]:
    """Vendors that are one name once legal and filler words are gone ("Calder Landscaping"
    and "Calder Landscaping Group"), or where one is the other cut short ("Calder"). A shorter
    name must keep the longer one's first word: "Water" is not "Thames Water".
    Looks each shorter form up instead of comparing names with each other, so it is linear."""
    by_words: dict[frozenset, list[str]] = defaultdict(list)
    core = {key: _core_words(key) for key in keys}
    for key, words in core.items():
        if words:
            by_words[frozenset(words)].append(key)
    pairs = set()
    for key, words in core.items():
        for size in range(len(words)):
            for rest in combinations(words[1:], size):
                same = by_words.get(frozenset((words[0], *rest)), ())
                for other in same[:2]:   # one partner is enough to flag a vendor
                    if other != key:
                        pairs.add((key, other) if key < other else (other, key))
    return sorted(pairs)


def find_similar_vendor_names(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[Anomaly]:
    """A vendor whose name is almost, but not exactly, another vendor's name
    (look-alike vendors, or typos that split one vendor's history in two).

    Spellings that share a vendor key (the confusable skeleton) are one vendor, so
    they are not flagged here; find_confusable_vendors flags those. A name with nothing
    left to compare (only punctuation) is skipped. The printed spelling is what the
    reviewer sees."""
    raw: dict[str, list[Invoice]] = defaultdict(list)
    for inv in invoices:
        raw[inv.vendor].append(inv)
    by_key: dict[str, list[str]] = defaultdict(list)
    for name in raw:
        by_key[_vendor_key(name)].append(name)
    label: dict[str, str] = {}
    groups: dict[str, list[Invoice]] = {}
    for key, names in by_key.items():
        label[key] = sorted(names, key=lambda n: (-len(raw[n]), n))[0]
        groups[key] = [inv for n in names for inv in raw[n]]
    norm = {key: _normalize_name(label[key]) for key in groups}
    norm = {key: n for key, n in norm.items() if n}
    size = {key: len(groups[key]) for key in norm}
    looks_like = _look_alikes(norm, size, cfg.name_similarity)
    for a, b in _renamed_pairs(list(norm)):
        minor, major = (a, b) if (size[a], a) <= (size[b], b) else (b, a)
        looks_like.setdefault(minor, major)
    return [Anomaly(inv.id, "similar_vendor_name", "medium",
                    f"vendor '{inv.vendor}' looks like existing vendor '{label[major]}'")
            for minor, major in sorted(looks_like.items()) for inv in groups[minor]]


def find_confusable_vendors(invoices: list[Invoice]) -> list[Anomaly]:
    """confusable_vendor_name: a vendor name that looks exactly like an existing vendor's but
    is made of different characters: Cyrillic or Greek letters that look Latin, accents,
    a zero for an O. On screen and on paper it is the same vendor; to a system matching
    text it is a new one, with no bank-account history to compare against.

    Names are grouped by skeleton. The spelling with the most invoices (then the earliest)
    is the established one; every invoice under another spelling is flagged."""
    by_key: dict[str, dict[str, list[Invoice]]] = defaultdict(lambda: defaultdict(list))
    for inv in invoices:
        by_key[_vendor_key(inv.vendor)][spelling(inv.vendor)].append(inv)
    out = []
    for spellings in by_key.values():
        if len(spellings) < 2:
            continue
        ranked = sorted(spellings.items(), key=lambda kv: (-len(kv[1]), min(i.date for i in kv[1]), kv[0]))
        established = Counter(i.vendor for i in ranked[0][1]).most_common(1)[0][0]
        for _, invs in ranked[1:]:
            for inv in invs:
                out.append(Anomaly(inv.id, "confusable_vendor_name", "high",
                                   f"vendor '{inv.vendor}' looks the same as existing vendor '{established}' "
                                   "but is written with different characters (another alphabet, accents "
                                   "or digits): possible impersonation"))
    return out


def find_mixed_script_names(invoices: list[Invoice]) -> list[Anomaly]:
    """mixed_script_name: a word in the vendor name mixes alphabets ("Асme": Cyrillic А, с
    and Latin m, e). Real names don't do that; names made to look like another do."""
    out = []
    for inv in invoices:
        words = mixed_script_words(inv.vendor)
        if words:
            out.append(Anomaly(inv.id, "mixed_script_name", "medium",
                               f"vendor name mixes alphabets (for example Latin and Cyrillic letters) in "
                               f"{len(words)} word(s)"))
    return out


def find_bank_issues(invoices: list[Invoice]) -> list[Anomaly]:
    """invalid_bank_account: the account was written as an IBAN, but its check digits (or its
    length for that country) are wrong. A typo sends the payment back, or somewhere else."""
    return [Anomaly(i.id, "invalid_bank_account", "medium", i.bank_issue) for i in invoices if i.bank_issue]


def find_new_vendor_large(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[Anomaly]:
    """A large invoice from a vendor with little history: one of its first invoices, or, until
    there are enough for the unusual-amount check, one far above both its own others and the
    company's usual bill (a few small invoices to warm a fake vendor up, then the real one)."""
    if len(invoices) < 10:
        return []
    overall = median(i.amount for i in invoices)
    out = []
    for group in _by_vendor(invoices).values():
        if len(group) >= cfg.min_history:
            continue
        if len(group) > cfg.new_vendor_max_invoices:
            for inv in group:
                own = median(o.amount for o in group if o is not inv)
                if inv.amount > cfg.new_vendor_multiple * own and inv.amount > 2 * overall:
                    out.append(Anomaly(inv.id, "new_vendor_large", "medium",
                                       f"{inv.amount / own:.1f}x the vendor's other {len(group) - 1} invoices "
                                       f"(typically {own:,.2f})"))
            continue
        for inv in group:
            if inv.amount > cfg.new_vendor_multiple * overall:
                out.append(Anomaly(inv.id, "new_vendor_large", "medium",
                                   f"new vendor with a large invoice ({inv.amount:,.2f} vs overall "
                                   f"median {overall:,.2f})"))
    return out


def _is_round(inv: Invoice) -> bool:
    cents = _cents(inv.amount)
    return cents >= 100_000 and cents % 100_000 == 0


def find_round_amounts(invoices: list[Invoice]) -> list[Anomaly]:
    """A round thousand is a weak sign of a made-up amount, except from a vendor that always
    bills round amounts (a fixed retainer): then it is just their price."""
    usual = _usual_ids(invoices, _is_round)
    return [Anomaly(i.id, "round_amount", "low", f"suspiciously round amount {i.amount:,.2f}")
            for i in invoices if _is_round(i) and i.id not in usual]


def find_totals_mismatch(invoices: list[Invoice]) -> list[Anomaly]:
    """The invoice's own numbers don't agree (line items vs subtotal, or subtotal + tax vs
    total). Common with honest typos, and with altered invoices where only the total was
    changed. Only invoices read from documents carry this information."""
    return [Anomaly(i.id, "totals_mismatch", "medium", i.totals_issue) for i in invoices if i.totals_issue]


def find_weekend_invoices(invoices: list[Invoice]) -> list[Anomaly]:
    """A weekend date is a weak sign, except from a vendor that usually invoices then."""
    weekend = lambda i: _day(i).weekday() >= 5   # noqa: E731
    usual = _usual_ids(invoices, weekend)
    return [Anomaly(i.id, "weekend_invoice", "low", f"dated on a weekend ({i.date})")
            for i in invoices if weekend(i) and i.id not in usual]


# ---------------------------------------------------------------- machine learning
def ml_features(invoices: list[Invoice]) -> list[list[float]]:
    """One row per invoice: size, deviation from the vendor's norm, timing and vendor history.

    Vendor names match the way the rules match them, so "ACME  Supplies" and "Acme Supplies"
    are one vendor. The first bill is given the vendor's typical later gap, and every bill
    is told how many bills that vendor has in this whole ledger. Both of those look ahead.
    Scoring only the history up to each bill was tried: on the synthetic benchmark it cut
    precision from 96.6% to 68.6%, because ordinary first bills then looked rare. Leave
    the features as they are until there is a real labelled ledger to retune the cut-off.
    """
    groups = _by_vendor(invoices)
    scales = {v: _log_scale([math.log(i.amount) for i in g]) for v, g in groups.items() if len(g) >= 3}
    gap_before: dict[str, float] = {}
    for group in groups.values():
        gaps = [(_day(b) - _day(a)).days for a, b in zip(group, group[1:])]
        typical_gap = median(gaps) if gaps else 0
        gap_before[group[0].id] = typical_gap
        for inv, gap in zip(group[1:], gaps):
            gap_before[inv.id] = gap
    rows = []
    for inv in invoices:
        d = _day(inv)
        key = _vendor_key(inv.vendor)
        z = _robust_log_z(inv.amount, scales[key]) if key in scales else 0.0
        rows.append([
            math.log1p(inv.amount),
            max(-10.0, min(10.0, z)),
            1.0 if d.weekday() >= 5 else 0.0,
            float(d.day),
            math.log1p(gap_before[inv.id]),
            math.log1p(len(groups[key])),
        ])
    return rows


def ml_available() -> bool:
    """Whether the Isolation Forest can run here. scikit-learn is a required dependency, but a
    broken install (a blocked or missing binary) only shows when it is imported. Callers that
    report results must say so, or a check that never ran looks like a clean ledger."""
    try:
        import sklearn.ensemble  # noqa: F401
    except ImportError:
        return False
    return True


def ml_scores(invoices: list[Invoice]) -> dict[str, float]:
    """Isolation Forest anomaly score per invoice (higher = more unusual).
    Returns {} if scikit-learn can't be loaded: see ml_available()."""
    try:
        import numpy as np
        from sklearn.ensemble import IsolationForest
    except ImportError:
        return {}
    ordered = sorted(invoices, key=lambda i: i.id)  # stable order => reproducible scores
    x = np.array(ml_features(ordered))
    model = IsolationForest(n_estimators=300, random_state=0).fit(x)
    return {inv.id: float(-s) for inv, s in zip(ordered, model.score_samples(x))}


def find_ml_outliers(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[Anomaly]:
    """Flags invoices whose Isolation Forest score stands far out from the rest.
    Uses a data-driven cut-off (median + k x MAD of the scores) instead of a fixed
    percentage, so a clean dataset isn't forced to produce flags."""
    if len(invoices) < cfg.ml_min_rows:
        return []
    scores = ml_scores(invoices)
    if not scores:
        return []
    values = list(scores.values())
    med = median(values)
    mad = median(abs(v - med) for v in values) or 1e-9
    cutoff = med + cfg.ml_sensitivity * mad
    return [Anomaly(inv_id, "ml_outlier", "medium",
                    f"unusual mix of amount, vendor history and timing "
                    f"(Isolation Forest score {score:.2f}, cut-off {cutoff:.2f})")
            for inv_id, score in scores.items() if score > cutoff]


# ---------------------------------------------------------------- credit notes
CREDIT_MATCH_DAYS = 365   # a credit note cancels an invoice issued up to this long before it


def _ref_key(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower()).lstrip("0") or ""


def credit_links(invoices: list[Invoice]) -> dict[str, tuple[str | None, str]]:
    """What each credit note that names an invoice says about it: {credit id: (invoice id, status)}.

    status: "full" (cancels it), "partial" (reduces it), "missing" (no such invoice on file),
    "other_vendor" (that invoice is another vendor's), "exceeds" (the credits for it add up
    to more than the invoice), "ambiguous" (more than one of that vendor's invoices normalizes
    to the reference, so none of them is linked). Credits that name no invoice aren't in the result."""
    by_number: dict[str, list[Invoice]] = defaultdict(list)
    for inv in invoices:
        if inv.kind == "invoice":
            by_number[_ref_key(inv.id)].append(inv)
    links: dict[str, tuple[str | None, str]] = {}
    credited: dict[str, int] = defaultdict(int)
    for credit in sorted((i for i in invoices if i.kind == "credit" and _ref_key(i.reference)),
                         key=lambda i: (i.date, i.id)):
        found = by_number.get(_ref_key(credit.reference), [])
        same_vendor = [b for b in found if _vendor_key(b.vendor) == _vendor_key(credit.vendor)]
        if not found:
            links[credit.id] = (None, "missing")
        elif not same_vendor:
            links[credit.id] = (found[0].id, "other_vendor")
        elif len(same_vendor) > 1:
            links[credit.id] = (None, "ambiguous")
        else:
            bill = same_vendor[0]
            credited[bill.id] += _cents(credit.amount)
            if credited[bill.id] > _cents(bill.amount):
                links[credit.id] = (bill.id, "exceeds")
            elif _cents(credit.amount) == _cents(bill.amount):
                links[credit.id] = (bill.id, "full")
            else:
                links[credit.id] = (bill.id, "partial")
    return links


def match_credits(invoices: list[Invoice]) -> dict[str, str]:
    """Which invoice each credit note cancels in full: {credit id: invoice id}.

    A credit note that names its invoice is taken at its word (if that invoice exists, is
    from the same vendor and the amounts are equal). Otherwise a credit for exactly an
    invoice's amount, from the same vendor, dated on or after it, cancels that invoice. If
    several invoices fit, the most recent one before the credit is taken (a correction
    usually follows quickly), and each invoice is cancelled at most once. Credits for other
    amounts (a price adjustment, a returned item) match nothing: they simply reduce what is
    owed to the vendor."""
    links = credit_links(invoices)
    matched = {c: inv for c, (inv, status) in links.items() if status == "full"}
    used: set[str] = set(matched.values())
    bills: dict[tuple[str, int], list[Invoice]] = defaultdict(list)
    for inv in invoices:
        if inv.kind == "invoice":
            bills[(_vendor_key(inv.vendor), _cents(inv.amount))].append(inv)
    for group in bills.values():
        group.sort(key=lambda i: (i.date, i.id))
    dates = {key: [b.date for b in group] for key, group in bills.items()}
    for credit in sorted((i for i in invoices if i.kind == "credit"), key=lambda i: (i.date, i.id)):
        if credit.id in links:
            continue           # it named its invoice: don't guess another one
        key = (_vendor_key(credit.vendor), _cents(credit.amount))
        pos = bisect_right(dates.get(key, []), credit.date) - 1      # the last one before the credit
        while pos >= 0:
            bill = bills[key].pop(pos)   # used already, about to be, or too old for every later credit too
            dates[key].pop(pos)
            pos -= 1
            if bill.id in used:
                continue
            if (_day(credit) - _day(bill)).days <= CREDIT_MATCH_DAYS:
                used.add(bill.id)
                matched[credit.id] = bill.id
            break
    return matched


def find_credit_issues(invoices: list[Invoice], matched: dict[str, str]) -> list[Anomaly]:
    """Checks that only make sense for credit notes.

    - credited_invoice / matched_credit: an invoice and the credit note that cancels it.
      Both are flagged, as a pair: paying the invoice anyway is money lost, and deducting
      the credit from some other payment as well would short the vendor.
    - unmatched_credit: a credit note from a vendor with nothing billed before it, or for
      more than the vendor has ever billed. Fake credits are used to hide missing money
      or to make an account look settled.
    - duplicate_credit: the same credit recorded twice (it would be deducted twice)."""
    out = []
    links = credit_links(invoices)
    by_id = {i.id: i for i in invoices}
    for credit_id, bill_id in matched.items():
        paid = by_id[bill_id].paid
        if paid:
            # Too late to cancel: the money has gone. The credit is now money owed back.
            out.append(Anomaly(bill_id, "credited_invoice", "high",
                               f"paid on {paid}, then cancelled by credit note {credit_id}: a refund is due"))
            out.append(Anomaly(credit_id, "matched_credit", "high",
                               f"cancels invoice {bill_id}, which was already paid on {paid}: ask the vendor "
                               "for a refund, or deduct it from their next payment"))
        else:
            out.append(Anomaly(bill_id, "credited_invoice", "high",
                               f"cancelled by credit note {credit_id} (same vendor and amount)"))
            out.append(Anomaly(credit_id, "matched_credit", "medium",
                               f"cancels invoice {bill_id} (same vendor and amount)"))
    billed: dict[str, list[Invoice]] = defaultdict(list)
    for inv in invoices:
        if inv.kind == "invoice":
            billed[_vendor_key(inv.vendor)].append(inv)
    by_ref: dict[tuple[str, str], list[Invoice]] = defaultdict(list)
    history: dict[str, tuple[list[str], list[int]]] = {}     # vendor -> dates, running total billed
    for vendor, group in billed.items():
        group.sort(key=lambda i: i.date)
        running, total = [], 0
        for b in group:
            by_ref[(vendor, _ref_key(b.id))].append(b)
            total += _cents(b.amount)
            running.append(total)
        history[vendor] = ([b.date for b in group], running)
    seen: dict[tuple, str] = {}
    for credit in sorted((i for i in invoices if i.kind == "credit"), key=lambda i: (i.date, i.id)):
        key = (_vendor_key(credit.vendor), _cents(credit.amount), credit.date)
        if key in seen:
            out.append(Anomaly(credit.id, "duplicate_credit", "medium",
                               f"same vendor, amount and date as credit note {seen[key]}"))
        else:
            seen[key] = credit.id
        if credit.id in matched:
            continue
        link = links.get(credit.id)
        if link and link[1] == "ambiguous":
            out.append(Anomaly(credit.id, "unmatched_credit", "medium",
                               f"refers to {credit.reference}, which matches more than one invoice "
                               "from this vendor"))
            # Taken out once used: a second credit naming the same number adds nothing to these.
            for bill in by_ref.pop((_vendor_key(credit.vendor), _ref_key(credit.reference)), ()):
                out.append(Anomaly(bill.id, "unmatched_credit", "medium",
                                   f"credit note {credit.id} names a number that also matches "
                                   "another invoice, so this one is not cancelled"))
            continue
        if link and link[1] != "partial":
            bill_id, status = link
            detail = {"missing": f"refers to invoice {credit.reference}, which isn't on file",
                      "other_vendor": f"refers to invoice {bill_id}, which is from another vendor",
                      "exceeds": f"credits for invoice {bill_id} now add up to more than the invoice itself"}[status]
            out.append(Anomaly(credit.id, "unmatched_credit", "medium", detail))
            continue
        if link:
            continue           # reduces the invoice it names, within its amount: ordinary
        dates, running = history.get(_vendor_key(credit.vendor), ([], []))
        before = bisect_right(dates, credit.date)
        if not before:
            out.append(Anomaly(credit.id, "unmatched_credit", "medium",
                               f"credit note from '{credit.vendor}', which has no invoices on file before it"))
        elif _cents(credit.amount) > running[before - 1]:
            out.append(Anomaly(credit.id, "unmatched_credit", "medium",
                               f"credit of {credit.amount:,.2f} is more than everything '{credit.vendor}' "
                               f"has billed ({running[before - 1] / 100:,.2f})"))
    return out


def find_reissues(invoices: list[Invoice], matched: dict[str, str], days: int = 90,
                  incomplete: dict[str, str] | None = None) -> list[Anomaly]:
    """reissued_invoice: another invoice for the same vendor and (nearly) the same amount as one
    a credit note cancelled. Usually the corrected copy, and not a duplicate, but it is exactly
    what a fake credit note would be used for: "cancel" an invoice that was already paid, so
    its copy no longer looks like a duplicate and is paid a second time. So the copy waits,
    lightly flagged, until someone has confirmed the credit note with the vendor.

    "Nearly" is within 3%: a copy half a percent higher used to walk through. If the original
    was paid, every such invoice waits, not just the first (which could be a decoy)."""
    by_id = {i.id: i for i in invoices}
    cancelled = {bill_id: credit_id for credit_id, bill_id in matched.items()}
    by_vendor: dict[str, list[tuple[int, int]]] = defaultdict(list)   # vendor -> (cents, position)
    for pos, inv in enumerate(invoices):
        if inv.kind == "invoice" and inv.id not in cancelled and not inv.paid:
            by_vendor[_vendor_key(inv.vendor)].append((_cents(inv.amount), pos))
    for group in by_vendor.values():
        group.sort()
    budget: dict[str, int] = defaultdict(lambda: VENDOR_COMPARE_BUDGET)
    out, taken = [], set()
    for bill_id, credit_id in sorted(cancelled.items(), key=lambda kv: (by_id[kv[0]].paid is None, kv[0])):
        original = by_id[bill_id]
        vendor, cents = _vendor_key(original.vendor), _cents(original.amount)
        group = by_vendor.get(vendor, [])
        near = group[bisect_left(group, (round(0.97 * cents), -1)):
                     bisect_right(group, (round(1.03 * cents), len(invoices)))]
        budget[vendor] -= len(near)
        if budget[vendor] < 0:
            if incomplete is not None and budget[vendor] + len(near) >= 0:   # once: from here on, all of them
                for _, pos in group:
                    incomplete.setdefault(invoices[pos].id, "this vendor has too many invoices and credit notes for "
                                                            "similar amounts to tell which replaces which")
            continue
        for copy_cents, pos in sorted(near, key=lambda e: (e[0] != cents, invoices[e[1]].date, invoices[e[1]].id)):
            inv = invoices[pos]
            if inv.id in taken or not -10 <= (_day(inv) - _day(original)).days <= days:
                continue
            taken.add(inv.id)
            same = ("same vendor and amount as" if copy_cents == cents
                    else "same vendor and nearly the same amount as")
            if original.paid:
                out.append(Anomaly(inv.id, "reissued_invoice", "high",
                                   f"{same} invoice {bill_id}, which was already PAID on "
                                   f"{original.paid} and then cancelled by credit note {credit_id}: paying this "
                                   "pays twice unless the vendor refunds the original"))
            else:
                out.append(Anomaly(inv.id, "reissued_invoice", "low",
                                   f"{same} invoice {bill_id}, which credit note {credit_id} "
                                   "cancels: pay once that credit is confirmed with the vendor"))
                break
    return out


_NUMBER = re.compile(r"^([A-Z]*)0*(\d+)([A-Z0-9]*)$")


def _number_key(inv_id: str) -> tuple[str, int | None]:
    """An invoice number without its formatting: 'INV-0042', 'inv 42' and 'INV42' are the
    same. Returns (key, the number in it, if any)."""
    s = re.sub(r"[^A-Z0-9]", "", inv_id.upper())
    m = _NUMBER.match(s)
    if not m:
        return s, None
    return m.group(2) + m.group(3), int(m.group(2))


def find_duplicate_numbers(invoices: list[Invoice]) -> list[Anomaly]:
    """duplicate_number: the same vendor's invoice number seen twice in different spellings
    ('INV-1001', 'INV1001', '1001'). Exact duplicates are caught elsewhere; this catches the
    re-sent invoice with a new date or a changed amount, the commonest way duplicates are paid."""
    seen: dict[tuple, Invoice] = {}
    out = []
    for inv in sorted(invoices, key=_original_first):
        key, number = _number_key(inv.id)
        if number is None or len(key) < 3:
            continue           # too short to mean anything ("7", "A1")
        first = seen.get((_vendor_key(inv.vendor), key))
        if first is None:
            seen[(_vendor_key(inv.vendor), key)] = inv
            continue
        same = "same amount" if _cents(first.amount) == _cents(inv.amount) else f"{first.amount:,.2f} then {inv.amount:,.2f}"
        out.append(Anomaly(inv.id, "duplicate_number", "high",
                           f"same invoice number as {first.id} from this vendor ({same}){_paid_note(first)}"))
    return out


def find_sequential_numbers(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[Anomaly]:
    """sequential_numbers: a vendor whose invoices to you are numbered 1041, 1042, 1043, 1044:
    nobody else received an invoice in between, so you may be its only customer. Typical of
    a shell company set up to be paid. Flagged once, on the latest invoice of the run."""
    internal = _internal_prefix(invoices)
    by_vendor: dict[str, list[Invoice]] = defaultdict(list)
    for inv in invoices:
        if internal is None or _prefix(inv.id) != internal:
            by_vendor[_vendor_key(inv.vendor)].append(inv)
    out = []
    for group in by_vendor.values():
        numbered = [(inv, _number_key(inv.id)[1]) for inv in sorted(group, key=lambda i: (i.date, i.id))]
        numbered = [(inv, n) for inv, n in numbered if n is not None and n >= 100]   # "1", "2": too short to tell
        run = 1
        for (prev, a), (cur, b) in zip(numbered, numbered[1:]):
            run = run + 1 if b == a + 1 else 1
        if run >= cfg.sequential_run and len(numbered) == run or run >= cfg.sequential_run + 2:
            last, n = numbered[-1]
            out.append(Anomaly(last.id, "sequential_numbers", "low",
                               f"the last {run} invoices from {last.vendor} are numbered {n - run + 1} to {n} with no gaps"))
    return out


def _prefix(inv_id: str) -> str:
    m = _NUMBER.match(re.sub(r"[^A-Z0-9]", "", inv_id.upper()))
    return m.group(1) if m else ""


def _internal_prefix(invoices: list[Invoice]) -> str | None:
    """If most invoice numbers form one dense sequence across all vendors (INV-0001,
    INV-0002...), they were numbered by the company's own system, not by the vendors, and
    say nothing about who else a vendor bills. Returns that sequence's prefix, else None."""
    if len(invoices) < 20:
        return None
    counts = Counter(_prefix(i.id) for i in invoices)
    prefix, n = counts.most_common(1)[0]
    if n < len(invoices) / 2:
        return None
    numbers = [k for i in invoices if _prefix(i.id) == prefix and (k := _number_key(i.id)[1]) is not None]
    vendors = {i.vendor for i in invoices if _prefix(i.id) == prefix}
    if len(vendors) >= 3 and numbers and max(numbers) - min(numbers) + 1 <= 1.5 * len(numbers):
        return prefix
    return None


def find_future_dates(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[Anomaly]:
    today = Date.fromisoformat(cfg.today) if cfg.today else Date.today()
    out = []
    for inv in invoices:
        ahead = (_day(inv) - today).days
        if ahead > cfg.future_days:
            out.append(Anomaly(inv.id, "future_date", "medium", f"dated {inv.date}, {ahead} days from today"))
    return out


# ---------------------------------------------------------------- combine
def _usable(amount: float) -> bool:
    return isinstance(amount, (int, float)) and math.isfinite(amount) and 0.005 <= amount < 1e12


def detect(invoices: list[Invoice], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[Anomaly]:
    """Every flag, strongest first. An invoice a check could not finish carries a `not_checked`
    flag, so it waits for a person; incomplete_checks() summarises them for the caller."""
    # The database and every importer refuse such amounts. If one gets here anyway it must not
    # stop the checks for the whole company, and must not be paid.
    incomplete = {i.id: "the amount is not a usable number, so no check could run"
                  for i in invoices if not _usable(i.amount)}
    invoices = [i for i in invoices if i.id not in incomplete]
    # Credit notes are not purchases. The checks that learn what is normal for a vendor
    # (amounts, timing, splits, the ML model) look at invoices only, so a credit can't skew
    # them or be mistaken for a duplicate of the invoice it cancels.
    bills = [i for i in invoices if i.kind == "invoice"]
    matched = match_credits(invoices)
    cancelled = set(matched.values())
    # An invoice that was cancelled and then re-issued correctly is not a duplicate of its
    # replacement: leave cancelled invoices out of the duplicate checks.
    live = [i for i in bills if i.id not in cancelled]
    # Except from the number check when the original was PAID: a credit note anyone can send
    # must not make a second bill with the same number acceptable.
    numbered = [i for i in bills if i.id not in cancelled or i.paid]
    found = [
        *find_duplicates(live),
        *find_duplicate_numbers(numbered),
        *find_sequential_numbers(bills, cfg),
        *find_future_dates(invoices, cfg),
        *find_reissues(bills, matched, incomplete=incomplete),
        *find_near_duplicates(live, cfg, incomplete),
        *find_amount_outliers(bills, cfg),
        *find_bank_account_changes(invoices),
        *find_missing_bank_accounts(invoices),
        *find_shared_bank_accounts(invoices),
        *find_split_invoices(bills, cfg),
        *find_below_threshold(bills, cfg),
        *find_similar_vendor_names(invoices, cfg),
        *find_confusable_vendors(invoices),
        *find_mixed_script_names(invoices),
        *find_bank_issues(invoices),
        *find_new_vendor_large(bills, cfg),
        *find_round_amounts(bills),
        *find_weekend_invoices(bills),
        *find_totals_mismatch(invoices),
        *find_credit_issues(invoices, matched),
    ]
    if cfg.use_ml:
        found += find_ml_outliers(bills, cfg)
    found += [Anomaly(inv_id, "not_checked", "medium", why) for inv_id, why in incomplete.items()]
    return sorted(found, key=lambda a: (SEVERITY_RANK[a.severity], a.invoice_id, a.rule))


def incomplete_checks(found: list[Anomaly], cfg: DetectionConfig = DEFAULT_CONFIG) -> list[str]:
    """What a run could not check, for the audit log and the screen: [] when everything ran.
    Give it detect()'s result. The machine-learning check is listed as "ml_outlier"."""
    out = [] if not cfg.use_ml or ml_available() else ["ml_outlier"]
    n = sum(1 for a in found if a.rule == "not_checked")
    return out + ([f"not_checked: {n} invoice(s)"] if n else [])


# Rules that are one fact wearing two names. risk_scores counts the strongest only,
# so a single scheme cannot outrank a real duplicate by being described twice.
# The queue still lists every rule that fired.
_RULE_FAMILIES = (
    frozenset({"duplicate", "duplicate_number", "near_duplicate"}),
    frozenset({"bank_account_change", "shared_bank_account"}),
    frozenset({"amount_outlier", "ml_outlier"}),
    frozenset({"similar_vendor_name", "confusable_vendor_name", "mixed_script_name"}),
)
# A noisy review queue must not be able to switch these off. The floor is half
# the starting weight, which keeps a lone flag at or above the risk-30 cutoff.
# Weights never rise above the hand-set base: one review is copied onto every
# co-fired rule, so a rise would train the tag-along rules too.
_POLICY_RULES = frozenset({
    "duplicate", "bank_account_change", "shared_bank_account",
    "duplicate_number", "credited_invoice", "matched_credit", "confusable_vendor_name",
})
def learned_weights(feedback: dict[str, tuple[int, int]], prior: int = 5) -> dict[str, float]:
    """Adjust each rule's weight using a company's own review decisions.

    feedback is {rule: (confirmed, dismissed)}. The multiplier is
    (confirmed + prior) / (confirmed + dismissed + prior), which is at most 1.
    Confirmations keep a rule at its starting weight. They do not raise it:
    one review is stored against every rule that fired on that invoice, so a
    rise would strengthen the tag-along rules (a weekend date on a real
    duplicate) as well as the rule that mattered. Dismissals fade a rule.
    Policy rules (duplicates, bank changes, full credits, look-alike characters) stop at half their
    starting weight, so a noisy queue cannot switch them off. Other rules fade
    to 0.05, never to zero. `prior` is how many reviews it takes before the
    counts dominate.
    """
    weights = dict(RULE_WEIGHT)
    for rule, (confirmed, dismissed) in feedback.items():
        if rule not in weights:
            continue
        factor = (confirmed + prior) / (confirmed + dismissed + prior)
        floor = round(RULE_WEIGHT[rule] * 0.5, 3) if rule in _POLICY_RULES else 0.05
        weights[rule] = round(max(floor, RULE_WEIGHT[rule] * factor), 3)
    return weights


def _weights_that_count(pairs: list[tuple[str, float]]) -> list[float]:
    """One weight per independent fact. Rules in a family share a cause."""
    counted: list[float] = []
    consumed: set[str] = set()
    for family in _RULE_FAMILIES:
        members = [weight for rule, weight in pairs if rule in family]
        if members:
            counted.append(max(members))
            consumed.update(rule for rule, _weight in pairs if rule in family)
    counted.extend(weight for rule, weight in pairs if rule not in consumed)
    return counted


def risk_scores(anomalies: list[Anomaly], weights: dict[str, float] | None = None) -> dict[str, int]:
    """Risk 0-100 per invoice. Independent signals combine as a noisy-OR.
    Rules that describe the same fact (a resubmit, a diverted payment, one
    unusual amount) contribute their strongest weight only, so describing one
    scheme twice cannot outrank a different scheme. Highest first."""
    weights = RULE_WEIGHT if weights is None else weights
    per_invoice: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for a in anomalies:
        weight = weights.get(a.rule, 0.3)
        if a.rule == "amount_outlier" and a.severity == "high":
            weight = min(0.95, weight * 0.75 / RULE_WEIGHT["amount_outlier"])
        per_invoice[a.invoice_id].append((a.rule, weight))
    scores = {}
    for inv_id, pairs in per_invoice.items():
        miss = 1.0
        for weight in _weights_that_count(pairs):
            miss *= 1 - weight
        scores[inv_id] = round(100 * (1 - miss))
    return dict(sorted(scores.items(), key=lambda kv: (-kv[1], kv[0])))


def review_queue(anomalies: list[Anomaly], weights: dict[str, float] | None = None) -> list[dict]:
    """Invoices ranked by risk, each with the reasons it was flagged."""
    reasons: dict[str, list[Anomaly]] = defaultdict(list)
    for a in anomalies:
        reasons[a.invoice_id].append(a)
    return [{"invoice_id": inv_id, "risk": risk,
             "rules": [a.rule for a in reasons[inv_id]],
             "details": [a.detail for a in reasons[inv_id]]}
            for inv_id, risk in risk_scores(anomalies, weights).items()]
