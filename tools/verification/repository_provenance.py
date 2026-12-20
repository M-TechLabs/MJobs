"""Repository identities accepted in stored MJobs evidence."""

# The 2026-12-19 organization transfer redirects the old GitHub URLs.
# Accept that slug only in historical provenance, never in live trust checks.
HISTORICAL_REPO_SLUGS = ("M-TechLabs/MJobs", "MulattoTech/MJobs")
GITHUB_PROVENANCE_ROOTS = tuple(f"https://github.com/{slug}/" for slug in HISTORICAL_REPO_SLUGS)
