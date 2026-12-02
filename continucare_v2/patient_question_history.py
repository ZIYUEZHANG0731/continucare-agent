"""Read the signed questions opened by this patient in the current invitation."""

from .pilot_store import PilotStore

PAGE_SIZE = 5
HISTORY_ROWS = """
    SELECT d.revision,d.answer_sequence,ask.detail AS question,ask.occurred_at AS asked_at,
           answer.detail AS reply,answer.occurred_at AS signed_at,answer.actor AS role,author.label AS author
    FROM followup_question_history_opens d
    JOIN actions answer ON answer.visit_id=d.visit_id AND answer.revision=d.revision
        AND answer.sequence=d.answer_sequence AND answer.action='answer' AND answer.actor IN ('doctor','nurse')
    JOIN accounts author ON author.id=answer.actor_id
    JOIN actions ask ON ask.visit_id=d.visit_id AND ask.revision=d.revision AND ask.actor_id=d.patient_id
        AND ask.sequence=(SELECT q.sequence FROM actions q WHERE q.visit_id=d.visit_id
            AND q.revision=d.revision AND q.sequence<d.answer_sequence AND q.action='ask'
            ORDER BY q.sequence DESC LIMIT 1)
    LEFT JOIN hospital_plan_sources h ON h.visit_id=d.visit_id AND h.revision=d.revision
    WHERE d.visit_id=:visit AND d.patient_id=:patient AND d.invitation_id=:invitation
      AND d.revision<:revision AND (d.revision,d.answer_sequence)<(:before_revision,:before_answer)
      AND ((:subject IS NULL AND h.visit_id IS NULL) OR (h.namespace=:namespace AND h.subject=:subject))
    ORDER BY d.revision DESC,d.answer_sequence DESC LIMIT :limit
"""


def read_patient_question_history(
    store: PilotStore, token: str, visit: str, revision: int, before: tuple[int, int] | None, namespace: str,
    receipt_scope: str,
) -> dict:
    with store.tx() as db:
        actor = store._actor(db, token, "patient")
        row = store._visit(db, actor, visit)
        store._plan_open(row, revision)
        store._require_patient_receipt_scope(db, actor["id"], visit, receipt_scope)
        scope = store._question_history_scope(db, row, namespace)
        if scope is None:
            return {"entries": [], "before": None}
        invitation, subject = scope
        before_revision, before_answer = before or (revision, 0)
        rows = db.execute(
            HISTORY_ROWS,
            {"visit": visit, "patient": actor["id"], "invitation": invitation, "subject": subject,
             "namespace": namespace, "revision": revision, "before_revision": before_revision, "before_answer": before_answer,
             "limit": PAGE_SIZE + 1},
        ).fetchall()
        next_page = None
        if len(rows) > PAGE_SIZE:
            last = rows[PAGE_SIZE - 1]
            next_page = f"{last['revision']}:{last['answer_sequence']}"
        entries = []
        for item in rows[:PAGE_SIZE]:
            entry = dict(item)
            entry.pop("answer_sequence")
            entries.append(entry)
        return {"entries": entries, "before": next_page}
