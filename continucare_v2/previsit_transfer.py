import json
import sqlite3
from itertools import permutations
from typing import TYPE_CHECKING, NamedTuple

from .previsit_profiles import PROFILES, ROLES, Role, Specialty
from .store import WorkflowError, token_hash, utc_now

if TYPE_CHECKING:
    from .pilot_store import PilotStore

_BITS = {role: 1 << index for index, role in enumerate(ROLES)}
_SCHEMA = "previsit-transfer/v1"


class _Vote(NamedTuple):
    specialty: str
    shape: int
    choice: str
    votes: int


class _Rule(NamedTuple):
    present: tuple[Role, ...]
    ask: Role
    excluded: Role | None = None

    @property
    def absent(self) -> tuple[Role, ...]:
        return (self.ask, self.excluded) if self.excluded else (self.ask,)

    def applies(self, shape: int) -> bool:
        return all(shape & _BITS[role] for role in self.present) and not any(shape & _BITS[role] for role in self.absent)

    def overlaps(self, other: "_Rule") -> bool:
        return any(self.applies(shape) and other.applies(shape) for shape in range(1, 1 << len(ROLES)))


def _consistent(rule: _Rule, votes: list[_Vote]) -> bool:
    if len(rule.present) == 2:
        expected = _pair_outcomes(rule)
        return all(
            vote.choice == expected[vote.shape] if vote.shape in expected else vote.choice != rule.ask
            for vote in votes
        )

    outcomes = {}
    for vote in votes:
        if not (vote.shape & _BITS[rule.present[0]]) and (vote.shape & _BITS[rule.ask]):
            continue
        if outcomes.setdefault(vote.shape, vote.choice) != vote.choice:
            return False
        if rule.applies(vote.shape) != (vote.choice == rule.ask):
            return False
    return True


def _sources(rule: _Rule, votes: list[_Vote]) -> list[dict]:
    trigger, ask = _BITS[rule.present[0]], _BITS[rule.ask]
    exception = trigger | _BITS[rule.excluded] if rule.excluded else None
    categories = ("missing", "complete", "contrast")
    if exception is not None:
        categories += ("exceptions",)
    counts = {}
    for vote in votes:
        if rule.applies(vote.shape):
            category = "missing"
        elif vote.choice != "complete":
            continue
        elif vote.shape == exception:
            category = "exceptions"
        elif bool(vote.shape & trigger) == bool(vote.shape & ask):
            category = "complete" if vote.shape & trigger else "contrast"
        else:
            continue
        tally = counts.setdefault(vote.specialty, dict.fromkeys(categories, 0))
        tally[category] += vote.votes
    return [{"specialty": code, "label": PROFILES[code].label, **tally}
            for code, tally in counts.items() if all(tally.values())]


def _pair_outcomes(rule: _Rule) -> dict[int, str]:
    first, second = (_BITS[role] for role in rule.present)
    pair = first | second
    return {first: "complete", second: "complete", pair: rule.ask, pair | _BITS[rule.ask]: "complete"}


def _pair_sources(rule: _Rule, votes: list[_Vote], names: dict[Role, str]) -> list[dict]:
    expected = _pair_outcomes(rule)
    pair = sum(_BITS[role] for role in rule.present)
    counts = {}
    for vote in votes:
        if expected.get(vote.shape) == vote.choice:
            counts.setdefault(vote.specialty, dict.fromkeys(expected, 0))[vote.shape] += vote.votes
    return [
        {"specialty": code, "label": PROFILES[code].label, "missing": tally[pair],
         "complete": tally[pair | _BITS[rule.ask]],
         "contrast": sum(tally[_BITS[role]] for role in rule.present),
         "singleton_contrasts": {names[role]: tally[_BITS[role]] for role in rule.present}}
        for code, tally in counts.items() if all(tally.values())
    ]


def _policy(profile: Specialty, votes: list[_Vote]) -> dict:
    training = [v for v in votes if v.specialty != profile.code]
    names: dict[Role, str] = {field.role: field.name for field in profile.fields}
    candidates = {}
    for trigger, ask, other in permutations(ROLES):
        for rule in (_Rule((trigger,), ask), _Rule((trigger,), ask, other)):
            if _consistent(rule, training) and len(sources := _sources(rule, training)) >= 2:
                candidates[rule] = sources
                break
    for ask in ROLES:
        rule = _Rule(tuple(role for role in ROLES if role != ask), ask)
        if _consistent(rule, training) and len(sources := _pair_sources(rule, training, names)) >= 2:
            candidates[rule] = sources

    rules, evidence = [], []
    for rule, sources in candidates.items():
        if any(rule.overlaps(other) for other in candidates if other != rule):
            continue
        if not _consistent(rule, votes):
            continue
        rules.append({"present": [names[role] for role in rule.present], "absent": [names[role] for role in rule.absent],
                      "ask": names[rule.ask]})
        evidence.append({"ask": names[rule.ask], "sources": sources})
    return {"fields": [{"name": field.name, "label": field.label} for field in profile.fields],
            "rules": rules, "evidence": evidence}


def _digest(value: object) -> str:
    return token_hash(json.dumps(value, sort_keys=True, separators=(",", ":")))


