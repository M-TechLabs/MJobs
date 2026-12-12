"""Offline operation admission checks for browser-owning inline work."""
import os
import tempfile
from unittest.mock import patch

import pytest
from sqlalchemy import update

from packages.persistence import models as m
from packages.persistence.store import Store
from workers.operations import OperationConcurrencyLimit, admit_inline


def test_inline_manual_auth_limit_preserves_unconfirmed_hold_and_is_category_scoped():
    with tempfile.TemporaryDirectory(prefix="browser-capacity-236-") as directory:
        store = Store("sqlite:///" + os.path.join(directory, "capacity.db").replace("\\", "/"))
        try:
            store.migrate()
            with patch.dict(os.environ, {"MJOBS_APPLICATION_AUTOMATION_CONCURRENCY": "2"}):
                held = admit_inline(store, "MANUAL_AUTH", "synthetic-profile-a")
                with store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(m.operations.c.id == held).values(
                        state="BLOCKED", error="BROWSER_RELEASE_UNCONFIRMED"))

                # Same profile remains unavailable while the uncertain browser hold exists.
                with pytest.raises(OperationConcurrencyLimit):
                    admit_inline(store, "MANUAL_AUTH", "synthetic-profile-a")

                # The configured category ceiling permits one separate profile,
                # while the unconfirmed hold still occupies its original slot.
                admit_inline(store, "MANUAL_AUTH", "synthetic-profile-b")
                with pytest.raises(OperationConcurrencyLimit):
                    admit_inline(store, "MANUAL_AUTH", "synthetic-profile-c")

                # Capacity is category-scoped; an unrelated AI inline operation proceeds.
                admit_inline(store, "AI_EVALUATE", "synthetic-ai-task")
        finally:
            store.engine.dispose()
