"""Regression coverage for the file picker on the data enrichment page."""
import unittest

from fastapi.testclient import TestClient

from backend.app.main import app
from tests import test_ale513_workspace as fixture


class EnrichmentFilePickerTests(unittest.TestCase):
    setUp = fixture.WorkspaceTests.setUp
    execute = fixture.WorkspaceTests.execute

    def test_file_picker_keeps_choose_button_without_extra_caption(self):
        with TestClient(app) as client:
            response = client.get("/data-maintenance/enrichment/biographies")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Заполненный файл XLS", response.text)
        self.assertIn('for="bio-file-input"', response.text)
        self.assertIn('id="bio-file-choose-label">Выбрать файл</span>', response.text)
        self.assertIn('aria-labelledby="bio-file-choose-label"', response.text)
        self.assertIn('type="file" name="file" accept=".xlsx"', response.text)
