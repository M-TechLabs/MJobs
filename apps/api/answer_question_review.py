"""Exclude retired ordinary-question marks from owner-facing profile responses."""


def public_profile(profile: dict) -> dict:
    data = dict(profile)
    preferences = data.get("preferences")
    if isinstance(preferences, dict):
        prefs = dict(preferences)
        prefs.pop("reviewed_ordinary_questions", None)
        prefs.pop("reviewed_ordinary_question_proofs", None)
        data["preferences"] = prefs
    return data
