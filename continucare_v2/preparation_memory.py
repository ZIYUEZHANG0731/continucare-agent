"""Patient-visible preparation for this appointment, independent of agenda priority."""

import sqlite3
from collections.abc import Callable

from .patient_timeline import PatientTimeline
from .pilot_store import local_day
from .previsit import Previsit, _intake_notice
from .previsit_continuity import ReplacementLookup
from .store import WorkflowError


class PreparationMemory:
    def __init__(self, timeline: PatientTimeline, previsit: Previsit):
        self.timeline = timeline
        self.previsit = previsit

    def read(self, token: str, visit: str, revision: int) -> dict:
        return self.capture(token, visit, revision)[0]

    def capture(self, token: str, visit: str, revision: int) -> tuple[dict, Callable[[sqlite3.Connection], None]]:
        scope, plans = self.timeline.read(token, visit, revision, kinds=("plan",))
        store = self.timeline.store
        verified = None

        def project(lookup: ReplacementLookup) -> dict:
            def checked(old, new):
                nonlocal verified
                proof = lookup(old, new)
                verified = old, new, proof
                return proof

            with store.tx() as db:
                return self._project(db, token, visit, revision, scope, plans, checked)

        result = self.previsit.continuity.read_with_replacement(project)

        def local_proof(old, new):
            if verified is None or verified[:2] != (old, new):
                raise WorkflowError(409, "档案关联已变化，请重新核对。")
            return verified[2]

        def validate(db: sqlite3.Connection) -> None:
            # Reproject using the same immutable plan revision. Never call the hospital under a write lock.
            if self._project(db, token, visit, revision, scope, plans, local_proof) != result:
                raise WorkflowError(409, "准备进度已变化，请重新核对。")

        return result, validate

    def _project(self, db: sqlite3.Connection, token: str, visit: str, revision: int, scope: str,
                 plans: dict, lookup: ReplacementLookup) -> dict:
        store = self.timeline.store
        if self.timeline._authorize(db, token, visit, revision)[0] != scope:
            raise WorkflowError(409, "随访授权已变化，请重新核对。")
        items = [{**event, "revision": revision} for event in plans["events"]
                 if event["status"] in {"current", "unverified"}]
        stage = "inactive"
        if plans["team"]:
            _, plan, bound, current = self.previsit._current(db, token, visit, "patient")
            if current:
                progress = self._progress(db, plan, bound, current)
                progress["chart"] = store.previsit_chart_marker(db, visit)
                items.append(progress)
                stage = progress["status"]
            if stage != "changed":
                _, profile, older = self.previsit.prior_rounds(db, plan, bound, current, lookup)
                items.extend(self._history(profile.label, older, bool(bound)))
        else:
            plan = store._visit(db, store._actor(db, token, "patient"), visit)
        task = store._task_projection(db, plan, "patient", local_day())
        return {"tool": "preparation", "team": plans["team"],
                "state": "found" if items else "empty", "stage": stage, "items": items,
                "task": {key: task[key] for key in ("status", "version", "checklist")}}

    @staticmethod
    def _history(specialty: str, older: list[dict], hospital: bool):
        for index, record in enumerate(older):
            signed = record["signed"]
            if not hospital and signed.get("appointment_ref"):
                break
            if record["intake"].get("remember") != "1" or not signed["carry"]:
                continue
            # Earlier versions can be located, but cannot replace the latest decision.
            yield {
                "kind": "previous" if index == 0 else "history_index",
                "title": "上次同科签署事项" if index == 0 else "更早的同科接诊",
                "text": signed["carry"] if index == 0 else "仅供回看，可在诊前资料中核对原记录。",
                "source": f"{specialty} · {signed['author']} · {signed['appointment']}",
                "at": signed["at"], "source_round": record["id"], "source_version": record["version"],
            }

    def _progress(self, db, plan, bound, current: dict) -> dict:
        item = {"kind": "previsit", "title": "本次预问诊", "source": current["profile"].label,
                "at": current["at"], "source_round": current["id"], "version": current["version"]}
        signed = current.get("signed")
        if signed:
            if (signed["appointment"] == plan["appointment"]
                    and signed.get("appointment_ref", "") == (bound["reference"] if bound else "")):
                return {**item, "status": "signed", "text": "本次接诊记录已签署，可回看医生原文。",
                        "at": signed["at"], "source": f"{item['source']} · 医生 · {signed['author']}"}
        elif not self.previsit._appointment_changed(current, plan, bound):
            if current["operation"] == "submit":
                notice = _intake_notice(current["intake"])
                return {**item, "status": "submitted", "text": "诊前资料已提交，请等待接诊医生核对。",
                        **({"notice": notice} if notice else {})}
            action, _ = self.previsit.patient_progress(db, plan)
            if action:
                return {**item, "status": "draft", "text": action["answer"],
                        "source": f"{item['source']} · 诊前草稿",
                        "step": action["previsit_step"], **({"notice": action["notice"]} if "notice" in action else {})}
        return {**item, "status": "changed", "text": "预约已变化，请联系随访团队核对本次诊前资料。"}
