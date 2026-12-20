from pathlib import Path
import unittest


class AboutReleaseTests(unittest.TestCase):
    def test_customer_labels(self):
        html = (Path(__file__).resolve().parents[1] / "backend/app/templates/legacy.html").read_text(encoding="utf-8")
        self.assertIn("<dt>Режим работы</dt>", html)
        self.assertNotIn("<dt>Commit</dt>", html)
        self.assertIn('class="about-team-role">Разработка проекта</p>', html)
