"""Read-only, patient-initiated planning over the current authorized episode."""

import hmac
import sqlite3
import time
from threading import BoundedSemaphore

from starlette.concurrency import run_in_threadpool

from .handoff_review import Planner
from .longitudinal_memory import LongitudinalMemory
from .model_choice import choose
from .patient_timeline import PatientTimeline
from .pilot_cadence import FollowupCadence
from .previsit import Previsit
from .store import WorkflowError
from .timeline_progress import TimelineProgress
from .tool_learning import RULES, ToolLearning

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
SOURCES = {"reports": ("report", "correction"), "replies": ("reply", "question_reply", "cadence_reply")}
PROMPT = """Plan the next step of a read-only patient task. Return exactly one JSON object
{"tool":"name"} using a name from available. Never supply arguments. Check required sources
first. Inspect results before deciding whether a further lookup helps. Choose finish when done.
visit: prepare for a return visit. If previous is empty, consider history or recent reports for context.
continuity: compare current tasks with authorized prior visits across specialties.
If history is empty or unavailable, look for previous same-specialty instructions.
If history and agenda are both found, finish.
followup: compare patient reports and staff responses. If replies is empty, check agenda.
history reads patient-shared signed instructions from other specialties. previous reads
prior instructions in the same specialty. agenda checks the current task or appointment.
reports reads the latest reports and corrections. replies reads current signed responses.
A corrected report may need a replies check. An unavailable source is not an empty one."""
STALE = "就医记录已有更新，请刷新时间线后重试。"
MODEL_BUDGET = 8.5
CHOICE_TIMEOUT = 3.0
MIN_CHOICE_WINDOW = 0.75


