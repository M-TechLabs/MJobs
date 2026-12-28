"""Ordinary synthetic public-host caller recovers after validation rejection."""
import copy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


def test_public_profile_validation_rejection_then_valid_save_and_readback():
    host = "mjobs.example.test"
    headers = {"host": host, "origin": f"https://{host}"}
    with TemporaryDirectory(prefix="mjobs-validation-recovery-173-") as directory:
        root = Path(directory)
        store = Store(f"sqlite:///{(root / 'fixture.db').as_posix()}")
        try:
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))
            with patch.dict("os.environ", {"MJOBS_PUBLIC_HOST": host}):
                app = create_app(store, "http://127.0.0.1:8090", root,
                                 "redis://127.0.0.1:1/0", operation_mode="PERSONAL")
            with TestClient(app) as client:
                invalid = copy.deepcopy(PROFILE)
                invalid["email"] = "not-an-email"
                rejected = client.put("/profiles", headers=headers, json=invalid)
                assert rejected.status_code == 422
                assert "not-an-email" not in rejected.text
                assert store.profile("fixture")["email"] == PROFILE["email"]

                valid = copy.deepcopy(PROFILE)
                valid["email"] = "updated@example.test"
                valid["expected_version"] = store.profile("fixture")["version"]
                saved = client.put("/profiles", headers=headers, json=valid)
                assert saved.status_code == 200
                assert "set-cookie" not in saved.headers
                readback = client.get("/profiles/fixture", headers=headers)
                assert readback.status_code == 200
                assert readback.json()["email"] == valid["email"]
                assert store.profile("fixture")["email"] == valid["email"]
                assert store.count("career_profiles") == 1
        finally:
            store.engine.dispose()
