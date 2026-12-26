"""Explicit fictional local ATS/aggregator fixtures, never production job data."""
import hashlib
import json
import re
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import parse_qs, quote

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.datastructures import UploadFile


# These are the two explicitly fictional personas used by the spine and public
# first-run UI journeys. Keep each name/email paired; neither field is an open
# allowlist. This accepted domain is part of the native contract digest below.
_NATIVE_SYNTHETIC_PERSONAS = (
    ("Alex Fixture", "alex@example.test"),
    ("Synthetic Onboarding Applicant", "onboarding@example.invalid"),
)


def create_mock_app(receipt_file=None, *, scenario="baseline"):
    scenarios = {"baseline", "coverage", "native-greenhouse", "native-lever",
                 "native-ashby", "dynamic-134", "dynamic-134-late",
                 "dynamic-134-interactive", "dynamic-134-known-rows",
                 "ordinary-only", "held-country"}
    country_label = "Country of residence" if scenario == "held-country" else "Country"
    if not isinstance(scenario, str) or scenario not in scenarios:
        raise ValueError("Unknown fictional fixture scenario")
    dynamic_scenario = scenario == "dynamic-134"
    native_provider = (scenario.removeprefix("native-")
                      if scenario.startswith("native-") else None)
    app = FastAPI(title="MJobs fictional mock ATS")
    receipts = json.loads(Path(receipt_file).read_text(encoding="utf-8")) if receipt_file and Path(receipt_file).exists() else {}
    request_counts = {"review": 0, "submit": 0}
    known_row_state = {"value": "two"}
    known_row_fill_count = {"value": 0}
    challenge_tokens = {}
    completed_challenge_sessions = {}
    supporting_uploads = []
    lock = threading.Lock()

    def jobs(origin):
        return [{"source_job_id": f"employer-{key}", "requisition": key, "tenant": "example",
                 "company": "Example Systems Inc.", "company_website": origin + "/company",
                 "title": "Python Developer" if key == "A" else "Data Engineer",
                 "description": "<p>Required: Python and SQL. Responsibilities: Build and support Python and SQL systems.</p>", "skills": ["Python", "SQL"],
                 "location": "United States", "remote_type": "REMOTE", "salary_min": 80000,
                 "salary_max": 110000, "salary_currency": "USD", "salary_period": "YEAR",
                 "application_url": (
                     origin + f"/ats/native/{native_provider}/B" if key == "B" and native_provider
                     else origin + "/ats/apply/" + key
                 )} for key in ("A", "B")]

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": "MOCK"}

    @app.post("/_test/known-row-state")
    async def set_known_row_state(request: Request):
        if scenario != "dynamic-134-known-rows":
            return HTMLResponse("Unknown fixture scenario", status_code=404)
        try:
            payload = await request.json()
        except ValueError:
            return HTMLResponse("Invalid fixture state", status_code=422)
        value = payload.get("state") if isinstance(payload, dict) else None
        if value not in {"two", "one", "reversed", "hidden", "duplicate", "unknown"}:
            return HTMLResponse("Invalid fixture state", status_code=422)
        with lock:
            known_row_state["value"] = value
        return {"state": value}

    @app.post("/_test/known-row-fill")
    def record_known_row_fill():
        if scenario != "dynamic-134-known-rows":
            return HTMLResponse("Unknown fixture scenario", status_code=404)
        with lock:
            known_row_fill_count["value"] += 1
        return {"row_fills": known_row_fill_count["value"]}

    @app.get("/_test/known-row-counts")
    def known_row_counts():
        if scenario != "dynamic-134-known-rows":
            return HTMLResponse("Unknown fixture scenario", status_code=404)
        with lock:
            return {"row_fills": known_row_fill_count["value"]}

    @app.get("/board/jobs")
    def board(request: Request):
        row = jobs(str(request.base_url).rstrip("/"))[0]
        origin = str(request.base_url).rstrip("/")
        rows = [dict(row, source_job_id="board-A", application_url=origin + "/board/apply/A"),
                dict(row, source_job_id="board-A-syndicated", salary_min=90000, remote_type="HYBRID", application_url=origin + "/board/apply/A")]
        if scenario == "coverage":
            rows.extend([
                dict(jobs(origin)[1], source_job_id="board-B", salary_min=40,
                     salary_max=55, salary_period="HOUR", remote_type="ONSITE",
                     application_url=origin + "/board/apply/B"),
                dict(row, source_job_id="board-C", requisition="C", tenant=None,
                     company=None, company_website=None, title="Unattributed support role",
                     salary_min=None, salary_max=None, salary_currency=None,
                     salary_period=None, remote_type="UNKNOWN",
                     application_url=origin + "/board/apply/C"),
            ])
        return {"jobs": rows}

    @app.get("/board/apply/{requisition}")
    def application_redirect(requisition: str):
        return RedirectResponse("/ats/apply/" + quote(requisition, safe=""))

    @app.get("/company", response_class=HTMLResponse)
    def company():
        return '<h1>Example Systems Inc.</h1><a rel="careers" href="/company/careers">Careers</a>'

    @app.get("/company/careers")
    def careers():
        return RedirectResponse("/ats/example")

    @app.get("/ats/example", response_class=HTMLResponse)
    def tenant():
        return '<h1>Example Systems jobs</h1><a data-provider="mock-ats" data-tenant="example" href="/ats/example/jobs">Jobs</a>'

    @app.get("/ats/example/jobs")
    def employer(request: Request):
        return {"jobs": jobs(str(request.base_url).rstrip("/"))}

    @app.get("/ats/questions/{requisition}")
    def questions(requisition: str, dynamic: str | None = None):
        if requisition not in ("A", "B"):
            return HTMLResponse("Question metadata is unavailable", status_code=404)
        selected = dynamic if dynamic in {
            "known", "unknown", "optional", "repeatable", "optional_repeatable", "interactive",
        } else ("known-rows" if scenario == "dynamic-134-known-rows"
                else "optional_repeatable" if dynamic_scenario else None)
        if scenario == "dynamic-134-late":
            selected = "late"
        elif scenario == "dynamic-134-interactive":
            selected = "interactive"
        return question_schema(requisition, selected)

    def question_schema(requisition, dynamic=None):
        ordinary_only = scenario == "ordinary-only"
        questions = [
            {"id": "name", "label": "Name", "required": True,
             "requirements": {"profile_paths": ["name"]}},
            {"id": "email", "label": "Email", "required": True,
             "requirements": {"profile_paths": ["email"]}},
            {"id": "resume", "label": "Resume", "required": True,
             "requirements": {"document_kinds": ["resume"]}},
            {"id": "cover-letter", "label": "Cover letter", "required": True,
             "requirements": {"document_kinds": ["cover-letter"]}},
        ]
        if not ordinary_only:
            questions.append(
                {"id": "country", "label": country_label, "required": True,
                 "requirements": {"answer_ids": ["country"]}},
            )
        questions.extend([
            {"id": "remote", "label": "Phone", "required": True,
             "requirements": {"answer_ids": ["remote"]}},
            {"id": "fixture_question", "label": "Email", "required": True,
             "requirements": {"answer_ids": ["fixture_question"]}},
            {"id": "application-id", "label": "Application ID", "required": True,
             "requirements": {"application_context": ["application_id"]}},
            {"id": "optional_note", "label": "Optional note", "required": False,
             "requirements": {"answer_ids": ["optional_note"]}},
        ])
        if not ordinary_only:
            questions.append(
                {"id": "region", "label": "State or province", "required": False,
                 "tag": "select", "options": ["Oklahoma", "Texas"],
                 "condition": {"question_id": "country", "equals": "United States"},
                 "requirements": {"answer_ids": ["state"]}},
            )
        schema = {
            "provider": "mock-ats", "tenant": "example", "requisition": requisition,
            "revision": 1,
            "questions": questions,
        }
        if ordinary_only:
            schema["fixture_mode"] = "ordinary-only"
            return schema
        if dynamic in {"optional", "repeatable", "optional_repeatable", "interactive", "known-rows"}:
            country = next(question for question in schema["questions"]
                           if question["id"] == "country")
            country["tag"] = "select"
            country["options"] = ["United States", "Canada"]
        if dynamic == "late":
            country = next(question for question in schema["questions"]
                           if question["id"] == "country")
            country["tag"] = "select"
            country["options"] = ["United States", "Canada"]
        if dynamic in {"optional", "optional_repeatable"}:
            schema["questions"].append({
                "id": "optional-details", "label": "Optional details",
                "tag": "input", "input_type": "text", "required": True,
                "optional_section_id": "optional-details",
                "optional_sections": ["optional-details"],
                "requirements": {},
            })
        if dynamic == "known-rows":
            schema["questions"] = [question for question in schema["questions"]
                                   if question["id"] != "region"]
            for question_id, label, answer_id, options in (
                ("known-row-country", "Country", "country", ["United States", "Canada"]),
                ("known-row-remote", "Phone", "remote", ["2025550123", "2025550142"]),
            ):
                schema["questions"].append({
                    "id": question_id, "label": label, "tag": "select",
                    "required": True, "options": options,
                    "condition": {"question_id": "country", "equals": "United States"},
                    "repeatable": True, "repeatable_group": "experience",
                    "repeatable_min_rows": 1, "repeatable_max_rows": 2,
                    "repeatable_group_required": True,
                    "repeatable_group_visible": True,
                    "requirements": {"answer_ids": [answer_id]},
                })
        if dynamic in {"repeatable", "optional_repeatable"}:
            schema["questions"].append({
                "id": "experience-role", "label": "Prior role",
                "tag": "select", "required": True,
                "options": ["Engineer", "Analyst"],
                "repeatable": True, "repeatable_group": "experience",
                "repeatable_min_rows": 1, "repeatable_max_rows": 3,
                "repeatable_group_required": True,
                "repeatable_group_visible": True,
                "requirements": {},
            })
        return schema

    def auth_required_markup(requisition):
        requisition_path = escape(quote(requisition, safe=""), quote=True)
        return (f'<h1 data-auth-required="true">Sign in required</h1>'
                f'<a href="/ats/login/{requisition_path}">Sign in manually</a>')

    @app.get("/ats/apply/{requisition}", response_class=HTMLResponse)
    def application(requisition: str, request: Request, challenge: bool = False,
                    dynamic: str | None = None, auth_expired: bool = False,
                    flow: str | None = None, auth_expire_at: str | None = None):
        # Route encoding preserves identity; HTML encoding protects the attribute
        # boundary independently, even if the route representation changes.
        requisition_path = escape(quote(requisition, safe=""), quote=True)
        if flow not in {None, "onepage"}:
            return HTMLResponse('<p role="alert">Unknown fictional application flow</p>', status_code=422)
        if auth_expire_at not in {None, "review"}:
            return HTMLResponse('<p role="alert">Unknown fictional authentication stage</p>', status_code=422)
        one_page = flow == "onepage"
        if one_page and auth_expire_at is not None:
            return HTMLResponse('<p role="alert">Authentication stage unavailable for one-page flow</p>', status_code=422)
        with lock:
            challenge_complete = (completed_challenge_sessions.get(
                request.cookies.get("mock_challenge_session")) == requisition_path)
        if challenge and not challenge_complete:
            token = secrets.token_urlsafe(24)
            with lock:
                if len(challenge_tokens) >= 100:
                    return HTMLResponse("Too many open fixture challenges", status_code=429)
                challenge_tokens[token] = requisition_path
            return (f'<h1 data-intervention="CAPTCHA">Manual challenge required</h1>'
                    f'<form method="post" action="/ats/challenge/{requisition_path}/complete">'
                    f'<input type="hidden" name="challenge_token" value="{escape(token, quote=True)}">'
                    '<button type="submit">Complete fictional challenge</button></form>')
        if auth_expired and request.cookies.get("mock_session") != "fixture-authenticated":
            return auth_required_markup(requisition)
        dynamic_mode = dynamic if dynamic in {
            "known", "unknown", "optional", "repeatable", "optional_repeatable",
        } else ("optional_repeatable" if dynamic_scenario else None)
        if scenario == "dynamic-134-late":
            dynamic_mode = "late"
        elif scenario == "dynamic-134-interactive":
            dynamic_mode = "interactive"
        repeatable_group = ""
        if scenario == "dynamic-134-known-rows" and dynamic_mode == "known":
            with lock:
                row_state = known_row_state["value"]
            first = {"id": "experience-row-country", "question_id": "known-row-country",
                     "name": "known-row-country", "label": "Country",
                     "answer": "United States", "options": ["United States", "Canada"]}
            second = {"id": "experience-row-remote", "question_id": "known-row-remote",
                      "name": "known-row-remote", "label": "Phone",
                      "answer": "2025550123", "options": ["2025550123", "2025550142"]}
            rows = [first, second]
            if row_state == "one":
                rows = rows[:1]
            elif row_state == "reversed":
                rows.reverse()
            elif row_state == "duplicate":
                rows[1] = {**rows[1], "question_id": first["question_id"],
                           "label": first["label"], "answer": first["answer"],
                           "options": first["options"]}
            elif row_state == "unknown":
                rows[1] = {**rows[1], "question_id": "unknown-row"}
            row_markup = "".join(
                f'''<div data-mjobs-repeatable-row="{escape(row["id"], quote=True)}"{(
                    ' hidden' if row_state == "hidden" and index == 0 else "")}>
                  <label for="{escape(row["name"], quote=True)}">{escape(row["label"])} {index + 1}</label>
                  <select id="{escape(row["name"], quote=True)}" name="{escape(row["name"], quote=True)}"
                          required data-mjobs-question-id="{escape(row["question_id"], quote=True)}"
                          data-mjobs-dynamic-field>
                    <option value="">Choose</option>{"".join(f'<option>{escape(option)}</option>' for option in row["options"])}</select>
                </div>'''
                for index, row in enumerate(rows)
            )
            repeatable_group = f'''<fieldset data-mjobs-repeatable="experience">
              <legend>Experience</legend>{row_markup}</fieldset>
              <div aria-label="Synthetic row controls">
                <button type="button" id="known-row-add">Add second known row</button>
                <button type="button" id="known-row-remove">Remove second known row</button>
                <button type="button" id="known-row-reorder">Reorder known rows</button>
              </div>
              <script>
              async function setKnownRowState(state) {{
                const response = await fetch('/_test/known-row-state', {{method:'POST',
                  headers:{{'content-type':'application/json'}}, body:JSON.stringify({{state}})}});
                if (response.ok) location.reload();
              }}
              document.getElementById('known-row-add').addEventListener('click', () => setKnownRowState('two'));
              document.getElementById('known-row-remove').addEventListener('click', () => setKnownRowState('one'));
              document.getElementById('known-row-reorder').addEventListener('click', () => setKnownRowState('reversed'));
              document.querySelectorAll('[data-mjobs-repeatable-row] select').forEach(control =>
                control.addEventListener('change', () => fetch('/_test/known-row-fill', {{method:'POST'}})));
              </script>'''
        dynamic_field = ""
        if dynamic_mode == "known" and scenario != "dynamic-134-known-rows":
            dynamic_field = '''<label for="region">State or province</label>
                <select id="region" name="region" data-mjobs-dynamic-field
                        data-mjobs-question-id="region">
                  <option value="">Choose</option>
                  <option>Oklahoma</option><option>Texas</option>
                </select>'''
        elif dynamic_mode == "unknown":
            dynamic_field = '''<label for="unlisted">Additional required field</label>
                <input id="unlisted" name="unlisted" data-mjobs-dynamic-field
                       data-mjobs-question-id="unlisted">'''
        optional_section = ""
        if dynamic_mode in {"optional", "optional_repeatable"}:
            optional_section = '''<label><input id="optional-details-toggle"
                name="optional_details_enabled" type="checkbox" value="yes">Add optional details</label>
                <section id="optional-details-section" data-mjobs-optional-section="optional-details" hidden>
                  <label for="optional-details">Optional details</label>
                  <input id="optional-details" name="optional-details" required
                         data-mjobs-question-id="optional-details" data-mjobs-dynamic-field>
                </section>'''
        if dynamic_mode in {"repeatable", "optional_repeatable"} and not repeatable_group:
            repeatable_group = '''<fieldset data-mjobs-repeatable="experience">
                  <legend>Experience</legend>
                  <label for="experience-role-1">Prior role 1</label>
                  <select id="experience-role-1" name="experience-role-1" required
                          data-mjobs-question-id="experience-role" data-mjobs-dynamic-field>
                    <option value="">Choose</option>
                    <option>Engineer</option><option>Analyst</option>
                  </select>
                </fieldset>'''
        late_fields = ""
        if dynamic_mode == "late":
            late_fields = '''<section id="country-dependent" hidden>
              <section id="optional-details-section" data-mjobs-optional-section="optional-details">
                <label for="optional-details">Optional details</label>
                <input id="optional-details" name="optional-details"
                       data-mjobs-question-id="optional-details" data-mjobs-dynamic-field>
              </section>
              <fieldset data-mjobs-repeatable="experience">
                <legend>Experience</legend>
                <label for="experience-role-1">Prior role 1</label>
                <select id="experience-role-1" name="experience-role-1" required
                        data-mjobs-question-id="experience-role" data-mjobs-dynamic-field>
                  <option value="">Choose</option><option>Engineer</option><option>Analyst</option>
                </select>
              </fieldset>
            </section>'''
        interactive_fields = ""
        if dynamic_mode == "interactive":
            interactive_fields = '''<section id="country-dependent" hidden>
              <section id="optional-details-section" data-mjobs-optional-section="optional-details">
                <label for="optional-details-toggle">Add optional details</label>
                <input id="optional-details-toggle" name="optional_details_enabled" type="checkbox"
                       value="yes" data-mjobs-question-id="optional-details-toggle">
                <div id="optional-details-fields" hidden>
                  <label for="optional-details">Optional details</label>
                  <input id="optional-details" name="optional-details"
                         data-mjobs-question-id="optional-details" data-mjobs-dynamic-field>
                </div>
              </section>
              <fieldset data-mjobs-repeatable="experience" data-min-rows="1" data-max-rows="2">
                <legend>Experience</legend>
                <div data-experience-row="1">
                  <label for="experience-role-1">Prior role 1</label>
                  <select id="experience-role-1" name="experience-role" required
                          data-mjobs-question-id="experience-role-1" data-mjobs-dynamic-field>
                    <option value="">Choose</option>
                    <option value="Engineer">Engineer</option><option value="Analyst">Analyst</option>
                  </select>
                </div>
                <template id="experience-row-template">
                  <div data-experience-row="2">
                    <label for="experience-role-2">Prior role 2</label>
                    <select id="experience-role-2" name="experience-role" required
                            data-mjobs-question-id="experience-role-2" data-mjobs-dynamic-field>
                      <option value="">Choose</option>
                      <option value="Engineer">Engineer</option><option value="Analyst">Analyst</option>
                    </select>
                    <button type="button" data-remove-experience-row>Remove role 2</button>
                  </div>
                </template>
                <button id="add-experience-row" type="button">Add experience row</button>
              </fieldset>
            </section>'''
        review_params = []
        if dynamic_mode:
            review_params.append(f"dynamic={dynamic_mode}")
        if auth_expire_at == "review" and not one_page:
            review_params.append("auth_expire_at=review")
        review_query = escape("?" + "&".join(review_params), quote=True) if review_params else ""
        form_route = "onepage" if one_page else "review"
        extra_country = '<option>Canada</option>' if dynamic_mode or one_page else ""
        country_control = (
            "" if scenario == "ordinary-only" else
            f'<label for="country">{country_label}</label><select id="country" name="country" required>'
            f'<option value="">Choose</option><option>United States</option>{extra_country}</select>'
        )
        submission_fields = '''<label>Application ID<input name="application_id" required></label>
        <label>Email<textarea name="answer" required></textarea></label>
        <label><input name="confirmed" type="checkbox" required>Confirm fictional test submission</label>''' if one_page else ""
        return f'''<h1>Mock ATS application {escape(requisition)}</h1>
        <form action="/ats/{form_route}/{requisition_path}{review_query}" method="post" enctype="multipart/form-data">
        <label>Name<input name="name" required maxlength="200"></label>
        <label>Email<input name="email" type="email" required></label>
        <label>Resume<input name="resume" type="file" accept=".pdf" required></label>
        <label>Cover letter<input name="cover" type="file" accept=".pdf" required></label>
        <label>Supporting documents<input name="supporting" type="file" accept=".pdf,.docx,.txt" multiple></label>
        {country_control}
        {f'<section id="conditional-field" hidden>{dynamic_field}</section>' if dynamic_mode in {"known", "unknown"} else ''}{optional_section}{repeatable_group}{late_fields}{interactive_fields}
        <label>Phone<input type="radio" name="remote" value="2025550123" required></label><span>2025550123</span>
        <label><input name="reviewed" type="checkbox" required>Documents reviewed</label>
        {submission_fields}
        <button type="submit">{'Submit mock application' if one_page else 'Review application'}</button></form>
        {f'''<script>
        document.getElementById('country').addEventListener('change', event => {{
          const visible = event.target.value === 'United States';
          const section = document.getElementById('conditional-field');
          const field = section.querySelector('[data-mjobs-dynamic-field]');
          section.hidden = !visible;
          field.required = visible;
          if (!visible) field.value = '';
        }});
        </script>''' if dynamic_mode in {"known", "unknown"} and scenario != "dynamic-134-known-rows" else ''}{f'''<script>
        document.getElementById('optional-details-toggle').addEventListener('change', event => {{
          const visible = event.target.checked;
          const section = document.getElementById('optional-details-section');
          const field = document.getElementById('optional-details');
          section.hidden = !visible;
          field.required = visible;
          if (!visible) field.value = '';
        }});
        </script>''' if dynamic_mode in {"optional", "optional_repeatable"} else ''}{f'''<script>
        document.getElementById('country').addEventListener('change', event => {{
          document.getElementById('country-dependent').hidden = event.target.value !== 'United States';
        }});
        </script>''' if dynamic_mode == "late" else ''}{f'''<script>
        const country = document.getElementById('country');
        const dependent = document.getElementById('country-dependent');
        const optionalToggle = document.getElementById('optional-details-toggle');
        const optionalFields = document.getElementById('optional-details-fields');
        const optionalValue = document.getElementById('optional-details');
        const experience = document.querySelector('[data-mjobs-repeatable="experience"]');
        const addExperience = document.getElementById('add-experience-row');
        const rowTemplate = document.getElementById('experience-row-template');
        const rows = () => Array.from(experience.querySelectorAll('[data-experience-row]'));
        const updateExperienceControls = () => {{
          const active = country.value === 'United States';
          addExperience.disabled = !active || rows().length >= 2;
        }};
        const clearOptional = () => {{
          optionalToggle.checked = false;
          optionalFields.hidden = true;
          optionalValue.required = false;
          optionalValue.disabled = true;
          optionalValue.value = '';
        }};
        dependent.querySelectorAll('input,select,textarea').forEach(control => {{ control.disabled = true; }});
        optionalValue.disabled = true;
        optionalToggle.addEventListener('change', () => {{
          optionalFields.hidden = !optionalToggle.checked;
          optionalValue.required = optionalToggle.checked;
          optionalValue.disabled = !optionalToggle.checked;
          if (!optionalToggle.checked) optionalValue.value = '';
        }});
        experience.addEventListener('click', event => {{
          if (event.target.closest('[data-remove-experience-row]')) {{
            event.target.closest('[data-experience-row]').remove();
            updateExperienceControls();
          }}
        }});
        addExperience.addEventListener('click', () => {{
          if (rows().length >= 2 || country.value !== 'United States') return;
          experience.insertBefore(rowTemplate.content.cloneNode(true), addExperience);
          updateExperienceControls();
        }});
        country.addEventListener('change', () => {{
          const visible = country.value === 'United States';
          dependent.hidden = !visible;
          dependent.querySelectorAll('input,select,textarea').forEach(control => {{ control.disabled = !visible; }});
          if (!visible) {{
            clearOptional();
            rows().slice(1).forEach(row => row.remove());
            document.getElementById('experience-role-1').value = '';
          }}
          updateExperienceControls();
        }});
        </script>''' if dynamic_mode == "interactive" else ''}'''

    @app.post("/ats/challenge/{requisition}/complete")
    async def complete_manual_challenge(requisition: str, request: Request):
        if requisition not in ("A", "B"):
            return HTMLResponse("Unknown fixture application", status_code=404)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
            return HTMLResponse("Challenge action is unavailable", status_code=415)
        body = await request.body()
        if len(body) > 512:
            return HTMLResponse("Challenge action is unavailable", status_code=409)
        try:
            form = parse_qs(body.decode("ascii"), max_num_fields=2, strict_parsing=True)
        except (UnicodeDecodeError, ValueError):
            return HTMLResponse("Challenge action is unavailable", status_code=409)
        token = form.get("challenge_token", [None])[0]
        # Only the one-time token rendered in a currently open challenge form
        # can complete this local fixture condition; no clearance query flag.
        if not isinstance(token, str) or len(token) > 128:
            return HTMLResponse("Challenge action is unavailable", status_code=409)
        with lock:
            if challenge_tokens.get(token) != requisition:
                return HTMLResponse("Challenge action is unavailable", status_code=409)
            if len(completed_challenge_sessions) >= 1000:
                return HTMLResponse("Challenge action is unavailable", status_code=429)
            del challenge_tokens[token]
            session_token = secrets.token_urlsafe(24)
            completed_challenge_sessions[session_token] = requisition
        response = RedirectResponse(
            f"/ats/apply/{quote(requisition, safe='')}?challenge=true", status_code=303)
        response.set_cookie("mock_challenge_session", session_token, max_age=3600,
                            path="/ats", httponly=True, samesite="strict")
        return response

    @app.get("/ats/login/{requisition}", response_class=HTMLResponse)
    def login_page(requisition: str):
        if requisition not in ("A", "B"):
            return HTMLResponse("Unknown fixture application", status_code=404)
        return f'''<h1>Fictional mock ATS sign in</h1>
        <form method="post" action="/ats/login/{requisition}">
          <label>Fixture username<input name="username" required></label>
          <label>Fixture password<input name="password" type="password" required></label>
          <button type="submit">Sign in</button>
        </form>'''

    @app.post("/ats/login/{requisition}")
    async def login(requisition: str, request: Request):
        if requisition not in ("A", "B"):
            return HTMLResponse("Unknown fixture application", status_code=404)
        form = await request.form()
        authenticated = bool(form.get("username") and form.get("password"))
        await form.close()
        if not authenticated:
            return HTMLResponse("Fixture sign in is required", status_code=401)
        response = RedirectResponse(
            f"/ats/apply/{requisition}?auth_expired=true", status_code=303)
        response.set_cookie("mock_session", "fixture-authenticated", max_age=3600,
                            httponly=True, samesite="strict")
        return response

    def validation_error(message="Validation failed", *, status_code=422):
        return HTMLResponse(f'<p role="alert">{escape(message)}</p>', status_code=status_code)

    async def validate_document_fields(form, dynamic_mode):
        """Shared fictional form validation; never publish a receipt here."""
        required_fields = ("name", "email", "resume", "cover", "remote", "reviewed")
        if scenario != "ordinary-only":
            required_fields += ("country",)
        if not all(form.get(field) for field in required_fields):
            return "Validation failed", []
        active_condition = scenario != "ordinary-only" and form.get("country") == "United States"
        if active_condition and dynamic_mode == "known" and form.get("region") != "Oklahoma":
            return "Dependent field validation failed", []
        if active_condition and dynamic_mode == "unknown" and not form.get("unlisted"):
            return "Dependent field validation failed", []
        if dynamic_mode == "interactive":
            optional_enabled = form.get("optional_details_enabled") == "yes"
            optional_value = form.get("optional-details")
            experience_rows = form.getlist("experience-role")
            if active_condition:
                if optional_enabled and not optional_value:
                    return "Optional section validation failed", []
                if not optional_enabled and optional_value:
                    return "Optional section state mismatch", []
                if not 1 <= len(experience_rows) <= 2 or any(not row for row in experience_rows):
                    return "Repeatable row validation failed", []
            elif optional_enabled or optional_value or any(experience_rows):
                return "Dependent field validation failed", []
        if (dynamic_mode in {"optional", "optional_repeatable"}
                and form.get("optional_details_enabled")
                and not form.get("optional-details")):
            return "Optional section validation failed", []
        if (dynamic_mode in {"repeatable", "optional_repeatable"}
                and not form.get("experience-role-1")):
            return "Repeatable row validation failed", []
        for field in ("resume", "cover"):
            uploaded = form.get(field)
            if not isinstance(uploaded, UploadFile):
                return "Invalid document", []
            data = await uploaded.read(2_000_001)
            if len(data) > 2_000_000 or not data.startswith(b"%PDF-"):
                return "Invalid document", []
        received_supporting = []
        for uploaded in form.getlist("supporting"):
            if not isinstance(uploaded, UploadFile):
                return "Invalid supporting document", []
            filename = uploaded.filename or ""
            if not filename:
                continue
            data = await uploaded.read(10 * 1024 * 1024 + 1)
            extension = filename.rsplit(".", 1)[-1].casefold()
            valid = (
                len(data) <= 10 * 1024 * 1024
                and ((extension == "pdf" and data.startswith(b"%PDF-"))
                     or (extension == "docx" and data.startswith(b"PK"))
                     or (extension == "txt" and bool(data)))
            )
            if not valid:
                return "Invalid supporting document", []
            received_supporting.append({
                "filename": filename,
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
        return None, received_supporting

    def submission_identity(form):
        if (not all(form.get(key) for key in ("application_id", "answer", "confirmed"))
                or not isinstance(form.get("application_id"), str)
                or form.get("answer") != "alex@example.test"):
            return None
        return form["application_id"]

    def publish_receipt(requisition, application_id, request_url, *, native_binding=None):
        """Preserve one durable fictional receipt for a bound application identity."""
        reference_number = "MOCK-" + application_id[:16]
        confirmation_text = (
            f"Thank you for applying. Application received. Application reference: {reference_number}"
        )
        with lock:
            existing = receipts.get(application_id)
            if existing is not None:
                if not isinstance(existing, dict) or existing.get("requisition") != requisition:
                    return validation_error("Application identity belongs to another fictional requisition", status_code=409)
                if existing.get("native_provider") and native_binding is None:
                    return validation_error("Application identity is bound to a native fixture receipt", status_code=409)
                if native_binding is not None and any(
                        existing.get(key) != value for key, value in native_binding.items()):
                    return validation_error("Application identity has conflicting native fixture bindings", status_code=409)
            if existing is None:
                receipts[application_id] = {
                    "application_id": application_id, "requisition": requisition,
                    "receipt": reference_number,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "confirmation_url": str(request_url),
                    "confirmation_text": confirmation_text,
                    "reference_number": reference_number, "submission_count": 1,
                    **(native_binding or {}),
                }
                if receipt_file:
                    path = Path(receipt_file)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temporary = path.with_suffix(".tmp")
                    try:
                        temporary.write_text(json.dumps(receipts), encoding="utf-8")
                        temporary.replace(path)
                    except Exception:
                        receipts.pop(application_id, None)
                        temporary.unlink(missing_ok=True)
                        raise
            receipt = dict(receipts[application_id])
        # Encode at rendering time, including references restored from receipt_file.
        reference_html = escape(receipt["reference_number"], quote=True)
        return (f'<h1 data-confirmation="{reference_html}">Thank you for applying.</h1>'
                f'<p>Application received.</p><p>Application reference: '
                f'{reference_html}</p>')

    def native_contract(provider, requisition):
        version = "native-form-v1"
        questions = question_schema(requisition)["questions"]
        payload = {
            "provider": provider,
            "requisition": requisition,
            "template_version": version,
            "questions": questions,
            "fields": ["name", "email", "country", "remote", "resume",
                       "cover_letter", "fixture_question"],
            "synthetic_personas": _NATIVE_SYNTHETIC_PERSONAS,
        }
        digest = hashlib.sha256(json.dumps(
            payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        return version, questions, digest

    def native_route_enabled(provider, requisition):
        return (native_provider == provider and provider in {"greenhouse", "lever", "ashby"}
                and requisition in {"A", "B"})

    @app.get("/ats/native/{provider}/{requisition}", response_class=HTMLResponse)
    def native_application(provider: str, requisition: str):
        if not native_route_enabled(provider, requisition):
            return HTMLResponse("Native fictional application is unavailable", status_code=404)
        if provider == "ashby":
            return f'''<!doctype html><html><body>
        <div id="ashby-job-board" data-ashby-fixture="native-v1" data-ashby-dry-run-only="true">
          <h1>Fictional ashby application</h1>
          <p>Owned dry-run fixture only; submission disabled.</p>
          <form id="ashby-application-form" data-ashby-form="true" action="/ats/native/ashby/{escape(requisition)}/dry-run" method="post" enctype="multipart/form-data">
            <div class="ashby-field-group"><input id="ashby-name" aria-label="Name" name="name" required></div>
            <div class="ashby-field-group"><input id="ashby-email" aria-label="Email" name="email" type="email" required></div>
            <div class="ashby-field-group"><input id="ashby-country" aria-label="Country" name="country" type="text" required></div>
            <div class="ashby-field-group"><input id="ashby-remote" aria-label="Phone" name="remote" type="text" required></div>
            <div class="ashby-field-group"><input id="ashby-resume" aria-label="Resume" name="resume" type="file" accept=".pdf,application/pdf" required></div>
            <div class="ashby-field-group"><input id="ashby-cover-letter" aria-label="Cover letter" name="cover_letter" type="file" accept=".pdf,application/pdf" required></div>
            <div class="ashby-field-group"><textarea id="ashby-fixture-question" aria-label="Email" name="fixture_question" required></textarea></div>
          </form>
        </div></body></html>'''
        return f'''<!doctype html><html><body><h1>Fictional {escape(provider)} application</h1>
        <form action="/ats/native/{escape(provider)}/{escape(requisition)}/submit" method="post" enctype="multipart/form-data">
          <input aria-label="Name" name="name" required>
          <input aria-label="Email" name="email" type="email" required>
          <input aria-label="Country" name="country" type="text" required>
          <input aria-label="Phone" name="remote" type="text" required>
          <input aria-label="Resume" name="resume" type="file" accept=".pdf,application/pdf" required>
          <input aria-label="Cover letter" name="cover_letter" type="file" accept=".pdf,application/pdf" required>
          <textarea aria-label="Email" name="fixture_question" required></textarea>
          <button type="submit">Submit owned fixture</button>
        </form></body></html>'''

    @app.get("/ats/native/{provider}/{requisition}/questions")
    def native_questions(provider: str, requisition: str):
        if not native_route_enabled(provider, requisition):
            return HTMLResponse("Question metadata is unavailable", status_code=404)
        version, _questions, digest = native_contract(provider, requisition)
        return {**question_schema(requisition), "template_version": version,
                "contract_sha256": digest}

    @app.post("/ats/native/{provider}/{requisition}/submit", response_class=HTMLResponse)
    async def native_submit(provider: str, requisition: str, request: Request):
        if not native_route_enabled(provider, requisition):
            return validation_error("Native fictional application is unavailable", status_code=404)
        if provider == "ashby":
            return validation_error("Native Ashby fixture submission is disabled", status_code=405)
        form = await request.form()
        try:
            required = ("name", "email", "country", "remote", "fixture_question",
                        "application_id", "request_id", "contract_sha256", "review_sha256")
            values = {key: form.get(key) for key in required}
            if (not all(isinstance(value, str) and value for value in values.values())
                    or (values["name"], values["email"]) not in _NATIVE_SYNTHETIC_PERSONAS
                    or values["country"] != "United States"
                    or values["remote"] != "2025550123"
                    or values["fixture_question"] != "alex@example.test"):
                return validation_error("Native fixture fields do not match the approved synthetic profile")
            if (not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", values["application_id"])
                    or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", values["request_id"])):
                return validation_error("Invalid native fixture identity")
            if not re.fullmatch(r"[0-9a-f]{64}", values["review_sha256"]):
                return validation_error("Invalid reviewed fixture binding digest")
            _version, _questions, expected_contract = native_contract(provider, requisition)
            if values["contract_sha256"] != expected_contract:
                return validation_error("Native fixture contract is stale", status_code=409)

            file_hashes = {}
            for field in ("resume", "cover_letter"):
                uploaded = form.get(field)
                if not isinstance(uploaded, UploadFile):
                    return validation_error("Both PDF documents are required")
                contents = await uploaded.read(2_000_001)
                if len(contents) > 2_000_000 or not contents.startswith(b"%PDF-"):
                    return validation_error("Invalid PDF document")
                file_hashes[f"{field}_sha256"] = hashlib.sha256(contents).hexdigest()

            native_binding = {
                "native_provider": provider,
                "request_id": values["request_id"],
                "contract_sha256": expected_contract,
                "review_sha256": values["review_sha256"],
                **file_hashes,
            }
            return publish_receipt(
                requisition, values["application_id"], request.url,
                native_binding=native_binding)
        finally:
            await form.close()

    @app.post("/ats/review/{requisition}", response_class=HTMLResponse)
    async def review(requisition: str, request: Request):
        if request.query_params.get("auth_expire_at") not in {None, "review"}:
            return HTMLResponse('<p role="alert">Unknown fictional authentication stage</p>', status_code=422)
        # Simulate a login that expired after the user-form work but before the
        # provider accepts the review request. The saved cookie keeps a later
        # explicit rerun working after the user signs in again.
        if (request.query_params.get("auth_expire_at") == "review"
                and request.cookies.get("mock_session") != "fixture-authenticated"):
            return auth_required_markup(requisition)
        with lock:
            request_counts["review"] += 1
        form = await request.form()
        try:
            error, received_supporting = await validate_document_fields(form, request.query_params.get("dynamic"))
            if error:
                return validation_error(error)
        finally:
            await form.close()
        with lock:
            supporting_uploads.extend(received_supporting)
        # A fictional question, supplied only by an explicitly approved test answer.
        return f'''<h1>Review mock application</h1><p data-validated="true">Documents validated</p>
        <form method="post" action="/ats/submit/{escape(quote(requisition, safe=""), quote=True)}">
        <label>Application ID<input name="application_id" required></label>
        <label>Email<textarea name="answer" required></textarea></label>
        <label><input name="confirmed" type="checkbox" required>Confirm fictional test submission</label>
        <button type="submit">Submit mock application</button></form>'''

    @app.post("/ats/submit/{requisition}", response_class=HTMLResponse)
    async def submit(requisition: str, request: Request):
        with lock:
            request_counts["submit"] += 1
        form = await request.form()
        try:
            application_id = submission_identity(form)
            if application_id is None:
                return validation_error()
            return publish_receipt(requisition, application_id, request.url)
        finally:
            await form.close()

    @app.post("/ats/onepage/{requisition}", response_class=HTMLResponse)
    async def onepage(requisition: str, request: Request):
        with lock:
            request_counts["submit"] += 1
        form = await request.form()
        try:
            error, received_supporting = await validate_document_fields(form, request.query_params.get("dynamic"))
            if error:
                return validation_error(error)
            application_id = submission_identity(form)
            if application_id is None:
                return validation_error()
            with lock:
                supporting_uploads.extend(received_supporting)
            return publish_receipt(requisition, application_id, request.url)
        finally:
            await form.close()

    @app.get("/ats/receipts/{application_id}")
    def receipt(application_id: str):
        with lock:
            return receipts.get(application_id, {"status": "not_found"})

    @app.get("/_test/request-counts")
    def test_request_counts():
        with lock:
            return dict(request_counts)

    @app.get("/_test/supporting-uploads")
    def test_supporting_uploads():
        with lock:
            return {"uploads": list(supporting_uploads)}

    return app


@contextmanager
def fixture_server(receipt_file=None, *, scenario="baseline", close_connections=False):
    sock = None
    server = None
    thread = None
    thread_started = False
    cleaned = False

    def cleanup():
        nonlocal cleaned
        if cleaned:
            return []
        cleaned = True
        failures = []

        started = thread_started
        if not started and thread is not None:
            # Thread.start can fail after the OS thread has been created. Only
            # touch the server/thread if the thread reports that it did start.
            try:
                started = thread.is_alive()
            except BaseException:
                failures.append("thread_start_state")
            if not started:
                try:
                    started = thread.ident is not None
                except BaseException:
                    failures.append("thread_start_state")

        if started and server is not None:
            try:
                server.should_exit = True
            except BaseException:
                failures.append("server_stop_signal")
            try:
                thread.join(timeout=10)
            except BaseException:
                failures.append("thread_join")
            try:
                if thread.is_alive():
                    failures.append("thread_still_alive")
            except BaseException:
                failures.append("thread_liveness_check")

        if sock is not None:
            try:
                sock.close()
            except BaseException:
                failures.append("socket_close")

        return failures

    def cleanup_note(failures):
        return "Fixture server cleanup failed at: " + ", ".join(failures) + "."

    def cleanup_after_exception(primary):
        failures = cleanup()
        if failures:
            primary.add_note(cleanup_note(failures))

    try:
        app = create_mock_app(receipt_file, scenario=scenario)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        headers = [("Connection", "close")] if close_connections else None
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", headers=headers))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        thread_started = True
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("Fixture server failed to start")
            time.sleep(0.02)
    except BaseException as primary:
        cleanup_after_exception(primary)
        raise

    try:
        yield f"http://127.0.0.1:{port}"
    except BaseException as primary:
        cleanup_after_exception(primary)
        raise
    else:
        failures = cleanup()
        if failures:
            error = RuntimeError("Fixture server cleanup failed")
            error.add_note(cleanup_note(failures))
            raise error


if __name__ == "__main__":
    import os
    uvicorn.run(create_mock_app(
        os.environ.get("MOCK_RECEIPT_FILE"),
        scenario=os.environ.get("MJOBS_MOCK_SCENARIO", "baseline")),
        host="0.0.0.0", port=8090)
