"""Check the initial enrichment instructions without uploading a file."""
import unittest

from fastapi.testclient import TestClient

from backend.app.main import app
from tests import test_ale513_workspace as fixture


class EnrichmentHintTests(unittest.TestCase):
    setUp = fixture.WorkspaceTests.setUp
    execute = fixture.WorkspaceTests.execute

    def test_warning_follows_instruction_once_on_load_and_reload(self):
        instruction = "Загрузите файл, чтобы увидеть готовые изменения и спорные строки."
        warning = "До подтверждения данные не записываются."
        with TestClient(app) as client:
            for visit in ("initial", "reload"):
                with self.subTest(visit=visit):
                    response = client.get("/data-maintenance/enrichment/biographies")
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(f"<p>{instruction} {warning}</p>", response.text)
                    self.assertEqual(response.text.count(warning), 1)
