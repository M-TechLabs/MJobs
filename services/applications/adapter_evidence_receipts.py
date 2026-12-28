"""Value-free provenance for one observed native fixture form.

This receipt is descriptive evidence only. It is deliberately separate from
the legacy native review receipt and cannot authorize application admission.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import re
import sys
import types
from datetime import UTC, datetime
from types import CodeType, FunctionType, MethodType
from urllib.parse import urlsplit

from sqlalchemy import select

from packages.persistence import models as m
from services.applications.attempt_history import (
    STARTED,
    _event_id,
    attempt_id_for_request,
    input_fingerprint,
)
from workers.operations import _lock as lock_operation_category


ACTION = "OWNED_ATS_ADAPTER_EVIDENCE_V1"
SCHEMA_VERSION = 1
SEMANTIC_REVISION = "native-form-structure-v1"
_HEX_256 = re.compile(r"[0-9a-f]{64}\Z")
_FIELD_KEYS = frozenset({
    "name", "email", "resume", "cover_letter",
    "country", "remote", "fixture_question",
})
_OBSERVATION_KEYS = frozenset({"status", "fields"})
_NORMALIZED_FIELD_KEYS = frozenset({
    "field_key", "tag", "input_type", "required", "sensitivity", "ambiguous",
})
_RECEIPT_KEYS = frozenset({
    "schema_version", "semantic_revision", "provider", "config", "config_sha256",
    "implementation_revision_sha256", "adapter_revision_sha256", "template_sha256",
    "analysis_sha256", "observation",
    "observation_sha256", "application_id", "job_id", "route_id", "route_sha256",
    "profile_id", "profile_version", "document_version", "documents", "attempt_id",
    "request_id", "started_event_id", "started_at_utc", "attempt_started_at_utc",
    "worker_claim_event_id", "worker_attempt_count", "worker_started_at_utc",
    "input_fingerprint",
    "operation_params_sha256", "preflight_event_id", "preflight_fingerprint",
    "observed_at_utc", "profile_sha256", "receipt_sha256",
})
_TYPE_TOKEN = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_PROVIDERS = {"greenhouse", "lever", "ashby"}
_OBSERVATION_FUNCTIONS = {
    "services.applications.owned_ats_execution": (
        "_hash", "_adapter", "_is_native_document_upload_field", "_timeout", "_observe",
        "review_native_form_matches",
    ),
    "services.applications.form_matching_wiring": (
        "_valid_control_id", "_valid_field_id", "_valid_text", "_normalize",
        "validate_selector_contract", "validate_controls", "_validate_field_specs",
        "_semantic_field_id", "_control_semantic_id", "_control_text_values",
        "_edit_distance", "_fuzzy_score", "_field_evidence", "_resolve_field",
        "match_form_fields", "extract_form_match_controls", "classify_match_control",
    ),
    "services.applications.form_matching_order": (
        "_valid_control_id", "normalize_aria_role", "_unique_control_id", "_fuzzy_match",
        "_manual_review", "resolve_form_match",
    ),
    "services.applications.form_analysis": (
        "call_bounded_browser_operation", "count_page_selector", "_unknown",
        "_normalize_text", "_option_labels", "_sensitivity", "analyze_controls",
        "analyze_form_page", "_legacy_sensitivity", "_combine_sensitivity", "_merged_sensitivity",
    ),
    "services.applications.semantic_fields": (
        "_normalize", "semantic_contract_version", "_metadata_values",
        "semantic_context_sensitivity", "map_semantic_field", "_split_camel_match",
        "metadata_contains_sensitive_taxonomy_alias",
    ),
    "services.applications.preflight": ("questionnaire_fingerprint",),
}
_OBSERVATION_CLASSES = {
    "services.applications.application_adapter": {
        "ContextBoundApplicationAdapter": ("analyze_page",),
    },
    "services.applications.adapters.greenhouse": {
        "GreenhouseApplicationAdapter": ("analyze_page",),
    },
    "services.applications.adapters.lever": {
        "LeverApplicationAdapter": (),
    },
    "services.applications.adapters.ashby": {
        "AshbyApplicationAdapter": (),
    },
}
_OBSERVATION_PROPERTIES = {
    "services.applications.application_adapter": {
        "ContextBoundApplicationAdapter": ("provider",),
    },
}
_OBSERVATION_CONSTANTS = {
    "services.applications.owned_ats_execution": ("_LABELS",),
    "services.applications.form_matching_wiring": (
        "_MATCH_CONTROL_SCRIPT", "_CONTROL_KEYS", "_TEXT_KEYS", "_CONTROL_TAGS", "_FIELD_ID",
        "MAX_MATCH_CONTROLS", "MAX_MATCH_METADATA_LENGTH", "MAX_MATCH_LABELS",
        "MAX_MATCH_SELECTORS", "MAX_FIELD_SPECS", "MAX_FUZZY_LENGTH",
    ),
    "services.applications.form_matching_order": (
        "MAX_CONTROL_ID_LENGTH", "MINIMUM_FUZZY_SCORE", "MINIMUM_FUZZY_MARGIN",
        "ARIA_FORM_ROLES", "_SIMPLE_TIERS", "_FUZZY_KEYS",
    ),
    "services.applications.form_analysis": (
        "MAX_CONTROLS", "MAX_OPTIONS", "MAX_METADATA_LENGTH", "_CONTROL_TAGS",
        "_CONTROL_KEYS", "_FORBIDDEN_KEYS", "_DOM_METADATA_SCRIPT", "_CONTEXT_SENSITIVITY_KEYS",
    ),
    "services.applications.semantic_fields": (
        "_SCHEMA", "_VERSION", "_NORMALIZE", "_COMBINING_MARKS", "_SOURCES",
        "_FIELDS", "_CONTEXT_POLICY", "_CAMEL_BOUNDARY", "_MAX_CONTEXT_CHARACTERS",
        "_SENSITIVE_ALIASES",
    ),
}


def _json_value(value):
    """Normalize only deterministic code/config primitives; reject unknowns."""
    if value is Ellipsis:
        return {"special": "ellipsis"}
    if value is NotImplemented:
        return {"special": "not-implemented"}
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
        return {"float_hex": value.hex()}
    if isinstance(value, bytes):
        return {"bytes_hex": value.hex()}
    if isinstance(value, re.Pattern):
        return {"pattern": value.pattern, "flags": value.flags}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_json_value(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")))
    if isinstance(value, dict):
        if any(type(key) is not str for key in value):
            raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
        return {key: _json_value(value[key]) for key in sorted(value)}
    if isinstance(value, CodeType):
        return {
            "argcount": value.co_argcount,
            "posonlyargcount": value.co_posonlyargcount,
            "kwonlyargcount": value.co_kwonlyargcount,
            "nlocals": value.co_nlocals,
            "stacksize": value.co_stacksize,
            "flags": value.co_flags,
            "bytecode": value.co_code.hex(),
            "constants": [_json_value(item) for item in value.co_consts],
            "names": list(value.co_names),
            "varnames": list(value.co_varnames),
            "freevars": list(value.co_freevars),
            "cellvars": list(value.co_cellvars),
            "exceptiontable": value.co_exceptiontable.hex(),
        }
    raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")


def _function_projection(function, module_name):
    if (not isinstance(function, FunctionType) or function.__code__ is None
            or function.__module__ != module_name or function.__closure__):
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
    try:
        defaults = _json_value(function.__defaults__ or ())
        kwdefaults = _json_value(function.__kwdefaults__ or {})
    except (TypeError, ValueError):
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE") from None
    return {"code": _json_value(function.__code__), "defaults": defaults,
            "kwdefaults": kwdefaults}


def _explicit_loaded_projection(provider, implementation):
    """Project only reviewed observation functions and config from loaded modules."""
    modules = tuple(dict.fromkeys((
        *_OBSERVATION_FUNCTIONS, *_OBSERVATION_CLASSES, *_OBSERVATION_CONSTANTS,
    )))
    result = []
    for module_name in modules:
        module = sys.modules.get(module_name)
        if not isinstance(module, types.ModuleType) or module.__name__ != module_name:
            raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
        symbols = {}
        for name in _OBSERVATION_FUNCTIONS.get(module_name, ()):
            function = getattr(module, name, None)
            symbols[f"function:{name}"] = _function_projection(function, module_name)
        for class_name, method_names in _OBSERVATION_CLASSES.get(module_name, {}).items():
            cls = getattr(module, class_name, None)
            if (not isinstance(cls, type) or type(cls.__module__) is not str
                    or cls.__module__ != module_name or type(cls.__qualname__) is not str):
                raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
            bases = []
            for base in cls.__bases__:
                base_module, base_qualname = getattr(base, "__module__", None), getattr(base, "__qualname__", None)
                if type(base_module) is not str or type(base_qualname) is not str:
                    raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
                bases.append(base_module + "." + base_qualname)
            methods = {}
            for method_name in method_names:
                method = vars(cls).get(method_name)
                methods[method_name] = _function_projection(method, module_name)
            properties = {}
            for property_name in _OBSERVATION_PROPERTIES.get(module_name, {}).get(class_name, ()):
                descriptor = vars(cls).get(property_name)
                if type(descriptor) is not property or not isinstance(descriptor.fget, FunctionType):
                    raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
                properties[property_name] = _function_projection(descriptor.fget, module_name)
            if (module_name == "services.applications.application_adapter"
                    and class_name == "ContextBoundApplicationAdapter"):
                if "provider" not in properties:
                    raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
                provider_value = None
            else:
                provider_value = vars(cls).get("provider")
                if type(provider_value) is not str or provider_value not in _PROVIDERS:
                    raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
            symbols[f"class:{class_name}"] = {
                "module": cls.__module__,
                "qualname": cls.__qualname__,
                "bases": bases,
                "methods": methods,
                "properties": properties,
                "provider_value": provider_value,
            }
        for name in _OBSERVATION_CONSTANTS.get(module_name, ()):
            if name not in vars(module):
                raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
            try:
                symbols[f"constant:{name}"] = _json_value(vars(module)[name])
            except (TypeError, ValueError):
                raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE") from None
        result.append({"module": module_name, "symbols": symbols})

    implementation_type = type(implementation)
    resolved_method = getattr(implementation_type, "analyze_page", None)
    type_module, type_qualname = implementation_type.__module__, implementation_type.__qualname__
    if type(type_module) is not str or type(type_qualname) is not str:
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
    bases = []
    for base in implementation_type.__bases__:
        base_module, base_qualname = getattr(base, "__module__", None), getattr(base, "__qualname__", None)
        if type(base_module) is not str or type(base_qualname) is not str:
            raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
        bases.append(base_module + "." + base_qualname)
    provider_value = implementation.provider
    if type(provider_value) is not str or provider_value != provider:
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
    if (not isinstance(resolved_method, FunctionType)
            or type(resolved_method.__module__) is not str
            or type(resolved_method.__qualname__) is not str):
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
    resolved_method_name = resolved_method.__module__ + "." + resolved_method.__qualname__
    result.append({"provider_adapter": {
        "provider": provider,
        "module": type_module,
        "qualname": type_qualname,
        "bases": bases,
        "provider_value": provider_value,
        "resolved_analyze_page": resolved_method_name,
    }})
    return result


def _implementation(provider, adapter):
    from services.applications.adapters.ashby import AshbyApplicationAdapter
    from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
    from services.applications.adapters.lever import LeverApplicationAdapter

    expected = {
        "greenhouse": GreenhouseApplicationAdapter,
        "lever": LeverApplicationAdapter,
        "ashby": AshbyApplicationAdapter,
    }.get(provider)
    implementation = getattr(adapter, "implementation", None)
    if expected is None or type(implementation) is not expected:
        raise ValueError("ADAPTER_EVIDENCE_PROVIDER_UNSUPPORTED")
    return implementation


def _require_loaded_observer(provider, implementation):
    """Require supported loaded observer descriptors and the real native adapter method."""
    module_name = "services.applications.owned_ats_execution"
    observer_module = sys.modules.get(module_name)
    observe = getattr(observer_module, "_observe", None)
    if (not isinstance(observer_module, types.ModuleType)
            or observer_module.__name__ != module_name
            or not isinstance(observe, FunctionType)
            or observe.__module__ != module_name or observe.__code__ is None):
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")

    from services.applications.application_adapter import ContextBoundApplicationAdapter

    wrapper_method = vars(ContextBoundApplicationAdapter).get("analyze_page")
    if (not isinstance(wrapper_method, FunctionType)
            or wrapper_method.__module__ != ContextBoundApplicationAdapter.__module__
            or wrapper_method.__code__ is None):
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
    member = getattr(type(implementation), "analyze_page", None)
    bound = getattr(implementation, "analyze_page", None)
    from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter

    if (not isinstance(member, FunctionType) or member.__code__ is None
            or member.__module__ != GreenhouseApplicationAdapter.__module__
            or member.__globals__ is not GreenhouseApplicationAdapter.analyze_page.__globals__
            or member.__name__ != GreenhouseApplicationAdapter.analyze_page.__name__
            or member.__qualname__ != GreenhouseApplicationAdapter.analyze_page.__qualname__
            or not isinstance(bound, MethodType) or bound.__func__ is not member
            or bound.__self__ is not implementation):
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
    if implementation.provider != provider:
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")


def _require_observation_entrypoints(provider, adapter, implementation):
    """Keep producer capture bound to the actual execution wrapper and native method."""
    from services.applications.application_adapter import ContextBoundApplicationAdapter

    if type(adapter) is not ContextBoundApplicationAdapter:
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
    member = getattr(type(adapter), "analyze_page", None)
    bound = getattr(adapter, "analyze_page", None)
    if (not isinstance(member, FunctionType) or member.__code__ is None
            or not isinstance(bound, MethodType) or bound.__func__ is not member
            or bound.__self__ is not adapter):
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
    _require_loaded_observer(provider, implementation)


def _normalized_config(provider, route, questionnaire):
    from services.applications.semantic_fields import semantic_contract_version

    if (provider not in _PROVIDERS or not isinstance(route, dict)
            or not isinstance(questionnaire, dict)
            or route.get("provider") != "mock-ats"
            or route.get("tenant") != "example"
            or questionnaire.get("provider") != route.get("provider")
            or questionnaire.get("tenant") != route.get("tenant")
            or questionnaire.get("requisition") != route.get("requisition")
            or questionnaire.get("requisition") not in {"A", "B"}
            or questionnaire.get("template_version") != "native-form-v1"
            or type(questionnaire.get("revision")) is not int
            or questionnaire["revision"] < 1
            or not isinstance(questionnaire.get("contract_sha256"), str)
            or not _HEX_256.fullmatch(questionnaire["contract_sha256"])):
        raise ValueError("ADAPTER_EVIDENCE_CONFIG_UNAVAILABLE")
    semantic_version = semantic_contract_version()
    if type(semantic_version) is not int or semantic_version < 1:
        raise ValueError("ADAPTER_EVIDENCE_CONFIG_UNAVAILABLE")
    return {
        "adapter_provider": provider,
        "route_provider": "mock-ats",
        "tenant": "example",
        "requisition": questionnaire["requisition"],
        "questionnaire_revision": questionnaire["revision"],
        "template_version": "native-form-v1",
        "server_contract_sha256": questionnaire["contract_sha256"],
        "semantic_contract_version": semantic_version,
    }


def _implementation_revision(provider, adapter):
    implementation = _implementation(provider, adapter)
    _require_observation_entrypoints(provider, adapter, implementation)
    return _loaded_implementation_revision(provider, implementation)


def _readback_implementation_revision(provider, implementation):
    """Recompute the writer digest from the real route-selected native adapter."""
    from services.applications.adapters.ashby import AshbyApplicationAdapter
    from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
    from services.applications.adapters.lever import LeverApplicationAdapter

    expected = {"greenhouse": GreenhouseApplicationAdapter,
                "lever": LeverApplicationAdapter,
                "ashby": AshbyApplicationAdapter}.get(provider)
    if expected is None or type(implementation) is not expected:
        raise ValueError("ADAPTER_EVIDENCE_PROVIDER_UNSUPPORTED")
    _require_loaded_observer(provider, implementation)
    return _loaded_implementation_revision(provider, implementation)


def _loaded_implementation_revision(provider, implementation):
    projection = {
        "semantic_revision": SEMANTIC_REVISION,
        "python": [sys.implementation.name, sys.version_info.major,
                   sys.version_info.minor, sys.version_info.micro],
        "provider": provider,
        "loaded_observation": _explicit_loaded_projection(provider, implementation),
    }
    encoded = json.dumps(projection, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False).encode("ascii")
    return hashlib.sha256(b"mjobs-native-loaded-implementation-v1\0" + encoded).hexdigest()


def _adapter_revision(provider, adapter, route, questionnaire, implementation_revision=None):
    config = _normalized_config(provider, route, questionnaire)
    implementation_revision = implementation_revision or _implementation_revision(provider, adapter)
    if not _HEX_256.fullmatch(str(implementation_revision)):
        raise ValueError("ADAPTER_EVIDENCE_REVISION_UNAVAILABLE")
    projection = {
        "semantic_revision": SEMANTIC_REVISION,
        "implementation_revision_sha256": implementation_revision,
        "config": config,
    }
    encoded = json.dumps(projection, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False).encode("ascii")
    return config, hashlib.sha256(b"mjobs-native-adapter-revision-v1\0" + encoded).hexdigest()


def require_coherent_implementation_revision(before, after):
    """Refuse missing or changed loaded code snapshots without a public value."""
    if (not isinstance(before, str) or not _HEX_256.fullmatch(before)
            or not isinstance(after, str) or not _HEX_256.fullmatch(after)
            or before != after):
        raise ValueError("ADAPTER_EVIDENCE_REVISION_CHANGED")
    return before


def _normalized_observation(provider, analysis, control_required):
    if (provider not in _PROVIDERS or not isinstance(analysis, dict)
            or analysis.get("status") != "PASS"
            or not isinstance(analysis.get("fields"), list)):
        raise ValueError("ADAPTER_EVIDENCE_OBSERVATION_UNAVAILABLE")
    fields = analysis["fields"]
    if (len(fields) != len(_FIELD_KEYS)
            or any(not isinstance(field, dict) for field in fields)
            or {field.get("name") for field in fields} != _FIELD_KEYS):
        raise ValueError("ADAPTER_EVIDENCE_OBSERVATION_UNAVAILABLE")
    normalized = []
    for field in fields:
        tag, input_type = field.get("tag"), field.get("input_type")
        sensitivity, ambiguous = field.get("sensitivity"), field.get("ambiguous")
        if (not isinstance(tag, str) or tag not in {"input", "select", "textarea"}
                or (input_type is not None and (not isinstance(input_type, str)
                                                 or not _TYPE_TOKEN.fullmatch(input_type)))
                or not isinstance(sensitivity, str)
                or sensitivity not in {"STANDARD", "SENSITIVE", "CREDENTIAL", "UNKNOWN"}
                or type(ambiguous) is not bool):
            raise ValueError("ADAPTER_EVIDENCE_OBSERVATION_UNAVAILABLE")
        # Required-ness is never inferred from the analysis (which has no such
        # flag): it must come from the field's exact validated DOM control binding.
        if (not isinstance(control_required, dict)
                or control_required.get(field["name"]) is not True):
            raise ValueError("ADAPTER_EVIDENCE_OBSERVATION_UNAVAILABLE")
        normalized.append({
            "field_key": field["name"],
            "tag": tag,
            "input_type": input_type,
            "required": True,
            "sensitivity": sensitivity,
            "ambiguous": ambiguous,
        })
    normalized.sort(key=lambda row: row["field_key"])
    return {"status": "PASS", "fields": normalized}


def _valid_normalized_observation(observation):
    if (not isinstance(observation, dict) or set(observation) != _OBSERVATION_KEYS
            or observation.get("status") != "PASS"):
        return False
    fields = observation.get("fields")
    if (not isinstance(fields, list) or len(fields) != len(_FIELD_KEYS)
            or any(not isinstance(field, dict) or set(field) != _NORMALIZED_FIELD_KEYS
                   for field in fields)):
        return False
    names = [field.get("field_key") for field in fields]
    return (
        set(names) == _FIELD_KEYS
        and names == sorted(names)
        and all(
            field.get("tag") in {"input", "select", "textarea"}
            and (field.get("input_type") is None
                 or (isinstance(field.get("input_type"), str)
                     and _TYPE_TOKEN.fullmatch(field["input_type"])))
            and field.get("sensitivity") in {"STANDARD", "SENSITIVE", "CREDENTIAL", "UNKNOWN"}
            and type(field.get("required")) is bool
            and type(field.get("ambiguous")) is bool
            for field in fields
        )
    )


def _digest(value):
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        allow_nan=False).encode("ascii")).hexdigest()


def _scope_snapshot(connection, store, application_id, attempt_id, request_id,
                    observed_at_utc):
    application = connection.execute(select(m.applications).where(
        m.applications.c.id == application_id).with_for_update()).mappings().one_or_none()
    if (application is None or application["target"] != "MOCK"
            or application["state"] not in {"FILLING", "READY_TO_SUBMIT"}):
        raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE")
    application = dict(application)
    route = connection.execute(select(m.routes).where(
        m.routes.c.id == application["route_id"],
        m.routes.c.job_id == application["job_id"],
    ).with_for_update()).mappings().one_or_none()
    if route is None or route.get("provider") != "mock-ats":
        raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE")
    route = dict(route)
    documents = [dict(row) for row in connection.execute(select(m.documents).where(
        m.documents.c.application_id == application_id,
        m.documents.c.version == application["document_version"],
        m.documents.c.profile_version == application["profile_version"],
    ).order_by(m.documents.c.kind, m.documents.c.id).with_for_update()).mappings()]
    if len(documents) != 2 or {row["kind"] for row in documents} != {"resume", "cover-letter"}:
        raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE")

    started_id = _event_id(STARTED, attempt_id)
    started = connection.execute(select(m.audit).where(
        m.audit.c.id == started_id,
        m.audit.c.entity_id == application_id,
        m.audit.c.action == STARTED,
    ).with_for_update()).mappings().one_or_none()
    attempt = connection.execute(select(m.attempts).where(
        m.attempts.c.id == attempt_id,
        m.attempts.c.application_id == application_id,
    ).with_for_update()).mappings().one_or_none()
    operation = connection.execute(select(m.operations).where(
        m.operations.c.id == request_id,
        m.operations.c.kind == "APPLY_MOCK",
        m.operations.c.entity_id == application_id,
    ).with_for_update()).mappings().one_or_none()
    if (started is None or attempt is None or attempt["state"] != "RUNNING"
            or operation is None or operation["state"] != "RUNNING"):
        raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")
    if (not _valid_utc_timestamp(started["timestamp"])
            or not _valid_utc_timestamp(attempt["started_at"])):
        raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")
    started_payload = started["payload"]
    snapshot = started_payload.get("snapshot") if isinstance(started_payload, dict) else None
    params = operation["params"]
    worker_claim = _current_worker_claim(
        connection, request_id, operation["attempt_count"])
    worker_attempt_count = operation["attempt_count"]
    if (not isinstance(started_payload, dict) or not isinstance(snapshot, dict)
            or started_payload.get("schema_version") != 1
            or started_payload.get("attempt_id") != attempt_id
            or started_payload.get("adapter") != "mock-ats"
            or attempt_id != attempt_id_for_request(application_id, request_id)
            or not isinstance(params, dict)
            or type(params.get("run_contract_version")) is not int
            or params.get("run_contract_version") != 1
            or type(params.get("submit")) is not bool
            or params.get("input_snapshot") != snapshot
            or params.get("input_fingerprint") != started_payload.get("input_fingerprint")
            or input_fingerprint(snapshot) != started_payload.get("input_fingerprint")
            or snapshot.get("mode") != ("MOCK_SUBMISSION" if params.get("submit")
                                          else "DRY_RUN")
            or snapshot.get("profile_id") != application["profile_id"]
            or snapshot.get("profile_version") != application["profile_version"]
            or snapshot.get("document_version") != application["document_version"]
            or snapshot.get("route_id") != route["id"]
            or snapshot.get("route_url_sha256") != _digest_url(route.get("url"))):
        raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")
    if (started["timestamp"] != attempt["started_at"]
            or not _utc_ordered(worker_claim["timestamp"], started["timestamp"],
                                observed_at_utc)):
        raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")
    if operation["cancel_requested"] is True:
        raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")

    preflight_rows = list(connection.execute(select(m.audit).where(
        m.audit.c.entity_id == application_id,
        m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).mappings())
    if not preflight_rows or not isinstance(preflight_rows[0]["payload"], dict):
        raise ValueError("ADAPTER_EVIDENCE_PREFLIGHT_UNAVAILABLE")
    preflight = preflight_rows[0]
    preflight_payload = preflight["payload"]
    if (preflight_payload.get("result") != "PASS"
            or preflight_payload.get("profile_version") != application["profile_version"]
            or preflight_payload.get("document_version") != application["document_version"]
            or preflight_payload.get("route_id") != application["route_id"]
            or not isinstance(preflight_payload.get("metadata_fingerprint"), str)
            or not _HEX_256.fullmatch(preflight_payload["metadata_fingerprint"])):
        raise ValueError("ADAPTER_EVIDENCE_PREFLIGHT_UNAVAILABLE")
    observed_at = observed_at_utc
    scope = {
        "application_id": application_id,
        "job_id": application["job_id"],
        "route_id": route["id"],
        "route_sha256": _digest(route),
        "profile_id": application["profile_id"],
        "profile_version": application["profile_version"],
        "document_version": application["document_version"],
        "documents": [{"id": row["id"], "kind": row["kind"],
                        "profile_version": row["profile_version"],
                        "version": row["version"], "sha256": row["sha256"]}
                       for row in documents],
        "attempt_id": attempt_id,
        "request_id": request_id,
        "started_event_id": started_id,
        "started_at_utc": started["timestamp"],
        "attempt_started_at_utc": attempt["started_at"],
        "worker_claim_event_id": worker_claim["id"],
        "worker_attempt_count": worker_attempt_count,
        "worker_started_at_utc": worker_claim["timestamp"],
        "input_fingerprint": started_payload["input_fingerprint"],
        "operation_params_sha256": _digest(params),
        "preflight_event_id": preflight["id"],
        "preflight_fingerprint": preflight_payload["metadata_fingerprint"],
        "observed_at_utc": observed_at,
        "profile_sha256": _digest(store.profile(
            application["profile_id"], application["profile_version"], connection=connection)),
    }
    return application, route, preflight_payload, scope


def _digest_url(value):
    if not isinstance(value, str):
        raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _owned_fixture_origin(route):
    if not isinstance(route, dict) or not isinstance(route.get("url"), str):
        raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE")
    try:
        parts = urlsplit(route["url"])
        port = parts.port
        address = ipaddress.ip_address(parts.hostname or "")
    except ValueError:
        raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE") from None
    if (parts.scheme != "http" or parts.username is not None or parts.password is not None
            or parts.hostname != "127.0.0.1" or not address.is_loopback
            or port is None or not 1 <= port <= 65535 or parts.query or parts.fragment):
        raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE")
    return f"http://127.0.0.1:{port}"


def observation_time_utc():
    """Capture a fixed UTC timestamp immediately after the native observation."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _valid_utc_timestamp(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == UTC.utcoffset(parsed)


