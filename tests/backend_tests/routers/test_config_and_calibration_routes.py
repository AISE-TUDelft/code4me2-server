"""Regression tests for admin config routes the website depends on."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from App import App
from backend.routers.analytics.auth_utils import (
    AuthenticatedUser,
    require_admin,
)
from main import app

ADMIN = AuthenticatedUser(
    user_id=uuid.uuid4(), is_admin=True, email="admin@example.com", name="Admin"
)


@pytest.fixture()
def config_client():
    mock_app = MagicMock()
    app.dependency_overrides[App.get_instance] = lambda: mock_app
    app.dependency_overrides[require_admin] = lambda: ADMIN
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_config_languages_route_is_not_shadowed_by_config_id(config_client):
    languages = [SimpleNamespace(language_id=1, language_name="python")]
    with patch("database.crud.get_all_programming_languages", return_value=languages):
        response = config_client.get("/api/config/languages")
    assert response.status_code == 200
    assert response.json()["languages"] == [{"language_id": 1, "language_name": "python"}]
    assert response.json()["mapping"] == {"python": 1}


def test_config_models_route_is_not_shadowed_by_config_id(config_client):
    models = [SimpleNamespace(model_id=3, model_name="org/model")]
    with patch("database.crud.get_all_model_names", return_value=models):
        response = config_client.get("/api/config/models")
    assert response.status_code == 200
    assert response.json() == {"models": [{"model_id": 3, "model_name": "org/model"}]}


def test_config_by_id_still_resolves_numeric_ids(config_client):
    row = SimpleNamespace(config_id=7, config_data='{"a": 1}')
    with patch("database.crud.get_config_by_id", return_value=row):
        response = config_client.get("/api/config/7")
    assert response.status_code == 200
    assert response.json() == {"config_id": 7, "config_data": {"a": 1}}


def test_config_collection_is_served_without_a_trailing_slash(config_client):
    """The website's fetch wrapper strips the trailing slash; a 307 to the
    absolute backend URL fails CORS preflight cross-origin, so both spellings
    answer directly."""
    rows = [SimpleNamespace(config_id=1, config_data='{"a": 1}')]
    with patch("database.crud.get_all_configs", return_value=rows):
        bare = config_client.get("/api/config")
        slashed = config_client.get("/api/config/")
    assert bare.status_code == 200 and bare.history == []
    assert slashed.status_code == 200 and slashed.history == []
    assert bare.json() == slashed.json() == {"configs": [{"config_id": 1, "config_data": {"a": 1}}]}


def test_deleting_a_missing_config_is_404_not_500(config_client):
    with patch("database.crud.delete_config", return_value=False):
        response = config_client.delete("/api/config/999")
    assert response.status_code == 404
