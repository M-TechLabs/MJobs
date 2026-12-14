"""Profile-scoped HTTP interface for explicit company preference decisions."""
from __future__ import annotations

from collections.abc import Mapping

from fastapi import APIRouter, Body, HTTPException


_STATUSES = frozenset({"BLACKLISTED", "PREFERRED", "NEUTRAL"})
_DISCOVERY_STATUSES = frozenset({"NOT_QUEUED", "NEEDS_ORIGIN_REVIEW", "QUEUED",
    "RUNNING", "COMPLETED", "FAILED", "DEAD_LETTERED", "DISCARDED", "BLOCKED",
    "CANCELLED", "DISMISSED"})
_DISCOVERY_REASONS = frozenset({"EMPLOYER_ORIGIN_UNVERIFIED",
    "POLICY_OR_SOURCE_NOT_ELIGIBLE", "DISCOVERY_REQUEST_UNAVAILABLE"})
_MAX_ID = 128


def _error(status_code: int, code: str) -> None:
    raise HTTPException(status_code=status_code, detail={"code": code})


def _text(value, *, optional=False) -> bool:
    if optional and value is None:
        return True
    return isinstance(value, str) and bool(value.strip()) and len(value) <= _MAX_ID


def _invoke(operation, *args):
    try:
        return operation(*args)
    except LookupError:
        _error(404, "COMPANY_PREFERENCE_SCOPE_NOT_FOUND")
    except ValueError:
        _error(422, "COMPANY_PREFERENCE_INVALID_REQUEST")
    except Exception:
        _error(503, "COMPANY_PREFERENCE_SERVICE_UNAVAILABLE")


def _preference(value, profile_id: str, company_id: str, *, write=False) -> dict:
    expected = {"profile_id", "company_id", "status", "updated_at"}
    if write:
        expected.add("replayed")
    if isinstance(value, Mapping) and 'discovery' in value:
        expected.add('discovery')
        discovery = value['discovery']
        if (not isinstance(discovery, Mapping) or set(discovery) != {'request_id', 'status', 'reason'}
                or not _text(discovery.get('request_id'), optional=True)
                or not _text(discovery.get('reason'), optional=True)
                or discovery.get('status') not in {'NOT_QUEUED', 'NEEDS_ORIGIN_REVIEW', 'QUEUED',
                    'RUNNING', 'COMPLETED', 'FAILED', 'DEAD_LETTERED', 'DISCARDED', 'BLOCKED', 'CANCELLED', 'DISMISSED'}):
            _error(503, "COMPANY_PREFERENCE_SERVICE_UNAVAILABLE")
    if (not isinstance(value, Mapping) or set(value) != expected
            or value.get("profile_id") != profile_id
            or value.get("company_id") != company_id
            or value.get("status") not in _STATUSES
            or not _text(value.get("updated_at"), optional=True)
            or (write and type(value.get("replayed")) is not bool)):
        _error(503, "COMPANY_PREFERENCE_SERVICE_UNAVAILABLE")
    normalized = {key: value[key] for key in ("profile_id", "company_id", "status", "updated_at")}
    if write:
        normalized["replayed"] = value["replayed"]
    if 'discovery' in value:
        normalized['discovery'] = dict(value['discovery'])
    return normalized


