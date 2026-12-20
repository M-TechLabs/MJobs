"""Connected browser acceptance for saved, profile-scoped match explanations.

The workflow renderer and app mount are integrated by the root lane. Keep this
test skipped until its component is mounted and the checked web bundle includes it.
"""

from copy import deepcopy
from datetime import datetime
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.matching import recalculate
from services.discovery.search_profiles import save_search_profile
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PROFILES = {
    "fixture": {
        "id": "fixture", "name": "Synthetic Cloud Profile",
        "email": "cloud-browser@example.test", "contact": {},
        "preferences": {"desired_roles": [], "avoid_terms": []},
        "facts": [{
            "id": "fixture-systems-fact",
            "text": "Administered Windows Server and configured Active Directory.",
            "kind": "technology_experience",
            "source": "synthetic-browser-fixture",
            "verified": True,
            "user_approved": True,
            "confidence": 95,
        }, {
            "id": "fixture-linux-fact", "text": "Linux", "kind": "skill",
            "source": "synthetic-browser-fixture", "verified": True,
            "user_approved": True, "confidence": 95,
        }, {
            "id": "fixture-python-fact", "text": "Python", "kind": "skill",
            "source": "synthetic-browser-fixture", "verified": True,
            "user_approved": True, "confidence": 95,
        }], "answers": [],
    },
    "other": {
        "id": "other", "name": "Synthetic Network Profile",
        "email": "network-browser@example.test", "contact": {},
        "preferences": {"desired_roles": [], "avoid_terms": []},
        "facts": [{
            "id": "other-sql-fact", "text": "SQL", "kind": "skill",
            "source": "synthetic-browser-fixture", "verified": True,
            "user_approved": True, "confidence": 95,
        }], "answers": [],
    },
}


def _workflow_bundle_is_mounted() -> bool:
    """Avoid browser runs against stale bundles or a not-yet-mounted workflow."""
    main_source = (ROOT / "apps/web/src/main.tsx").read_text(encoding="utf-8")
    api_source = (ROOT / "apps/api/main.py").read_text(encoding="utf-8")
    index = ROOT / "apps/web/dist/index.html"
    bundles = list((ROOT / "apps/web/dist/assets").glob("*.js"))
    if not index.is_file() or not bundles:
        return False
    if "MatchingExplanationWorkflow" not in main_source:
        return False
    if "create_matching_explanations_router" not in api_source:
        return False
    return any("Saved match explanation" in bundle.read_text(
        encoding="utf-8", errors="ignore") for bundle in bundles)


def _profile_scoring(profile_id,version,role_family,weights):
    return {
        "id": profile_id,"version": version,"schema_version": 1,
        "role_family": role_family,"weights": weights,"thresholds": {},
    }


def _snapshot(store):
    with store.engine.connect() as connection:
        return {
            table.name: [dict(row) for row in connection.execute(select(table)).mappings()]
            for table in m.metadata.sorted_tables
        }


