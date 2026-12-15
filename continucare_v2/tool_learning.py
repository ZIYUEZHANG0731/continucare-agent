"""Reviewable, local learning from recovery attempts by distinct patients."""

import hmac
import json
import sqlite3
from typing import TYPE_CHECKING

from .preparation_semantics import DOCUMENTS, OPERATIONS, SAME_ITEM
from .store import WorkflowError, utc_now

if TYPE_CHECKING:
    from .pilot_store import PilotStore

REQUIRED = {
    "visit": ("previous", "agenda"),
    "followup": ("reports", "replies"),
    "continuity": ("history", "agenda"),
}
OPTIONAL = {
    "visit": ("history", "reports", "replies"),
    "followup": ("agenda",),
    "continuity": ("previous",),
}
Rule = tuple[str, str, str]
RULES = (
    ("visit", "previous", "history"),
    ("visit", "previous", "reports"),
    ("followup", "replies", "agenda"),
    ("continuity", "history_unavailable", "history"),
)
# Change this when the meaning of a route, its observations or validation changes.
POLICY_VERSION = {"visit": 3, "followup": 1, "continuity": 1}
FEEDBACK_RULE = ("visit", "previous", "replies")
REPORTS_UNRESOLVED = "reports_unresolved"
REPORT_FEEDBACK_RULE = ("visit", REPORTS_UNRESOLVED, "replies")
REPLIES_GAP = "replies_gap"
EARLIER_RULE = ("visit", REPLIES_GAP, "earlier")
ACTION_GAP = "action_gap"
ACTION_RULE = ("visit", ACTION_GAP, "earlier")
EARLIER_RULES = (EARLIER_RULE, ACTION_RULE)
EARLIER_GAPS = (REPLIES_GAP, ACTION_GAP)
EARLIER_CAUSES = ("source", "reading", "uncertain", "unavailable")
UNRESOLVED_RULES = (REPORT_FEEDBACK_RULE, *EARLIER_RULES)
FEEDBACK_RULES = (FEEDBACK_RULE, *UNRESOLVED_RULES)
CANDIDATE_POSITIVES = 2
VALIDATED_POSITIVES = CANDIDATE_POSITIVES + 1


def recovery_tools(goal: str, failed: str) -> tuple[str, ...]:
    for rule in UNRESOLVED_RULES:
        if (goal, failed) == rule[:2]:
            return (rule[2],)
    # A missing current plan cannot be replaced with an older source.
    if failed == "agenda" or failed not in REQUIRED.get(goal, ()):
        return ()
    return OPTIONAL[goal]


def _allowed(rule: Rule) -> bool:
    goal, failed, recovery = rule
    return rule in RULES or recovery in recovery_tools(goal, failed)


def reset_tool_learning(db: sqlite3.Connection) -> None:
    """Drop private deduplication data and invalidate copied approvals on backup."""
    db.execute("DELETE FROM followup_action_examples")
    db.execute("DELETE FROM followup_tool_observations")
    db.execute("DELETE FROM followup_earlier_failures")
    db.execute("UPDATE followup_tool_observation_seed SET secret=randomblob(32) WHERE id=1")
    db.execute(
        """UPDATE followup_tool_restore_floor
           SET through_version=(SELECT coalesce(max(version),0) FROM followup_tool_learning_events) WHERE id=1""",
    )


def _latest(db: sqlite3.Connection, rule: Rule) -> sqlite3.Row | None:
    return db.execute(
        """SELECT version,operation,at FROM followup_tool_learning_events
           WHERE policy=? AND goal=? AND failed=? AND recovery=?
             AND version>(SELECT through_version FROM followup_tool_restore_floor WHERE id=1)
           ORDER BY version DESC LIMIT 1""",
        (POLICY_VERSION[rule[0]], *rule),
    ).fetchone()


def _seed(db: sqlite3.Connection) -> bytes:
    return db.execute("SELECT secret FROM followup_tool_observation_seed WHERE id=1").fetchone()[0]


def _round(db: sqlite3.Connection, rule: Rule) -> int:
    return db.execute(
        """SELECT coalesce(max(version),0) FROM followup_tool_learning_events
           WHERE policy=? AND goal=? AND failed=? AND recovery=? AND operation!='approve'
             AND version>(SELECT through_version FROM followup_tool_restore_floor WHERE id=1)""",
        (POLICY_VERSION[rule[0]], *rule),
    ).fetchone()[0]


