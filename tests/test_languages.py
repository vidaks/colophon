"""Prose language detection and the allowed-language gate. The gate deletes a rejected
download, so a language the detector cannot tell apart must pass."""
import unittest

from colophon import languages

SAMPLES = {
    "bokmål": "Han hadde ikke sett henne på mange år, og det var som om hun aldri var reist fra byen. "
              "Jeg har alltid trodd at den gamle mannen kom til å sitte med bøkene sine for seg selv. ",
    "nynorsk": "Han hadde ikkje sett henne på mange år, og det var som om ho aldri var reist frå byen. "
               "Eg har alltid trudd at den gamle mannen kom til å sitje med bøkene sine for seg sjølv. ",
    "riksmål": "Han havde ikke seet hende paa mange Aar, og det var som om hun aldrig var reist fra Byen. "
               "Jeg har altid troet, at den gamle Mand kom til at sidde med sine Bøger for sig selv. ",
    "danish": "Han havde ikke set hende i mange år, og det var som om hun aldrig var rejst fra byen. "
              "Jeg har altid troet at den gamle mand af huset kom til at sidde med sine bøger for sig selv. ",
    "swedish": "Han hade inte sett henne på många år, och det var som om hon aldrig hade rest från staden. "
               "Jag har alltid trott att den gamle mannen skulle sitta med sina böcker för sig själv. ",
    "polish": "Nie widział jej od wielu lat, ale to było tak, jak gdyby nigdy nie wyjechała z miasta. "
              "Zawsze myślał, że jego ojciec jest tylko człowiekiem, który się nie zmienia przez lata. ",
    "english": "He had not seen her for many years, and it was as if they had never left the town. "
               "This was what the old man said when he came into the room with their books. ",
    "japanese": "彼は長い間その町に戻らなかった。彼女はそれを知っていたが何も言わなかった。",
    "russian": "Он не видел её много лет, и казалось, что она никогда не уезжала из города. ",
}


def _allowed(sample, codes):
    detected, _ = languages.detect_prose_language(SAMPLES[sample] * 30)
    return languages.prose_allowed(detected, languages.allowed_languages(codes))


class ProseGate(unittest.TestCase):
    def test_norwegian_is_never_rejected_when_allowed(self):
        for sample in ("bokmål", "nynorsk", "riksmål"):
            for codes in ("en,no", "nb", "en,nn"):
                self.assertTrue(_allowed(sample, codes), (sample, codes))

    def test_configured_languages_pass(self):
        for sample, codes in (("danish", "en,da"), ("swedish", "en,sv"), ("polish", "en,pl"),
                              ("japanese", "en,ja"), ("russian", "ru")):
            self.assertTrue(_allowed(sample, codes), (sample, codes))

    def test_other_languages_are_rejected(self):
        for sample, codes in (("polish", "en,no,tl,ceb"), ("swedish", "en,no"), ("polish", "en,da"),
                              ("japanese", "en,no"), ("danish", "en"), ("english", "no")):
            self.assertFalse(_allowed(sample, codes), (sample, codes))

    def test_allowed_language_without_stopwords_disables_the_rejection(self):
        self.assertTrue(_allowed("polish", "en,sk"))
        self.assertTrue(_allowed("russian", "en,mn"))

    def test_short_text_is_undecided(self):
        self.assertEqual(languages.detect_prose_language("og det som ikke"), (None, 0.0))
        self.assertTrue(languages.prose_allowed(None, {"en"}))


if __name__ == "__main__":
    unittest.main()
