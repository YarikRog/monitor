import unittest

from filter import filter_message, find_places


class PlaceFilterTests(unittest.TestCase):
    def test_ukrainian_name(self):
        self.assertEqual(find_places("Повідомляють про Обухів"), ["Обухів"])

    def test_russian_name_and_case_insensitive(self):
        self.assertEqual(find_places("Рух у напрямку ОБУХОВА"), ["Обухів"])

    def test_does_not_match_inside_another_word(self):
        self.assertEqual(find_places("обухівський напрямок"), [])

    def test_compound_name_matches_as_phrase(self):
        self.assertEqual(find_places("Подія біля Красної Слобідки"), ["Красна Слобідка"])

    def test_ambiguous_name_needs_geographic_context(self):
        self.assertEqual(find_places("Долина можливостей"), [])
        self.assertEqual(find_places("Повідомляють про село Долина"), ["Долина"])

    def test_duplicate_aliases_return_one_place(self):
        result = filter_message("Обухів та Обухова")
        self.assertEqual(result["places"], ["Обухів"])
        self.assertTrue(result["matched"])

    def test_empty_message(self):
        self.assertEqual(filter_message("")["places"], [])


if __name__ == "__main__":
    unittest.main()