def _approved(db: sqlite3.Connection, goal: str, failed: str) -> str | None:
    # Competing routes for one trigger are mutually exclusive.
    event = db.execute(
        """SELECT operation,recovery FROM followup_tool_learning_events
           WHERE policy=? AND goal=? AND failed=?
             AND version>(SELECT through_version FROM followup_tool_restore_floor WHERE id=1)
           ORDER BY version DESC LIMIT 1""",
        (POLICY_VERSION[goal], goal, failed),
    ).fetchone()
    if event and event["operation"] == "approve" and _allowed((goal, failed, event["recovery"])):
        return event["recovery"]
    return None


def _record_decision(db: sqlite3.Connection, rule: Rule, operation: str, actor_id: str | None) -> int:
    return db.execute(
        """INSERT INTO followup_tool_learning_events(policy,goal,failed,recovery,operation,actor_id,at)
           VALUES (?,?,?,?,?,?,?) RETURNING version""",
        (POLICY_VERSION[rule[0]], *rule, operation, actor_id, utc_now()),
    ).fetchone()[0]


def _proposal(db: sqlite3.Connection, rule: Rule) -> dict:
    goal, failed, recovery = rule
    event = _latest(db, rule)
    round_id = _round(db, rule)
    # A supported reply stays unscored until the patient answers. A rejection breaks the
    # streak through every lookup already made, even if an earlier confirmation arrives later.
    positive, negative, consecutive, pending, subjects, operations = db.execute(
        """WITH evidence AS (
               SELECT sequence, CASE WHEN ? AND found THEN helpful ELSE found END AS success,
                      coalesce(through_sequence,sequence) AS seen
               FROM followup_tool_observations LEFT JOIN followup_tool_feedback USING(sequence)
               WHERE policy=? AND goal=? AND failed=? AND recovery=? AND round=?
           ), streak AS (
               SELECT *, success AND sequence>(SELECT coalesce(max(seen),0) FROM evidence WHERE NOT success) AS credit
               FROM evidence
           )
           SELECT count(*) FILTER (WHERE success), count(*) FILTER (WHERE NOT success),
                  count(*) FILTER (WHERE credit), count(*) FILTER (WHERE success IS NULL),
                  count(DISTINCT subject) FILTER (WHERE credit), count(DISTINCT operation) FILTER (WHERE credit)
           FROM streak LEFT JOIN followup_action_examples USING(sequence)""",
        (rule in FEEDBACK_RULES, POLICY_VERSION[goal], *rule, round_id),
    ).fetchone()
    totals = {}
    if rule in FEEDBACK_RULES:
        # Keep the reason for a pause visible even when a new validation round starts.
        helpful, unhelpful = db.execute(
            """SELECT count(*) FILTER (WHERE helpful), count(*) FILTER (WHERE NOT helpful)
               FROM followup_tool_observations JOIN followup_tool_feedback USING(sequence)
               WHERE policy=? AND goal=? AND failed=? AND recovery=?""", (POLICY_VERSION[goal], *rule),
        ).fetchone()
        totals = {"helpful": helpful, "unhelpful": unhelpful, "pending": pending}
    active = _approved(db, goal, failed)
    verified = consecutive >= VALIDATED_POSITIVES and positive >= 2 * negative
    if rule == ACTION_RULE:
        # Repeated confirmations for one document or task do not demonstrate transfer.
        totals.update(subjects=subjects, operations=operations)
        verified = verified and subjects >= 2 and operations >= 2
    if active == recovery:
        state = "active"
    elif verified:
        state = "verified"
    elif consecutive >= CANDIDATE_POSITIVES:
        state = "candidate"
    elif event:
        state = "paused"
    else:
        state = "observing"
    # A competing change or backup rotation also invalidates a still-open review.
    version = event["version"] if event else 0
    group_version = db.execute(
        """SELECT coalesce(max(version),0) FROM followup_tool_learning_events
           WHERE policy=? AND goal=? AND failed=?""", (POLICY_VERSION[goal], goal, failed),
    ).fetchone()[0]
    review = json.dumps(["review", POLICY_VERSION[goal], rule, group_version, positive, negative,
                         consecutive, *totals.values()]).encode()
    basis = hmac.digest(_seed(db), review, "sha256").hex()
    # Diagnostics span validation rounds and never count as votes or change the review basis.
    if rule == EARLIER_RULE:
        counts = dict(db.execute(
            "SELECT cause,count(*) FROM followup_earlier_failures WHERE policy=? GROUP BY cause",
            (POLICY_VERSION[goal],),
        ))
        if counts:
            totals["causes"] = {cause: counts.get(cause, 0) for cause in EARLIER_CAUSES}
    return {
        "goal": goal, "failed": failed, "recovery": recovery, "state": state, "basis": basis,
        "positive": positive, "negative": negative, "consecutive_positive": consecutive, "shadow_verified": verified,
        "can_approve": verified and active is None, "can_pause": active == recovery,
        **totals,
        **({"version": version, "last_decision": event["operation"], "at": event["at"]} if event else {}),
    }