def create_company_preferences_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/company-preferences")
    def list_preferences(profile_id: str):
        if not _text(profile_id):
            _error(404, "COMPANY_PREFERENCE_SCOPE_NOT_FOUND")
        from services.matching.company_preferences import list_company_preferences
        values = _invoke(list_company_preferences, store, profile_id)
        if not isinstance(values, list):
            _error(503, "COMPANY_PREFERENCE_SERVICE_UNAVAILABLE")
        preferences = []
        for value in values:
            if (not isinstance(value, Mapping)
                    or set(value) != {"profile_id", "company_id", "company", "status", "updated_at"}
                    or value.get("profile_id") != profile_id
                    or not _text(value.get("company_id"))
                    or not isinstance(value.get("company"), str)
                    or value.get("status") not in _STATUSES
                    or not _text(value.get("updated_at"))):
                _error(503, "COMPANY_PREFERENCE_SERVICE_UNAVAILABLE")
            preferences.append({key: value[key] for key in (
                "profile_id", "company_id", "company", "status", "updated_at")})
        return {"profile_id": profile_id, "preferences": preferences}

    @router.get("/profiles/{profile_id}/company-preferences/{company_id}")
    def read_preference(profile_id: str, company_id: str):
        if not _text(profile_id) or not _text(company_id):
            _error(404, "COMPANY_PREFERENCE_SCOPE_NOT_FOUND")
        from services.matching.company_preferences import get_company_preference
        return _preference(_invoke(get_company_preference, store, profile_id, company_id),
                           profile_id, company_id)

    @router.put("/profiles/{profile_id}/company-preferences/{company_id}")
    def write_preference(profile_id: str, company_id: str, payload: object = Body(...)):
        if (not _text(profile_id) or not _text(company_id)
                or not isinstance(payload, dict)
                or set(payload) not in ({"status", "request_id"}, {"status", "request_id", "job_id"})
                or ('job_id' in payload and (not _text(payload['job_id'])
                    or payload['job_id'] != payload['job_id'].strip()))
                or payload.get("status") not in _STATUSES
                or not _text(payload.get("request_id"))
                or payload["request_id"] != payload["request_id"].strip()):
            _error(422, "COMPANY_PREFERENCE_INVALID_REQUEST")
        from services.matching.company_preferences import (
            CompanyPreferenceConflict, set_company_preference,
        )
        try:
            value = set_company_preference(
                store, profile_id, company_id, payload["status"], payload["request_id"],
                **({'job_id': payload['job_id']} if 'job_id' in payload else {}))
        except CompanyPreferenceConflict:
            _error(409, "COMPANY_PREFERENCE_REQUEST_CONFLICT")
        except LookupError:
            _error(404, "COMPANY_PREFERENCE_SCOPE_NOT_FOUND")
        except ValueError:
            _error(422, "COMPANY_PREFERENCE_INVALID_REQUEST")
        except Exception:
            _error(503, "COMPANY_PREFERENCE_SERVICE_UNAVAILABLE")
        return _preference(value, profile_id, company_id, write=True)

    def saved_company(value, profile_id: str, company_id: str, *, write=False) -> dict:
        expected = {"profile_id", "company_id", "saved", "profile_version", "job_id",
                    "posting_id", "candidate_id", "updated_at", "discovery"}
        if write:
            expected.add("replayed")
        discovery = value.get("discovery") if isinstance(value, Mapping) else None
        if (not isinstance(discovery, Mapping)
                or set(discovery) != {"request_id", "status", "reason"}
                or not _text(discovery.get("request_id"), optional=True)
                or not _text(discovery.get("reason"), optional=True)
                or not isinstance(discovery.get("status"), str)
                or discovery["status"] not in _DISCOVERY_STATUSES
                or (discovery["reason"] is not None and
                    discovery["reason"] not in _DISCOVERY_REASONS)
                or (discovery["status"] == "NOT_QUEUED" and discovery["request_id"] is not None)
                or (discovery["status"] != "NOT_QUEUED" and discovery["request_id"] is None)
                or (discovery["status"] == "NEEDS_ORIGIN_REVIEW"
                    and discovery["reason"] != "EMPLOYER_ORIGIN_UNVERIFIED")
                or (discovery["status"] not in {"NOT_QUEUED", "NEEDS_ORIGIN_REVIEW"}
                    and discovery["reason"] is not None)):
            _error(503, "COMPANY_SAVE_SERVICE_UNAVAILABLE")
        if (not isinstance(value, Mapping) or set(value) != expected
                or value.get("profile_id") != profile_id or value.get("company_id") != company_id
                or type(value.get("saved")) is not bool
                or not _text(value.get("profile_version"), optional=True)
                or not _text(value.get("job_id"), optional=True)
                or not _text(value.get("posting_id"), optional=True)
                or not _text(value.get("candidate_id"), optional=True)
                or not _text(value.get("updated_at"), optional=True)
                or (value.get("updated_at") is None and
                    (value.get("saved") or any(value.get(key) is not None for key in (
                        "profile_version", "job_id", "posting_id", "candidate_id"))))
                or (value.get("updated_at") is not None and any(
                    not _text(value.get(key)) for key in (
                        "profile_version", "job_id", "posting_id", "candidate_id")))
                or (write and type(value.get("replayed")) is not bool)):
            _error(503, "COMPANY_SAVE_SERVICE_UNAVAILABLE")
        return dict(value)

    @router.get("/profiles/{profile_id}/companies/{company_id}/saved")
    def read_saved_company(profile_id: str, company_id: str):
        """Return current state and live discovery status for this profile/company."""
        if not _text(profile_id) or not _text(company_id):
            _error(404, "COMPANY_SAVE_SCOPE_NOT_FOUND")
        from services.matching.company_saves import get_company_save
        try:
            value = get_company_save(store, profile_id, company_id)
        except LookupError:
            _error(404, "COMPANY_SAVE_SCOPE_NOT_FOUND")
        except Exception:
            _error(503, "COMPANY_SAVE_SERVICE_UNAVAILABLE")
        return saved_company(value, profile_id, company_id)

    @router.put("/profiles/{profile_id}/companies/{company_id}/saved")
    def write_saved_company(profile_id: str, company_id: str, payload: object = Body(...)):
        """Return the original transition receipt on replay; GET returns current state."""
        fields = {"profile_version", "job_id", "posting_id", "candidate_id", "request_id", "saved"}
        if (not _text(profile_id) or not _text(company_id) or not isinstance(payload, dict)
                or set(payload) != fields
                or any(not _text(payload.get(key)) or payload[key] != payload[key].strip()
                       for key in ("profile_version", "job_id", "posting_id", "candidate_id", "request_id"))
                or type(payload.get("saved")) is not bool):
            _error(422, "COMPANY_SAVE_INVALID_REQUEST")
        from services.matching.company_saves import CompanySaveConflict, set_company_save
        try:
            value = set_company_save(store, profile_id, company_id, **payload)
        except CompanySaveConflict:
            _error(409, "COMPANY_SAVE_REQUEST_CONFLICT")
        except LookupError:
            _error(404, "COMPANY_SAVE_SCOPE_NOT_FOUND")
        except ValueError:
            _error(422, "COMPANY_SAVE_INVALID_REQUEST")
        except Exception:
            _error(503, "COMPANY_SAVE_SERVICE_UNAVAILABLE")
        return saved_company(value, profile_id, company_id, write=True)

    return router
