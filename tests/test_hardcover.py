"""ISBN selection from a Hardcover book's editions. Network-free.
Run: python -m unittest -v tests.test_hardcover"""
import os
import unittest
from unittest import mock

from colophon import hardcover


def _ed(isbn, lang):
    return {"isbn_13": isbn, "language": {"code2": lang} if lang else None}


def _select(default, *editions, allowed="en,no"):
    with mock.patch.dict(os.environ, {"COLOPHON_ALLOWED_LANGUAGES": allowed}):
        return hardcover._select_isbn({"default_physical_edition": default, "editions": list(editions)})


class SelectIsbn(unittest.TestCase):
    def test_a_translation_is_never_chosen(self):
        self.assertIsNone(_select(None, _ed("9789895707577", "pt")))
        self.assertIsNone(_select(_ed("9785998507915", "ru"), _ed("9785998507915", "ru"), _ed("9788466638821", "es")))
        self.assertIsNone(_select(None, _ed("9789895707577", "pt"), allowed=""))

    def test_the_default_edition_comes_first(self):
        self.assertEqual(_select(_ed("1", "en"), _ed("2", "en")), "1")
        self.assertEqual(_select(_ed("1", None), _ed("2", "en")), "1")

    def test_an_allowed_language_beats_a_translated_default_edition(self):
        self.assertEqual(_select(_ed("1", "ru"), _ed("1", "ru"), _ed("2", None), _ed("3", "nb")), "3")

    def test_an_edition_without_a_language_is_the_last_choice(self):
        self.assertEqual(_select(_ed("1", "ru"), _ed("1", "ru"), _ed("2", None)), "2")

    def test_no_editions(self):
        self.assertIsNone(_select(None))
        self.assertIsNone(_select(_ed(None, "en")))


if __name__ == "__main__":
    unittest.main()