@unittest.skipUnless(
    _workflow_bundle_is_mounted(),
    "Root must mount MatchingExplanationWorkflow and rebuild apps/web before Chromium acceptance",
)
class MatchingExplanationWorkflowBrowserTests(unittest.TestCase):
    def test_saved_match_explanation_scope_stale_retry_and_read_only(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-match-explanation-browser-") as directory:
            root=Path(directory)
            store=Store(f"sqlite:///{(root / 'matching-explanation.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            for profile in FIXTURE_PROFILES.values():
                store.save_profile(deepcopy(profile))

            save_search_profile(store,{
                "id":"cloud-search","profile_id":"fixture","name":"Cloud search",
                "enabled":False,"include_titles":[
                    "Cloud Systems Engineer","Platform Cloud Engineer",
                    "Cloud Reliability Engineer",
                ],
                "exclude_titles":[],"required_keywords":[],
                "optional_keywords":[],"excluded_keywords":[],"exact_phrases":[],
                "technology_aliases":{},"remote":"ANY","employment_types":[],"source_ids":[],
            })
            save_search_profile(store,{
                "id":"network-search","profile_id":"other","name":"Network search",
                "enabled":False,"include_titles":["Network Operations Engineer"],
                "exclude_titles":[],"required_keywords":["routing"],
                "optional_keywords":[],"excluded_keywords":[],"exact_phrases":[],
                "technology_aliases":{},"remote":"ANY","employment_types":[],"source_ids":[],
            })

            cloud_config=_profile_scoring(
                "cloud-scoring-profile","cloud-scoring-v2","Cloud Operations",
                {"skills":70.0,"hourly_comp_suitability":30.0,"ai_intensity":20.0},
            )
            network_config=_profile_scoring(
                "network-scoring-profile","network-scoring-v1","Network Operations",
                {"skills":70.0,"hourly_comp_suitability":30.0,"ai_intensity":20.0},
            )
            with store.engine.begin() as connection:
                for search_id,config in (("cloud-search",cloud_config),
                                         ("network-search",network_config)):
                    search=connection.execute(select(m.search_profiles).where(
                        m.search_profiles.c.id==search_id,
                    )).mappings().one()
                    criteria=dict(search["criteria"])
                    criteria["role_scoring_profile"]=config
                    connection.execute(update(m.search_profiles).where(
                        m.search_profiles.c.id==search_id,
                    ).values(criteria=criteria))
                connection.execute(m.companies.insert().values(
                    id="synthetic-employer",name="Synthetic Infrastructure Co",
                    domain="synthetic.example.test",
                ))
                jobs=(
                    ("cloud-one","Cloud Systems Engineer","Cloud systems and Linux operations",
                     ["Linux","Python"],90,"fixture:cloud-signal"),
                    ("cloud-two","Platform Cloud Engineer","Platform services and containers",
                     ["Linux","Docker"],50,"fixture:platform-signal"),
                    ("cloud-stale","Cloud Reliability Engineer","Cloud reliability and operations",
                     ["Linux","Python","Go"],70,"fixture:stale-signal"),
                    ("network-one","Network Operations Engineer","Routing and network operations",
                     ["SQL","Python","Linux","Docker"],75,"other:network-signal"),
                )
                for job_id,title,description,skills,signal_score,evidence_ref in jobs:
                    connection.execute(m.jobs.insert().values(
                        id=job_id,company_id="synthetic-employer",requisition=f"fixture-{job_id}",
                        title=title,description=description,skills=skills,
                        location="Remote",remote_type="REMOTE",attributes={
                            "fictional":True,
                            "specialized_signals":{
                                "hourly_comp_suitability":{
                                    "score":signal_score,
                                    "provenance":{
                                        "source":"EMPLOYER_POSTING_METADATA",
                                        "evidence_ref":evidence_ref,
                                    },
                                },
                            },
                        },
                    ))

                    connection.execute(m.routes.insert().values(
                        id=f"route-{job_id}", job_id=job_id,
                        company_id="synthetic-employer", provider="GREENHOUSE",
                        tenant="synthetic-match-explanation", requisition=f"fixture-{job_id}",
                        url=f"https://match-explanation.example.test/apply/{job_id}",
                    ))

            # Persist the positive baseline with the real writer, so its saved
            # contributions describe current job/profile evidence. Only the
            # negative stale case below changes the attribution version.
            for profile_id,search_id,job_ids in (
                ("fixture","cloud-search",["cloud-one","cloud-two","cloud-stale"]),
                ("other","network-search",["network-one"]),
            ):
                with store.engine.connect() as connection:
                    search=connection.execute(select(m.search_profiles).where(
                        m.search_profiles.c.id==search_id,
                    )).mappings().one()
                recalculate(store,profile_id,candidate_job_ids=job_ids,
                            scoring_criteria=search["criteria"])
            with store.engine.connect() as connection:
                saved_matches={row["job_id"]:dict(row) for row in connection.execute(
                    select(m.matches)).mappings()}
            self.assertEqual({job_id:row["score"] for job_id,row in saved_matches.items()},{
                "cloud-one":97.0,"cloud-two":50.0,"cloud-stale":67.67,"network-one":40.0,
            })
            stale_match_id=saved_matches["cloud-stale"]["id"]
            stale_components=deepcopy(saved_matches["cloud-stale"]["components"])
            stale_components["scoring_profile"]["profile_version"]="old-scoring-version"
            with store.engine.begin() as connection:
                connection.execute(update(m.matches).where(
                    m.matches.c.id==stale_match_id,
                ).values(components=stale_components))

            app=create_app(
                store,"http://127.0.0.1:1",root,"redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock=bound_browser_socket()
            origin=f"http://127.0.0.1:{sock.getsockname()[1]}"
            server=uvicorn.Server(uvicorn.Config(app,log_level="error"))
            thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
            explanation_requests=[]
            blocked_writes=[]
            external_requests=[]
            ai_requests=[]
            submission_requests=[]
            rescore_requests=[]
            expected_visits=[
                ("fixture","cloud-one",1),
                ("fixture","cloud-two",2),
                ("fixture","cloud-stale",3),
                ("other","network-one",1),
            ]
            expected_view_urls=[
                f"{origin}/profiles/{profile_id}/jobs/{job_id}/view"
                for profile_id,job_id,_ in expected_visits
            ]
            view_requests=[]
            view_receipts={}

            def read_visits():
                with store.engine.connect() as connection:
                    return {row["id"]:dict(row) for row in connection.execute(
                        select(m.profile_job_views)).mappings()}

            def assert_visit_receipt(response,index):
                self.assertEqual(response.status,201)
                receipt=response.json()
                profile_id,job_id,_=expected_visits[index]
                self.assertEqual((receipt["profile_id"],receipt["job_id"]),(profile_id,job_id))
                self.assertIsInstance(receipt["viewed_at"],str)
                self.assertIsNotNone(datetime.fromisoformat(receipt["viewed_at"]).tzinfo)
                view_receipts[(profile_id,job_id)]=receipt["viewed_at"]
                visits=read_visits()
                self.assertEqual(sorted(
                    (row["profile_id"],row["job_id"],row["visit_order"])
                    for row in visits.values()
                ),sorted(expected_visits[:index+1]))
                for row in visits.values():
                    self.assertEqual(row["viewed_at"],
                                     view_receipts[(row["profile_id"],row["job_id"])])
                return visits

            cloud_two_attempts=0
            try:
                thread.start()
                deadline=time.monotonic()+10
                while not server.started:
                    if not thread.is_alive() or time.monotonic()>deadline:
                        self.fail("Isolated matching API did not start")
                    time.sleep(0.02)
                database_before_browser=_snapshot(store)
                database_after_refresh=None
                view_table=m.profile_job_views.name
                self.assertEqual(database_before_browser[view_table],[])

                with sync_playwright() as playwright:
                    browser=playwright.chromium.launch(headless=True)
                    context=browser.new_context()
                    context.add_init_script("""
                        Object.defineProperty(navigator, "clipboard", {
                            value: {writeText: async text => {
                                window.__mjobsCopiedExplanation = text;
                            }},
                        });
                    """)

                    def read_only_fixture_route(route):
                        nonlocal cloud_two_attempts
                        request=route.request
                        parsed=urlsplit(request.url)
                        path=parsed.path.lower()
                        if parsed.netloc!=urlsplit(origin).netloc:
                            external_requests.append(request.url)
                            route.abort()
                        elif any(token in path for token in (
                            "/inference","/generate","/completions","/chat/","/ai/",
                        )):
                            ai_requests.append((request.method,request.url))
                            route.abort()
                        elif any(token in path for token in (
                            "/submit","/mock-run","/applications/submit","/apply",
                        )):
                            submission_requests.append((request.method,request.url))
                            route.abort()
                        elif path=="/matches" and request.method=="POST":
                            rescore_requests.append(request.post_data_json)
                            route.fulfill(status=202,json={
                                "operation_id":"synthetic-role-score-refresh",
                                "state":"QUEUED",
                            })
                        elif path=="/operations/synthetic-role-score-refresh" and request.method=="GET":
                            with store.engine.begin() as connection:
                                stale_match=connection.execute(select(m.matches).where(
                                    m.matches.c.job_id=="cloud-stale",
                                    m.matches.c.profile_id=="fixture",
                                )).mappings().one()
                                components=dict(stale_match["components"])
                                saved_profile=dict(components["scoring_profile"])
                                saved_profile["profile_version"]="cloud-scoring-v2"
                                components["scoring_profile"]=saved_profile
                                connection.execute(update(m.matches).where(
                                    m.matches.c.id==stale_match["id"],
                                ).values(components=components))
                            route.fulfill(json={
                                "id":"synthetic-role-score-refresh","kind":"DISCOVER",
                                "state":"COMPLETED","attempt_count":1,"error":None,
                            })
                        elif path.endswith("/match-explanation"):
                            explanation_requests.append((request.method,request.url))
                            if path.endswith("/cloud-two/match-explanation") and cloud_two_attempts==0:
                                cloud_two_attempts+=1
                                route.fulfill(status=503,json={"detail":"Synthetic retry fixture"})
                            else:
                                route.continue_()
                        elif (request.method=="POST"
                              and len(view_requests)<len(expected_view_urls)
                              and request.url==expected_view_urls[len(view_requests)]
                              and request.post_data in (None,"")):
                            # Only these explicit card opens may record visits.
                            view_requests.append(request.url)
                            route.continue_()
                        elif request.method not in {"GET","HEAD","OPTIONS"} and not urlsplit(request.url).path.endswith("/resume-alignment-preview"):
                            blocked_writes.append((request.method,request.url))
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*",read_only_fixture_route)
                    page=context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin,wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile",exact=True)).to_have_value("fixture")

                    saved_search=page.get_by_label("Saved search profile",exact=True)
                    with page.expect_response(lambda response:
                        urlsplit(response.url).path=="/jobs"
                        and "search_profile_id=cloud-search" in response.url
                    ) as initial_search:
                        saved_search.select_option("cloud-search")
                    self.assertEqual(parse_qs(urlsplit(initial_search.value.url).query)
                                     .get("search_profile_id"),["cloud-search"])

                    explanation=page.locator(".job-detail section.panel").filter(has=page.get_by_role(
                        "heading",name=re.compile("match explanation",re.IGNORECASE)))
                    self.assertEqual(read_visits(),{})
                    with page.expect_response(lambda response:
                        urlsplit(response.url).path.endswith("/cloud-one/match-explanation")
                    ) as first_explanation, page.expect_response(lambda response:
                        response.request.method=="POST" and response.url==expected_view_urls[0]
                    ) as first_view:
                        page.locator(".job-card").filter(has_text="Cloud Systems Engineer").click()
                    assert_visit_receipt(first_view.value,0)
                    self.assertEqual(first_explanation.value.status,200,first_explanation.value.text())
                    first_body=first_explanation.value.json()
                    self.assertEqual(first_body["profile_id"],"fixture")
                    self.assertEqual(first_body["search_profile_id"],"cloud-search")
                    self.assertEqual(first_body["job_id"],"cloud-one")
                    self.assertEqual(first_body["score"],97.0)
                    self.assertEqual(first_body["scoring_contributions"],
                                     saved_matches["cloud-one"]["components"]["scoring_contributions"])
                    expect(explanation).to_be_visible()
                    expect(explanation).to_contain_text("97")
                    expect(explanation).to_contain_text("Cloud Operations")
                    expect(explanation).to_contain_text("cloud-scoring-profile")
                    expect(explanation).to_contain_text("cloud-scoring-v2")
                    expect(explanation).to_contain_text("LEGACY_MATCH_BASELINE")
                    expect(explanation).to_contain_text("EMPLOYER_POSTING_METADATA")
                    expect(explanation).to_contain_text("fixture:cloud-signal")
                    expect(explanation).to_contain_text(
                        "The legacy deterministic match score contributes as the skills baseline.")
                    expect(explanation).to_contain_text("UNKNOWN")
                    expect(explanation).to_contain_text("ai_intensity is UNKNOWN")

                    copy_explanation=explanation.get_by_role("button",name="Copy explanation",exact=True)
                    copy_explanation.click()
                    expect(explanation.get_by_role("status")).to_have_text("Copied explanation.")
                    contributions={
                        row["dimension"]:row["weighted_contribution"]
                        for row in first_body["scoring_contributions"]
                    }
                    self.assertIsNone(contributions["ai_intensity"])
                    self.assertEqual(page.evaluate("window.__mjobsCopiedExplanation"),"\n".join([
                        f"+{contributions['hourly_comp_suitability']:g} Hourly Comp Suitability",
                        f"+{contributions['skills']:g} Skills",
                        "UNKNOWN AI intensity",
                        "",
                        "Score: 97",
                    ]))

                    match_context=page.locator(".matching-explanation-with-lens")
                    expect(match_context).to_be_visible()
                    expect(match_context.get_by_role(
                        "heading",name="Role lens for this job",
                    )).to_be_visible()
                    expect(match_context).to_contain_text("does not create career facts or change the match score")
                    expect(match_context).to_contain_text("reused when preparing a resume or cover letter")
                    expect(match_context).to_contain_text("Suggested lens: Cloud (version 1)")
                    lens_picker=match_context.get_by_label("Role lens for this job",exact=True)
                    with page.expect_response(lambda response:
                        urlsplit(response.url).path.endswith("/role-lenses/selection")
                        and "role_lens_id=systems" in response.url
                    ) as selected_lens_response:
                        lens_picker.select_option(label="Systems · version 1")
                    self.assertEqual(selected_lens_response.value.status,200)
                    expect(match_context).to_contain_text(
                        "Selected lens: Systems (version 1) is confirmed for this job.",
                    )
                    expect(match_context).to_contain_text(
                        "Fact fixture-systems-fact · verified evidence fingerprint",
                    )
                    expect(match_context).to_contain_text("emphasized by this lens")
                    expect(match_context).to_contain_text("97")

                    with page.expect_response(lambda response:
                        urlsplit(response.url).path.endswith("/cloud-two/match-explanation")
                    ) as transient_failure, page.expect_response(lambda response:
                        response.request.method=="POST" and response.url==expected_view_urls[1]
                    ) as second_view:
                        page.locator(".job-card").filter(has_text="Platform Cloud Engineer").click()
                    views_before_retry=assert_visit_receipt(second_view.value,1)
                    self.assertEqual(transient_failure.value.status,503)
                    expect(explanation.get_by_role("alert")).to_be_visible()
                    expect(explanation).not_to_contain_text("fixture:cloud-signal")
                    expect(explanation).not_to_contain_text("cloud-scoring-profile")
                    retry=explanation.get_by_role("button",name=re.compile("retry",re.IGNORECASE))
                    expect(retry).to_be_visible()
                    with page.expect_response(lambda response:
                        urlsplit(response.url).path.endswith("/cloud-two/match-explanation")
                    ) as recovered_explanation:
                        retry.click()
                    self.assertEqual(recovered_explanation.value.status,200)
                    self.assertEqual(recovered_explanation.value.json()["score"],50.0)
                    self.assertEqual(recovered_explanation.value.json()["scoring_contributions"],
                                     saved_matches["cloud-two"]["components"]["scoring_contributions"])
                    expect(explanation).to_contain_text("50")
                    expect(explanation).to_contain_text("fixture:platform-signal")
                    expect(explanation).not_to_contain_text("fixture:cloud-signal")
                    expect(explanation).not_to_contain_text("97")
                    self.assertEqual(read_visits(),views_before_retry,
                                     "Retrying an explanation must not record another visit")

                    with page.expect_response(lambda response:
                        urlsplit(response.url).path.endswith("/cloud-stale/match-explanation")
                    ) as stale_response, page.expect_response(lambda response:
                        response.request.method=="POST" and response.url==expected_view_urls[2]
                    ) as third_view:
                        page.locator(".job-card").filter(has_text="Cloud Reliability Engineer").click()
                    views_before_refresh=assert_visit_receipt(third_view.value,2)
                    self.assertEqual(stale_response.value.status,409)
                    expect(explanation.get_by_role("alert")).to_contain_text("out of date")
                    expect(copy_explanation).to_have_count(0)
                    refresh_matches=page.get_by_role("button",name="Refresh profile matches",exact=True)
                    expect(refresh_matches).to_be_visible()
                    expect(explanation).not_to_contain_text("fixture:platform-signal")
                    expect(explanation).not_to_contain_text("50")

                    with page.expect_request(lambda request:
                        request.method=="POST" and urlsplit(request.url).path=="/matches"
                    ) as rescore_request:
                        with page.expect_response(lambda response:
                            response.request.method=="GET"
                            and urlsplit(response.url).path.endswith("/cloud-stale/match-explanation")
                        ) as recovered_stale_response:
                            refresh_matches.click()
                    self.assertEqual(rescore_request.value.post_data_json["profile_id"],"fixture")
                    self.assertEqual(recovered_stale_response.value.status,200)
                    self.assertEqual(recovered_stale_response.value.json()["score"],67.67)
                    self.assertEqual(recovered_stale_response.value.json()["scoring_contributions"],
                                     saved_matches["cloud-stale"]["components"]["scoring_contributions"])
                    expect(explanation).to_contain_text("67.67")
                    self.assertEqual(len(rescore_requests),1)
                    database_after_refresh=_snapshot(store)
                    match_table=m.matches.name
                    before_matches={row["id"]:row for row in database_before_browser[match_table]}
                    after_matches={row["id"]:row for row in database_after_refresh[match_table]}
                    changed_matches=sorted(
                        match_id for match_id in before_matches
                        if before_matches[match_id]!=after_matches[match_id]
                    )
                    self.assertEqual(changed_matches,[stale_match_id])
                    self.assertEqual(
                        before_matches[stale_match_id]["components"]["scoring_profile"]["profile_version"],
                        "old-scoring-version",
                    )
                    self.assertEqual(
                        after_matches[stale_match_id]["components"]["scoring_profile"]["profile_version"],
                        "cloud-scoring-v2",
                    )
                    for table_name in database_before_browser:
                        if table_name==view_table:
                            self.assertEqual(
                                {row["id"]:row for row in database_after_refresh[view_table]},
                                views_before_refresh,
                                "Refreshing a match must not mutate recorded visits",
                            )
                        elif table_name!=match_table:
                            self.assertEqual(
                                database_after_refresh[table_name],database_before_browser[table_name],
                                f"Refreshing a match must not mutate {table_name}",
                            )

                    page.get_by_label("Active profile",exact=True).select_option("other")
                    expect(page.get_by_label("Active profile",exact=True)).to_have_value("other")
                    other_search=page.get_by_label("Saved search profile",exact=True)
                    other_search.select_option("network-search")
                    with page.expect_response(lambda response:
                        urlsplit(response.url).path.endswith("/network-one/match-explanation")
                    ) as other_profile_response, page.expect_response(lambda response:
                        response.request.method=="POST" and response.url==expected_view_urls[3]
                    ) as other_view:
                        page.locator(".job-card").filter(has_text="Network Operations Engineer").click()
                    views_after_other=assert_visit_receipt(other_view.value,3)
                    self.assertEqual(
                        {key:row for key,row in views_after_other.items() if row["profile_id"]=="fixture"},
                        views_before_refresh,
                        "Opening another profile's job must preserve the first profile's visits",
                    )
                    self.assertEqual(other_profile_response.value.status,200)
                    other_body=other_profile_response.value.json()
                    self.assertEqual(other_body["profile_id"],"other")
                    self.assertEqual(other_body["search_profile_id"],"network-search")
                    self.assertEqual(other_body["score"],40.0)
                    self.assertEqual(other_body["scoring_contributions"],
                                     saved_matches["network-one"]["components"]["scoring_contributions"])
                    expect(explanation).to_contain_text("other:network-signal")
                    expect(explanation).to_contain_text("Network Operations")
                    expect(explanation).to_contain_text("network-scoring-profile")
                    expect(explanation).not_to_contain_text("Cloud Operations")
                    expect(explanation).not_to_contain_text("fixture:cloud-signal")
                    expect(explanation).not_to_contain_text("fixture:platform-signal")

                    self.assertEqual(cloud_two_attempts,1)
                    self.assertGreaterEqual(len(explanation_requests),6)
                    self.assertEqual(view_requests,expected_view_urls)
                    self.assertEqual(blocked_writes,[])
                    self.assertEqual(external_requests,[])
                    self.assertEqual(ai_requests,[])
                    self.assertEqual(submission_requests,[])
                    browser.close()

                database_after_browser=_snapshot(store)
                for table_name in database_after_refresh:
                    if table_name==view_table:
                        self.assertEqual(
                            {row["id"]:row for row in database_after_browser[view_table]},views_after_other,
                            "Reading explanations must not mutate the four recorded visits",
                        )
                    else:
                        self.assertEqual(database_after_browser[table_name],database_after_refresh[table_name],
                                         f"Reading score explanations must not mutate {table_name}")
            finally:
                server.should_exit=True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(),"Isolated matching API did not stop")


def _signed_evidence_panel_is_mounted() -> bool:
    """Avoid Chromium runs unless the additive panel is mounted in a built bundle."""
    main_source = (ROOT / "apps/web/src/main.tsx").read_text(encoding="utf-8")
    api_source = (ROOT / "apps/api/main.py").read_text(encoding="utf-8")
    index = ROOT / "apps/web/dist/index.html"
    bundles = list((ROOT / "apps/web/dist/assets").glob("*.js"))
    if not index.is_file() or not bundles:
        return False
    if "ExplainableMatchingBreakdown" not in main_source:
        return False
    if "job-signed-match-evidence" not in main_source:
        return False
    if "build_saved_match_breakdown" not in api_source:
        return False
    return any(
        "job-signed-match-evidence" in bundle.read_text(encoding="utf-8", errors="ignore")
        or "Signed subtotal" in bundle.read_text(encoding="utf-8", errors="ignore")
        for bundle in bundles
    )


@unittest.skipUnless(
    _signed_evidence_panel_is_mounted(),
    "Root must mount ExplainableMatchingBreakdown and rebuild apps/web before Chromium acceptance",
)
class SignedMatchEvidenceBrowserTests(unittest.TestCase):
    def test_producer_persisted_signed_breakdown_mounted_order_and_copy(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-producer-evidence-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'producer-evidence.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            for profile in FIXTURE_PROFILES.values():
                store.save_profile(deepcopy(profile))

            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id="producer-employer", name="Producer Synthetic Employer",
                    domain="synthetic.example.test",
                ))
                connection.execute(m.jobs.insert().values(
                    id="producer-job", company_id="producer-employer",
                    requisition="producer-req", title="Signed Producer Engineer",
                    description="Synthetic producer evidence role",
                    skills=["Python"], location="Remote", remote_type="REMOTE",
                    attributes={"fictional": True, "specialized_signals": {
                        "ai_intensity": {
                            "score": 80,
                            "provenance": {
                                "source": "EMPLOYER_POSTING_METADATA",
                                "evidence_ref": "posting:producer-ai-intensity",
                            },
                        },
                    }},
                ))
                connection.execute(m.routes.insert().values(
                    id="producer-route", job_id="producer-job",
                    company_id="producer-employer", provider="GREENHOUSE",
                    tenant="synthetic-producer", requisition="producer-req",
                    url="https://producer.example.test/apply/producer-job",
                ))

            # Drive the ordinary producer/store path rather than seeding a
            # positive match: 50% skills baseline (100) + 50% AI (80) = 90.
            criteria = {"role_scoring_profile": {
                "id": "producer-profile", "version": "producer-v1",
                "schema_version": 1, "role_family": "Producer",
                "weights": {"skills": 50, "ai_intensity": 50}, "thresholds": {},
            }}
            recalculate(store, "fixture", candidate_job_ids=["producer-job"],
                        scoring_criteria=criteria)
            with store.engine.connect() as connection:
                saved = dict(connection.execute(select(m.matches).where(
                    m.matches.c.job_id == "producer-job",
                    m.matches.c.profile_id == "fixture",
                )).mappings().one())
            self.assertEqual(saved["score"], 90.0)
            self.assertEqual(
                {row["dimension"]: row["weighted_contribution"]
                 for row in saved["components"]["scoring_contributions"]},
                {"ai_intensity": 40.0, "skills": 50.0},
            )
            expected_text = "+50 Skills\n+40 Ai Intensity\n\nScore: 90"

            app = create_app(
                store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]},
                                      daemon=True)
            external_requests = []
            blocked_writes = []

            def read_only_fixture_route(route):
                request = route.request
                parsed = urlsplit(request.url)
                if parsed.netloc != urlsplit(origin).netloc:
                    external_requests.append(request.url)
                    route.abort()
                elif request.method not in {"GET", "HEAD", "OPTIONS"} and not (parsed.path.endswith("/view") or parsed.path.endswith("/resume-alignment-preview")):
                    blocked_writes.append((request.method, request.url))
                    route.abort()
                else:
                    route.continue_()

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated producer-evidence API did not start")
                    time.sleep(0.02)
                database_before = _snapshot(store)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    context.add_init_script("""
                        Object.defineProperty(navigator, "clipboard", {
                            value: {writeText: async text => {
                                window.__mjobsCopiedSignedBreakdown = text;
                            }},
                        });
                    """)
                    context.route("**/*", read_only_fixture_route)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")

                    page.locator(".job-card").filter(has_text="Signed Producer Engineer").click()
                    panel = page.locator('[data-testid="job-signed-match-evidence"]')
                    expect(panel).to_be_visible()
                    expect(panel).to_contain_text("Saved score: 90")
                    expect(panel).to_contain_text("Signed subtotal: 90")
                    expect(panel.locator('[data-testid="score-reconciliation"]')).to_have_count(0)

                    # Deterministic user-visible order after reload.
                    positives = panel.locator('[data-testid^="positive-factor-"]')
                    expect(positives).to_have_count(2)
                    expect(positives.nth(0)).to_contain_text("Skills")
                    expect(positives.nth(1)).to_contain_text("Ai Intensity")

                    # The signed panel's copy output is the exact deterministic text.
                    panel.locator('[data-testid="copy-breakdown-btn"]').click()
                    self.assertEqual(
                        page.evaluate("window.__mjobsCopiedSignedBreakdown"),
                        expected_text,
                    )
                    self.assertEqual(blocked_writes, [])
                    self.assertEqual(external_requests, [])
                    browser.close()

                database_after = _snapshot(store)
                for table_name in database_before:
                    if table_name == m.profile_job_views.name:
                        continue
                    self.assertEqual(
                        database_after[table_name], database_before[table_name],
                        f"Opening producer evidence must not mutate {table_name}",
                    )
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated producer-evidence API did not stop")

    def test_user_refresh_recomputes_and_renders_approved_preferred_denial(self):
        from unittest.mock import patch
        from workers.tasks import execute_operation
        from services.matching.explainable_breakdown import build_saved_match_breakdown

        with tempfile.TemporaryDirectory(prefix="mjobs-preferred-denial-browser-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'preferred-denial.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = deepcopy(FIXTURE_PROFILES["fixture"])
            original_version = store.save_profile(profile)
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id="denial-employer", name="Synthetic Denial Employer",
                    domain="synthetic.example.test",
                ))
                connection.execute(m.jobs.insert().values(
                    id="denial-job", company_id="denial-employer",
                    requisition="denial-req", title="Preferred Systems Engineer",
                    description="Synthetic job with an explicitly preferred Kubernetes skill.",
                    skills=["Python", "Kubernetes"], location="Remote",
                    remote_type="REMOTE", attributes={
                        "fictional": True,
                        "required_skills": ["Python"],
                        "preferred_skills": ["Kubernetes"],
                        "skill_evidence": "structured_requirements",
                    },
                ))
                # This fixture route binds the synthetic job for readback only;
                # no application-capability or submission evidence is created.
                connection.execute(m.routes.insert().values(
                    id="denial-route", job_id="denial-job",
                    company_id="denial-employer", provider="GREENHOUSE",
                    tenant="preferred-denial-browser", requisition="denial-req",
                    url="https://synthetic.example.test/apply/denial-job",
                ))

            recalculate(store, "fixture", candidate_job_ids=["denial-job"])
            with store.engine.connect() as connection:
                historical = dict(connection.execute(select(m.matches).where(
                    m.matches.c.job_id == "denial-job",
                    m.matches.c.profile_id == "fixture",
                )).mappings().one())
            self.assertEqual(historical["profile_version"], original_version)
            self.assertEqual(historical["score"], 66.67)

            updated_profile = deepcopy(profile)
            updated_profile["facts"].append({
                "id": "fixture-kubernetes-denial",
                "text": "No experience with Kubernetes",
                "kind": "skill", "source": "synthetic-browser-fixture",
                "verified": True, "user_approved": True, "confidence": 95,
            })
            current_version = store.save_profile(updated_profile)
            self.assertNotEqual(current_version, original_version)
            store.engine.dispose()
            store = Store(database_url)

            app = create_app(
                store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]},
                                      daemon=True)
            rescore_requests = []
            worker_results = []
            external_requests = []
            submission_requests = []
            blocked_writes = []

            def local_fixture_route(route):
                request = route.request
                parsed = urlsplit(request.url)
                if parsed.netloc != urlsplit(origin).netloc:
                    external_requests.append(request.url)
                    route.abort()
                elif any(token in parsed.path.lower() for token in (
                    "/submit", "/mock-run", "/applications/submit", "/apply",
                )):
                    submission_requests.append((request.method, request.url))
                    route.abort()
                elif parsed.path == "/matches" and request.method == "POST":
                    rescore_requests.append(request.post_data_json)
                    response = route.fetch()
                    self.assertEqual(response.status, 202, response.text())
                    operation_id = response.json()["operation_id"]
                    with patch.dict("os.environ", MJOBS_DATABASE_URL=database_url,
                                    MJOBS_OPERATION_MODE="FIXTURE",
                                    MJOBS_OUTPUT_DIR=str(root)):
                        outcome = execute_operation(operation_id)
                    worker_results.append(outcome)
                    route.fulfill(response=response)
                elif request.method == "POST" and parsed.path.endswith("/view"):
                    route.continue_()
                elif request.method not in {"GET", "HEAD", "OPTIONS"} and not parsed.path.endswith("/resume-alignment-preview"):
                    blocked_writes.append((request.method, request.url))
                    route.abort()
                else:
                    route.continue_()

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated preferred-denial API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    context.route("**/*", local_fixture_route)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")

                    page.locator(".job-card").filter(
                        has_text="Preferred Systems Engineer",
                    ).click()
                    expect(page.locator(".job-detail")).to_contain_text(
                        "Unscored — select a profile and refresh matches to calculate a score.",
                    )
                    with page.expect_response(lambda response:
                        response.request.method == "POST"
                        and urlsplit(response.url).path == "/matches"
                        and response.status == 202
                    ) as user_rescore:
                        page.get_by_role("button", name="Refresh matches", exact=True).click()
                    self.assertEqual(user_rescore.value.json()["state"], "QUEUED")
                    self.assertEqual(
                        user_rescore.value.request.post_data_json["profile_id"], "fixture",
                    )
                    self.assertEqual(len(worker_results), 1)
                    self.assertEqual(worker_results[0]["status"], "COMPLETED", worker_results[0])
                    self.assertEqual(len(rescore_requests), 1)

                    reopened = Store(database_url)
                    try:
                        saved = reopened.job("denial-job", profile_id="fixture")["match"]
                        self.assertEqual(saved["profile_version"], current_version)
                        self.assertEqual(saved["score"], 63.67)
                        self.assertEqual(saved["components"]["score_before_preferred_denial"], 66.67)
                        self.assertEqual(
                            saved["components"]["preferred_skill_deductions"], [{
                                "canonical_id": "KUBERNETES",
                                "skill": "Kubernetes",
                                "evidence_reason": "EXPLICIT_APPROVED_DENIAL",
                                "requested_points": 3.0,
                                "applied_points": 3.0,
                            }],
                        )
                        breakdown = build_saved_match_breakdown(
                            saved["score"], saved["components"],
                        )
                        self.assertEqual(breakdown["state"], "READY")
                        self.assertEqual(breakdown["total_score"], 63.67)
                        self.assertEqual(breakdown["negative_points_deduction"], 3.0)
                        self.assertEqual(breakdown["negative_factors"][0]["description"],
                                         "Kubernetes preferred skill denial")
                        with reopened.engine.connect() as connection:
                            preserved = connection.execute(select(m.matches).where(
                                m.matches.c.id == historical["id"],
                            )).mappings().one()
                        self.assertEqual(preserved["score"], 66.67)
                        self.assertEqual(preserved["profile_version"], original_version)
                    finally:
                        reopened.engine.dispose()

                    page.locator(".job-card").filter(
                        has_text="Preferred Systems Engineer",
                    ).click()
                    panel = page.locator('[data-testid="job-signed-match-evidence"]')
                    expect(panel).to_be_visible()
                    expect(panel).to_contain_text("Saved score: 63.67")
                    expect(panel).to_contain_text("Signed subtotal: 63.67")
                    positives = panel.locator('[data-testid^="positive-factor-"]')
                    expect(positives).to_have_count(1)
                    expect(positives.nth(0)).to_contain_text("+66.67")
                    negative_rows = panel.locator('[data-testid^="negative-factor-"]')
                    expect(negative_rows).to_have_count(1)
                    negative_row = negative_rows.nth(0)
                    negative_line = negative_row.locator("div.flex.items-center.gap-2")
                    expect(negative_line.locator("span").nth(0)).to_have_text("-3")
                    expect(negative_line.locator("span").nth(1)).to_have_text(
                        "Kubernetes preferred skill denial",
                    )
                    self.assertEqual(blocked_writes, [])
                    self.assertEqual(external_requests, [])
                    self.assertEqual(submission_requests, [])
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated preferred-denial API did not stop")

    def test_seeded_corrupt_contribution_stays_unavailable_control(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-signed-evidence-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'signed-evidence.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            for profile in FIXTURE_PROFILES.values():
                store.save_profile(deepcopy(profile))

            def contribution(dimension, weight, raw_score, weighted, source,
                             evidence_ref=None):
                provenance = {"source": source}
                if evidence_ref is not None:
                    provenance["evidence_ref"] = evidence_ref
                return {
                    "dimension": dimension,
                    "weight": weight,
                    "raw_score": raw_score,
                    "weighted_contribution": weighted,
                    "explanation": "Synthetic persisted contribution.",
                    "provenance": provenance,
                }

            fixture_version = store.profile("fixture")["version"]
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id="signed-employer", name="Signed Synthetic Employer",
                    domain="synthetic.example.test",
                ))
                connection.execute(m.jobs.insert().values(
                    id="signed-job", company_id="signed-employer",
                    requisition="signed-req", title="Signed Match Engineer",
                    description="Synthetic signed evidence role", skills=["Python"],
                    location="Remote", remote_type="REMOTE",
                    attributes={"fictional": True},
                ))
                connection.execute(m.routes.insert().values(
                    id="signed-route", job_id="signed-job",
                    company_id="signed-employer", provider="GREENHOUSE",
                    tenant="synthetic-signed", requisition="signed-req",
                    url="https://signed.example.test/apply/signed-job",
                ))
                # Direct seeding is retained only for a corrupt control: a huge
                # JSON integer contribution is outside the producer contract.
                connection.execute(m.matches.insert().values(
                    id="signed-match", job_id="signed-job", profile_id="fixture",
                    profile_version=fixture_version, score=91.0, missing=[],
                    components={"scoring_contributions": [
                        contribution("skills", 100, 96, 10 ** 400,
                                     "LEGACY_MATCH_BASELINE"),
                    ]},
                ))

            app = create_app(
                store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]},
                                      daemon=True)
            external_requests = []
            blocked_writes = []

            def read_only_fixture_route(route):
                request = route.request
                parsed = urlsplit(request.url)
                if parsed.netloc != urlsplit(origin).netloc:
                    external_requests.append(request.url)
                    route.abort()
                elif request.method not in {"GET", "HEAD", "OPTIONS"} and not (parsed.path.endswith("/view") or parsed.path.endswith("/resume-alignment-preview")):
                    blocked_writes.append((request.method, request.url))
                    route.abort()
                else:
                    route.continue_()

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated signed-evidence API did not start")
                    time.sleep(0.02)
                database_before = _snapshot(store)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    context.route("**/*", read_only_fixture_route)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")

                    page.locator(".job-card").filter(has_text="Signed Match Engineer").click()
                    panel = page.locator('[data-testid="job-signed-match-evidence"]')
                    expect(panel).to_be_visible()
                    # Corrupt persisted evidence is explicit, never invented.
                    expect(panel).to_contain_text("Signed match evidence is unavailable")
                    expect(panel.get_by_role("status")).to_contain_text("The saved score 91/100 is preserved; no factors are inferred.")
                    expect(panel).not_to_contain_text("POSITIVE SIGNED CONTRIBUTIONS")
                    expect(panel).not_to_contain_text("+96")
                    expect(panel).not_to_contain_text("Difference")

                    # Profile isolation: another profile has no saved projection.
                    page.get_by_label("Active profile", exact=True).select_option("other")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("other")
                    other_card = page.locator(".job-card").filter(has_text="Signed Match Engineer")
                    if other_card.count():
                        other_card.click()
                    expect(page.locator('[data-testid="job-signed-match-evidence"]')).to_have_count(0)
                    self.assertEqual(blocked_writes, [])
                    self.assertEqual(external_requests, [])
                    browser.close()

                database_after = _snapshot(store)
                for table_name in database_before:
                    if table_name == m.profile_job_views.name:
                        continue
                    self.assertEqual(
                        database_after[table_name], database_before[table_name],
                        f"Opening signed evidence must not mutate {table_name}",
                    )
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated signed-evidence API did not stop")


if __name__=="__main__":
    unittest.main()
