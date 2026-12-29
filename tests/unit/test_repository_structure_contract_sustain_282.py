"""Static repository-layout and import-boundary contract (MJ-REQ-281)."""
import json
from pathlib import Path, PurePosixPath
import re
import subprocess


ROOT = Path(__file__).resolve().parents[2]
REQUIRED_ROOTS = (
    "apps/web",
    "apps/api",
    "workers",
    "services",
    "packages",
    "tests",
    "docs",
    "infra",
    "cli",
    "tools",
)
IMPORTABLE_BOUNDARIES = (
    "apps.api.main",
    "workers.tasks",
    "services.matching.components",
    "packages.persistence.store",
    "cli.init_env",
    "tools.ci.check_repository",
)
DOCUMENTATION = (
    "README.md",
    "AGENTS.md",
    "CODEX_START.md",
    "CONTRIBUTING.md",
    "docs/INSTALLATION.md",
    "docs/DEVELOPMENT.md",
    "docs/ARCHITECTURE.md",
    "docs/USER_TESTING.md",
)
DOCUMENTED_MODULE = re.compile(
    r"\bpython\s+-m\s+((?:cli|tools|apps|workers|services|packages)"
    r"(?:\.[A-Za-z_]\w*)+)"
)
SOURCE_SUFFIXES = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".css", ".scss", ".html", ".sh", ".ps1", ".bat", ".cmd", ".sql",
}
GENERATED_OR_PRIVATE_COMPONENTS = {
    ".cache", ".pytest_cache", ".worktrees", "__pycache__", "_generated",
    "__generated__", "build", "cache", "coverage", "dist", "generated",
    "node_modules", "outputs", "private-output", "private-outputs",
    "private_output", "private_outputs", "runtime-data", ".venv", "venv",
}
WEB_IMPORT = re.compile(
    r"\b(?:from\s*|import\s*\(?\s*|require\s*\()\s*['\"]([^'\"]+)['\"]"
)
PRIVATE_RUNTIME_PREFIXES = (
    "apps/api",
    "services",
    "workers",
    "packages/domain",
    "packages/persistence",
)


def _resolve_module_path(root, module):
    """Resolve a Python module to source without importing or executing it."""
    if not isinstance(module, str) or not re.fullmatch(
        r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", module
    ):
        return None
    stem = root.joinpath(*module.split("."))
    module_file = stem.with_suffix(".py")
    if module_file.is_file():
        return module_file
    for entry in (stem / "__main__.py", stem / "__init__.py"):
        if entry.is_file():
            return entry
    return None


def _tracked_paths(root):
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        check=True,
    )
    return [item for item in result.stdout.decode("utf-8").split("\0") if item]


def _source_path_violations(paths):
    violations = []
    forbidden = {part.casefold() for part in GENERATED_OR_PRIVATE_COMPONENTS}
    for value in paths:
        path = PurePosixPath(value.replace("\\", "/"))
        if path.suffix.casefold() not in SOURCE_SUFFIXES:
            continue
        if any(part.casefold() in forbidden for part in path.parts):
            violations.append(value)
    return violations


def _private_web_import(web_root, source_file, specifier):
    """Return true for imports that cross from web code into backend runtime."""
    if specifier.startswith("."):
        resolved = (source_file.parent / specifier).resolve()
        repo_root = web_root.parent.parent
        public_contracts = (
            (repo_root / "contracts" / "semantic_field_taxonomy.v1.json").resolve(),
            (repo_root / "contracts" / "legal_question_classifier.v1.json").resolve(),
        )
        if any(resolved == contract and contract.is_file() for contract in public_contracts):
            return False
        shared_test_fixture = (
            repo_root / "tests" / "fixtures" / "legal_question_sensitivity.json"
        ).resolve()
        if (
            resolved == shared_test_fixture
            and shared_test_fixture.is_file()
            and source_file.name.endswith((".test.ts", ".test.tsx"))
        ):
            return False
        return not resolved.is_relative_to(web_root.resolve())

    normalized = specifier.replace("\\", "/")
    dotted = normalized.replace("/", ".")
    return any(
        normalized == prefix
        or normalized.startswith(prefix + "/")
        or dotted == prefix.replace("/", ".")
        or dotted.startswith(prefix.replace("/", ".") + ".")
        for prefix in PRIVATE_RUNTIME_PREFIXES
    )


