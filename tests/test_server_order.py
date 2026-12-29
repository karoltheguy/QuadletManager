"""The server order set in Settings must hold wherever servers are listed (#634)."""
import re
import sqlite3
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from main import app


@pytest.mark.unit
@pytest.mark.parametrize(
    ("url", "name_pattern"),
    [
        pytest.param("/api/overview", r'<h3 class="overview-server-name">(.*?)</h3>', id="overview-cards"),
        pytest.param("/api/modal/new", r'<option value="\d+"[^>]*>(.*?)</option>', id="new-file-window"),
    ],
)
def test_servers_follow_the_order_set_in_settings(isolated_database, url, name_pattern):
    with sqlite3.connect(isolated_database) as db:
        db.executemany(
            "INSERT INTO servers (id, name, ip_address, ssh_user, position) VALUES (?, ?, ?, 'root', ?)",
            [(1, "alpha", "10.0.0.1", 0), (2, "bravo", "10.0.0.2", 1), (3, "charlie", "10.0.0.3", 2)],
        )

    def listed_names(client):
        return re.findall(name_pattern, client.get(url).text)

    with patch("core.config_loader.global_config.dev_auto_login", True), TestClient(app) as client:
        assert listed_names(client) == ["alpha", "bravo", "charlie"]
        response = client.patch("/api/settings/servers/reorder", json={"order": [3, 1, 2]})
        assert response.status_code == 200
        assert listed_names(client) == ["charlie", "alpha", "bravo"]
