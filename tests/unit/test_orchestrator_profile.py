import json
import sqlite3

import httpx

from tools.agent_dashboard.orchestrator_profile import read_orchestrator_profile


def make_profile(tmp_path):
    root = tmp_path.resolve()
    data = root / "profile" / "data"
    data.mkdir(parents=True)
    config = root / "observer.json"
    config.write_text(json.dumps({"schema_version": 1, "root": str(root), "port": 43864,
                                  "version": "0.15.10-nightly.202612042132"}), encoding="utf-8")
    runfile = root / "profile" / "running.json"
    runfile.write_text(json.dumps({"pid": 831, "port": 43864, "owner": "app"}), encoding="utf-8")
    with sqlite3.connect(data / "ao.db") as db:
        db.execute("CREATE TABLE projects (id, repo_origin_url, archived_at)")
    identity = {"service": "agent-orchestrator-daemon", "status": "ok", "pid": 831, "workingDirectory": str(data),
                "executablePath": str(root / "app" / "resources" / "daemon" / "ao.exe")}
    return config, data, identity


def test_clean_and_foreign_profiles_do_not_synthesize_activity(tmp_path):
    config, _, identity = make_profile(tmp_path)

    def health_only(request):
        assert request.method == "GET"
        assert request.url.host == "127.0.0.1" and request.url.port == 43864
        assert request.url.path == "/healthz"
        return httpx.Response(200, json=identity)

    transport = httpx.MockTransport(health_only)
    result = read_orchestrator_profile(config, transport=transport)
    assert result["state"] == "unconfigured"
    assert result["session_count"] == 0
    identity["pid"] = 832
    foreign = read_orchestrator_profile(config, transport=transport)
    assert foreign["state"] == "unavailable"
    assert "session_count" not in foreign


def test_native_pages_are_filtered_to_mjobs_and_counted_once(tmp_path):
    config, data, identity = make_profile(tmp_path)
    with sqlite3.connect(data / "ao.db") as db:
        db.executemany("INSERT INTO projects VALUES (?,?,?)", [
            ("mjobs", "git@github.com:M-TechLabs/MJobs.git", None),
            ("another", "https://github.com/other/MJobs.git", None),
            ("archived", "https://github.com/M-TechLabs/MJobs.git", "2026-12-01"),
            ("former", "https://github.com/MulattoTech/MJobs.git", None),
        ])

    def session(sid, display_status, readiness="ready"):
        return {"id": sid, "projectId": "mjobs", "statusReadiness": readiness, "displayStatus": display_status}

    def native(request):
        assert request.method == "GET"
        if request.url.path == "/healthz":
            return httpx.Response(200, json=identity)
        assert request.url.path == "/api/v1/sessions"
        assert request.url.params["project"] == "mjobs"
        if not request.url.params["cursor"]:
            return httpx.Response(200, json={"sessions": [session("one", "Working"), session("two", "Reviewing")],
                                            "nextCursor": "example-next-page"})
        assert request.url.params["cursor"] == "example-next-page"
        return httpx.Response(200, json={"sessions": [session("three", "Awaiting review"),
                                                        session("four", "Working", "checking")]})

    result = read_orchestrator_profile(config, transport=httpx.MockTransport(native))
    assert result["state"] == "observing" and result["project_count"] == 1 and result["complete"]
    assert result["session_count"] == 4
    assert result["counts"]["working"] == result["counts"]["reviewing"] == result["counts"]["awaiting_review"] == 1
    assert result["counts"]["other"] == 1


def test_duplicate_pages_are_partial_and_foreign_session_identity_is_rejected(tmp_path):
    config, data, identity = make_profile(tmp_path)
    with sqlite3.connect(data / "ao.db") as db:
        db.execute("INSERT INTO projects VALUES (?,?,?)", ("mjobs", "https://github.com/M-TechLabs/MJobs", None))
    original = (data / "ao.db").read_bytes()
    foreign = False

    def native(request):
        assert request.method == "GET" and request.url.host == "127.0.0.1"
        if request.url.path == "/healthz":
            return httpx.Response(200, json=identity)
        item = {"id": "one", "projectId": "foreign" if foreign else "mjobs",
                "statusReadiness": "ready", "displayStatus": "Working"}
        return httpx.Response(200, json={"sessions": [item, item]})

    result = read_orchestrator_profile(config, transport=httpx.MockTransport(native))
    assert result["session_count"] == 1 and result["complete"] is False
    foreign = True
    rejected = read_orchestrator_profile(config, transport=httpx.MockTransport(native))
    assert rejected["state"] == "unavailable" and "session_count" not in rejected
    assert (data / "ao.db").read_bytes() == original


def test_missing_and_closed_profiles_do_not_contact_daemon(tmp_path):
    def unexpected(_request):
        raise AssertionError("No daemon request is allowed without a linked, running profile")

    transport = httpx.MockTransport(unexpected)
    assert read_orchestrator_profile(tmp_path / "missing.json", transport=transport) == {"state": "not_linked"}
    config, data, _identity = make_profile(tmp_path)
    (data.parent / "running.json").rename(data.parent / "closed-running.json")
    assert read_orchestrator_profile(config, transport=transport)["state"] == "closed"
