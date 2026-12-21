import re
from unittest import TestCase

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.routers.fio_corrections import router


class FioNoticeTests(TestCase):
    def test_notice_follows_correction_buttons(self):
        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            response = client.get("/data-maintenance/corrections")

        self.assertEqual(response.status_code, 200)
        text = " ".join(re.sub(r"<[^>]+>", " ", response.text).split())
        self.assertIn(
            "Проверить ФИО Исправить Проверка ФИО не изменяет данные в базе. "
            "«Исправить» сохранит показанный безопасный набор после создания и проверки резервной копии.",
            text,
        )
        self.assertNotIn("Проверка ФИО не меняет базу.", text)
