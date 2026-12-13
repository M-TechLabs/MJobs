from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import sqlite3
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .supervisor import AgentSupervisor, LANES
from .external_sprints import current_activity, current_round3
from .observability import windows_process_snapshot, read_codex_rate_limits
from .mission_control import MissionControl, LaunchRequest
from .work_history import WorkHistory
from .progress_history import ProgressHistory
from .acceptance_history import AcceptanceHistory
from .acceptance_timeline import AcceptanceTimeline
from .campaign_progress import campaign_progress
from .delivery_ledger import DeliveryLedger
from .development_activity import read_development_activity
from .orchestrator_profile import read_orchestrator_profile
from .published_acceptance import PublishedAcceptance, REFRESH_SECONDS, published_origin
from tools.feature_studio.control import StudioStore, inventory as studio_inventory, probe as studio_probe, probe_remote as studio_probe_remote, plan as studio_plan
from tools.feature_studio.validate import MAX_SPEC_BYTES, validate_spec



class LanePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str | None = None
    reasoning: str | None = None
    auto_continue: bool | None = None
    prompt_file: str | None = None
    prompt_override: str | None = None
    gpu_offload_percent: int | None = Field(default=None, ge=0, le=100)


class StudioDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: dict[str, Any]
    expected_revision: int | None = None
    idempotency_key: str = Field(min_length=8, max_length=128)


class FeatureStudioBodyLimit:
    """Reject oversized draft requests while receiving, before JSON buffering."""

    def __init__(self, app, limit: int = MAX_SPEC_BYTES):
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") != "/api/feature-studio/specs":
            await self.app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        length = headers.get(b"content-length")
        if length:
            try:
                if int(length) > self.limit:
                    await self._too_large(scope, send)
                    return
            except ValueError:
                await self._too_large(scope, send)
                return
        body = bytearray()
        # Drain only through the first over-limit chunk, then reject without
        # retaining any more request bytes.
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                # The body is incomplete; do not invoke FastAPI or persist a
                # partially received draft after the client has gone away.
                return
            if message["type"] == "http.request":
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > self.limit:
                    await self._too_large(scope, send)
                    return
                body.extend(chunk)
                if not message.get("more_body", False):
                    break
        sent = False
        async def replay():
            nonlocal sent
            if sent:
                return {"type": "http.request", "body": b"", "more_body": False}
            sent = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}
        await self.app(scope, replay, send)

    async def _too_large(self, scope, send):
        response = JSONResponse({"detail": "Feature Studio specification exceeds the request size limit."}, status_code=413)
        async def no_receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        await response(scope, no_receive, send)


