"""Project explicitly shared, signed previsit carry text across hospital visits."""

import hmac
import json
import re
import sqlite3

from .pilot_store import PilotStore, local_day
from .previsit_profiles import PROFILES
from .store import WorkflowError, utc_now


def _episode_scope(visit: sqlite3.Row) -> tuple:
    return tuple(visit[key] for key in (
        "id", "revision", "patient_id", "reference", "invitation", "doctor_basis", "nurse_basis",
        "doctor_grant", "nurse_grant",
    ))


def _proof(secret: bytes, *parts: object) -> str:
    message = json.dumps(["longitudinal-memory/v1", *parts], separators=(",", ":")).encode()
    return hmac.digest(secret, message, "sha256").hex()


class LongitudinalMemory:
    def __init__(self, store: PilotStore):
        self.store = store

    def _target(self, db: sqlite3.Connection, actor: sqlite3.Row, visit: str, revision: int, namespace: str):
        plan = self.store._visit(db, actor, visit)
        if (not namespace or plan["withdrawn"] or plan["revision"] != revision
                or plan["appointment"] < local_day().isoformat()):
            return None
        current = db.execute(
            """SELECT r.id,r.specialty,r.specialty_version,e.revision FROM previsit_rounds r
               JOIN orthopedic_round_events e ON e.round_id=r.id
               WHERE r.visit_id=? ORDER BY r.sequence DESC,e.version DESC LIMIT 1""", (visit,),
        ).fetchone()
        if (not current or current["revision"] != revision or current["specialty"] not in PROFILES
                or current["specialty_version"] != PROFILES[current["specialty"]].version):
            return None
        target = db.execute(
            """SELECT * FROM longitudinal_hospital_visit_scopes
               WHERE id=? AND namespace=? AND invitation IS NOT NULL AND reference<>''""", (visit, namespace),
        ).fetchone()
        return (target, current) if target else None

    @staticmethod
    def _records(db: sqlite3.Connection, target: sqlite3.Row, current: sqlite3.Row, *, preview: bool,
                 source_round: str | None = None, source_version: int | None = None):
        return db.execute(
            """SELECT s.*,r.id AS source_round,r.specialty,e.version AS source_version,
                      json_extract(e.payload,'$.signed.at') AS signed_at,
                      json_extract(e.payload,'$.signed.author') AS author,
                      json_extract(e.payload,'$.signed.carry') AS text,
                      decision.id AS previous,decision.operation,decision.scope
               FROM longitudinal_hospital_visit_scopes s
               JOIN previsit_rounds r ON r.visit_id=s.id
               JOIN orthopedic_round_events e ON e.round_id=r.id AND e.operation='sign' AND e.revision=s.revision
               LEFT JOIN longitudinal_memory_events decision ON decision.id=(
                   SELECT d.id FROM longitudinal_memory_events d
                   WHERE d.target_round=:round AND d.source_round=r.id AND d.source_version=e.version
                   ORDER BY d.id DESC LIMIT 1
               )
               WHERE s.namespace=:namespace AND s.subject=:subject AND s.id<>:visit
                 AND s.reference<>'' AND s.reference<>:reference
                 AND s.invitation IS NOT NULL AND s.appointment<=:today AND s.appointment<:appointment
                 AND r.specialty<>:specialty
                 AND json_extract(e.payload,'$.intake.remember')='1'
                 AND json_type(e.payload,'$.signed.carry')='text' AND json_extract(e.payload,'$.signed.carry')<>''
                 AND json_extract(e.payload,'$.signed.appointment_ref')=s.reference
                 AND json_extract(e.payload,'$.signed.appointment')=s.appointment
                 AND (:preview OR decision.operation='share')
                 AND (:source_round IS NULL OR r.id=:source_round AND e.version=:source_version)
               ORDER BY s.appointment DESC,e.at DESC,r.id""",
            {"round": current["id"], "namespace": target["namespace"], "subject": target["subject"],
             "visit": target["id"], "reference": target["reference"], "appointment": target["appointment"],
             "specialty": current["specialty"], "preview": preview, "today": local_day().isoformat(),
             "source_round": source_round, "source_version": source_version},
        )

    @staticmethod
    def _state(secret: bytes, target: sqlite3.Row, current: sqlite3.Row, source: sqlite3.Row) -> tuple[str, str, bool]:
        scope = _proof(secret, target["namespace"], target["subject"], _episode_scope(target), current["id"],
                       current["specialty"], _episode_scope(source), source["source_round"], source["source_version"])
        basis = _proof(secret, scope, source["previous"])
        shared = source["operation"] == "share" and source["scope"] == scope
        return scope, basis, shared

    def read(self, token: str, visit: str, revision: int, *, namespace: str, include_candidates: bool = True) -> dict:
        entries, candidates = [], []
        result = {"round": "", "specialty": "", "specialty_label": "", "entries": entries, "candidates": candidates}
        with self.store.tx() as db:
            actor = self.store._actor(db, token, ("patient", "doctor"))
            context = self._target(db, actor, visit, revision, namespace)
            if context is None:
                return result
            target, current = context
            specialty = current["specialty"]
            result.update(round=current["id"], specialty=specialty, specialty_label=PROFILES[specialty].label)
            secret = db.execute("SELECT secret FROM followup_plan_display_seed WHERE id=1").fetchone()[0]
            preview = include_candidates and actor["role"] == "patient"
            for record in self._records(db, target, current, preview=preview):
                profile = PROFILES.get(record["specialty"])
                if profile is None:
                    continue
                _, basis, shared = self._state(secret, target, current, record)
                if shared or preview:
                    (entries if shared else candidates).append({
                        "source_visit": record["id"], "source_round": record["source_round"],
                        "source_version": record["source_version"], "text": record["text"], "source": record["author"],
                        "at": record["signed_at"], "appointment": record["appointment"], "specialty": profile.code,
                        "specialty_label": profile.label, "basis": basis,
                    })
        return result

    def change(self, token: str, visit: str, revision: int, round_id: str, source_round: str, source_version: int,
               operation: str, basis: str, request: str, *, namespace: str) -> dict:
        if operation not in ("share", "revoke") or not re.fullmatch(r"[0-9a-f]{32}", request):
            raise WorkflowError(400, "请选择分享或撤回，并重新提交。")
        if not re.fullmatch(r"[0-9a-f]{64}", basis):
            raise WorkflowError(409, "请重新核对当前接诊和原签署记录。")
        with self.store.tx(write=True) as db:
            patient = self.store._actor(db, token, "patient")
            context = self._target(db, patient, visit, revision, namespace)
            if context is None or round_id != context[1]["id"]:
                raise WorkflowError(409, "本次接诊已变更，请重新核对。")
            target, current = context
            choice = (visit, revision, round_id, source_round, source_version, patient["id"], operation, basis)
            saved = db.execute(
                """SELECT target_visit,target_revision,target_round,source_round,source_version,patient_id,operation,basis
                   FROM longitudinal_memory_events WHERE request_id=?""", (request,),
            ).fetchone()
            receipt = {"round": round_id, "source_round": source_round, "source_version": source_version,
                       "shared": operation == "share", "saved": True}
            if saved:
                if tuple(saved) != choice:
                    raise WorkflowError(409, "这次提交编号已使用，请核对原记录。")
                return receipt
            record = self._records(db, target, current, preview=True, source_round=source_round,
                                   source_version=source_version).fetchone()
            if record is None or record["specialty"] not in PROFILES:
                raise WorkflowError(409, "原签署记录已变更，请重新核对。")
            secret = db.execute("SELECT secret FROM followup_plan_display_seed WHERE id=1").fetchone()[0]
            scope, expected, shared = self._state(secret, target, current, record)
            if not hmac.compare_digest(basis, expected) or shared == (operation == "share"):
                raise WorkflowError(409, "分享状态已变更，请重新核对原签署记录。")
            db.execute(
                """INSERT INTO longitudinal_memory_events
                   (target_visit,target_revision,target_round,source_round,source_version,patient_id,operation,basis,
                    request_id,scope,at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (*choice, request, scope, utc_now()),
            )
            self.store._audit(db, patient["id"], visit, "longitudinal_memory_" + operation)
            return receipt
