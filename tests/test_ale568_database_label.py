"""Database names in the shared navigation, using disposable profiles only."""
from unittest.mock import patch

from fastapi.testclient import TestClient
from markupsafe import escape

from backend.app.config import Settings
from backend.app.main import app
from backend.app.services import workspace
from backend.app.services.app_settings import app_settings_path, save_program_title
from backend.app.version import APP_NAME
from tests.test_ale546_workspace import create_fixture


TABS = (
    "/legacy?tab=rewards",
    "/legacy?tab=search",
    "/legacy?tab=marks",
    "/legacy?tab=summary",
    "/guides",
    "/data-maintenance",
    "/legacy?tab=about",
)


def make_profile(root):
    return Settings(
        rewards_data_dir=root,
        rewards_db_path=create_fixture(root, "Макет", "navy"),
        app_install_dir=root.parent / "preview",
        update_check_enabled=False,
        write_mode=True,
    )


def assert_tabs(client, title):
    label = escape(f"База — {title}".rstrip())
    for path in TABS:
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.text.count('class="legacy-active-database"') == 1, path
        assert f'title="{label}">{label}</span>' in response.text, path
        if path == "/legacy?tab=about":
            assert f'name="program_title" value="{escape(title)}"' in response.text


def test_default_and_explicitly_empty_titles(tmp_path):
    profile = make_profile(tmp_path / "folder")
    with patch.object(workspace, "current", workspace.Workspace(profile)), TestClient(app) as client:
        assert_tabs(client, APP_NAME)
        assert not app_settings_path(profile).exists()
        save_program_title(profile, "")
        assert_tabs(client, "")


def test_all_tabs_follow_active_profile_and_switch_back(tmp_path):
    first = make_profile(tmp_path / "first" / "data")
    second = make_profile(tmp_path / "second" / "data")
    first_title = 'Архив "А" & <1>'
    second_title = "Коллекция Б"
    save_program_title(first, first_title)
    save_program_title(second, second_title)
    files = [path for profile in (first, second)
             for path in (app_settings_path(profile), profile.rewards_db_path)]
    before = {path: path.read_bytes() for path in files}
    controller = workspace.Workspace(first)
    with patch.object(workspace, "current", controller), TestClient(app) as client:
        assert_tabs(client, first_title)
        with patch.object(workspace, "choose_directory", return_value=second.rewards_data_dir):
            selection = controller.choose()["selection"]
        controller.apply(selection)
        assert_tabs(client, second_title)
        controller.apply_recent(1)
        assert_tabs(client, first_title)
    assert controller.settings.rewards_data_dir == first.rewards_data_dir
    assert {path: path.read_bytes() for path in files} == before