def _utc_ordered(*values):
    """Require bounded persisted timestamps to be valid and chronologically ordered."""
    if not all(_valid_utc_timestamp(value) for value in values):
        return False
    try:
        parsed = [datetime.fromisoformat(value) for value in values]
    except (TypeError, ValueError):
        return False
    return all(left <= right for left, right in zip(parsed, parsed[1:]))


def _current_worker_claim(connection, request_id, attempt_count):
    """Resolve one immutable worker start marker for the operation's current attempt."""
    if type(attempt_count) is not int or attempt_count < 1:
        raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")
    rows = list(connection.execute(select(m.audit).where(
        m.audit.c.entity_id == request_id,
        m.audit.c.action == "OPERATION_ATTEMPT_STARTED",
    ).limit(101)).mappings())
    if not rows or len(rows) > 100:
        raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")
    seen_counts = set()
    matches = []
    for row in rows:
        payload = row["payload"]
        count = payload.get("attempt_count") if isinstance(payload, dict) else None
        if (row["entity_id"] != request_id
                or row["action"] != "OPERATION_ATTEMPT_STARTED"
                or not isinstance(row["id"], str) or not row["id"]
                or not isinstance(payload, dict) or set(payload) != {"attempt_count"}
                or type(count) is not int or count < 1
                or count in seen_counts
                or not _valid_utc_timestamp(row["timestamp"])):
            raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")
        seen_counts.add(count)
        if count == attempt_count:
            matches.append(row)
    if len(matches) != 1:
        raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")
    return dict(matches[0])


