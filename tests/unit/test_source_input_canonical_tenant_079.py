"""MJ-REQ-079 companion authorizer: reviewed global sources require default tenant."""
import pytest
from pydantic import ValidationError

from apps.api.main import SourceInput


@pytest.mark.parametrize("provider", [
    "remotive", "remoteok", "wwr", "yubhub", "arbeitnow", "usajobs",
])
def test_reviewed_default_tenant_sources_reject_noncanonical_tenant(provider):
    with pytest.raises(ValidationError, match="Global sources use the canonical default tenant"):
        SourceInput(provider=provider, tenant="arbitrary")
    validated = SourceInput(provider=provider, tenant="default")
    assert (validated.provider, validated.tenant) == (provider, "default")


def test_remote_ok_alias_normalizes_and_requires_default_tenant():
    assert SourceInput(provider="remote_ok", tenant="default").provider == "remoteok"
    with pytest.raises(ValidationError, match="Global sources use the canonical default tenant"):
        SourceInput(provider="remote_ok", tenant="arbitrary")


def test_non_global_provider_keeps_tenant_specific_identity():
    assert SourceInput(provider="greenhouse", tenant="acme").tenant == "acme"
