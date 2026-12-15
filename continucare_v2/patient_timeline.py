"""Read patient-visible milestones for one authorized visit, without recording opens."""

import hashlib
import json
import sqlite3

from .patient_plan_history import HISTORY_LIMIT as PLAN_HISTORY_LIMIT
from .patient_plan_history import _access_cycle
from .pilot_cadence import REPLY_HISTORY_PAGE_SIZE, SIGNED_REPLIES
from .pilot_store import PilotStore
from .previsit_continuity import HISTORY_LIMIT as PREVISIT_HISTORY_LIMIT
from .store import WorkflowError

TIMELINE_LIMIT = 30
TRENDS = {"better": "好些了", "same": "差不多", "worse": "变重了", "unsure": "说不清"}

EVENTS = """
WITH authorized_revisions AS (
    SELECT p.revision FROM plans p
    LEFT JOIN hospital_plan_sources h ON h.visit_id=p.visit_id AND h.revision=p.revision
    WHERE p.visit_id=:visit AND p.revision<=:revision
      AND ((:subject IS NULL AND h.visit_id IS NULL) OR (h.namespace=:namespace AND h.subject=:subject))
), patient_reports AS (
    SELECT f.id,f.revision,f.body,f.at,f.trend,x.checkin_id IS NOT NULL AS followup,(
        SELECT c.id FROM followup_checkin_amendments c WHERE c.checkin_id=f.id ORDER BY c.sequence DESC LIMIT 1
    ) AS last_amendment
    FROM followup_checkins f JOIN authorized_revisions p ON p.revision=f.revision
    LEFT JOIN followup_checkin_reply_context x ON x.checkin_id=f.id
    WHERE f.visit_id=:visit AND f.by_patient=:patient
), report_work AS (
    SELECT f.id || ':' AS key,r.at,'review' AS action,0 AS corrected,f.last_amendment IS NULL AS current
    FROM patient_reports f JOIN followup_checkin_reviews r ON r.checkin_id=f.id
    WHERE NOT EXISTS (SELECT 1 FROM followup_checkin_referrals q
        WHERE q.checkin_id=f.id AND q.at=r.at AND q.nurse_id=r.nurse_id)
    UNION ALL
    SELECT f.id || ':',q.at,'refer',0,f.last_amendment IS NULL
    FROM patient_reports f JOIN followup_checkin_referrals q ON q.checkin_id=f.id
    UNION ALL
    SELECT f.id || ':' || c.id,a.at,a.kind,1,f.last_amendment=c.id
    FROM patient_reports f JOIN followup_checkin_amendments c ON c.checkin_id=f.id AND c.by_patient=:patient
    JOIN followup_amendment_actions a ON a.amendment_id=c.id AND a.kind IN ('review','refer')
), authorized_answers AS (
    SELECT answer.request_id AS key,answer.detail AS body,answer.occurred_at AS at,author.label AS author,
           answer.actor AS role,answer.revision,ask.request_id AS question_key,
           ask.detail AS question,ask.occurred_at AS asked_at
    FROM actions answer JOIN authorized_revisions p ON p.revision=answer.revision
    JOIN accounts author ON author.id=answer.actor_id
    JOIN actions ask ON ask.visit_id=answer.visit_id AND ask.revision=answer.revision
        AND ask.action='ask' AND ask.actor_id=:patient AND ask.sequence=(
            SELECT q.sequence FROM actions q WHERE q.visit_id=answer.visit_id AND q.revision=answer.revision
                AND q.action='ask' AND q.sequence<answer.sequence ORDER BY q.sequence DESC LIMIT 1)
    LEFT JOIN followup_question_history_opens receipt ON receipt.visit_id=answer.visit_id
        AND receipt.revision=answer.revision AND receipt.answer_sequence=answer.sequence
        AND receipt.patient_id=:patient AND receipt.invitation_id=:invitation
    WHERE answer.visit_id=:visit AND answer.action='answer'
      AND (answer.actor IN ('doctor','nurse') OR (NOT :team AND answer.actor='coordinator'))
      AND (answer.revision=:revision OR receipt.opened_at IS NOT NULL)
), previous_plans AS (
    SELECT p.revision,p.appointment,p.published_at FROM followup_plan_displays d
    JOIN plans p ON p.visit_id=d.visit_id AND p.revision=d.revision
    JOIN authorized_revisions allowed ON allowed.revision=p.revision
    WHERE d.visit_id=:visit AND d.patient_id=:patient AND d.access_cycle=:cycle AND p.revision<:revision
    ORDER BY p.revision DESC LIMIT :plan_history_limit
), latest_round AS (
    SELECT r.id,r.specialty,e.operation FROM previsit_rounds r
    JOIN orthopedic_round_events e ON e.round_id=r.id
    WHERE r.visit_id=:visit ORDER BY r.sequence DESC,e.version DESC LIMIT 1
), signed_rounds AS (
    SELECT r.id,e.payload,e.revision FROM previsit_rounds r
    JOIN orthopedic_round_events e ON e.round_id=r.id AND e.operation='sign'
    JOIN latest_round latest ON latest.specialty=r.specialty
    WHERE r.visit_id=:visit ORDER BY r.sequence DESC LIMIT
        :previsit_history_limit + coalesce((SELECT operation='sign' FROM latest_round),0)
), cadence_replies AS (
    """ + SIGNED_REPLIES + """
), cadence_versions AS (
    SELECT s.id,count(e.day) AS evidence,count(v.action_id) AS known,
           sum(e.day IS NOT NULL AND f.id IS NULL) AS hidden,
           sum(v.action_id IS NOT NULL AND v.amendment_id IS NOT f.last_amendment) AS obsolete
    FROM cadence_replies s LEFT JOIN followup_cadence_evidence e ON e.task_id=s.task_id
    LEFT JOIN patient_reports f ON f.id=e.checkin_id
    LEFT JOIN followup_cadence_review_snapshots v ON v.action_id=s.id AND v.day=e.day
    GROUP BY s.id
), events(kind,key,at,title,source,text,status,trend) AS (
    SELECT 'report',f.id,f.at,CASE WHEN f.followup THEN '补充说明' ELSE '提交近况' END,'患者原文',f.body,
           CASE WHEN f.last_amendment IS NULL THEN 'current' ELSE 'obsolete' END,CASE WHEN NOT f.followup THEN f.trend END
    FROM patient_reports f
    UNION ALL
    SELECT 'correction',c.id,c.at,CASE WHEN f.followup THEN '更正补充说明' ELSE '更正近况' END,'患者原文',c.body,
           CASE WHEN f.last_amendment=c.id THEN 'current' ELSE 'obsolete' END,CASE WHEN NOT f.followup THEN c.trend END
    FROM patient_reports f JOIN followup_checkin_amendments c ON c.checkin_id=f.id AND c.by_patient=:patient
    UNION ALL
    SELECT CASE action WHEN 'review' THEN 'report_review' ELSE 'report_referral' END,key,at,
           CASE WHEN corrected AND action='review' THEN '更正已核对'
                WHEN corrected THEN '更正已转交医生'
                WHEN action='review' THEN '原近况已核对' ELSE '原近况已转交医生' END,
           CASE action WHEN 'review' THEN '随访团队' ELSE '随访护士' END,
           CASE action WHEN 'review' THEN '随访团队已核对这次提交。' ELSE '已转给负责医生核对。' END,
           CASE WHEN current THEN 'current' ELSE 'obsolete' END,NULL
    FROM report_work
    UNION ALL
    -- A doctor can answer a retained report or trend after a plan change. These signatures have
    -- no plan revision, so older work needs a signature strictly after the new publication.
    SELECT 'reply',s.checkin || ':' || coalesce(s.amendment,''),s.at,
           CASE WHEN s.amendment IS NULL THEN '近况署名回复' ELSE '更正署名回复' END,
           '医生 · ' || s.author,s.body,
           CASE WHEN f.last_amendment IS NOT s.amendment THEN 'obsolete'
                WHEN f.revision=:revision OR julianday(s.at)>julianday(:published_at) THEN 'current'
                ELSE 'previous' END,NULL
    FROM followup_signed_checkin_versions s JOIN patient_reports f ON f.id=s.checkin
    WHERE s.visit_id=:visit AND s.by_patient=:patient
    UNION ALL
    SELECT 'cadence_reply',s.id,s.at,'随访复核署名回复','医生 · ' || s.author,s.message,
           CASE WHEN v.obsolete THEN 'obsolete'
                WHEN v.known=0 OR v.known<>v.evidence THEN 'signed'
                WHEN c.revision=:revision OR julianday(s.at)>julianday(:published_at) THEN 'current'
                ELSE 'previous' END,NULL
    FROM cadence_replies s JOIN followup_cadence_tasks t ON t.id=s.task_id
    JOIN followup_cadences c ON c.id=t.cadence_id JOIN authorized_revisions p ON p.revision=c.revision
    JOIN cadence_versions v ON v.id=s.id AND NOT v.hidden
    WHERE (s.seen_at IS NULL OR s.id IN (
        SELECT id FROM cadence_replies WHERE seen_at IS NOT NULL ORDER BY seen_order DESC LIMIT :cadence_history_limit))
    UNION ALL
    SELECT 'question',a.request_id,a.occurred_at,'随访留言','患者原文',a.detail,'current',NULL
    FROM actions a WHERE a.visit_id=:visit AND a.revision=:revision AND a.actor_id=:patient AND a.action='ask'
    UNION ALL
    SELECT DISTINCT 'question',question_key,asked_at,'随访留言','患者原文',question,'previous',NULL
    FROM authorized_answers WHERE revision<:revision
    UNION ALL
    SELECT 'question_reply',key,at,CASE role WHEN 'coordinator' THEN '协调员回复' ELSE '留言署名回复' END,
           CASE role WHEN 'doctor' THEN '医生 · ' WHEN 'nurse' THEN '护士 · ' ELSE '协调员 · ' END || author,
           body,CASE WHEN revision=:revision THEN 'current' ELSE 'previous' END,NULL
    FROM authorized_answers
    UNION ALL
    SELECT 'previsit',e.round_id || ':' || e.version,e.at,
           CASE e.operation WHEN 'save' THEN '保存诊前资料' ELSE '提交诊前资料' END,'患者操作',
           CASE e.operation WHEN 'save' THEN '诊前资料已保存。' ELSE '诊前资料已提交。' END,
           CASE e.operation WHEN 'save' THEN 'saved' ELSE 'submitted' END,NULL
    FROM orthopedic_rounds r JOIN orthopedic_round_events e ON e.round_id=r.id
    JOIN authorized_revisions p ON p.revision=e.revision
    WHERE r.visit_id=:visit AND e.actor_id=:patient AND e.operation IN ('save','submit')
      AND e.version=(SELECT max(v.version) FROM orthopedic_round_events v
          WHERE v.round_id=r.id AND v.operation=e.operation AND v.actor_id=:patient)
    UNION ALL
    SELECT 'previsit',s.id || ':signed',json_extract(s.payload,'$.signed.at'),'接诊记录已签署',
           '医生 · ' || json_extract(s.payload,'$.signed.author'),json_extract(s.payload,'$.signed.note'),'signed',NULL
    FROM signed_rounds s JOIN authorized_revisions p ON p.revision=s.revision
    UNION ALL
    SELECT 'report_draft',cast(generation AS TEXT),updated_at,'保存近况草稿','患者操作','近况草稿已保存。','saved',NULL
    FROM followup_patient_report_drafts WHERE visit_id=:visit AND payload IS NOT NULL
      AND json_extract(payload,'$.origin_revision') IN (SELECT revision FROM authorized_revisions)
    UNION ALL
    SELECT 'plan',cast(revision AS TEXT),published_at,'本次复诊安排',
           CASE WHEN :team THEN '医护签发' ELSE '协调员登记' END ||
           CASE WHEN :subject IS NULL THEN ' · 本地录入' ELSE ' · 院内预约' END,
           CASE WHEN :subject IS NULL THEN appointment || char(10) || instruction
                ELSE '院内预约请从本次复诊安排核对。' END,
           CASE WHEN :subject IS NULL THEN 'current' ELSE 'unverified' END,NULL
    FROM plans WHERE visit_id=:visit AND revision=:revision
    UNION ALL
    SELECT 'plan',cast(revision AS TEXT),published_at,'此前显示的复诊日期',
           CASE WHEN :team THEN '医护签发' ELSE '协调员登记' END ||
           CASE WHEN :subject IS NULL THEN ' · 本地录入' ELSE ' · 院内预约' END,
           appointment,'previous',NULL
    FROM previous_plans
)
SELECT kind,key,at,title,source,status,text,trend FROM events
WHERE (:kinds IS NULL OR kind IN (SELECT value FROM json_each(:kinds)))
  AND (NOT :current_only OR status='current')
ORDER BY julianday(at) DESC,at DESC,CASE status WHEN 'current' THEN 0 WHEN 'obsolete' THEN 2 ELSE 1 END,
         kind DESC,key DESC LIMIT :limit
"""


