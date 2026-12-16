"""MJ-REQ-174 PARTIAL: persistence AST and selected offline API evidence only.

Other runtime SQL modules/interprocedural taint and PostgreSQL privileges are
NOT_RUN. This is not whole-requirement or whole-repository certification.
"""
import ast
import base64
import inspect
import json
import re
import textwrap
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

from fastapi.testclient import TestClient
from sqlalchemy import event, select, text

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity


HOSTILE = "雪 café '); DROP TABLE profiles; -- Ω"
OWNER = "owner';--雪"


def dynamic_sql_calls(source, *, allow_model_lock=False):
    """Conservative AST oracle, not a whole-program taint analysis.

    Raw-text sinks require literals; execute/executemany additionally reject
    direct string construction and assigned-name flows within the same scope.
    Unknown execute arguments may be ORM expressions: interprocedural flows are
    deliberately not certified. Aliased sqlalchemy.text is recognized.
"""
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

    def scope(node):
        while node in parents and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node = parents[node]
        return node

    def assigned(name, node):
        return [assignment if isinstance(assignment, ast.AugAssign) else assignment.value
                for assignment in ast.walk(scope(node))
                if isinstance(assignment, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr))
                and any(isinstance(target, ast.Name) and target.id == name
                        for target in (assignment.targets if isinstance(assignment, ast.Assign)
                                       else [assignment.target])) and assignment.value is not None]

    def constructed(value, node, seen=frozenset()):
        if isinstance(value, (ast.JoinedStr, ast.BinOp, ast.AugAssign)):
            return True
        if isinstance(value, ast.NamedExpr):
            return constructed(value.value, node, seen)
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "format":
            return True
        if isinstance(value, ast.Name) and value.id not in seen:
            return any(constructed(item, node, seen | {value.id}) for item in assigned(value.id, node))
        return False
    names = {"text"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "sqlalchemy":
            names.update(alias.asname or alias.name for alias in node.names if alias.name == "text")
    allowed = set()
    expected = ast.dump(ast.parse('f\'LOCK TABLE "{table.name}" IN SHARE MODE\'', mode="eval").body)
    expected_helper = ast.dump(ast.parse(
        'return sorted((table for table in m.metadata.tables.values() if table is not m.workspace_identity), '
        'key=lambda table: table.name)').body[0])
    trusted_import = any(isinstance(node, ast.ImportFrom) and node.module == "packages.persistence"
                         and any(alias.name == "models" and alias.asname == "m" for alias in node.names)
                         for node in tree.body)
    trusted_tables = all(m.metadata.tables.get(table.name) is table and re.fullmatch(r"[a-z_][a-z0-9_]*", table.name)
                         for table in Store._business_tables())
    trusted_class = next((node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Store"), None)
    helper = next((node for node in trusted_class.body if isinstance(node, ast.FunctionDef)
                   and node.name == "_business_tables"), None) if trusted_class else None
    if (allow_model_lock and trusted_import and trusted_tables and helper is not None
            and len(helper.body) == 1 and ast.dump(helper.body[0]) == expected_helper):
        for method in trusted_class.body:
            if isinstance(method, ast.FunctionDef) and method.name == "adopt_legacy_workspace_mode":
                for loop in ast.walk(method):
                    if (isinstance(loop, ast.For) and isinstance(loop.target, ast.Name)
                            and loop.target.id == "table"
                            and ast.dump(loop.iter) == ast.dump(ast.parse("self._business_tables()", mode="eval").body)
                            and len(loop.body) == 1 and isinstance(loop.body[0], ast.Expr)
                            and not any(isinstance(item, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr))
                                        and any(isinstance(target, ast.Name) and target.id in {"table", "m"}
                                                or isinstance(target, ast.Attribute) and
                                                (target.attr == "_business_tables" or
                                                 isinstance(target.value, ast.Name) and target.value.id == "table")
                                                for target in (item.targets if isinstance(item, ast.Assign) else [item.target]))
                                        for item in ast.walk(method))):
                        for call in ast.walk(loop):
                            if isinstance(call, ast.Call) and call.args and ast.dump(call.args[0]) == expected:
                                allowed.add(id(call))
    failures = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        raw_sink = ((isinstance(function, ast.Name) and function.id in names) or
                    (isinstance(function, ast.Attribute) and function.attr in {"text", "exec_driver_sql"}))
        execute_sink = isinstance(function, ast.Attribute) and function.attr in {"execute", "executemany"}
        sink = raw_sink or execute_sink
        if not sink:
            continue
        statement = node.args[0] if node.args else next(
            (kw.value for kw in node.keywords if kw.arg in {"text", "statement"}), None)
        if ((raw_sink and id(node) not in allowed and not
             (isinstance(statement, ast.Constant) and isinstance(statement.value, str)))
                or (execute_sink and constructed(statement, node))):
            failures.append(node.lineno)
    return failures


class ParameterizedSqlStaticTests(unittest.TestCase):
    def test_negative_snippets_are_rejected_and_literal_bound_sql_and_ddl_are_allowed(self):
        for source in (
            'text("SELECT * FROM jobs WHERE title = " + job)',
            'text(f"SELECT {job}")',
            'text("SELECT %s" % job)',
            'connection.exec_driver_sql("DELETE {}".format(job))',
            'query = "SELECT " + job\nconnection.exec_driver_sql(query)',
            'from sqlalchemy import text as sql\nsql(f"SELECT {job}")',
            'connection.exec_driver_sql(statement=f"SELECT {job}")',
            'text(f\'LOCK TABLE "{table.name}" IN SHARE MODE\')',
            'connection.execute(f"SELECT {job}")',
            'connection.execute("SELECT " + job)',
            'query = f"SELECT {job}"\nalias = query\nconnection.execute(alias)',
            'cursor.executemany(f"INSERT INTO {job} VALUES (?)", rows)',
            'cursor.executemany("INSERT " + job, rows)',
            'query = "DELETE " + job\ncursor.executemany(query, rows)',
            'query = "SELECT "\nquery += hostile\nconnection.execute(query)',
            'connection.execute(query := f"SELECT {hostile}")',
            'query = "SELECT "\nquery += hostile\nalias = query\ncursor.executemany(alias, rows)',
            'query = f"SELECT {hostile}"\nconnection.execute(alias := query)',
            '(query := f"SELECT {hostile}")\nalias = query\nconnection.execute(alias)',
            'connection.executemany(query := (alias := f"SELECT {hostile}"), rows)',
        ):
            with self.subTest(source=source):
                self.assertTrue(dynamic_sql_calls(source, allow_model_lock=True))
        for source in (
            'text("SELECT * FROM jobs WHERE title = :title")',
            'connection.execute(text("SELECT :value"), {"value": job})',
            'connection.exec_driver_sql("CREATE TABLE fixture (id INTEGER)")',
            'connection.exec_driver_sql("BEGIN IMMEDIATE")',
        ):
            with self.subTest(source=source):
                self.assertEqual(dynamic_sql_calls(source), [])

    def test_metadata_lock_allowance_rejects_untrusted_tables_reassignment_and_unsafe_identifiers(self):
        source = "from packages.persistence import models as m\n" + textwrap.dedent(inspect.getsource(Store))
        self.assertEqual(dynamic_sql_calls(source, allow_model_lock=True), [])
        for mutated in (
            source.replace("m.metadata.tables.values()", "untrusted_tables"),
            source.replace("for table in self._business_tables():", "for table in supplied_tables:"),
            source.replace("for table in self._business_tables():\n", "for table in self._business_tables():\n                    table = user_input\n"),
            source.replace("for table in self._business_tables():\n", "for table in self._business_tables():\n                    table.name = user_input\n"),
        ):
            with self.subTest(mutation=mutated != source):
                self.assertTrue(dynamic_sql_calls(mutated, allow_model_lock=True))
        table = Store._business_tables()[0]
        with patch.object(table, "name", 'unsafe"; DROP TABLE jobs;--'):
            self.assertTrue(dynamic_sql_calls(source, allow_model_lock=True))

    def test_persistence_sql_sinks_are_literal_or_exact_metadata_lock(self):
        root = Path(__file__).resolve().parents[2] / "packages" / "persistence"
        files = sorted(root.rglob("*.py"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(path=path.name):
                self.assertEqual(dynamic_sql_calls(path.read_text(encoding="utf-8"),
                                                   allow_model_lock=path.name == "store.py"), [])


class DatabaseParameterizationApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-sql-oracle-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'fixture.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(lambda: self.store.engine.dispose())
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.environment = patch.dict("os.environ", {
            "MJOBS_CREDENTIAL_ENCRYPTION_KEY": base64.urlsafe_b64encode(bytes(range(32))).decode(),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                            "redis://127.0.0.1:1/0", operation_mode="PERSONAL"))
        self.addCleanup(lambda: self.client.close())
        for identifier in (OWNER, "sibling"):
            self.ok(self.client.put("/profiles", json={"id": identifier, "name": "Synthetic",
                "email": "fixture@example.test", "facts": [], "answers": []}))
        self.statements = []
        event.listen(self.store.engine, "before_cursor_execute", self.record_statement)
        self.schema = self.schema_snapshot()

    def record_statement(self, connection, cursor, statement, parameters, context, executemany):
        def freeze(value):
            if isinstance(value, dict):
                return {key: freeze(item) for key, item in value.items()}
            if isinstance(value, (tuple, list)):
                return tuple(freeze(item) for item in value)
            return bytes(value) if isinstance(value, memoryview) else value
        self.statements.append((statement, freeze(parameters)))

    @staticmethod
    def parameter_leaves(item):
        leaves = DatabaseParameterizationApiTests.parameter_leaves
        if isinstance(item, dict):
            return [leaf for pair in item.items() for child in pair for leaf in leaves(child)]
        if isinstance(item, (list, tuple)):
            return [leaf for child in item for leaf in leaves(child)]
        if isinstance(item, (bytes, bytearray, memoryview)):
            # Preserve raw bytes and also inspect any JSON/text encoded in them.
            return [bytes(item), *leaves(bytes(item).decode("utf-8", errors="replace"))]
        if isinstance(item, str):
            try:
                decoded = json.loads(item)
            except (ValueError, TypeError):
                return [item]
            if decoded != item:
                return [item, *leaves(decoded)]
        return [item]

    def assert_bound(self, value, statements):
        self.assertFalse(any(value in sql or value.replace("'", "''") in sql for sql, _params in statements))
        self.assertTrue(any(value == parameter for _sql, params in statements
                            for parameter in self.parameter_leaves(params)))

    def assert_absent(self, value, statements):
        variants = (value, value.replace("'", "''"))
        for sql, params in statements:
            self.assertFalse(any(variant in sql for variant in variants))
            for parameter in self.parameter_leaves(params):
                if isinstance(parameter, str):
                    self.assertFalse(any(variant in parameter for variant in variants))
                elif isinstance(parameter, bytes):
                    self.assertFalse(any(variant.encode("utf-8") in parameter for variant in variants))

    def bound_request(self, method, url, *, bound, status=200, absent=(), no_sql=False, **kwargs):
        start = len(self.statements)
        response = self.client.request(method, url, **kwargs)
        delta = self.statements[start:]
        result = self.ok(response, status)
        if no_sql:
            self.assertEqual(delta, [])
        for value in bound:
            self.assert_bound(value, delta)
        for value in absent:
            self.assert_absent(value, delta)
        return result

    def test_binding_oracle_rejects_later_escaped_interpolation_despite_earlier_safe_bind(self):
        self.statements.append(("SELECT ?", (HOSTILE,)))
        start = len(self.statements)
        escaped = HOSTILE.replace("'", "''")
        self.statements.append((f"SELECT '{escaped}'", ()))
        with self.assertRaises(AssertionError):
            self.assert_bound(HOSTILE, self.statements[start:])
        # Even an unrelated safe bind in the same operation must not excuse SQL literals.
        with self.assertRaises(AssertionError):
            self.assert_bound(HOSTILE, self.statements)
        with self.assertRaises(AssertionError):
            self.assert_bound(HOSTILE, [("SELECT 1", ())])
        for later_sql in (f"SELECT '{escaped}'", "SELECT 1"):
            with self.subTest(later_sql=later_sql):
                self.statements[:] = [("SELECT ?", (HOSTILE,))]

                def interpolated_request(*args, **kwargs):
                    self.statements.append((later_sql, ()))
                    response = Mock(status_code=200, text="{}")
                    response.json.return_value = {}
                    return response

                with patch.object(self.client, "request", side_effect=interpolated_request):
                    with self.assertRaises(AssertionError):
                        self.bound_request("GET", "/synthetic-oracle", bound=(HOSTILE,))

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def test_absence_oracle_rejects_parameter_leaks_in_the_current_request(self):
        for parameters in (
            (HOSTILE,), [("safe",), (HOSTILE,)], {"nested": [HOSTILE]},
            {HOSTILE: "value"}, (json.dumps({"nested": [HOSTILE]}),),
            (json.dumps(HOSTILE),), (HOSTILE.encode("utf-8"),),
            (HOSTILE.replace("'", "''"),),
        ):
            with self.subTest(parameters=parameters):
                self.statements[:] = [("SELECT ?", ("earlier safe",))]

                def leaking_request(*args, **kwargs):
                    self.statements.append(("SELECT ?", parameters))
                    response = Mock(status_code=200, text="{}")
                    response.json.return_value = {}
                    return response

                with patch.object(self.client, "request", side_effect=leaking_request):
                    with self.assertRaises(AssertionError):
                        self.bound_request("GET", "/synthetic-absence", bound=(), absent=(HOSTILE,))

    def test_validation_rejection_requires_no_sql_even_without_hostile_values(self):
        self.statements[:] = [("SELECT ?", (HOSTILE,))]

        def rejected_request(*args, **kwargs):
            self.statements.append(("SELECT 1", ()))
            response = Mock(status_code=422, text="{}")
            response.json.return_value = {}
            return response

        with patch.object(self.client, "request", side_effect=rejected_request):
            with self.assertRaises(AssertionError):
                self.bound_request("DELETE", "/synthetic-rejected", bound=(),
                                   absent=(HOSTILE,), status=422, no_sql=True)

    def schema_snapshot(self):
        with self.store.engine.connect() as connection:
            return list(connection.execute(text(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")))

    def audit_snapshot(self):
        with self.store.engine.connect() as connection:
            return {row["id"]: dict(row) for row in connection.execute(select(m.audit)).mappings()}

    def test_job_text_search_and_filters_remain_data_with_schema_and_audit_intact(self):
        before_audit = self.audit_snapshot()
        created = []
        for index, title in enumerate((HOSTILE, "Ordinary sibling role")):
            result = self.bound_request("POST", "/jobs/manual", bound=(OWNER, title), status=201, json={
                "profile_id": OWNER, "request_id": f"capture-{index}", "title": title,
                "company": f"Synthetic Employer {index}", "description": title,
                "location": "Remote", "reference_url": f"https://example.invalid/job/{index}",
            })
            created.append(result["job"]["id"])
        read = self.bound_request("GET", f"/jobs/{created[0]}", bound=(OWNER,), params={"profile_id": OWNER})
        self.assertEqual(read["title"], HOSTILE)
        self.assertEqual(read["description"], HOSTILE)
        for field in ("q", "title"):
            found = self.bound_request("GET", "/jobs", bound=(OWNER, HOSTILE), params={"profile_id": OWNER, field: HOSTILE})
            self.assertEqual([job["id"] for job in found["jobs"]], [created[0]])
        for field in ("q", "title", "company", "location"):
            found = self.bound_request("GET", "/jobs", bound=(OWNER, "' OR 1=1 --"),
                                       params={"profile_id": OWNER, field: "' OR 1=1 --"})
            self.assertEqual(found["jobs"], [])
        self.assertEqual(self.store.count("canonical_jobs"), 2)
        self.assertEqual(self.schema_snapshot(), self.schema)
        after_audit = self.audit_snapshot()
        for identifier, row in before_audit.items():
            self.assertEqual(after_audit[identifier], row)
        captures = [row for key, row in after_audit.items() if key not in before_audit
                    and row["action"] == "MANUAL_JOB_CAPTURED"]
        self.assertEqual({row["entity_id"] for row in captures}, set(created))
        self.assertEqual(len(captures), 2)
        # #113 (MJ-REQ-112) also records JOB_DISCOVERED per capture. MATCH_SCORED is written only
        # when the match explanation score is finite and numeric, which this fixture does not produce.
        new_actions = sorted(row["action"] for key, row in after_audit.items() if key not in before_audit)
        self.assertEqual(new_actions, sorted(["MANUAL_JOB_CAPTURED", "JOB_DISCOVERED"] * 2))
        self.assertTrue(all(row["payload"]["source"] == "MANUAL_USER_ENTRY" for row in captures))
        with self.store.engine.connect() as connection:
            provenance = connection.execute(select(m.source_candidate_observations)).mappings().all()
        self.assertEqual({(row["profile_id"], row["job_id"]) for row in provenance},
                         {(OWNER, job_id) for job_id in created})
        self.assertEqual(len(provenance), 2)
        # Jobs are shared canonical records; private tracking is profile-scoped.
        tracking = f"/profiles/{quote(OWNER, safe='')}/jobs/{created[0]}/tracking"
        sibling_tracking = f"/profiles/sibling/jobs/{created[0]}/tracking"
        untouched = self.ok(self.client.get(sibling_tracking))
        before_tracking_audit = self.audit_snapshot()
        self.bound_request("POST", tracking + "/notes", bound=(OWNER, HOSTILE), status=201,
                           absent=("note';--",), json={"text": HOSTILE, "request_id": "note';--"})
        self.bound_request("PUT", tracking + "/disposition", bound=(OWNER,), absent=("save';--",),
                           json={"disposition": "SAVED", "request_id": "save';--"})
        self.assertEqual(self.ok(self.client.get(sibling_tracking)), untouched)
        sibling_job = self.ok(self.client.get(f"/jobs/{created[0]}", params={"profile_id": "sibling"}))
        self.assertEqual(sibling_job["tracking"], untouched)
        for field in ("q", "title"):
            visible = self.bound_request("GET", "/jobs", bound=(HOSTILE,), params={"profile_id": "sibling", field: HOSTILE})
            self.assertEqual([job["id"] for job in visible["jobs"]], [created[0]])
            self.assertTrue(all("notes" not in job["tracking"] for job in visible["jobs"]))
            self.assertTrue(all(job["tracking"]["disposition"] == "ACTIVE" for job in visible["jobs"]))
        new_tracking = [row for key, row in self.audit_snapshot().items() if key not in before_tracking_audit]
        self.assertEqual({row["action"] for row in new_tracking}, {"JOB_NOTE", "JOB_DISPOSITION"})
        self.assertEqual(len(new_tracking), 2)
        for row in new_tracking:
            self.assertEqual(row["entity_id"], identity("job-tracking", OWNER, created[0]))
            self.assertNotEqual(row["entity_id"], identity("job-tracking", "sibling", created[0]))

    def test_profile_update_saved_search_ownership_and_credential_delete_are_scoped(self):
        before_audit = self.audit_snapshot()
        owner_url = "/profiles/" + quote(OWNER, safe="")
        sibling = self.ok(self.client.get("/profiles/sibling"))
        profile = self.bound_request("GET", owner_url, bound=(OWNER,))
        fact = {"id": "fact';--雪", "text": HOSTILE, "source": "synthetic",
                "verified": True, "user_approved": True, "confidence": 100}
        self.bound_request("PUT", "/profiles", bound=(OWNER, HOSTILE, fact["id"]), json={"id": OWNER, "name": HOSTILE,
            "email": "fixture@example.test", "facts": [fact], "answers": [],
            "expected_version": profile["version"]})
        self.assertEqual(self.bound_request("GET", owner_url, bound=(OWNER,))["facts"][0]["text"], HOSTILE)
        search = {"id": "search';--雪", "profile_id": OWNER, "name": HOSTILE,
                  "include_titles": [HOSTILE], "excluded_keywords": ["' OR 1=1 --"]}
        self.bound_request("PUT", "/search-profiles", bound=(OWNER, HOSTILE, search["id"], "' OR 1=1 --"), json=search)
        saved = self.bound_request("GET", "/search-profiles/" + quote(search["id"], safe=""), bound=(search["id"],))
        self.assertEqual(saved["name"], HOSTILE)
        self.assertEqual(saved["criteria"]["include_titles"], [HOSTILE])
        self.bound_request("PUT", "/search-profiles", bound=(search["id"],), absent=(HOSTILE,),
                           status=409, json={**search, "profile_id": "sibling"})
        self.assertEqual(self.bound_request("GET", "/search-profiles/" + quote(search["id"], safe=""),
                                            bound=(search["id"],)), saved)
        self.assertEqual(self.ok(self.client.get("/search-profiles", params={"profile_id": "sibling"}))["search_profiles"], [])
        for url in (owner_url, "/profiles/sibling"):
            # Secret is encrypted before SQL; the exact profile key, not plaintext, is bound.
            self.bound_request("PUT", url + "/provider-credentials/openai",
                               bound=(OWNER if url == owner_url else "sibling",),
                               absent=(HOSTILE,), json={"secret": HOSTILE})
        with self.store.engine.connect() as connection:
            sibling_credential = dict(connection.execute(select(m.provider_credentials).where(
                m.provider_credentials.c.profile_id == "sibling")).mappings().one())
        self.bound_request("DELETE", owner_url + "/provider-credentials/" + quote("openai' OR 1=1 --", safe=""),
                           bound=(), absent=(OWNER, "openai' OR 1=1 --"), status=422, no_sql=True)
        self.assertEqual(self.store.count(m.provider_credentials.name), 2)
        self.bound_request("DELETE", owner_url + "/provider-credentials/openai", bound=(OWNER,))
        self.assertEqual(self.store.count(m.provider_credentials.name), 1)
        with self.store.engine.connect() as connection:
            self.assertEqual(dict(connection.execute(select(m.provider_credentials)).mappings().one()),
                             sibling_credential)
        self.assertEqual(len(self.ok(self.client.get("/profiles/sibling/provider-credentials"))["credentials"]), 1)
        self.assertEqual(self.ok(self.client.get("/profiles/sibling")), sibling)
        self.assertEqual(self.schema_snapshot(), self.schema)
        self.assertEqual(self.store.count(m.profiles.name), 2)
        after_audit = self.audit_snapshot()
        for identifier, row in before_audit.items():
            self.assertEqual(after_audit[identifier], row)
        changes = [row for key, row in after_audit.items() if key not in before_audit]
        self.assertCountEqual([(row["action"], row["entity_id"]) for row in changes],
                              [("PROFILE_SAVED", OWNER), ("SEARCH_PROFILE_SAVED", search["id"])])
        search_event = next(row for row in changes if row["action"] == "SEARCH_PROFILE_SAVED")
        self.assertEqual(search_event["payload"], {"profile_id": OWNER, "enabled": True, "source_count": 0})
        # Reopen the actual database rather than trusting response serialization.
        reopened = Store(self.url)
        try:
            self.assertEqual(reopened.profile(OWNER)["name"], HOSTILE)
            self.assertEqual(reopened.profile(OWNER)["facts"][0]["text"], HOSTILE)
            self.assertEqual(reopened.provider_credentials(OWNER), [])
            self.assertEqual(len(reopened.provider_credentials("sibling")), 1)
        finally:
            reopened.engine.dispose()
