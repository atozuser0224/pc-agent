import unittest

from pc_agent.apps import AppEntry, AppIndex, _add_korean_aliases, normalize, romanize_korean, score_entry, subsequence_match


class TextMatchingTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize("  Google  Chrome.exe "), "googlechromeexe")
        self.assertEqual(normalize("메모장_앱"), "메모장앱")

    def test_romanize_korean(self):
        self.assertEqual(romanize_korean("메모장"), "memojang")
        self.assertEqual(romanize_korean("카카오톡"), "kakaotok")
        self.assertEqual(romanize_korean("Chrome 앱"), "chromeaep")

    def test_subsequence_match(self):
        self.assertTrue(subsequence_match("katog", "kakatog"))
        self.assertFalse(subsequence_match("xyz", "kakatog"))
        self.assertFalse(subsequence_match("ab", "abc"))


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.entries = [
            AppEntry("메모장", "notepad.exe", "exe", "notepad.exe"),
            AppEntry("Google Chrome", "C:/Chrome/chrome.exe", "exe", "chrome.exe"),
            AppEntry("Microsoft Edge", "C:/Edge/msedge.exe", "exe", "msedge.exe"),
            AppEntry("KakaoTalk", "C:/Kakao/KakaoTalk.exe", "exe", "KakaoTalk.exe"),
            AppEntry("계산기", "calc.exe", "exe", "calc.exe"),
        ]
        self.index = AppIndex(self.entries)

    def test_exact_and_prefix_matches(self):
        self.assertEqual(self.index.find("메모장").label, "메모장")
        self.assertEqual(self.index.find("메모장").target, "notepad.exe")
        self.assertEqual(self.index.find("계산기").target, "calc.exe")

    def test_english_matches(self):
        self.assertEqual(self.index.find("chrome").label, "Google Chrome")
        self.assertEqual(self.index.find("Chrome").label, "Google Chrome")
        self.assertEqual(self.index.find("edge").label, "Microsoft Edge")
        self.assertEqual(self.index.find("kakaotalk").label, "KakaoTalk")
        self.assertEqual(self.index.find("notepad.exe").label, "메모장")  # target short name matches

    def test_korean_alias_bridge(self):
        entries = _add_korean_aliases(self.entries)
        index = AppIndex(entries)
        self.assertEqual(index.find("크롬").label, "크롬")
        self.assertEqual(index.find("크롬").target, "C:/Chrome/chrome.exe")
        self.assertEqual(index.find("엣지").label, "엣지")
        self.assertEqual(index.find("카톡").label, "카톡")

    def test_no_match(self):
        self.assertIsNone(self.index.find("존재하지않는앱"))
        self.assertIsNone(self.index.find(""))
        self.assertEqual(score_entry(self.entries[0], ""), 0)

    def test_strings_limit_and_format(self):
        strings = self.index.strings(limit=2)
        self.assertEqual(len(strings), 2)
        self.assertIn("메모장|notepad.exe", strings)
        self.assertIn("|", strings[0])

    def test_scan_entries_have_builtins(self):
        entries = AppIndex.scan_entries()
        labels = {normalize(e.label) for e in entries}
        self.assertIn(normalize("메모장"), labels)
        self.assertIn(normalize("설정"), labels)
        self.assertIn(normalize("계산기"), labels)
        self.assertTrue(any(e.label == "Notepad" for e in entries))
        self.assertTrue(len(entries) >= 10)


if __name__ == "__main__":
    unittest.main()
