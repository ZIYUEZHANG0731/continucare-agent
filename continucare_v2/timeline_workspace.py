"""Read-only, patient-initiated planning over the current authorized episode."""

import time
from threading import BoundedSemaphore

from starlette.concurrency import run_in_threadpool

from .handoff_review import Planner
from .model_choice import choose
from .patient_timeline import PatientTimeline
from .pilot_cadence import FollowupCadence
from .previsit import Previsit
from .store import WorkflowError
from .timeline_progress import TimelineProgress

REQUIRED = {"visit": ("previous", "agenda"), "followup": ("reports", "replies")}
OPTIONAL = {"visit": ("reports", "replies"), "followup": ("agenda",)}
SOURCES = {"reports": ("report", "correction"), "replies": ("reply", "question_reply", "cadence_reply")}
PROMPT = """Choose the next read-only tool for a patient preparing for a visit (visit)
or checking their recent reports and staff responses (followup). Return only {"tool":"name"}
from available. Cover required tools before finish. Use results to adapt the plan.
previous retrieves consented prior instructions. agenda checks the next pending task.
reports reads the latest reports including replacements. replies reads current signed responses.
If a previous instruction is absent, consider reports. After corrections consider replies.
For a followup with no reply consider agenda. Finish when no more reads are useful."""
STALE = "就医记录已有更新，请刷新时间线后重试。"


class TimelineWorkspace:
    def __init__(self, timeline: PatientTimeline, progress: TimelineProgress, cadence: FollowupCadence,
                 previsit: Previsit, planner: Planner | None):
        self.timeline = timeline
        self.progress = progress
        self.cadence = cadence
        self.previsit = previsit
        self.planner = planner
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

    async def ask(self, token: str, visit: str, revision: int, goal: str) -> dict:
        if goal not in REQUIRED:
            raise WorkflowError(400, "请选择要核对的就医记录。")
        scope, initial = await run_in_threadpool(self.timeline.read, token, visit, revision)
        pending = list(REQUIRED[goal])
        if goal == "visit" and not initial["team"]:
            pending.remove("previous")
        tools = pending + list(OPTIONAL[goal])
        mode = "model" if self.planner else "local"
        deadline = time.monotonic() + 4
        steps: list[dict] = []
        while tools:
            tool = None
            if mode == "model" and self.planner and (len(tools) > 1 or not pending):
                available = tools if pending else [*tools, "finish"]
                observations = {"goal": goal, "available": available.copy(), "required": pending.copy(),
                                "results": [{"tool": step["tool"], "state": step["state"]} for step in steps]}
                tool = await choose(self.planner, PROMPT, observations, tuple(available), key="tool",
                                    slots=self.slots, deadline=deadline, timeout=1.5)
                if tool is None:
                    mode = "fallback"
            if tool == "finish" or (not tool and not pending):
                break
            tool = tool or pending[0]
            tools.remove(tool)
            if tool in pending:
                pending.remove(tool)
            steps.append(await run_in_threadpool(self._execute, tool, token, visit, revision))
        # Linked consent and pending tasks can change without an event in this visit.
        for step in steps:
            if step["tool"] in {"previous", "agenda"} and step["items"]:
                fresh = await run_in_threadpool(self._execute, step["tool"], token, visit, revision)
                if step != fresh:
                    raise WorkflowError(409, STALE)
        current_scope, current = await run_in_threadpool(self.timeline.read, token, visit, revision)
        if scope != current_scope or initial["snapshot"] != current["snapshot"]:
            raise WorkflowError(409, STALE)
        return {"mode": mode, "steps": steps, "snapshot": current["snapshot"]}