class TransferReview:
    def __init__(self, store: "PilotStore"):
        self.store = store

    def record(self, db: sqlite3.Connection, profile: Specialty, intake: dict, feedback: str) -> None:
        roles = {field.name: field.role for field in profile.fields}
        shape = sum(_BITS[role] for name, role in roles.items() if intake.get(name, "").strip())
        choice = "complete" if feedback == "complete" else roles[feedback]
        db.execute(
            """INSERT INTO previsit_feedback (specialty,profile_version,shape,choice,votes) VALUES (?,?,?,?,1)
               ON CONFLICT(specialty,profile_version,shape,choice) DO UPDATE SET votes=votes+1""",
            (profile.code, profile.version, shape, choice),
        )

        for target in PROFILES.values():
            decision = self._latest(db, target)
            if not decision or decision["operation"] != "enable" or decision["suspended_at"]:
                continue
            if self._head(db, target, decision)["state"] != "enabled":
                db.execute("INSERT INTO previsit_transfer_suspensions VALUES (?,?,?)",
                           (target.code, decision["revision"], utc_now()))

    @staticmethod
    def _latest(db: sqlite3.Connection, profile: Specialty) -> sqlite3.Row | None:
        return db.execute(
            """SELECT revision,operation,manifest,snapshot,suspended_at FROM previsit_transfer_decisions
               LEFT JOIN previsit_transfer_suspensions USING (specialty,revision)
               WHERE specialty=? ORDER BY revision DESC LIMIT 1""", (profile.code,),
        ).fetchone()

    @staticmethod
    def _head(db: sqlite3.Connection, profile: Specialty, decision: sqlite3.Row | None) -> dict:
        snapshot = db.execute("SELECT id FROM followup_backup_snapshots ORDER BY rowid DESC LIMIT 1").fetchone()
        snapshot = snapshot["id"] if snapshot else ""
        versions = {code: p.version for code, p in PROFILES.items()}
        votes = [_Vote(row["specialty"], row["shape"], row["choice"], row["votes"]) for row in db.execute(
            "SELECT * FROM previsit_feedback ORDER BY specialty,shape,choice"
        ) if versions.get(row["specialty"]) == row["profile_version"]]
        policy = _policy(profile, votes)
        rule_digest = _digest([_SCHEMA, profile.code, versions, policy["rules"]])
        revision = decision["revision"] if decision else 0
        if not decision:
            state = "pending" if policy["rules"] else "insufficient"
        elif (decision["suspended_at"] or decision["manifest"] != rule_digest
              or decision["snapshot"] != snapshot or not policy["rules"]):
            state = "needs_review"
        else:
            state = "enabled" if decision["operation"] == "enable" else "paused"
        review_basis = _digest([rule_digest, snapshot, revision, state, votes])
        return {"specialty": profile.code, "label": profile.label, "state": state, "revision": revision,
                "basis": review_basis, "manifest": rule_digest, "snapshot": snapshot, **policy}

    @classmethod
    def suggestions(cls, db: sqlite3.Connection, profile: Specialty) -> list[dict]:
        decision = cls._latest(db, profile)
        if not decision or decision["operation"] != "enable" or decision["suspended_at"]:
            return []
        head = cls._head(db, profile, decision)
        return head["rules"] if head["state"] == "enabled" else []

    def read(self, token: str) -> dict:
        with self.store.tx() as db:
            self.store._actor(db, token, "terminal")
            profiles = []
            for profile in PROFILES.values():
                head = self._head(db, profile, self._latest(db, profile))
                del head["snapshot"]
                history = db.execute(
                    """SELECT revision,operation,author,at,manifest,policy,suspended_at FROM previsit_transfer_decisions
                       LEFT JOIN previsit_transfer_suspensions USING (specialty,revision)
                       WHERE specialty=? ORDER BY revision DESC LIMIT 10""", (profile.code,),
                )
                head["history"] = [{**row, "policy": json.loads(row["policy"])} for row in history]
                profiles.append(head)
            return {"profiles": profiles}

    def change(self, token: str, specialty: str, operation: str, basis: str, attempt: str) -> dict:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "terminal")
            if specialty not in PROFILES or operation not in ("enable", "pause"):
                raise WorkflowError(400, "请选择专科和补问提示操作。")
            profile = PROFILES[specialty]
            head = self._head(db, profile, self._latest(db, profile))
            prior = db.execute("SELECT * FROM previsit_transfer_decisions WHERE attempt=?", (attempt,)).fetchone()
            if prior:
                if (prior["basis"], prior["actor_id"], prior["specialty"], prior["operation"],
                    prior["snapshot"], prior["manifest"]) != (
                    basis, actor["id"], specialty, operation, head["snapshot"], head["manifest"]
                ):
                    raise WorkflowError(409, "这次操作与原回执不符，请重新核对专科补问提示。")
                return {"revision": prior["revision"]}
            expected = "pause" if head["state"] == "enabled" else "enable"
            if not head["rules"] or basis != head["basis"] or operation != expected:
                raise WorkflowError(409, "专科补问提示或反馈已变化，请重新核对当前状态。")
            revision = head["revision"] + 1
            policy = {key: head[key] for key in ("fields", "rules", "evidence")}
            db.execute(
                """INSERT INTO previsit_transfer_decisions
                   (specialty,revision,operation,attempt,basis,manifest,snapshot,actor_id,author,at,policy)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (specialty, revision, operation, attempt, basis, head["manifest"], head["snapshot"],
                 actor["id"], actor["label"], utc_now(), json.dumps(policy, ensure_ascii=False)),
            )
            self.store._audit(db, actor["id"], None, "previsit.transfer." + operation)
            return {"revision": revision}