def _digest(value: object) -> str:
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode()).hexdigest()


class PatientTimeline:
    def __init__(self, store: PilotStore, namespace: str = ""):
        self.store = store
        self.namespace = namespace

    def _authorize(self, db: sqlite3.Connection, token: str, visit: str, revision: int) -> tuple[str, dict]:
        actor = self.store._actor(db, token, "patient")
        row = self.store._visit(db, actor, visit)
        self.store._plan_open(row, revision)
        bound = self.store._bound_source(db, visit, revision)
        grants = []
        subject = None
        if bound:
            if bound["namespace"] != self.namespace or not self.store._bound_granted(db, row, bound):
                raise WorkflowError(403, "请由医院核对当前患者与随访团队。")
            subject = bound["subject"]
            grants = [entry["grant_id"] for entry in db.execute(
                """SELECT grant_id FROM hospital_followup_grants
                   WHERE namespace=? AND subject=? AND account_id IN (?,?) ORDER BY account_id""",
                (self.namespace, subject, row["coordinator_id"], row["nurse_id"]),
            )]
        patient = actor["id"]
        team = bool(row["nurse_id"])
        cycle = _access_cycle(self.store, db, row)
        authority = self.store._patient_receipt_scope(db, patient, visit)
        namespace = bound["namespace"] if bound else None
        scope = _digest(["patient-timeline", patient, visit, authority, cycle, namespace, subject, grants])
        return scope, {
            "visit": visit, "patient": patient, "revision": revision, "subject": subject, "namespace": self.namespace,
            "cycle": cycle, "invitation": cycle if team else None, "team": team, "published_at": row["published_at"],
        }

    def scope(self, token: str, visit: str, revision: int) -> str:
        with self.store.tx() as db:
            return self._authorize(db, token, visit, revision)[0]

    def read(
        self, token: str, visit: str, revision: int, *, kinds: tuple[str, ...] | None = None, current_only: bool = False,
    ) -> tuple[str, dict]:
        with self.store.tx() as db:
            scope, params = self._authorize(db, token, visit, revision)
            rows = db.execute(EVENTS, {
                **params,
                "plan_history_limit": PLAN_HISTORY_LIMIT, "previsit_history_limit": PREVISIT_HISTORY_LIMIT,
                "cadence_history_limit": REPLY_HISTORY_PAGE_SIZE, "limit": TIMELINE_LIMIT + 1,
                "kinds": None if kinds is None else json.dumps(kinds), "current_only": current_only,
            }).fetchall()
        events = []
        for row in rows[:TIMELINE_LIMIT]:
            event = dict(row)
            event["id"] = _digest([scope, event["kind"], event.pop("key")])
            if trend := event.pop("trend"):
                if event["text"]:
                    event["title"] += " · " + TRENDS[trend]
                else:
                    event["text"] = "患者选择「" + TRENDS[trend] + "」。"
            events.append(event)
        data = {"revision": revision, "team": params["team"], "events": events, "more": len(rows) > TIMELINE_LIMIT}
        return scope, {**data, "snapshot": _digest(data)}
