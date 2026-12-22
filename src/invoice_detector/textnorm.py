"""Unicode clean-up for names people type or paste, and look-alike-proof keys for detection.

Two different things, on purpose:

- clean_text() is what gets stored and shown. NFKC turns fullwidth and "styled" letters
  (Ａｃｍｅ, 𝐀𝐜𝐦𝐞) into plain ones, and invisible format characters (zero-width space and
  joiner, bidi controls, soft hyphen, byte-order mark) are removed. Letters from other
  alphabets are kept: a Cyrillic "а" stays Cyrillic, so a person can still be shown it.
- skeleton() is a key for comparing names, never shown. It follows the idea of the Unicode
  "confusable skeleton" (UTS #39): every character that looks like a Latin letter becomes
  that letter, accents are dropped, and case is folded. "Асmе Соrр" written with Cyrillic
  letters and "Acme Corp" get the same skeleton, so detection treats them as one vendor,
  and the rule that sees two spellings of one skeleton flags the newer one.

The confusables table below is a compact, hand-checked subset of the Unicode confusables
data: the Cyrillic, Greek and Armenian letters that look like Latin ones, a few Latin
variants (dotless i), and the digits 0 and 1. Fullwidth and mathematical letters need no
entry: NFKC already maps them. It is kept in the code, not taken from a package, so the
mapping can't change under the detector with a dependency update.
"""
import unicodedata
from functools import lru_cache

# Looks like (Latin) -> code points of the characters that look like it. Upper and lower case
# are listed separately: Cyrillic capital Ve looks like "B", but its small letter does not
# look like "b". Code points, not the characters, so the table can be read and checked.
_LOOKS_LIKE = {
    "A": (0x0410, 0x0391),  # Cyrillic cap A, Greek cap Alpha
    "B": (0x0412, 0x0392),  # Cyrillic cap Ve, Greek cap Beta
    "C": (0x0421, 0x03F9),  # Cyrillic cap Es, Greek cap Lunate Sigma Symbol
    "E": (0x0415, 0x0395),  # Cyrillic cap Ie, Greek cap Epsilon
    "H": (0x041D, 0x0397),  # Cyrillic cap En, Greek cap Eta
    "I": (0x0406, 0x0399, 0x04C0),  # Cyrillic cap Byelorussian-Ukrainian I, Greek cap Iota, Cyrillic Palochka
    "J": (0x0408, 0x037F),  # Cyrillic cap Je, Greek cap Yot
    "K": (0x041A, 0x039A),  # Cyrillic cap Ka, Greek cap Kappa
    "M": (0x041C, 0x039C),  # Cyrillic cap Em, Greek cap Mu
    "N": (0x039D,),  # Greek cap Nu
    "O": (0x041E, 0x039F, 0x0555),  # Cyrillic cap O, Greek cap Omicron, Armenian cap Oh
    "P": (0x0420, 0x03A1),  # Cyrillic cap Er, Greek cap Rho
    "Q": (0x051A,),  # Cyrillic cap Qa
    "S": (0x0405,),  # Cyrillic cap Dze
    "T": (0x0422, 0x03A4),  # Cyrillic cap Te, Greek cap Tau
    "W": (0x051C,),  # Cyrillic cap We
    "X": (0x0425, 0x03A7),  # Cyrillic cap Ha, Greek cap Chi
    "Y": (0x0423, 0x03A5, 0x04AE),  # Cyrillic cap U, Greek cap Upsilon, Cyrillic cap Straight U
    "Z": (0x0396,),  # Greek cap Zeta
    "a": (0x0430, 0x0251),  # Cyrillic small A, Latin small Alpha
    "b": (0x042C, 0x044C),  # Cyrillic cap Soft Sign, Cyrillic small Soft Sign
    "c": (0x0441, 0x03F2),  # Cyrillic small Es, Greek Lunate Sigma Symbol
    "d": (0x0501,),  # Cyrillic small Komi De
    "e": (0x0435,),  # Cyrillic small Ie
    "g": (0x0261,),  # Latin small Script G
    "h": (0x04BB, 0x0570),  # Cyrillic small Shha, Armenian small Ho
    "i": (0x0456, 0x03B9, 0x0131, 0x0269),  # Cyrillic small Byelorussian-Ukrainian I, Greek small Iota, Latin small Dotless I, Latin small Iota
    "j": (0x0458, 0x03F3, 0x0237),  # Cyrillic small Je, Greek Yot, Latin small Dotless J
    "k": (0x03BA, 0x043A),  # Greek small Kappa, Cyrillic small Ka
    "l": (0x04CF, 0x0031),  # Cyrillic small Palochka, Digit One
    "n": (0x043F, 0x0578),  # Cyrillic small Pe, Armenian small Vo
    "o": (0x043E, 0x03BF, 0x0585, 0x0030),  # Cyrillic small O, Greek small Omicron, Armenian small Oh, Digit Zero
    "p": (0x0440, 0x03C1),  # Cyrillic small Er, Greek small Rho
    "q": (0x051B,),  # Cyrillic small Qa
    "r": (0x0433,),  # Cyrillic small Ghe
    "s": (0x0455,),  # Cyrillic small Dze
    "u": (0x03C5, 0x057D),  # Greek small Upsilon, Armenian small Seh
    "v": (0x03BD,),  # Greek small Nu
    "w": (0x051D,),  # Cyrillic small We
    "x": (0x0445, 0x03C7),  # Cyrillic small Ha, Greek small Chi
    "y": (0x0443, 0x04AF, 0x03B3),  # Cyrillic small U, Cyrillic small Straight U, Greek small Gamma
}
CONFUSABLES = {chr(cp): latin for latin, points in _LOOKS_LIKE.items() for cp in points}
# Pairs of Latin letters that read as one in most fonts.
_LETTER_PAIRS = (("rn", "m"), ("vv", "w"))
_SCRIPTS = ("LATIN", "CYRILLIC", "GREEK", "ARMENIAN")


