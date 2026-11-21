import unittest

from threat_classifier import classify_alert
from filter import filter_message


class ThreatClassifierTests(unittest.TestCase):
    def test_movement_change_is_delivered(self):
        self.assertNotEqual(
            classify_alert("БпЛА на Обухів"),
            classify_alert("БпЛА над Обуховом"),
        )

    def test_repeated_direction_is_same_type(self):
        self.assertEqual(
            classify_alert("Шахед курсом на Обухів"),
            classify_alert("Шахед напрямком на Обухів"),
        )

    def test_distinct_threats(self):
        self.assertNotEqual(
            classify_alert("Ракета на Обухів"),
            classify_alert("Шахед на Обухів"),
        )

    def test_critical_updates_not_suppressed(self):
        for text in (
            "Вибух в Обухові", "ППО працює Обухів",
            "Відбій тривоги Обухів", "Ще один БпЛА над Обуховом",
            "Два шахеди на Обухів",
        ):
            with self.subTest(text=text):
                self.assertIsNone(classify_alert(text))

    def test_unknown_prose_not_suppressed(self):
        self.assertIsNone(classify_alert("Ситуація біля Обухова змінилася, деталі згодом"))


class UkrainkaTests(unittest.TestCase):
    def test_false_positive(self):
        for text in (
            "Українки крадуть польських чоловіків",
            "Українці обговорюють новини",
        ):
            with self.subTest(text=text):
                self.assertNotIn("Українка", filter_message(text)["places"])

    def test_real_geography(self):
        for text in (
            "БпЛА біля Українки", "В Українці вибухи",
            "На Українку курсом шахед", "Шахед над Українкою",
        ):
            with self.subTest(text=text):
                self.assertIn("Українка", filter_message(text)["places"])


if __name__ == "__main__":
    unittest.main()
