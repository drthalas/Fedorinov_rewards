import re
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.services import workspace
from tests.test_ale568_database_label import make_profile


def test_about_developer_label_survives_reload(tmp_path):
    profile = make_profile(tmp_path / "data")
    with patch.object(workspace, "current", workspace.Workspace(profile)), TestClient(app) as client:
        developers = []
        for _ in range(2):
            response = client.get("/legacy?tab=about")
            assert response.status_code == 200
            roles = re.findall(r'<p class="about-team-role">([^<]+)</p>', response.text)
            assert roles == ["Автор проекта", "Разработчики проекта"]
            groups = re.findall(r'<div class="about-team-group">(.*?)</div>', response.text, re.S)
            assert len(groups) == 2
            assert "Разработчики проекта" in groups[1]
            names = re.findall(r'<p class="about-team-name">([^<]+)</p>', groups[1])
            assert len(names) == 2
            assert all(name.strip() for name in names)
            developers.append(names)
        assert developers[0] == developers[1]