def clean_text(value) -> str:
    """NFKC, invisible format characters removed, runs of whitespace made one space."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    kept = []
    for ch in text:
        category = unicodedata.category(ch)
        if ch.isspace():
            kept.append(" ")
        elif category not in ("Cf", "Cc"):
            kept.append(ch)
    return " ".join("".join(kept).split())


@lru_cache(maxsize=65536)
def skeleton(value: str) -> str:
    """A key that is the same for names that look the same: case, spacing, accents,
    fullwidth forms, invisible characters and look-alike letters from other alphabets
    make no difference. Only for comparing; never show it."""
    kept, base = [], None
    for ch in unicodedata.normalize("NFD", clean_text(value)):
        if unicodedata.category(ch) == "Mn":
            # An accent on a Latin, Cyrillic or Greek letter goes ("é" is "e"). In other
            # scripts (Devanagari, Thai, Arabic...) these marks are vowels: keep them.
            if base in _SCRIPTS:
                continue
        else:
            base = _script(ch) or ("LATIN" if ch.isdigit() else None)
        kept.append(CONFUSABLES.get(ch, ch))
    text = "".join(CONFUSABLES.get(ch, ch) for ch in "".join(kept).casefold())
    for pair, single in _LETTER_PAIRS:
        text = text.replace(pair, single)
    return text


def spelling(value: str) -> str:
    """How a name is written, ignoring only case and spacing (after clean_text): two
    names with one skeleton but different spellings look alike but aren't the same text."""
    return clean_text(value).casefold()


def _script(ch: str) -> str | None:
    if not ch.isalpha():
        return None
    name = unicodedata.name(ch, "")
    return next((s for s in _SCRIPTS if name.startswith(s)), None)


def mixed_script_words(value: str) -> list[str]:
    """Words that mix Latin, Cyrillic, Greek or Armenian letters ("Асme": Cyrillic А, с
    and Latin m, e). Real names don't; look-alike names do. Words in one alphabet each
    ("ООО Acme") are fine."""
    out = []
    for word in clean_text(value).split():
        if len({s for ch in word if (s := _script(ch))}) > 1:
            out.append(word)
    return out