def record_adapter_evidence(store, *, application, route, profile, documents,
                            adapter, native, questionnaire, observed, template, analysis,
                            implementation_revision_before, implementation_revision_after,
                            observed_at_utc, attempt_id, request_id, control_required=None,
                            selection_decisions=None):
    """Append one separately versioned receipt for the already observed form."""
    if (not isinstance(attempt_id, str) or not attempt_id
            or not isinstance(request_id, str) or not request_id
            or not isinstance(application, dict) or not isinstance(route, dict)
            or not isinstance(profile, dict) or not isinstance(documents, list)
            or not isinstance(native, dict) or not _valid_utc_timestamp(observed_at_utc)):
        raise ValueError("ADAPTER_EVIDENCE_INPUT_INVALID")
    provider = native.get("provider")
    from services.applications.owned_ats_execution import native_route
    if native_route(route, _owned_fixture_origin(route)) != native:
        raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE")
    if (not isinstance(template, str) or not isinstance(observed, dict)
            or observed.get("provider") != provider
            or not _HEX_256.fullmatch(str(observed.get("template_sha256", "")))
            or hashlib.sha256(template.encode("utf-8")).hexdigest()
            != observed.get("template_sha256")
            or observed.get("analysis_sha256") != _digest(analysis)):
        raise ValueError("ADAPTER_EVIDENCE_OBSERVATION_UNAVAILABLE")
    normalized = _normalized_observation(provider, analysis, control_required)
    implementation_revision = require_coherent_implementation_revision(
        implementation_revision_before, implementation_revision_after)
    current_implementation_revision = _implementation_revision(provider, adapter)
    require_coherent_implementation_revision(
        implementation_revision, current_implementation_revision)
    config, adapter_revision = _adapter_revision(
        provider, adapter, route, questionnaire, implementation_revision)
    with store.engine.begin() as connection:
        lock_operation_category(connection, "application_automation")
        current, current_route, preflight, scope = _scope_snapshot(
            connection, store, application["id"], attempt_id, request_id,
            observed_at_utc)
        expected_documents = [{key: row.get(key) for key in (
            "id", "kind", "profile_version", "version", "sha256")}
            for row in documents]
        expected_documents.sort(key=lambda row: (row["kind"], row["id"]))
        if (any(current[key] != application[key] for key in (
                    "job_id", "route_id", "profile_id", "profile_version", "document_version", "target"))
                or _digest(current_route) != _digest(route)
                or current["profile_version"] != profile.get("version")
                or expected_documents != scope["documents"]):
            raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE")
        if preflight.get("metadata_fingerprint") != _questionnaire_fingerprint(
                questionnaire, observed):
            raise ValueError("ADAPTER_EVIDENCE_PREFLIGHT_STALE")
        existing = list(connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application["id"],
            m.audit.c.action == ACTION,
        ).limit(101)).scalars())
        if (len(existing) > 100
                or any(not isinstance(item, dict)
                       or not isinstance(item.get("attempt_id"), str)
                       or not item["attempt_id"] for item in existing)):
            raise ValueError("ADAPTER_EVIDENCE_AMBIGUOUS")
        if any(item["attempt_id"] == attempt_id for item in existing):
            raise ValueError("ADAPTER_EVIDENCE_DUPLICATE")
        if scope["profile_sha256"] != _digest(profile):
            raise ValueError("ADAPTER_EVIDENCE_SCOPE_STALE")
        payload = {
            "schema_version": SCHEMA_VERSION,
            "semantic_revision": SEMANTIC_REVISION,
            "provider": provider,
            "config": config,
            "config_sha256": _digest(config),
            "implementation_revision_sha256": implementation_revision,
            "adapter_revision_sha256": adapter_revision,
            "template_sha256": observed["template_sha256"],
            "analysis_sha256": observed["analysis_sha256"],
            "observation": normalized,
            "observation_sha256": _digest(normalized),
            **scope,
        }
        payload["receipt_sha256"] = _digest(payload)
        write_revision = _implementation_revision(provider, adapter)
        require_coherent_implementation_revision(implementation_revision, write_revision)
        store._audit(connection, application["id"], ACTION, payload)
        appended = list(connection.execute(select(m.audit).where(
            m.audit.c.entity_id == application["id"],
            m.audit.c.action == ACTION,
        ).limit(101)).mappings())
        appended_for_attempt = [row for row in appended
                                if isinstance(row["payload"], dict)
                                and row["payload"].get("attempt_id") == attempt_id]
        if (len(appended) > 100 or len(appended_for_attempt) != 1
                or not _utc_ordered(
                    scope["worker_started_at_utc"], scope["started_at_utc"],
                    observed_at_utc, appended_for_attempt[0]["timestamp"])):
            raise ValueError("ADAPTER_EVIDENCE_ATTEMPT_UNAVAILABLE")
        from services.applications.form_match_provenance_receipt import (
            record_selection_provenance,
        )
        selection_provenance = record_selection_provenance(
            store, connection,
            application_id=application["id"], attempt_id=attempt_id,
            provider=provider, analysis=analysis,
            control_required=control_required,
            observation_sha256=payload["observation_sha256"],
            analysis_sha256=payload["analysis_sha256"],
            template_sha256=payload["template_sha256"],
            decisions=selection_decisions,
        )
        if selection_decisions is not None and selection_provenance is None:
            raise ValueError("ADAPTER_EVIDENCE_SELECTION_UNAVAILABLE")
    return payload