def test_repository_roots_and_importable_boundaries_are_present():
    missing_roots = [name for name in REQUIRED_ROOTS if not (ROOT / name).is_dir()]
    assert missing_roots == []

    unresolved = [
        module for module in IMPORTABLE_BOUNDARIES
        if _resolve_module_path(ROOT, module) is None
    ]
    assert unresolved == []

    web_package = json.loads((ROOT / "apps/web/package.json").read_text("utf-8"))
    assert web_package["private"] is True
    assert {"build", "test"} <= set(web_package["scripts"])


def test_documented_python_entrypoints_resolve_without_running_them():
    modules = set()
    for name in DOCUMENTATION:
        text = (ROOT / name).read_text("utf-8")
        modules.update(DOCUMENTED_MODULE.findall(text))

    expected = {
        "tools.agent_context",
        "tools.verification.catalogue",
        "tools.verification.progress",
        "tools.verification.progress_dashboard",
    }
    assert expected <= modules
    unresolved = [
        module for module in sorted(modules)
        if _resolve_module_path(ROOT, module) is None
    ]
    assert unresolved == []


def test_tracked_source_does_not_live_in_generated_cache_or_private_output():
    assert _source_path_violations(_tracked_paths(ROOT)) == []


def test_source_path_policy_rejects_generated_cache_and_private_output_examples():
    paths = [
        "services/matching/components.py",
        "outputs/private-report.py",
        "apps/web/node_modules/vendor/index.js",
        "tools/__pycache__/entrypoint.pyc",
        "packages/domain/generated/schema.ts",
        "apps/web/src/app.tsx",
    ]

    assert _source_path_violations(paths) == [
        "outputs/private-report.py",
        "apps/web/node_modules/vendor/index.js",
        "packages/domain/generated/schema.ts",
    ]


def test_web_sources_do_not_import_private_runtime_or_escape_web_root():
    web_root = ROOT / "apps/web"
    violations = []
    for relative in _tracked_paths(ROOT):
        path = PurePosixPath(relative)
        if not relative.startswith("apps/web/") or path.suffix.casefold() not in SOURCE_SUFFIXES:
            continue
        source = ROOT.joinpath(*path.parts)
        for specifier in WEB_IMPORT.findall(source.read_text("utf-8")):
            if _private_web_import(web_root, source, specifier):
                violations.append((relative, specifier))

    assert violations == []


def test_web_import_boundary_rejects_backend_paths_and_allows_web_or_public_modules():
    web_root = ROOT / "apps" / "web"
    source = web_root / "src" / "component.tsx"

    assert _private_web_import(web_root, source, "../../../services/answers/review")
    assert _private_web_import(web_root, source, "workers.tasks")
    assert _private_web_import(web_root, source, "packages/persistence/store")
    assert not _private_web_import(web_root, source, "./component-utils")
    assert not _private_web_import(web_root, source, "react")
    assert not _private_web_import(web_root, source, "../../../contracts/semantic_field_taxonomy.v1.json")
    assert not _private_web_import(web_root, source, "../../../contracts/legal_question_classifier.v1.json")
    assert _private_web_import(web_root, source, "../../../services/semantic_field_taxonomy.v1.json")
    assert _private_web_import(web_root, source, "../../../services/answers/legal_question_classifier.json")
    assert _private_web_import(web_root, source, "../../../tests/fixtures/legal_question_sensitivity.json")
    test_source = web_root / "src" / "answer-matching.test.ts"
    assert not _private_web_import(web_root, test_source, "../../../tests/fixtures/legal_question_sensitivity.json")
