"""Print a bounded fictional Remote Rocketship sandbox preview."""
import argparse
import json
import os
import re
import sys

from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import source_adapter


def _display(value, limit=200):
    # Strip terminal controls and collapse whitespace before rendering provider text.
    return re.sub(r"\s+", " ", "".join(
        char for char in value if char.isprintable()
    )).strip()[:limit]


def run_preview(*, transport=None, environ=None, stdout=None):
    env = os.environ if environ is None else environ
    output = sys.stdout if stdout is None else stdout
    if env.get("RR_API_KEY"):
        raise SourceError("SOURCE_CREDENTIALS_UNSUPPORTED")
    adapter = source_adapter(
        {"provider": "remoterocketship", "sandbox_preview": True},
        transport=transport,
    )
    batch = adapter.search()
    result = {
        "provider": "Remote Rocketship",
        "scope": "fictional sandbox preview only",
        "count": len(batch.items),
        "jobs": [
            {"title": _display(item.raw["roleTitle"]),
             "company": _display(item.company.name)}
            for item in batch.items
        ],
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")), file=output)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sandbox-preview", action="store_true",
                        help="explicitly request the provider's fictional no-key sandbox")
    args = parser.parse_args(argv)
    if not args.sandbox_preview:
        parser.error("--sandbox-preview is required; live searches are not implemented")
    try:
        return run_preview()
    except SourceError as exc:
        print(exc.code, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
