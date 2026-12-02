"""Hospital decisions for the bundled, rehearsed orthopedic paper-report prompt."""

import json
import sqlite3

from .pilot_store import PilotStore
from .previsit_skill import PAPER_PROMPTS
from .store import WorkflowError, token_hash, utc_now


class PaperPromptReview:
    def __init__(self, store: PilotStore, record: dict):
        self.store = store
        self.manifest = token_hash(json.dumps(record, sort_keys=True, separators=(",", ":")))
        self.evaluation = record["evaluation"]

    def _head(self, db: sqlite3.Connection) -> tuple[str, int, str]:
        row = db.execute(
            """SELECT coalesce((SELECT id FROM followup_backup_snapshots ORDER BY rowid DESC LIMIT 1),'') AS snapshot,
                      e.version,e.manifest,e.snapshot AS decided_in,e.operation
               FROM (SELECT 1) LEFT JOIN orthopedic_prompt_decisions e
                 ON e.version=(SELECT max(version) FROM orthopedic_prompt_decisions)"""
        ).fetchone()
        snapshot, version = row["snapshot"], row["version"] or 0
        if (snapshot and row["decided_in"] != snapshot) or (version and row["manifest"] != self.manifest):
            state = "needs_review"
        elif version:
            state = "paused" if row["operation"] == "pause" else "resumed"
        else:
            state = "deployed"
        return snapshot, version, state

    def enabled(self, db: sqlite3.Connection) -> bool:
        return self._head(db)[2] in ("deployed", "resumed")

    def record_shape(self, db: sqlite3.Connection, shape: int) -> None:
        db.execute(
            """INSERT INTO orthopedic_prompt_shape_counts VALUES (?,?,?,1)
               ON CONFLICT(manifest,prompt_enabled,shape) DO UPDATE SET saves=saves+1""",
            (self.manifest, self.enabled(db), shape),
        )

    def _profile(self, db: sqlite3.Connection) -> dict:
        rows = db.execute(
            """SELECT shape,sum(CASE WHEN prompt_enabled=1 THEN saves ELSE 0 END) AS enabled_saves,
                            sum(CASE WHEN prompt_enabled=0 THEN saves ELSE 0 END) AS disabled_saves
               FROM orthopedic_prompt_shape_counts WHERE manifest=? GROUP BY shape ORDER BY shape""",
            (self.manifest,),
        )
        return {"schema": "previsit-paper-shapes/v1", "manifest": self.manifest,
                "patterns": [{"present": [name for bit, name in enumerate(PAPER_PROMPTS) if row["shape"] & (1 << bit)],
                              "enabled_saves": row["enabled_saves"], "disabled_saves": row["disabled_saves"]} for row in rows]}

    def _basis(self, snapshot: str, version: int) -> str:
        return token_hash(f"{self.manifest}/{snapshot}/{version}")

    def read(self, token: str) -> dict:
        with self.store.tx() as db:
            self.store._actor(db, token, "terminal")
            snapshot, version, state = self._head(db)
            events = db.execute(
                """SELECT version,operation,author,at,manifest FROM orthopedic_prompt_decisions
                   ORDER BY version DESC LIMIT 10"""
            ).fetchall()
            return {"manifest": self.manifest, "state": state, "basis": self._basis(snapshot, version),
                    "evaluation": self.evaluation, "profile": self._profile(db), "history": [dict(row) for row in events]}

    def change(self, token: str, operation: str, basis: str, attempt: str) -> dict:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "terminal")
            if operation not in ("pause", "resume"):
                raise WorkflowError(400, "请选择停用或启用诊前提示。")
            snapshot, version, state = self._head(db)
            prior = db.execute("SELECT * FROM orthopedic_prompt_decisions WHERE attempt=?", (attempt,)).fetchone()
            if prior:
                if (prior["basis"], prior["actor_id"], prior["operation"], prior["snapshot"], prior["manifest"]) != (
                    basis, actor["id"], operation, snapshot, self.manifest
                ):
                    raise WorkflowError(409, "这次操作与原回执不符，请重新读取诊前提示版本。")
                return {"revision": prior["version"]}
            expected = "pause" if state in ("deployed", "resumed") else "resume"
            if basis != self._basis(snapshot, version) or operation != expected:
                raise WorkflowError(409, "诊前提示版本已变化，请重新核对当前状态。")
            db.execute(
                """INSERT INTO orthopedic_prompt_decisions
                   (version,operation,attempt,basis,manifest,snapshot,actor_id,author,at) VALUES (?,?,?,?,?,?,?,?,?)""",
                (version + 1, operation, attempt, basis, self.manifest, snapshot, actor["id"], actor["label"], utc_now()),
            )
            self.store._audit(db, actor["id"], None, "previsit.paper." + operation)
            return {"revision": version + 1}
