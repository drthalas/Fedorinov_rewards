"""Verify the import hint on the data enrichment page without uploading a file."""
import unittest

from fastapi.testclient import TestClient

from backend.app.main import app
from tests import test_ale513_workspace as fixture


class ImportHintTests(unittest.TestCase):
    setUp = fixture.WorkspaceTests.setUp
    execute = fixture.WorkspaceTests.execute

    def test_import_hint_names_xlsx_above_the_picker(self):
        with TestClient(app) as client:
            response = client.get("/data-maintenance/enrichment/biographies")

        self.assertEqual(response.status_code, 200)
        html = response.text
        heading = html.index("Импорт данных</h2>")
        picker = html.index('id="bio-file-input"', heading)
        self.assertIn("<p>Загрузите файл в формате XLSX.</p>", html[heading:picker])
        self.assertNotIn("Загрузите заполненный файл.", html)
