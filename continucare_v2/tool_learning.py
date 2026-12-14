"""Reviewable, local learning from recovery attempts by distinct patients."""

import hmac
import json
import sqlite3
from typing import TYPE_CHECKING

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
POLICY_VERSION = 1
CANDIDATE_POSITIVES = 2
VALIDATED_POSITIVES = CANDIDATE_POSITIVES + 1


def recovery_tools(goal: str, failed: str) -> tuple[str, ...]:
    # A missing current plan cannot be replaced with an older source.
    if failed == "agenda" or failed not in REQUIRED.get(goal, ()):
        return ()
    return OPTIONAL[goal]


def _allowed(rule: Rule) -> bool:
    goal, failed, recovery = rule
    return rule in RULES or recovery in recovery_tools(goal, failed)


def reset_tool_learning(db: sqlite3.Connection) -> None:
    """Drop private deduplication data and invalidate copied approvals on backup."""
    db.execute("DELETE FROM followup_tool_observations")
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
        (POLICY_VERSION, *rule),
    ).fetchone()


def _seed(db: sqlite3.Connection) -> bytes:
    return db.execute("SELECT secret FROM followup_tool_observation_seed WHERE id=1").fetchone()[0]


def _round(db: sqlite3.Connection, rule: Rule) -> int:
    return db.execute(
        """SELECT coalesce(max(version),0) FROM followup_tool_learning_events
           WHERE policy=? AND goal=? AND failed=? AND recovery=? AND operation!='approve'
             AND version>(SELECT through_version FROM followup_tool_restore_floor WHERE id=1)""",
        (POLICY_VERSION, *rule),
    ).fetchone()[0]


def _approved(db: sqlite3.Connection, goal: str, failed: str) -> str | None:
    # Competing routes for one trigger are mutually exclusive.
    event = db.execute(
        """SELECT operation,recovery FROM followup_tool_learning_events
           WHERE policy=? AND goal=? AND failed=?
             AND version>(SELECT through_version FROM followup_tool_restore_floor WHERE id=1)
           ORDER BY version DESC LIMIT 1""",
        (POLICY_VERSION, goal, failed),
    ).fetchone()
    if event and event["operation"] == "approve" and _allowed((goal, failed, event["recovery"])):
        return event["recovery"]
    return None


def _record_decision(db: sqlite3.Connection, rule: Rule, operation: str, actor_id: str | None) -> int:
    return db.execute(
        """INSERT INTO followup_tool_learning_events(policy,goal,failed,recovery,operation,actor_id,at)
           VALUES (?,?,?,?,?,?,?) RETURNING version""",
        (POLICY_VERSION, *rule, operation, actor_id, utc_now()),
    ).fetchone()[0]


def _proposal(db: sqlite3.Connection, rule: Rule) -> dict:
    goal, failed, recovery = rule
    event = _latest(db, rule)
    round_id = _round(db, rule)
    positive, negative, consecutive = db.execute(
        """WITH evidence AS (
               SELECT sequence, found FROM followup_tool_observations
               WHERE policy=? AND goal=? AND failed=? AND recovery=? AND round=?
           )
           SELECT count(*) FILTER (WHERE found), count(*) FILTER (WHERE NOT found),
                  count(*) FILTER (WHERE found AND sequence>(
                      SELECT coalesce(max(sequence),0) FROM evidence WHERE NOT found
                  )) FROM evidence""",
        (POLICY_VERSION, *rule, round_id),
    ).fetchone()
    active = _approved(db, goal, failed)
    verified = consecutive >= VALIDATED_POSITIVES and positive >= 2 * negative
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
           WHERE policy=? AND goal=? AND failed=?""", (POLICY_VERSION, goal, failed),
    ).fetchone()[0]
    review = json.dumps(["review", POLICY_VERSION, rule, group_version, positive, negative, consecutive]).encode()
    basis = hmac.digest(_seed(db), review, "sha256").hex()
    return {
        "goal": goal, "failed": failed, "recovery": recovery, "state": state, "basis": basis,
        "positive": positive, "negative": negative, "consecutive_positive": consecutive, "shadow_verified": verified,
        "can_approve": verified and active is None, "can_pause": active == recovery,
        **({"version": version, "last_decision": event["operation"], "at": event["at"]} if event else {}),
    }


class ToolLearning:
    def __init__(self, store: "PilotStore"):
        self.store = store

    def observe(self, db: sqlite3.Connection, token: str, visit: str, revision: int, goal: str,
                failed: str, recovery: str, found: bool, *, namespace: str, selected: bool = False) -> None:
        rule = (goal, failed, recovery)
        if not _allowed(rule) or type(found) is not bool:
            raise WorkflowError(400, "不支持这项工具恢复记录。")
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
        # Until approval, only an explicit patient supplement can discover a route.
        if rule not in RULES and not selected and _approved(db, goal, failed) != recovery:
            return
        specimen = json.dumps(["observation", POLICY_VERSION, rule, identity]).encode()
        sample = hmac.digest(_seed(db), specimen, "sha256")
        db.execute(
            """INSERT INTO followup_tool_observations(policy,goal,failed,recovery,sample,round,found)
               VALUES (?,?,?,?,?,?,?) ON CONFLICT(policy,goal,failed,recovery,sample) DO NOTHING""",
            (POLICY_VERSION, *rule, sample, _round(db, rule), int(found)),
        )
        if not found and _approved(db, goal, failed) == recovery:
            # A prior successful observation cannot conceal a current counterexample.
            _record_decision(db, rule, "counterexample", None)

    def approved(self, goal: str, failed: str) -> str | None:
        with self.store.tx() as db:
            return _approved(db, goal, failed)

    def review(self, token: str) -> dict:
        with self.store.tx() as db:
            self.store._actor(db, token, "terminal")
            rules = [_proposal(db, rule) for rule in RULES]
            for goal, failed, recovery in db.execute(
                """SELECT DISTINCT goal,failed,recovery FROM followup_tool_observations
                   WHERE policy=? ORDER BY goal,failed,recovery""", (POLICY_VERSION,),
            ):
                rule = (goal, failed, recovery)
                if rule not in RULES and _allowed(rule):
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