def _questionnaire_fingerprint(questionnaire, observed):
    """Reproduce the exact current preflight fingerprint input."""
    from services.applications.preflight import questionnaire_fingerprint

    if not isinstance(observed, dict):
        raise ValueError("ADAPTER_EVIDENCE_PREFLIGHT_UNAVAILABLE")
    return questionnaire_fingerprint({**questionnaire, "owned_native": observed})


def read_current_adapter_evidence(store, application_id, attempt_id):
    """Return exactly one current receipt, or ``None`` for all ambiguity/staleness."""
    try:
        return _read_current_adapter_evidence(store, application_id, attempt_id)
    except Exception:
        return None


def _read_current_adapter_evidence(store, application_id, attempt_id):
    if (not isinstance(application_id, str) or not application_id
            or not isinstance(attempt_id, str) or not attempt_id):
        return None
    with store.engine.connect() as connection:
        rows = list(connection.execute(select(m.audit).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == ACTION,
        ).limit(101)).mappings())
        if len(rows) > 100:
            return None
        if any(not isinstance(row["payload"], dict)
               or not isinstance(row["payload"].get("attempt_id"), str)
               or not row["payload"]["attempt_id"] for row in rows):
            return None
        matching = [dict(row) for row in rows
                    if row["payload"].get("attempt_id") == attempt_id]
        if len(matching) != 1:
            return None
        payload = matching[0]["payload"]
        if (set(payload) != _RECEIPT_KEYS
                or payload.get("schema_version") != SCHEMA_VERSION
                or payload.get("semantic_revision") != SEMANTIC_REVISION
                or payload.get("application_id") != application_id
                or payload.get("attempt_id") != attempt_id
                or payload.get("receipt_sha256") != _digest({
                    key: value for key, value in payload.items() if key != "receipt_sha256"})
                or payload.get("config_sha256") != _digest(payload.get("config"))
                or payload.get("observation_sha256") != _digest(payload.get("observation"))
                or not _HEX_256.fullmatch(str(payload.get("implementation_revision_sha256", "")))
                or not _HEX_256.fullmatch(str(payload.get("adapter_revision_sha256", "")))):
            return None
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id)).mappings().one_or_none()
        if application is None:
            return None
        route = connection.execute(select(m.routes).where(
            m.routes.c.id == application["route_id"],
            m.routes.c.job_id == application["job_id"],
        )).mappings().one_or_none()
        documents = [dict(row) for row in connection.execute(select(m.documents).where(
            m.documents.c.application_id == application_id,
            m.documents.c.version == application["document_version"],
            m.documents.c.profile_version == application["profile_version"],
        ).order_by(m.documents.c.kind, m.documents.c.id)).mappings()]
        started = connection.execute(select(m.audit).where(
            m.audit.c.id == payload.get("started_event_id"),
            m.audit.c.entity_id == application_id,
            m.audit.c.action == STARTED,
        )).mappings().one_or_none()
        attempt = connection.execute(select(m.attempts).where(
            m.attempts.c.id == attempt_id,
            m.attempts.c.application_id == application_id,
        )).mappings().one_or_none()
        operation = connection.execute(select(m.operations).where(
            m.operations.c.id == payload.get("request_id"),
            m.operations.c.kind == "APPLY_MOCK",
            m.operations.c.entity_id == application_id,
        )).mappings().one_or_none()
        preflight = connection.execute(select(m.audit).where(
            m.audit.c.id == payload.get("preflight_event_id"),
            m.audit.c.entity_id == application_id,
            m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
        )).mappings().one_or_none()
        profile_version = connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == application["profile_id"])).scalar_one_or_none()
        latest_preflight_id = connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
        if operation is None:
            return None
        try:
            worker_claim = _current_worker_claim(
                connection, payload.get("request_id"), operation["attempt_count"])
        except (TypeError, ValueError, KeyError):
            return None
        if (route is None or started is None or attempt is None or operation is None
                or preflight is None or profile_version != application["profile_version"]
                or len(documents) != 2 or operation["state"] != "COMPLETED"):
            return None
        started_payload = started["payload"]
        snapshot = started_payload.get("snapshot") if isinstance(started_payload, dict) else None
        params = operation["params"]
        preflight_payload = preflight["payload"]
        if (not isinstance(started_payload, dict) or not isinstance(snapshot, dict)
                or not isinstance(params, dict) or not isinstance(preflight_payload, dict)
                or attempt["state"] not in {"RUNNING", "DRY_RUN_COMPLETE", "CONFIRMED",
                                            "REVIEW_REQUIRED", "FAILED", "AUTH_REQUIRED",
                                            "USER_INTERVENTION_REQUIRED"}
                or attempt_id != attempt_id_for_request(application_id, payload["request_id"])
                or started["id"] != _event_id(STARTED, attempt_id)
                or started["timestamp"] != payload.get("started_at_utc")
                or attempt["started_at"] != payload.get("attempt_started_at_utc")
                or worker_claim["id"] != payload.get("worker_claim_event_id")
                or worker_claim["payload"].get("attempt_count") != payload.get("worker_attempt_count")
                or payload.get("worker_attempt_count") != operation["attempt_count"]
                or worker_claim["timestamp"] != payload.get("worker_started_at_utc")
                or started["timestamp"] != attempt["started_at"]
                or not _valid_utc_timestamp(payload.get("started_at_utc"))
                or not _valid_utc_timestamp(payload.get("attempt_started_at_utc"))
                or not _valid_utc_timestamp(payload.get("worker_started_at_utc"))
                or not _valid_utc_timestamp(payload.get("observed_at_utc"))
                or not _utc_ordered(
                    payload.get("worker_started_at_utc"), payload.get("started_at_utc"),
                    payload.get("observed_at_utc"), matching[0]["timestamp"])
                or type(params.get("run_contract_version")) is not int
                or params.get("run_contract_version") != 1
                or type(params.get("submit")) is not bool
                or started_payload.get("input_fingerprint") != payload.get("input_fingerprint")
                or started_payload.get("attempt_id") != attempt_id
                or started_payload.get("schema_version") != 1
                or started_payload.get("adapter") != "mock-ats"
                or input_fingerprint(snapshot) != payload.get("input_fingerprint")
                or params.get("input_fingerprint") != payload.get("input_fingerprint")
                or params.get("input_snapshot") != snapshot
                or snapshot.get("profile_id") != application["profile_id"]
                or snapshot.get("profile_version") != application["profile_version"]
                or snapshot.get("document_version") != application["document_version"]
                or snapshot.get("route_id") != application["route_id"]
                or snapshot.get("documents") != [{
                    "id": row["id"], "kind": row["kind"], "sha256": row["sha256"],
                } for row in payload.get("documents", [])]
                or snapshot.get("mode") != ("MOCK_SUBMISSION" if params["submit"] else "DRY_RUN")
                or payload.get("job_id") != application["job_id"]
                or payload.get("route_id") != route["id"]
                or payload.get("route_sha256") != _digest(dict(route))
                or payload.get("profile_id") != application["profile_id"]
                or payload.get("profile_version") != application["profile_version"]
                or payload.get("profile_sha256") != _digest(store.profile(
                    application["profile_id"], application["profile_version"], connection=connection))
                or payload.get("document_version") != application["document_version"]
                or payload.get("documents") != [{
                    "id": row["id"], "kind": row["kind"],
                    "profile_version": row["profile_version"], "version": row["version"],
                    "sha256": row["sha256"],
                } for row in documents]
                or payload.get("preflight_fingerprint") != preflight_payload.get("metadata_fingerprint")
                or payload.get("preflight_event_id") != latest_preflight_id
                or preflight_payload.get("result") != "PASS"
                or preflight_payload.get("profile_version") != application["profile_version"]
                or preflight_payload.get("document_version") != application["document_version"]
                or preflight_payload.get("route_id") != application["route_id"]
                or payload.get("operation_params_sha256") != _digest(params)
                or not _HEX_256.fullmatch(str(payload.get("input_fingerprint", "")))):
            return None
        provider = payload.get("provider")
        config = payload.get("config")
        observation = payload.get("observation")
        if (provider not in _PROVIDERS or not isinstance(config, dict)
                or set(config) != {
                    "adapter_provider", "route_provider", "tenant", "requisition",
                    "questionnaire_revision", "template_version", "server_contract_sha256",
                    "semantic_contract_version",
                }
                or not isinstance(observation, dict)
                or observation.get("status") != "PASS"
                or not _HEX_256.fullmatch(str(payload.get("template_sha256", "")))
                or not _HEX_256.fullmatch(str(payload.get("analysis_sha256", "")))):
            return None
        if not _valid_normalized_observation(observation):
            return None
        from services.applications.owned_ats_execution import _adapter, native_route
        try:
            origin = _owned_fixture_origin(dict(route))
            native = native_route(dict(route), origin)
            if native is None or native.get("provider") != provider:
                return None
            adapter = _adapter(native)
            implementation_revision = _readback_implementation_revision(provider, adapter)
            current_config, current_revision = _adapter_revision(
                provider, adapter, dict(route), {
                    "provider": route.get("provider"), "tenant": route.get("tenant"),
                    "requisition": route.get("requisition"),
                    "revision": config.get("questionnaire_revision"),
                    "template_version": config.get("template_version"),
                    "contract_sha256": config.get("server_contract_sha256"),
                }, implementation_revision)
        except (TypeError, ValueError, KeyError, AttributeError):
            return None
        try:
            observed_at = datetime.fromisoformat(payload.get("observed_at_utc", ""))
            event_at = datetime.fromisoformat(matching[0]["timestamp"])
            if (observed_at.tzinfo is None or observed_at.utcoffset() != UTC.utcoffset(observed_at)
                    or event_at.tzinfo is None or event_at.utcoffset() != UTC.utcoffset(event_at)
                    or event_at < observed_at):
                return None
        except (TypeError, ValueError):
            return None
        if (current_config != config
                or implementation_revision != payload.get("implementation_revision_sha256")
                or current_revision != payload.get("adapter_revision_sha256")):
            return None
        return dict(payload)
