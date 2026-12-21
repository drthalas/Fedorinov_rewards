import re
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.main import app
from backend.app.services import workspace
from tests.test_ale546_workspace import create_fixture


def make_workspace(root, port=8080):
    folders = tuple(root / name for name in ("Альфа", "Бета", "Гамма"))
    for folder in folders:
        create_fixture(folder, folder.name, "navy")
    settings = Settings(
        rewards_data_dir=folders[0],
        rewards_db_path=folders[0] / "database" / "MyDatabase.sqlite",
        app_install_dir=root / "preview",
        app_port=port,
        update_check_enabled=False,
    )
    controller = workspace.Workspace(settings)
    controller.recent = folders
    return controller


def test_about_labels_each_recent_folder(tmp_path):
    controller = make_workspace(tmp_path)
    with patch.object(workspace, "current", controller), TestClient(
        app, base_url="http://127.0.0.1:8080", client=("127.0.0.1", 49152)
    ) as client:
        response = client.get("/legacy?tab=about")

    assert response.status_code == 200
    rows = re.findall(r'<button [^>]*data-workspace-recent="\d+"[^>]*>(.*?)</button>', response.text, re.S)
    assert len(rows) == 3
    for folder, row in zip(controller.recent, rows, strict=True):
        assert f'<span class="workspace-recent-path">{folder}</span>' in row
        labels = re.findall(r'<span class="workspace-recent-(active|inactive)">([^<]+)</span>', row)
        if folder == controller.settings.rewards_data_dir:
            assert labels == [("active", "Активна")]
        else:
            assert labels == [("inactive", "Не активно")]