def create_app(root: Path | None = None, *, mission_instance: bool = False,
               progress_history_db: Path | None = None,
               acceptance_history_db: Path | None = None,
               monitor_only: bool = False,
               monitor_session_root: Path | None = None) -> FastAPI:
    repo = (root or Path.cwd()).resolve()
    if monitor_only:
        from .monitor_server import create_monitor_app
        return create_monitor_app(repo, session_root=monitor_session_root)
    supervisor = AgentSupervisor(repo, mission_instance=mission_instance)
    static_dir = Path(__file__).parent / "static"
    mission = MissionControl(supervisor)
    progress_history = ProgressHistory(repo, db_path=progress_history_db)
    origin = published_origin(repo) if mission_instance else None
    published = PublishedAcceptance(mission, progress_history, origin) if origin else None

    async def refresh_published(tracker: PublishedAcceptance):
        while True:
            await asyncio.to_thread(tracker.refresh)
            await asyncio.sleep(REFRESH_SECONDS)

    @asynccontextmanager
    async def lifespan(_app):
        if published is None:
            yield
            return
        task = asyncio.create_task(refresh_published(published))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(
        title="MJobs Agent Control",
        description="Loopback-only supervisor for MJobs parallel implementation lanes.",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
    )
    app.add_middleware(FeatureStudioBodyLimit)
    @app.middleware("http")
    async def fresh_observations(request: Request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith(("/api/", "/static/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    app.state.supervisor = supervisor
    app.state.mission_control = mission
    history = WorkHistory(repo)
    app.state.work_history = history
    app.state.progress_history = progress_history
    acceptance_timeline = AcceptanceTimeline(progress_history, AcceptanceHistory(repo, acceptance_history_db))
    app.state.acceptance_timeline = acceptance_timeline
    delivery_ledger = DeliveryLedger(repo, progress_history)
    app.state.delivery_ledger = delivery_ledger

    studio = StudioStore()
    app.state.feature_studio = studio

    @app.get("/api/feature-studio/health")
    def feature_studio_health():
        return {"status": "ready", "storage": "local-sqlite",
                "remote_git_writes": False, "agent_execution": False}

    @app.get("/api/feature-studio/specs")
    def feature_studio_specs(repo: str | None = None):
        return {"specs": studio.list(repo)}

    @app.get("/api/feature-studio/spec/{owner}/{repo}/{spec_id}")
    def feature_studio_spec(owner: str, repo: str, spec_id: str):
        value = studio.get(f"{owner}/{repo}", spec_id)
        if value is None:
            raise HTTPException(404, "Specification not found")
        return value

    @app.post("/api/feature-studio/specs")
    def feature_studio_save(body: StudioDraftRequest, request: Request):
        mission.require_token(request, mission.token)
        try:
            return studio.save(body.spec, expected_revision=body.expected_revision,
                               key=body.idempotency_key)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get("/api/feature-studio/events")
    def feature_studio_events():
        return {"events": studio.events()}

    @app.get("/api/feature-studio/repos")
    def feature_studio_repos():
        try:
            return {"repositories": studio_inventory(), "scope": "read-only",
                    "all_repo_rollout_active": False}
        except (RuntimeError, OSError, ValueError) as exc:
            raise HTTPException(503, f"Repository inventory unavailable: {str(exc)[:150]}") from None

    @app.get("/api/feature-studio/probe/{owner}/{repo}/{spec_id}")
    def feature_studio_probe(owner: str, repo: str, spec_id: str):
        # Remote repositories are inspected via isolated read-only shallow clones.
        value = studio.get(f"{owner}/{repo}", spec_id)
        if not value:
            raise HTTPException(404, "Specification not found")
        try:
            findings = (studio_probe(supervisor.root, value["spec"]) if f"{owner}/{repo}" == "MulattoTech/MJobs" else studio_probe_remote(f"{owner}/{repo}", value["spec"]))
        except (RuntimeError, OSError, ValueError) as exc:
            raise HTTPException(503, f"Repository discovery unavailable: {str(exc)[:150]}") from None
        return {"discovery": findings, "plan": studio_plan(value["spec"], findings)}

    @app.get("/api/launcher/health")
    def launcher_health():
        return {
            "service": "mjobs-mission-control", "version": 8, "status": "ready",
            "root": str(repo), "prompt_preview": True, "approval_required": True,
            "history_available": True, "history_refresh_seconds": 5,
            "visible_terminal": True, "subagent_controls": True,
            "prompt_via_stdin": True, "console_output_binding": "CONOUT$",
            "python_environment_preflight": True,
            "accurate_partial_state": True,
            "readable_console_summary": True, "crlf_summary_fix": True,
            "fleet_control_path": "/fleet/", "shared_quota_feed": True,
        }

    def deny_legacy_process_controls():
        if mission_instance:
            raise HTTPException(
                403, "Legacy controls are disabled in Mission Control. "
                     "Use Read prompt, approve the effective prompt, then Launch CLI."
            )

    @app.get("/api/launcher/options")
    def launcher_options():
        return mission.options()

    @app.post("/api/launcher/models/refresh")
    def refresh_models(request: Request):
        mission.require_token(request, mission.token)
        return mission.refresh_models()

    @app.get("/api/development-activity")
    def development_activity():
        """Show GitHub delivery without changing canonical acceptance or local sessions."""
        return read_development_activity()

    @app.get("/api/orchestrator-profile")
    def orchestrator_profile_status():
        if not mission_instance:
            return {"state": "not_linked"}
        return supervisor._cached_telemetry("orchestrator_profile", 8.0, read_orchestrator_profile)

    def with_comparison_identity(response):
        receipt = response.get("history_capture") or {}
        snapshot_id = receipt.get("snapshot_id")
        if response.get("available") and snapshot_id:
            try:
                point = acceptance_timeline.canonical(snapshot_id)
                if all(response[kind][key] == point[kind][key]
                       for kind in ("original", "reference") for key in ("pass", "partial", "not_run", "total")):
                    return {**response, "acceptance_capture_id": point["id"],
                            "reference_statuses": point["reference_statuses"],
                            "reference_titles": point["reference_titles"]}
            except (KeyError, ValueError, TypeError, OSError, sqlite3.Error):
                pass
        return response

    @app.get("/api/progress")
    def release_progress():
        if published:
            view = published.view
            message = ("Waiting for validated published acceptance evidence." if view.status == "checking"
                       else "Published acceptance evidence could not be validated. The service will retry.")
            progress = view.evidence.progress if view.evidence else {
                "available": False, "error": message,
            }
            return with_comparison_identity({**progress, "publication": view.payload(), "history_capture": view.history_capture})
        response = mission.progress()
        if response.get("available"):
            try:
                response["history_capture"] = progress_history.observe()
            except (ValueError, OSError, KeyError):
                response["history_capture"] = {"created": False, "error": "history capture unavailable"}
        return with_comparison_identity(response)

    @app.get("/api/progress/campaigns")
    def campaign_progress_endpoint():
        """Read recorded campaign evidence without changing acceptance."""
        if published:
            view = published.view
            campaign = view.evidence.campaigns if view.evidence else {
                "schema_version": 1, "available": False, "campaigns": [],
                "error": "Waiting for validated published campaign evidence.",
            }
            return {**campaign, "publication": view.payload()}
        return campaign_progress(repo)

    @app.get("/api/progress/history")
    def progress_timeline(limit: int = Query(default=120, ge=1, le=500)):
        return progress_history.timeline(limit=limit)

    @app.get("/api/progress/history/{snapshot_id}")
    def progress_detail(snapshot_id: int):
        try:
            return progress_history.detail(snapshot_id)
        except KeyError:
            raise HTTPException(404, "Progress capture not found") from None

    @app.get("/api/progress/history/diff/{before_id}/{after_id}")
    def progress_diff(before_id: int, after_id: int):
        try:
            return progress_history.difference(before_id, after_id)
        except KeyError:
            raise HTTPException(404, "Progress capture not found") from None

    @app.post("/api/progress/history/capture")
    def progress_capture(request: Request):
        mission.require_token(request, mission.token)
        view = published.view if published else None
        if view and (view.status != "current" or view.evidence is None):
            raise HTTPException(503, "No current published acceptance evidence to capture")
        try:
            return published.capture(force=True) if published else progress_history.observe(force=True, reason="manual")
        except (ValueError, OSError, KeyError):
            raise HTTPException(503, "Progress capture unavailable; acceptance evidence was not changed") from None

    @app.get("/api/progress/timeline")
    def acceptance_history_timeline(limit: int = Query(default=200, ge=1, le=500)):
        try:
            return acceptance_timeline.list(limit)
        except (OSError, ValueError, KeyError, sqlite3.Error):
            raise HTTPException(503, "Historical baseline archive unavailable; current acceptance is unchanged") from None

    @app.get("/api/progress/timeline/{capture_id}")
    def acceptance_history_point(capture_id: int):
        try:
            value = acceptance_timeline.get(capture_id)
        except ValueError:
            raise HTTPException(422, "Invalid capture ID") from None
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "Historical baseline archive unavailable") from None
        if value is None:
            raise HTTPException(404, "Historical checkpoint not found")
        return value

    @app.get("/api/progress/compare")
    def acceptance_history_comparison(baseline_id: int = Query(ge=1), current_id: int | None = Query(default=None, ge=1)):
        if current_id is None:
            current_id = release_progress().get("acceptance_capture_id")
            if current_id is None:
                raise HTTPException(503, "Current canonical capture unavailable")
        try:
            return acceptance_timeline.compare(baseline_id, current_id)
        except ValueError:
            raise HTTPException(422, "Current comparison requires a canonical capture") from None
        except KeyError:
            raise HTTPException(404, "Historical checkpoint not found") from None
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "Historical comparison unavailable") from None

    @app.post("/api/progress/checkpoint")
    def acceptance_history_checkpoint(request: Request):
        # Reuse the current token, origin, source validation and publication gates.
        receipt = progress_capture(request)
        point = acceptance_timeline.canonical(receipt["snapshot_id"])
        return {"id": point["id"], "observed_at": point["observed_at"],
                "capture_kind": "manual", "provenance": point["provenance"], "recorded": True}

    @app.get("/api/delivery-ledger")
    def delivery_activity(
        offset: int = Query(default=0, ge=0, le=100000),
        limit: int = Query(default=60, ge=1, le=150),
        kind: Literal["all", "commit", "branch", "pr", "issue", "acceptance", "capture", "workspace", "pass"] = "all",
        search: str = Query(default="", max_length=120),
        refresh: bool = False,
    ):
        """Unified read-only timeline with actual coverage and provenance labels."""
        try:
            return delivery_ledger.query(
                offset=offset, limit=limit, kind=kind, search=search, refresh=refresh,
            )
        except (ValueError, OSError, RuntimeError):
            raise HTTPException(503, "Recorded delivery history is temporarily unavailable") from None

    @app.get("/api/history")
    def recent_work_history(limit: int = Query(default=50, ge=1, le=100),
                            refresh: bool = False,
                            source: Literal["checkout", "all", "github"] = "checkout"):
        """Read-only source-selected Git history; Github source uses gh API."""
        try:
            return history.snapshot(limit=limit, force=refresh, source=source)
        except (RuntimeError, OSError, ValueError):
            raise HTTPException(503, "Work history is unavailable. Try refreshing again.") from None

    @app.get("/api/launcher/profiles/{slug}")
    def launcher_profile(slug: str):
        from .mission_control import PROFILES
        if slug not in PROFILES:
            raise HTTPException(404, "Unknown profile")
        path = repo / PROFILES[slug]["path"]
        if not path.is_file():
            raise HTTPException(404, "Profile file missing")
        return {"profile": slug, "content": path.read_text(encoding="utf-8")}

    @app.post("/api/launcher/{lane}/preview")
    def launcher_preview(lane: str, options: LaunchRequest, request: Request):
        # Same authenticated origin as launch, but without any worktree,
        # configuration, process or model-execution side effects.
        mission.require_token(request, mission.token)
        try:
            return mission.preview(lane, options)
        except (ValueError, RuntimeError, OSError):
            raise HTTPException(409, "Prompt preview failed. Check the selected settings and try again.") from None

    @app.post("/api/launcher/{lane}/launch")
    def launcher_launch(lane: str, options: LaunchRequest, request: Request):
        mission.require_token(request, mission.token)
        if lane == "codex":
            observed = current_round3(
                repo, processes=supervisor._cached_telemetry(
                    "processes", 2.5, windows_process_snapshot,
                ),
            )
            if observed.get("observation") == "RUNNING":
                raise HTTPException(
                    409, "An external Codex P0/P1 sprint is already running; "
                         "Mission Control will not start a second integration owner.",
                )
        try:
            return mission.launch(lane, options)
        except (ValueError, RuntimeError, OSError):
            raise HTTPException(409, "Launch failed. Refresh the models and review the prompt before trying again.") from None

    @app.post("/api/launcher/{lane}/terminal-window")
    def launcher_terminal_window(lane: str, request: Request):
        """Show live or last stdout; NEVER creates another coding worker."""
        mission.require_token(request, mission.token)
        if lane not in ("codex", "antigravity", "claude"):
            raise HTTPException(404, "Unknown CLI lane")
        try:
            return supervisor.open_log_console(lane)
        except (ValueError, RuntimeError, OSError):
            raise HTTPException(409, "Terminal output is unavailable. Check the lane state and try again.") from None

    @app.post("/api/launcher/{lane}/stop")
    def launcher_stop(lane: str, request: Request):
        mission.require_token(request, mission.token)
        try:
            return mission.stop(lane)
        except (ValueError, RuntimeError, OSError):
            raise HTTPException(409, "Stop failed. Check the lane state before trying again.") from None

    @app.get("/")
    def index():
        return FileResponse(static_dir / "index.html")

    @app.get("/api/state")
    def state():
        return supervisor.snapshot()

    @app.get("/api/sprints/active")
    def external_sprint():
        """Observe externally launched Codex agents without assuming process ownership."""
        def inspect():
            processes = supervisor._cached_telemetry(
                "processes", 2.5, windows_process_snapshot,
            )
            return current_activity(repo, processes=processes)
        observed = supervisor._cached_telemetry("external_activity", 8.0, inspect)
        if not observed.get("available"):
            return observed
        # The account quota belongs to the account, not a particular Codex agent.
        try:
            quota = supervisor._cached_telemetry(
                "codex_usage", 5.0 if mission_instance else 30.0,
                lambda: read_codex_rate_limits(prefer_fleet=True) if mission_instance
                else read_codex_rate_limits(),
            )
        except (OSError, RuntimeError, ValueError):
            quota = {"available": False}
        return {
            **observed,
            "quota": {
                "available": quota.get("available", False),
                "used_percent": quota.get("used_percent"),
                "remaining_percent": quota.get("remaining_percent"),
                "resets_at": quota.get("resets_at"),
            },
        }

    @app.get("/api/lanes/{lane}/log")
    def log(lane: str, lines: int = Query(default=200, ge=1, le=1000)):
        try:
            return {"lane": lane, "log": supervisor.log_tail(lane, lines)}
        except KeyError:
            raise HTTPException(404, "unknown lane")

    @app.post("/api/lanes/{lane}/start")
    def start(lane: str):
        deny_legacy_process_controls()
        try:
            return supervisor.start(lane)
        except KeyError:
            raise HTTPException(404, "unknown lane")
        except Exception:
            raise HTTPException(409, "Start failed. Check the lane configuration before trying again.") from None

    @app.post("/api/lanes/{lane}/stop")
    def stop(lane: str):
        deny_legacy_process_controls()
        try:
            return supervisor.stop(lane)
        except KeyError:
            raise HTTPException(404, "unknown lane")

    @app.post("/api/lanes/{lane}/restart")
    def restart(lane: str):
        deny_legacy_process_controls()
        try:
            return supervisor.restart(lane)
        except KeyError:
            raise HTTPException(404, "unknown lane")
        except Exception:
            raise HTTPException(409, "Restart failed. Check the lane state and configuration before trying again.") from None

    @app.patch("/api/lanes/{lane}/config")
    def config(lane: str, patch: LanePatch):
        deny_legacy_process_controls()
        try:
            values: dict[str, Any] = {
                key: value for key, value in patch.model_dump().items() if value is not None
            }
            return supervisor.update_config(lane, values)
        except KeyError:
            raise HTTPException(404, "unknown lane")


    @app.websocket("/ws/lanes/{lane}/terminal")
    async def terminal_stream(websocket: WebSocket, lane: str):
        if lane not in LANES:
            await websocket.close(code=4404)
            return
        await websocket.accept()
        positions: dict[str, int] = {}
        current_run = "__unset__"
        last_heartbeat = 0.0
        try:
            while True:
                info = supervisor.terminal_sources(lane)
                run_id = info.get("run_id")
                if run_id != current_run:
                    current_run = run_id
                    positions = {
                        source["name"]: int(source.get("start_offset") or 0)
                        for source in info.get("sources", [])
                    }
                    await websocket.send_text(json.dumps({
                        "type": "run",
                        "run_id": run_id,
                        "status": info.get("status"),
                    }))
                sent = False
                for source in info.get("sources", []):
                    name = source["name"]
                    directory = (supervisor.native_log_dir if name == "native"
                                 else supervisor.log_dir if name == "stdout" else None)
                    if directory is None:
                        continue
                    path = supervisor._confined_log_path(source["path"], directory)
                    if path is None:
                        continue
                    if not path.exists():
                        continue
                    pos = positions.get(name, int(source.get("start_offset") or 0))
                    try:
                        size = path.stat().st_size
                        if pos > size:
                            pos = int(source.get("start_offset") or 0)
                        if size > pos:
                            with path.open("rb") as handle:
                                handle.seek(pos)
                                chunk = handle.read(min(131072, size - pos))
                            positions[name] = pos + len(chunk)
                            await websocket.send_text(json.dumps({
                                "type": "data",
                                "source": name,
                                "data": chunk.decode("utf-8", errors="replace"),
                            }))
                            sent = True
                    except OSError:
                        continue
                now = asyncio.get_running_loop().time()
                if not sent and (now - last_heartbeat) >= 1.0:
                    await websocket.send_text(json.dumps({
                        "type": "heartbeat",
                        "status": info.get("status"),
                    }))
                    last_heartbeat = now
                if not sent:
                    await asyncio.sleep(0.18)
        except WebSocketDisconnect:
            return

    @app.post("/api/stop-all")
    def stop_all():
        deny_legacy_process_controls()
        return {lane: supervisor.stop(lane) for lane in LANES}

    @app.exception_handler(KeyError)
    async def key_error(_, exc: KeyError):
        return JSONResponse({"detail": "Requested dashboard resource was not found."}, status_code=404)

    from .fleet_proxy import install_fleet_proxy
    install_fleet_proxy(app)
    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="MJobs parallel-agent control dashboard")
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=18704, type=int)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--mission-control", action="store_true", help="use isolated Mission Control settings and runtime")
    parser.add_argument("--monitor-only", action="store_true", help="observe this checkout without creating any supervisor, history database or process controls")
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost"}:
        parser.error("Agent dashboard is loopback-only; use 127.0.0.1 or localhost")
    app = create_app(Path(args.root), mission_instance=args.mission_control, monitor_only=args.monitor_only)
    if not args.no_open:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{args.port}/")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