class TimelineWorkspace:
    def __init__(self, timeline: PatientTimeline, progress: TimelineProgress, cadence: FollowupCadence,
                 previsit: Previsit, planner: Planner | None):
        self.timeline = timeline
        self.progress = progress
        self.cadence = cadence
        self.previsit = previsit
        self.planner = planner
        self.memory = LongitudinalMemory(timeline.store)
        self.learning = ToolLearning(timeline.store)
        self.slots = BoundedSemaphore(4)

    def read(self, token: str, visit: str, revision: int) -> dict:
        data = None
        if self.progress.endpoint:
            scope = self.timeline.scope(token, visit, revision)
        else:
            scope, data = self.timeline.read(token, visit, revision)
        try:
            bookmark = self.progress.read(scope)
        except WorkflowError as error:
            if error.status != 503:
                raise
            bookmark = None
        if data is None:
            # Recheck authority after the external read before fetching any event text.
            current, data = self.timeline.read(token, visit, revision)
            if scope != current:
                raise WorkflowError(409, STALE)
        return {**data, "bookmark": bookmark}

    def bookmark(self, token: str, visit: str, revision: int, previous: str, snapshot: str) -> dict:
        scope, data = self.timeline.read(token, visit, revision)
        if data["snapshot"] != snapshot:
            raise WorkflowError(409, STALE)
        self.progress.save(scope, previous, snapshot)
        return {"bookmark": snapshot}

    def _execute(self, tool: str, token: str, visit: str, revision: int) -> dict:
        if tool in SOURCES:
            _, result = self.timeline.read(token, visit, revision, kinds=SOURCES[tool], current_only=True)
            items = result["events"][:2]
        elif tool == "history":
            records = self.memory.read(token, visit, revision, namespace=self.timeline.namespace,
                                       include_candidates=False)
            items = [{"at": entry["at"], "text": entry["text"], "source_visit": entry["source_visit"],
                      "source_round": entry["source_round"], "source_version": entry["source_version"],
                      "source": " · ".join((entry["specialty_label"], entry["source"], entry["appointment"]))}
                     for entry in records["entries"]]
        elif tool == "previous":
            previous = self.previsit.recall(token, visit, revision)
            items = [{"at": previous["at"], "text": previous["text"],
                      "source": " · ".join((previous["specialty_label"], previous["author"], previous["appointment"]))}
                     ] if previous else []
        elif tool == "agenda":
            action, _ = self.cadence.patient_agenda(token, visit, revision)
            if action:
                items = [{"text": action["answer"], "source": action["source"],
                          **({"notice": action["notice"]} if action.get("notice") else {})}]
            else:
                _, plans = self.timeline.read(token, visit, revision, kinds=("plan",))
                items = [item for item in plans["events"] if item["status"] in {"current", "unverified"}]
        else:
            raise ValueError("Unknown timeline tool")
        state = "found" if items else "empty"
        if any(item.get("kind") == "correction" for item in items):
            state = "corrected"
        return {"tool": tool, "state": state, "items": items}

    @staticmethod
    def _receipt(db: sqlite3.Connection, scope: str, snapshot: str, goal: str,
                 failed: str, recovery: str, expires: int) -> str:
        key = db.execute("SELECT secret FROM followup_tool_observation_seed WHERE id=1").fetchone()[0]
        prefix = f"{expires}.{failed}.{recovery}"
        message = f"timeline-retry/v2:{scope}:{snapshot}:{goal}:{prefix}"
        return prefix + "." + hmac.digest(key, message.encode(), "sha256").hex()

    def _verify_retry(self, scope: str, snapshot: str, goal: str, retry: str) -> tuple[str, str]:
        parts = retry.split(".")
        if len(parts) != 4 or not retry.isascii() or not parts[0].isdecimal():
            raise WorkflowError(409, STALE)
        expiry, failed, recovery, _ = parts
        with self.timeline.store.tx() as db:
            expected = self._receipt(db, scope, snapshot, goal, failed, recovery, int(expiry))
        if int(expiry) < time.time() or not hmac.compare_digest(expected, retry):
            raise WorkflowError(409, STALE)
        return failed, recovery

    def _history(self, token: str, visit: str, revision: int) -> dict:
        try:
            return self._execute("history", token, visit, revision)
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
        except WorkflowError as error:
            if error.status != 503:
                raise
        return {"tool": "history", "state": "unavailable", "items": []}

    def _finish(self, token: str, visit: str, revision: int, scope: str, snapshot: str, goal: str,
                steps: dict, mode: str, retried: bool) -> dict:
        args = (token, visit, revision)
        # Same-specialty recall may need an external appointment check. Keep it outside the writer.
        if "previous" in steps and steps["previous"] != self._execute("previous", *args):
            raise WorkflowError(409, STALE)
        paths = [(failed, recovery) for task, failed, recovery in RULES if task == goal and (
            retried if failed == "history_unavailable" else steps.get(failed, {}).get("state") == "empty"
        )]
        # Acquire the writer before checking evidence so a concurrent withdrawal cannot win the gap.
        with self.timeline.store.tx(write=any(recovery in steps for _, recovery in paths)) as db:
            # A patient can pause check-ins without changing the timeline snapshot.
            if "agenda" in steps and steps["agenda"] != self._execute("agenda", *args):
                raise WorkflowError(409, STALE)
            authority, current = self.timeline.read(*args)
            if scope != authority or snapshot != current["snapshot"]:
                raise WorkflowError(409, STALE)
            # Other checks can block. Read patient sharing last, including after an initially empty result.
            if "history" in steps and steps["history"]["state"] != "unavailable":
                fresh = self._history(*args)
                if fresh["state"] == "unavailable":
                    steps["history"] = fresh
                elif steps["history"] != fresh:
                    raise WorkflowError(409, STALE)

            history = steps.get("history", {}).get("state")
            partial = history == "unavailable"
            offers = []
            expires = int(time.time()) + 300
            for failed, recovery in paths:
                if failed == "history_unavailable" and history == "empty":
                    continue
                if recovery not in steps:
                    if recovery != "history" or self.timeline.namespace:
                        offers.append({"tool": recovery, "failed": failed,
                                       "retry": self._receipt(db, scope, snapshot, goal, failed, recovery, expires)})
                    continue
                if failed != "history_unavailable" and (
                    list(steps).index(recovery) < list(steps).index(failed) or steps[recovery]["state"] == "unavailable"
                ):
                    continue
                self.learning.observe(db, token, visit, revision, goal, failed, recovery,
                                      bool(steps[recovery]["items"]), namespace=self.timeline.namespace)
            result = {"mode": mode, "steps": list(steps.values()), "snapshot": snapshot, "offers": offers,
                      "partial": partial, "recovered": retried and history == "found"}
            if partial:
                result["retry"] = self._receipt(db, scope, snapshot, goal, "history_unavailable", "history", expires)
            return result

    async def ask(self, token: str, visit: str, revision: int, goal: str, retry: str = "") -> dict:
        if goal not in REQUIRED:
            raise WorkflowError(400, "请选择要核对的就医记录。")
        args = (token, visit, revision)
        scope, initial = await run_in_threadpool(self.timeline.read, *args)
        snapshot = initial["snapshot"]
        if goal == "continuity" and not initial["team"]:
            raise WorkflowError(403, "当前随访没有跨科接诊记录。")
        pending = list(REQUIRED[goal])
        if goal == "visit" and not initial["team"]:
            pending.remove("previous")
        tools = pending + list(OPTIONAL[goal])
        if goal == "visit" and not (initial["team"] and self.timeline.namespace):
            tools.remove("history")
        mode = "model" if self.planner else "local"
        retried = False
        missing = ""
        if retry:
            failed, recovery = await run_in_threadpool(self._verify_retry, scope, snapshot, goal, retry)
            if recovery not in tools:
                raise WorkflowError(409, STALE)
            if recovery not in pending:
                pending.append(recovery)
            retried = failed == "history_unavailable"
            if not retried:
                missing, mode = failed, "manual"

        deadline = time.monotonic() + MODEL_BUDGET
        steps: dict[str, dict] = {}
        while tools:
            tool = None
            if mode == "model" and self.planner and (len(tools) > 1 or not pending):
                available = tools if pending else [*tools, "finish"]
                observations = {"goal": goal, "available": available.copy(), "required": pending.copy(),
                                "results": [{"tool": name, "state": step["state"]} for name, step in steps.items()]}
                if deadline - time.monotonic() >= MIN_CHOICE_WINDOW:
                    tool = await choose(self.planner, PROMPT, observations, tuple(available), key="tool",
                                        slots=self.slots, deadline=deadline, timeout=CHOICE_TIMEOUT)
                if tool is None:
                    mode = "fallback"
            if tool == "finish" or (not tool and not pending):
                break
            tool = tool or pending[0]
            tools.remove(tool)
            if tool in pending:
                pending.remove(tool)
            if tool == "history":
                step = await run_in_threadpool(self._history, *args)
                if (not retry and step["state"] == "unavailable"
                        and await run_in_threadpool(self.learning.approved, goal, "history_unavailable")):
                    retried = True
                    step = await run_in_threadpool(self._history, *args)
            else:
                step = await run_in_threadpool(self._execute, tool, *args)
            if tool == missing and step["state"] != "empty":
                raise WorkflowError(409, STALE)
            if mode != "manual" and step["state"] == "empty" and any(rule[:2] == (goal, tool) for rule in RULES):
                approved = await run_in_threadpool(self.learning.approved, goal, tool)
                if approved in tools and approved not in pending:
                    pending.append(approved)
            steps[tool] = step
        return await run_in_threadpool(self._finish, *args, scope, snapshot, goal, steps, mode, retried)
