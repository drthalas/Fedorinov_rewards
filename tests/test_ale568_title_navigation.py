"""Saved titles follow the active database through the local UI endpoints."""

from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.services import workspace
from tests.test_ale568_database_label import assert_tabs, make_profile


def test_saved_title_after_switching_from_and_back_to_a_database(tmp_path):
    first = make_profile(tmp_path / "source")
    second = make_profile(tmp_path / "target")
    controller = workspace.Workspace(first)
    origin = f"http://127.0.0.1:{first.app_port}"

    with patch.object(workspace, "current", controller), TestClient(
        app, base_url=origin, client=("127.0.0.1", 49152)
    ) as client:
        def submit(action, **kwargs):
            headers = {
                "origin": origin,
                "sec-fetch-site": "same-origin",
                "x-rewards-workspace": controller.generation,
            }
            response = client.post(f"/legacy/about/{action}", headers=headers, **kwargs)
            assert response.status_code == 200, action
            return response

        submit("title", data={"program_title": "Архив А"})
        with patch.object(workspace, "choose_directory", return_value=second.rewards_data_dir):
            selection = submit("workspace/choose").json()["selection"]
        submit("workspace/apply", params={"selection": selection})
        submit("title", data={"program_title": "Архив Б"})
        assert_tabs(client, "Архив Б")

        for expected in ("Архив А", "Архив Б"):
            submit("workspace/recent", params={"position": 1})
            assert_tabs(client, expected)
