from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from backend.app.config import Settings
from backend.app.main import app
from backend.app.services import biography_enrichment as bio, workspace
from backend.app.services.data_operation_lock import exclusive
from backend.app.services.updater import write_update_status


def create_fixture(root, name, color, *, database=None, count=1):
    database = database or root / "database" / "MyDatabase.sqlite"
    database.parent.mkdir(parents=True, exist_ok=True)
    photos = root / "Source"
    photos.mkdir(parents=True, exist_ok=True)
    if database.exists():
        raise FileExistsError(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        for table, columns in workspace.REQUIRED_COLUMNS.items():
            schema = ["id integer primary key"]
            schema += [f"{col} integer" if col.startswith("id") or col in {"instock", "number", "price_now", "price_purchase"}
                       else f"{col} text" for col in columns.split() if col != "id"]
            connection.execute(f"CREATE TABLE {table} ({', '.join(schema)})")
        connection.execute("INSERT INTO guide (id, name) VALUES (1, 'Тестовое звание')")
        for level, label in enumerate(("Тестовая страна", "Тестовые награды", "Демонстрационные", f"Медаль {name}", "Тестовый вариант")):
            connection.execute(f"INSERT INTO guide_lev_{level} VALUES (1, ?, ?)", (int(level > 0), label))
        for ident in range(1, count + 1):
            portrait = f"Source/portrait-{ident}.jpg"
            medal = f"Source/medal-{ident}.jpg"
            image = Image.new("RGB", (240, 280), color)
            draw = ImageDraw.Draw(image)
            draw.ellipse((75, 38, 165, 128), fill="#f3c9a0")
            draw.rounded_rectangle((47, 130, 193, 230), radius=37, fill="#293448")
            draw.text((108, 244), str(ident), fill="white", font_size=22)
            image.save(root / portrait)
            image = Image.new("RGB", (240, 280), color)
            draw = ImageDraw.Draw(image)
            draw.polygon(((73, 35), (167, 35), (140, 136), (100, 136)), fill="#e1e9ee")
            draw.ellipse((58, 112, 182, 236), fill="#ffc245", outline="#805324", width=5)
            draw.text((108, 157), str(ident), fill="#443822", font_size=28)
            image.save(root / medal)
            fio = f"Тестовый {name} Первый" if ident == 1 else f"Тестовый {name} Номер {ident}"
            connection.execute(
                "INSERT INTO person (id, fio, birthday, id_rank, main_foto) VALUES (?, ?, '1901', 1, ?)",
                (ident, fio, portrait),
            )
            connection.execute(
                "INSERT INTO rewards (id, person_id, id_gos, id_catigory, id_sub_catigory, id_name, number, instock, front_foto) "
                "VALUES (?, ?, 1, 1, 1, 1, ?, 1, ?)", (ident, ident, ident, medal),
            )
    return database


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.a = self.root / "Медиа Альфа"
        self.b = self.root / "База Бета"
        self.db_a = create_fixture(self.a, "Альфа", "navy", database=self.root / "SQLite отдельно" / "A #1.sqlite")
        self.db_b = create_fixture(self.b, "Бета", "crimson")
        self.base = Settings(
            rewards_data_dir=self.a, rewards_db_path=self.db_a, app_install_dir=self.root / "preview",
            write_mode=True, app_port=8080, update_check_enabled=False,
        )
        self.controller = workspace.Workspace(self.base)
        active = patch.object(workspace, "current", self.controller)
        active.start()
        self.addCleanup(active.stop)
        self.client = TestClient(app, base_url="http://127.0.0.1:8080", client=("127.0.0.1", 49152))
        self.addCleanup(self.client.close)

    def headers(self, generation=None):
        return {
            "origin": "http://127.0.0.1:8080",
            "sec-fetch-site": "same-origin",
            "x-rewards-workspace": generation or self.controller.generation,
        }

    def choose(self, path):
        with patch.object(workspace, "choose_directory", return_value=path):
            response = self.client.post("/legacy/about/workspace/choose", headers=self.headers())
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def apply(self, selection):
        return self.client.post(
            "/legacy/about/workspace/apply", params={"selection": selection}, headers=self.headers(),
        )

    def test_round_trip_restart_and_stale_posts_or_media(self):
        old = self.controller.generation
        image = {"path": "Source/portrait-1.jpg", "_workspace": old}
        self.assertEqual(self.client.get("/media", params=image).content, (self.a / image["path"]).read_bytes())
        self.assertIn("Тестовый Альфа Первый", self.client.get("/persons/1").text)
        self.assertEqual(self.apply(self.choose(self.b)["selection"]).status_code, 200)
        self.assertEqual(self.controller.settings.rewards_db_path, self.db_b)
        self.assertEqual(self.client.get("/media", params=image).status_code, 409)
        self.assertEqual(self.client.get("/persons/1", headers={"referer": f"http://127.0.0.1:8080/persons/1?_workspace={old}"}).status_code, 409)
        form = {"fio": "Тестовый Бета Изменённый", "birthday": "1901", "id_rank": "1"}
        self.assertEqual(self.client.post("/persons/1/edit", data=form, headers=self.headers(old)).status_code, 409)
        self.assertEqual(self.client.post("/persons/1/edit", data=form, headers=self.headers(), follow_redirects=False).status_code, 303)
        self.assertIn(form["fio"], self.client.get("/persons/1").text)
        self.assertEqual(self.client.get("/media", params={"path": image["path"]}).content, (self.b / image["path"]).read_bytes())
        restored = workspace.Workspace(self.base)
        self.assertEqual(restored.settings.rewards_db_path, self.db_b)
        self.assertEqual(restored.generation, self.controller.generation)
        self.assertEqual(self.apply(self.choose(self.a)["selection"]).status_code, 200)
        self.assertEqual(self.controller.settings.rewards_db_path, self.db_a)
        self.assertEqual(self.controller.settings.rewards_data_dir, self.a)
        self.assertIn("Тестовый Альфа Первый", self.client.get("/persons/1").text)
        self.assertEqual(workspace.Workspace(self.base).settings.rewards_db_path, self.db_a)

    def test_cancel_invalid_corrupt_locked_and_recovery(self):
        self.assertEqual(self.choose(None), {"cancelled": True})
        invalid = self.root / "Неверная папка"
        invalid.mkdir()
        self.assertEqual(self.apply(self.choose(invalid)["selection"]).status_code, 400)
        self.assertFalse((invalid / "database").exists())
        corrupt = invalid / "database" / "MyDatabase.sqlite"
        corrupt.parent.mkdir()
        corrupt.write_bytes(b"not sqlite")
        response = self.apply(self.choose(invalid)["selection"])
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("повреждён", response.text)
        self.assertFalse(self.controller.state_file.exists())
        with closing(sqlite3.connect(self.db_b)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            response = self.apply(self.choose(self.b)["selection"])
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn("заблокирована", response.text)
        self.assertEqual(self.apply(self.choose(self.b)["selection"]).status_code, 200)
        self.b.rename(self.root / "Отключено")
        self.controller = workspace.Workspace(self.base)
        with patch.object(workspace, "current", self.controller):
            self.assertEqual(self.controller.settings.rewards_data_dir, self.b)
            self.assertTrue(self.controller.error)
            self.assertEqual(self.client.get("/persons/1").status_code, 503)
            about = self.client.get("/legacy?tab=about").text
            self.assertIn(str(self.b), about)
            self.assertIn("Выбрать папку…", about)
            self.assertNotIn("Тестовый Альфа Первый", self.client.get("/legacy?tab=about").text)
            self.assertEqual(self.apply(self.choose(self.a)["selection"]).status_code, 200)
        self.assertFalse(self.b.exists())
        self.assertEqual(workspace.Workspace(self.base).settings.rewards_db_path, self.db_a)

    def test_active_operations_and_prepared_data(self):
        token = "a" * 64
        bio._save(self.controller.settings, token, {"created": time.time()})
        selected = self.choose(self.b)["selection"]
        with exclusive(self.base):
            self.assertEqual(self.apply(selected).status_code, 409)
        write_update_status(self.base, "running", "checking")
        self.assertIn("обновление", self.apply(selected).text)
        write_update_status(self.base, "success", "success")
        with patch.object(workspace, "_background_work_active", return_value=True):
            self.assertIn("фоновая", self.apply(selected).text)
        self.controller.requests = 1
        self.assertEqual(self.apply(selected).status_code, 409)
        self.controller.requests = 0
        self.assertEqual(self.apply(selected).status_code, 200)
        self.assertEqual(self.apply(self.choose(self.a)["selection"]).status_code, 200)
        with self.assertRaises(bio.ValidationError):
            bio.load_preview(self.controller.settings, token)
        self.assertEqual(bio._sign(self.base, "signed package"), bio._sign(self.controller.settings, "signed package"))

    def test_native_selection_requires_local_same_origin_and_readonly_stays_readonly(self):
        with patch.object(workspace, "choose_directory") as picker:
            self.assertEqual(self.client.post("/legacy/about/workspace/choose", headers=self.headers() | {
                "origin": "http://example.test",
            }).status_code, 403)
            with TestClient(app, base_url="http://127.0.0.1:8080", client=("192.0.2.1", 49152)) as remote:
                self.assertEqual(remote.post("/legacy/about/workspace/choose", headers=self.headers()).status_code, 403)
            picker.assert_not_called()
        self.controller = workspace.Workspace(self.base.model_copy(update={"write_mode": False, "read_only": True}))
        with patch.object(workspace, "current", self.controller):
            self.assertEqual(self.apply(self.choose(self.b)["selection"]).status_code, 200)
            result = self.client.get("/health").json()
            self.assertTrue(result["read_only"])
            self.assertFalse(result["write_mode"])
            self.assertEqual(self.controller.settings.rewards_db_path, self.db_b)


    def click_recent(self, position, generation=None):
        return self.client.post(
            "/legacy/about/workspace/recent", params={"position": position}, headers=self.headers(generation),
        )

    def test_recent_click_deduplicates_caps_and_restores_split_profile(self):
        same_name_as_b = self.root / "Отдельный путь" / self.b.name
        d = self.root / "Четвёртая база"
        create_fixture(same_name_as_b, "Гамма", "forestgreen")
        create_fixture(d, "Дельта", "purple")
        self.assertEqual(self.controller.recent, (self.a,))
        self.assertEqual(self.click_recent(0).json(), {"generation": self.controller.generation})
        self.assertFalse(self.controller.state_file.exists())
        self.choose(self.b)
        self.assertEqual(self.controller.recent, (self.a,))
        self.assertEqual(self.apply(self.choose(self.b)["selection"]).status_code, 200)
        self.assertEqual(self.controller.recent, (self.b, self.a))
        self.assertEqual(self.click_recent(1).status_code, 200)
        self.assertEqual(self.controller.settings.rewards_db_path, self.db_a)
        self.assertEqual(self.controller.recent, (self.a, self.b))
        self.assertEqual(self.click_recent(1).status_code, 200)
        self.assertEqual(self.controller.settings.rewards_db_path, self.db_b)

        alias = self.b / ".." / self.b.name
        self.assertEqual(self.apply(self.choose(alias)["selection"]).status_code, 200)
        self.assertEqual(self.controller.recent, (self.b, self.a))
        self.assertEqual(self.apply(self.choose(same_name_as_b)["selection"]).status_code, 200)
        self.assertEqual(self.controller.recent, (same_name_as_b, self.b, self.a))
        about = self.client.get("/legacy?tab=about").text
        self.assertIn("Последние базы", about)
        self.assertIn("Активна", about)
        self.assertIn(str(self.b), about)
        self.assertIn(str(same_name_as_b), about)
        self.assertIn('<div class="notice">База и фотографии остаются локально на компьютере, облако не используется.</div>', about)
        self.assertNotIn("Это preview рабочей версии старого Windows-приложения.", about)

        self.assertEqual(self.apply(self.choose(d)["selection"]).status_code, 200)
        self.assertEqual(self.controller.recent, (d, same_name_as_b, self.b))
        self.assertTrue(self.db_a.exists())
        restored = workspace.Workspace(self.base)
        self.assertEqual(restored.recent, self.controller.recent)
        self.assertEqual(restored.settings.rewards_data_dir, d)
        self.assertEqual(self.apply(self.choose(self.a)["selection"]).status_code, 200)
        self.assertEqual(self.controller.settings.rewards_db_path, self.db_a)
        self.assertEqual(self.controller.recent, (self.a, d, same_name_as_b))

    def test_recent_failure_keeps_order_and_supports_old_workspace_state(self):
        self.assertEqual(self.apply(self.choose(self.b)["selection"]).status_code, 200)
        previous_file = self.controller.state_file.read_bytes()
        previous_generation = self.controller.generation
        self.assertEqual(self.click_recent(1, "stale").status_code, 409)
        self.assertEqual(self.click_recent(1).status_code, 200)
        self.b.rename(self.root / "Недоступная папка")
        before_failure = self.controller.state_file.read_bytes()
        response = self.click_recent(1)
        self.assertEqual(response.status_code, 400)
        self.assertIn("недоступна", response.json()["detail"])
        self.assertEqual(self.controller.state_file.read_bytes(), before_failure)
        self.assertEqual(self.controller.settings.rewards_db_path, self.db_a)
        self.assertEqual(workspace.Workspace(self.base).recent, (self.a, self.b))

        with patch.object(self.controller, "_save", side_effect=OSError):
            valid_path = self.root / "База Гамма"
            create_fixture(valid_path, "Гамма", "forestgreen")
            self.assertEqual(self.apply(self.choose(valid_path)["selection"]).status_code, 400)
        self.assertEqual(self.controller.state_file.read_bytes(), before_failure)
        self.assertEqual(self.controller.recent, (self.a, self.b))

        (self.root / "Недоступная папка").rename(self.b)
        legacy_state = json.loads(previous_file)
        del legacy_state["recent"]
        self.controller.state_file.write_text(json.dumps(legacy_state), encoding="utf-8")
        restored = workspace.Workspace(self.base)
        self.assertEqual(restored.recent, (self.b,))
        self.assertEqual(restored.settings.rewards_db_path, self.db_b)
        self.assertEqual(restored.generation, previous_generation)
