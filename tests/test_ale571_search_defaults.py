"""Initial Search tab defaults and explicit searches on a disposable profile."""
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.main import app
from backend.app.services import workspace
from tests.test_ale546_workspace import create_fixture


@pytest.fixture
def client(tmp_path):
    root = tmp_path / "data"
    settings = Settings(
        rewards_data_dir=root,
        rewards_db_path=create_fixture(root, "Макет", "navy", count=11),
        app_install_dir=tmp_path / "preview",
        update_check_enabled=False,
    )
    with patch.object(workspace, "current", workspace.Workspace(settings)), TestClient(app) as client:
        yield client


def test_search_tab_opens_ready_for_number_without_running_search(client):
    response = client.get("/legacy?tab=search")
    assert response.status_code == 200
    assert 'value="reward_numbers" title="Номер награды" selected' in response.text
    assert 'value="exact" selected' in response.text
    assert 'name="q" value=""' in response.text
    assert 'name="photo_mode" value="photos" checked' in response.text
    assert 'name="photo_mode" value="flags" checked' not in response.text
    assert "Найдено строк" not in response.text
    assert "Ничего не найдено" not in response.text


def test_default_search_matches_only_the_full_number_and_renders_previews(client):
    initial = client.get("/legacy?tab=search")
    filters = {key: initial.context[key] for key in ("scope", "mode", "photo_mode")}
    response = client.get("/legacy", params={"tab": "search", "q": "1", **filters})
    assert response.status_code == 200
    assert 'data-search-row="reward-1"' in response.text
    assert 'data-search-row="reward-10"' not in response.text
    assert 'data-search-row="reward-11"' not in response.text
    assert 'class="search-photo-preview"' in response.text


def test_blank_explicit_search_keeps_user_choices(client):
    response = client.get("/legacy?tab=search&scope=all&mode=starts&q=&photo_mode=flags")
    assert response.status_code == 200
    assert 'value="all" title="Везде" selected' in response.text
    assert 'value="starts" selected' in response.text
    assert 'name="photo_mode" value="flags" checked' in response.text
    assert 'name="q" value=""' in response.text


def test_existing_links_without_photo_mode_keep_flags(client):
    response = client.get("/legacy?tab=search&scope=rewards&mode=contains&q=1&sort=number&dir=desc")
    assert response.status_code == 200
    assert 'value="rewards" title="Наименование награды" selected' in response.text
    assert 'value="contains" selected' in response.text
    assert 'name="q" value="1"' in response.text
    assert 'name="photo_mode" value="flags" checked' in response.text
    assert 'data-search-row="reward-1"' in response.text
    assert 'class="search-photo-flag"' in response.text
