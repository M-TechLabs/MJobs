"""Explicit answer reviews by the synthetic fixture applicant used by local checks.

Saved answers never fill an application until the user reviews them for it, so
the fictional applicant reviews each one too. Never use this with real data.
"""


def review_synthetic_application(call, settle, profile_id, application_id):
    """Review each question that stops a non-submitting run, as a user would.

    ``call(method, path, **kwargs)`` performs one public API request and
    ``settle(operation_id)`` returns the operation once it reaches a final state.
    Ends when the dry run completes with every saved answer reviewed.
    """
    path = f"/profiles/{profile_id}/applications/{application_id}"
    run = call("POST", path + "/mock-run", json={"submit": False})
    reviewed = set()
    while True:
        operation = settle(run["operation_id"])
        if operation["state"] == "COMPLETED":
            return sorted(reviewed)
        preflight = call("GET", path).get("question_preflight") or {}
        waiting = [row["question_id"] for row in preflight.get("missing", [])
                   if isinstance(row, dict) and isinstance(row.get("question_id"), str)]
        pending = [question_id for question_id in waiting if question_id not in reviewed]
        if not pending or len(pending) > 20:
            raise RuntimeError("Synthetic application stopped for another reason: "
                               + str(operation.get("error")) + "; preflight="
                               + str(preflight.get("reason")) + "; waiting="
                               + repr(waiting))
        question_id = pending[0]
        review = call("GET", f"{path}/answer-review-resumes/questions/{question_id}")
        run = call("POST", path + "/answer-review-resumes", json={
            "request_id": "synthetic-review-" + question_id,
            "question_id": question_id,
            "question_fingerprint": review["question"]["fingerprint"],
            "form_fingerprint": review["form_fingerprint"],
            # The fixture applicant saves each answer under its question's ID.
            "answer_id": question_id,
            "expected_profile_version": review["profile_version"],
        })
        reviewed.add(question_id)


def record_synthetic_application_reviews(store, profile_id, application_id, questionnaire):
    """Record explicit per-application review for every fixture questionnaire answer."""
    from services.applications.answer_review_gate import record_application_answer_review
    from services.applications.preflight import questionnaire_fingerprint

    fingerprint = questionnaire_fingerprint(questionnaire)
    profile = store.profile(profile_id)
    for question in questionnaire.get("questions", []):
        if not isinstance(question, dict):
            continue
        question_id = question.get("id")
        label = question.get("label")
        requirements = question.get("requirements")
        answer_ids = (requirements.get("answer_ids", [])
                      if isinstance(requirements, dict)
                      and isinstance(requirements.get("answer_ids"), list) else [])
        if not isinstance(question_id, str) or not isinstance(label, str):
            continue
        for answer in profile.get("answers", []):
            if not isinstance(answer, dict):
                continue
            saved = answer.get("question")
            matches = (
                (isinstance(saved, str) and saved.strip()
                 and " ".join(saved.split()).casefold() == " ".join(label.split()).casefold())
                or answer.get("id") in answer_ids
                or (answer.get("id") == question_id and saved is None)
            )
            if not matches or answer.get("verified") is not True or answer.get("user_approved") is not True:
                continue
            try:
                record_application_answer_review(
                    store, profile_id, application_id,
                    question_id=question_id, question=label,
                    answer_id=answer["id"], metadata_fingerprint=fingerprint,
                )
            except ValueError:
                continue
