import unittest

from invoice_detector.textnorm import clean_text, mixed_script_words, skeleton, spelling


def text(*points: int) -> str:
    """Characters by code point, so the look-alikes below are visible in the source."""
    return "".join(map(chr, points))


# "Acme Corp" with Cyrillic A, c, e, C, o, p: renders exactly like the Latin name.
CYRILLIC_ACME = text(0x410, 0x441, 0x6D, 0x435, 0x20, 0x421, 0x43E, 0x72, 0x440)
FULLWIDTH_ACME = text(0xFF21, 0xFF43, 0xFF4D, 0xFF45, 0x20, 0xFF23, 0xFF4F, 0xFF52, 0xFF50)
ZWSP = "\N{ZERO WIDTH SPACE}"
INVISIBLE = (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0xAD, 0x202E, 0x2066)   # zero-width, BOM, soft hyphen, bidi


class CleanTextTests(unittest.TestCase):
    def test_invisible_characters_are_removed(self):
        for point in INVISIBLE:
            hidden = chr(point)
            self.assertEqual(clean_text(f"Acme{hidden} Corp{hidden}"), "Acme Corp", hex(point))

    def test_fullwidth_and_styled_letters_become_plain(self):
        self.assertEqual(clean_text(FULLWIDTH_ACME), "Acme Corp")
        self.assertEqual(clean_text(text(0x1D400, 0x1D41C, 0x1D426, 0x1D41E)), "Acme")   # mathematical bold

    def test_other_alphabets_are_kept_as_written(self):
        self.assertEqual(clean_text(CYRILLIC_ACME), CYRILLIC_ACME)
        russian = text(0x420, 0x43E, 0x43C, 0x430, 0x448, 0x43A, 0x430)
        self.assertEqual(clean_text(f"  {russian}\t "), russian)


class SkeletonTests(unittest.TestCase):
    def test_look_alikes_share_a_skeleton(self):
        same = ["Acme Corp", "ACME  CORP", "acme corp" + ZWSP, FULLWIDTH_ACME, CYRILLIC_ACME,
                text(0x391) + "cme C" + text(0x3BF) + "rp",                  # Greek Alpha and omicron
                text(0xC1) + "cm" + text(0xE9) + " Corp",                    # accents
                "Acme C0rp"]                                                 # a zero for the o
        self.assertEqual({skeleton(s) for s in same}, {"acme corp"})

    def test_different_letters_stay_different(self):
        self.assertNotEqual(skeleton("Acme Supplies"), skeleton("Acme Suppiles"))
        self.assertNotEqual(skeleton("Acme Corp"), skeleton("Acme Corp."))

    def test_vowel_marks_of_other_scripts_are_kept(self):
        # In Devanagari the combining marks are vowels: two different words must stay two.
        self.assertNotEqual(skeleton(text(0x915, 0x947, 0x932, 0x93E)), skeleton(text(0x915, 0x932, 0x93E)))

    def test_spelling_tells_look_alikes_apart(self):
        self.assertEqual(spelling("ACME  Corp" + ZWSP), spelling("acme corp"))
        self.assertNotEqual(spelling(CYRILLIC_ACME), spelling("Acme Corp"))


class MixedScriptTests(unittest.TestCase):
    def test_a_word_mixing_alphabets_is_reported(self):
        self.assertEqual(mixed_script_words(CYRILLIC_ACME), CYRILLIC_ACME.split())
        self.assertEqual(mixed_script_words(text(0x410) + "cme Corp"), [text(0x410) + "cme"])

    def test_words_each_in_one_alphabet_are_fine(self):
        for name in ("Acme Corp", text(0x41E, 0x41E, 0x41E) + " Acme",                  # Russian legal form
                     text(0x391, 0x3BB, 0x3C6, 0x3B1, 0x20, 0x391, 0x395),             # Greek
                     text(0x682A, 0x5F0F, 0x4F1A, 0x793E, 0x30C8, 0x30E8, 0x30BF),      # Japanese
                     "Caf" + text(0xE9) + " M" + text(0xFC) + "ller 24/7"):
            self.assertEqual(mixed_script_words(name), [], name)


if __name__ == "__main__":
    unittest.main()