class ToolLearning:
    def __init__(self, store: "PilotStore"):
        self.store = store

    def _sample(self, db: sqlite3.Connection, token: str, visit: str, revision: int,
                namespace: str, rule: Rule) -> bytes:
        actor = self.store._actor(db, token, "patient")
        row = self.store._visit(db, actor, visit)
        self.store._plan_open(row, revision)
        bound = self.store._bound_source(db, visit, revision)
        if bound:
            if bound["namespace"] != namespace or not self.store._bound_granted(db, row, bound):
                raise WorkflowError(403, "请由医院核对当前患者与随访团队。")
            identity = ("hospital", bound["namespace"], bound["subject"])
        else:
            identity = ("patient", actor["id"])
        specimen = json.dumps(["observation", POLICY_VERSION[rule[0]], rule, identity]).encode()
        return hmac.digest(_seed(db), specimen, "sha256")

    @staticmethod
    def _ballot(sample: bytes, visit: str, revision: int, round_id: int, context: str) -> str:
        binding = json.dumps(["feedback", visit, revision, round_id, context]).encode()
        return hmac.digest(sample, binding, "sha256").hex()

    def observe(self, db: sqlite3.Connection, token: str, visit: str, revision: int, goal: str,
                failed: str, recovery: str, found: bool, *, namespace: str, selected: bool = False,
                context: str = "", cause: str = "", action_example: tuple[str, str] | None = None) -> None:
        rule = (goal, failed, recovery)
        if not _allowed(rule) or type(found) is not bool or (
            cause != "" and (found or rule not in EARLIER_RULES or cause not in EARLIER_CAUSES)
        ):
            raise WorkflowError(400, "不支持这项工具恢复记录。")
        if rule == ACTION_RULE and found and (
            not action_example or action_example[0] not in (*DOCUMENTS, SAME_ITEM)
            or action_example[1] not in OPERATIONS.values()
        ):
            raise WorkflowError(400, "缺少补查前的材料与操作依据。")
        sample = self._sample(db, token, visit, revision, namespace, rule)
        # Until approval, only an explicit patient supplement can discover a route.
        active = _approved(db, goal, failed) == recovery
        if rule not in RULES and not selected and not active:
            return
        if rule in UNRESOLVED_RULES and not found:
            if rule == ACTION_RULE and cause != "source":
                return
            if rule == EARLIER_RULE:
                cause = cause or "source"
                # A separate pseudonym for each cause keeps counts independent of patient ballots.
                key = hmac.digest(sample, f"failure:{cause}".encode(), "sha256")
                db.execute(
                    """INSERT INTO followup_earlier_failures(policy,cause,sample)
                       VALUES (?,?,?) ON CONFLICT DO NOTHING""", (POLICY_VERSION[goal], cause, key),
                )
                if cause != "source":
                    return
            # A missing or inapplicable reply can stop automation, but cannot
            # discover a strategy or stand in for a patient's judgement.
            if active:
                _record_decision(db, rule, "counterexample", None)
            return
        round_id = _round(db, rule)
        observation = db.execute(
            """INSERT INTO followup_tool_observations(policy,goal,failed,recovery,sample,round,found)
               VALUES (?,?,?,?,?,?,?) ON CONFLICT(policy,goal,failed,recovery,sample) DO NOTHING
               RETURNING sequence""",
            (POLICY_VERSION[goal], *rule, sample, round_id, int(found)),
        ).fetchone()
        if found and rule in FEEDBACK_RULES:
            ballot = self._ballot(sample, visit, revision, round_id, context)
            if not observation and rule == ACTION_RULE:
                # A new page invalidates an unanswered invitation. Retire it
                # and issue a fresh one in the same transaction. Never move
                # the observation in the streak or replace a patient's vote.
                observation = db.execute(
                    """DELETE FROM followup_tool_feedback WHERE helpful IS NULL AND basis<>?
                       AND sequence=(SELECT sequence FROM followup_tool_observations
                                     WHERE policy=? AND goal=? AND failed=? AND recovery=? AND sample=? AND round=?)
                       RETURNING sequence""", (ballot, POLICY_VERSION[goal], *rule, sample, round_id),
                ).fetchone()
            if observation:
                db.execute("INSERT INTO followup_tool_feedback(sequence,basis) VALUES (?,?)", (observation[0], ballot))
            if observation and rule == ACTION_RULE and action_example:
                # Count diversity without retaining the question, document name or action labels.
                secret = _seed(db)
                subject, action = action_example
                db.execute(
                    """INSERT INTO followup_action_examples(sequence,subject,operation) VALUES (?,?,?)
                       ON CONFLICT(sequence) DO UPDATE SET subject=excluded.subject,operation=excluded.operation""",
                    (observation[0], hmac.digest(secret, f"subject:{subject}".encode(), "sha256"),
                     hmac.digest(secret, f"action:{action}".encode(), "sha256")),
                )
        if not found and active:
            # A prior successful observation cannot conceal a current counterexample.
            _record_decision(db, rule, "counterexample", None)

    def feedback_basis(self, db: sqlite3.Connection, token: str, visit: str, revision: int, *,
                       namespace: str, context: str = "", rule: Rule = FEEDBACK_RULE) -> str:
        sample = self._sample(db, token, visit, revision, namespace, rule)
        ballot = self._ballot(sample, visit, revision, _round(db, rule), context)
        pending = db.execute("SELECT 1 FROM followup_tool_feedback WHERE basis=? AND helpful IS NULL", (ballot,))
        return ballot if pending.fetchone() else ""

    def feedback(self, db: sqlite3.Connection, token: str, visit: str, revision: int, *, namespace: str,
                 helpful: bool, basis: str, context: str = "") -> dict:
        if type(helpful) is not bool:
            raise WorkflowError(400, "请选择这次补查是否解决了问题。")
        for rule in FEEDBACK_RULES:
            expected = self.feedback_basis(db, token, visit, revision, namespace=namespace, context=context, rule=rule)
            if expected and isinstance(basis, str) and basis.isascii() and hmac.compare_digest(expected, basis):
                break
        else:
            raise WorkflowError(409, "这次补查已反馈或已更新，请重新核对。")
        updated = db.execute(
            """UPDATE followup_tool_feedback
               SET helpful=?, through_sequence=(SELECT max(sequence) FROM followup_tool_observations)
               WHERE basis=? AND helpful IS NULL""", (int(helpful), basis),
        )
        if not updated.rowcount:
            raise WorkflowError(409, "这次补查已反馈或已更新，请重新核对。")
        goal, failed, recovery = rule
        if not helpful and _approved(db, goal, failed) == recovery:
            _record_decision(db, rule, "counterexample", None)
        return {"helpful": helpful}

    def approved(self, goal: str, failed: str) -> str | None:
        with self.store.tx() as db:
            return _approved(db, goal, failed)

    def review(self, token: str) -> dict:
        with self.store.tx() as db:
            self.store._actor(db, token, "terminal")
            rules = [_proposal(db, rule) for rule in RULES]
            for policy, goal, failed, recovery in db.execute(
                """SELECT DISTINCT policy,goal,failed,recovery FROM followup_tool_observations
                   ORDER BY goal,failed,recovery""",
            ):
                rule = (goal, failed, recovery)
                if policy == POLICY_VERSION.get(goal) and rule not in RULES and _allowed(rule):
                    rules.append({**_proposal(db, rule), "discovered": True})
            return {"rules": rules}

    def decide(self, token: str, goal: str, failed: str, recovery: str, operation: str, basis: str) -> dict:
        rule = (goal, failed, recovery)
        if not _allowed(rule) or operation not in {"approve", "pause"}:
            raise WorkflowError(400, "不支持这项工具恢复审核。")
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "terminal")
            current = _proposal(db, rule)
            if current["basis"] != basis or not current[f"can_{operation}"]:
                raise WorkflowError(409, "恢复证据或启用状态已有变化，请重新核对。")
            version = _record_decision(db, rule, operation, actor["id"])
            self.store._audit(db, actor["id"], None, f"tool_learning_{operation}")
            return {"version": version}
