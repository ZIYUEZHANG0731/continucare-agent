"""Read-only, patient-initiated planning over the current authorized episode."""

import hmac
import json
import sqlite3
import time
from collections.abc import Callable
from hashlib import sha256
from threading import BoundedSemaphore

from starlette.concurrency import run_in_threadpool

from .answer_resolution import assess, conflicting_replies
from .handoff_review import Planner
from .longitudinal_memory import LongitudinalMemory
from .model_choice import choose
from .patient_timeline import PatientTimeline
from .pilot_cadence import FollowupCadence
from .previsit import Previsit
from .reply_recovery import can_expand, failure_cause, missing_action, recommend
from .store import WorkflowError
from .timeline_progress import TimelineProgress
from .tool_learning import (
    ACTION_GAP,
    EARLIER_GAPS,
    EARLIER_RULES,
    FEEDBACK_RULES,
    OPTIONAL,
    POLICY_VERSION,
    REPLIES_GAP,
    REPORT_FEEDBACK_RULE,
    REPORTS_UNRESOLVED,
    REQUIRED,
    RULES,
    ToolLearning,
    recovery_tools,
)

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
A corrected report may need a replies check. An unresolved result contains no useful answer
to the preparation question. An uncertain result needs clarification. In either case consider
a different authorized source before finishing. Never treat a patient report as a signed instruction. An unavailable source is not an empty one."""
STALE = "就医记录已有更新，请刷新时间线后重试。"
MODEL_BUDGET = 8.5
CHOICE_TIMEOUT = 3.0
MIN_CHOICE_WINDOW = 0.75


class TimelineWorkspace:
    def __init__(self, timeline: PatientTimeline, progress: TimelineProgress, cadence: FollowupCadence,
                 previsit: Previsit, planner: Planner | None, reviewer: Planner | None = None):
        self.timeline = timeline
        self.progress = progress
        self.cadence = cadence
        self.previsit = previsit
        self.planner = planner
        self.reviewer = reviewer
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
            if tool == "replies" and len(result["events"]) > 2:
                # Bind the next page even if the main timeline has paged past it.
                # No older text is returned or given to the planner at this point.
                return {"tool": tool, "state": "found", "items": items,
                        "_next": result["events"][2:4]}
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

    def feedback_context(self, token: str, visit: str, revision: int, scope: str, snapshot: str,
                         context: str, expected: dict | None = None, *, history: dict | None = None) -> str:
        # Filtered reports and replies can predate the unfiltered timeline's last page.
        current = self._execute("replies", token, visit, revision)
        if expected is not None and expected != current:
            raise WorkflowError(409, STALE)
        reports = self._execute("reports", token, visit, revision) if context else None
        digest = sha256(json.dumps([current, history, reports], sort_keys=True).encode()).hexdigest()
        return f"{scope}:{snapshot}:{context}:{digest}"

    @staticmethod
    def _receipt(db: sqlite3.Connection, scope: str, snapshot: str, goal: str,
                 failed: str, recovery: str, expires: int, replay: tuple[str, ...] = (), context: str = "") -> str:
        key = db.execute("SELECT secret FROM followup_tool_observation_seed WHERE id=1").fetchone()[0]
        prefix = f"{expires}.{failed}.{recovery}"
        if replay:
            prefix += "." + ",".join(replay)
        message = f"timeline-retry/v2:{scope}:{snapshot}:{goal}:{prefix}"
        if context:
            message = f"timeline-retry/v3:{context}:{scope}:{snapshot}:{goal}:{prefix}"
        message += f":policy={POLICY_VERSION[goal]}"
        return prefix + "." + hmac.digest(key, message.encode(), "sha256").hex()

    @staticmethod
    def _report_context(context: str, reports: dict, history: dict | None) -> str:
        return sha256(json.dumps([context, reports, history], sort_keys=True).encode()).hexdigest()

    def _verify_retry(self, scope: str, snapshot: str, goal: str, retry: str,
                      context: str, args: tuple[str, str, int]) -> tuple[str, str, tuple[str, ...]]:
        parts = retry.split(".")
        if len(parts) not in (4, 5) or not retry.isascii() or not parts[0].isdecimal():
            raise WorkflowError(409, STALE)
        expiry, failed, recovery = parts[:3]
        replay = tuple(parts[3].split(",")) if len(parts) == 5 else ()
        if failed in EARLIER_GAPS:
            if not context or "replies" not in replay or (goal, failed, recovery) not in EARLIER_RULES:
                raise WorkflowError(409, STALE)
            history = self._history(*args) if "history" in replay else None
            context = self.feedback_context(*args, scope, snapshot, context, history=history)
        if failed == REPORTS_UNRESOLVED:
            if not context or "reports" not in replay or (goal, failed, recovery) != REPORT_FEEDBACK_RULE:
                raise WorkflowError(409, STALE)
            history = self._history(*args) if "history" in replay else None
            context = self._report_context(context, self._execute("reports", *args), history)
        with self.timeline.store.tx() as db:
            expected = self._receipt(db, scope, snapshot, goal, failed, recovery, int(expiry), replay, context)
        if int(expiry) < time.time() or not hmac.compare_digest(expected, retry):
            raise WorkflowError(409, STALE)
        return failed, recovery, replay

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
                steps: dict, mode: str, retried: bool, *, checks: dict, required: tuple[str, ...] = (),
                attempts: frozenset[tuple[str, str]] = frozenset(), reports_unresolved: bool = False,
                validate: Callable[[sqlite3.Connection], None] | None = None, context: str = "",
                followup: str = "", earlier_failure: str = "", earlier_gap: str = REPLIES_GAP,
                action_example: tuple[str, str] | None = None) -> dict:
        args = (token, visit, revision)
        # Same-specialty recall may need an external appointment check. Keep it outside the writer.
        if "previous" in steps and steps["previous"] != self._execute("previous", *args):
            raise WorkflowError(409, STALE)
        paths = [(failed, recovery) for task, failed, recovery in RULES if task == goal and (
            retried if failed == "history_unavailable" else steps.get(failed, {}).get("state") == "empty"
        )]
        for failed in REQUIRED.get(goal, ()):
            if steps.get(failed, {}).get("state") == "empty" and (failed != "history" or self.timeline.namespace):
                paths.extend((failed, tool) for tool in recovery_tools(goal, failed)
                             if (goal, failed, tool) not in RULES)
        if reports_unresolved:
            # One click, one cause. An inconclusive report is more specific than
            # the simultaneous absence of previous same-specialty instructions.
            paths = [pair for pair in paths if pair != ("previous", "replies")]
            paths.append((REPORTS_UNRESOLVED, "replies"))

        if followup == "earlier":
            paths.append((earlier_gap, "earlier"))

        def relevant(failed: str, recovery: str) -> bool:
            if recovery not in steps or failed == "history_unavailable":
                return True
            # Two verified empty sources contradict an active route in either order.
            # A hit only counts if the recovery followed the failed lookup.
            attempted = (failed, recovery) in attempts
            if failed in (REPORTS_UNRESOLVED, *EARLIER_GAPS):
                return attempted
            if attempted and (steps[recovery]["state"] == "empty" or
                              checks.get(recovery, {}).get("status") == "unsupported"):
                return True
            if list(steps).index(recovery) < list(steps).index(failed):
                return False
            if attempted:
                return mode == "manual" or recovery not in required
            return mode != "manual" and recovery not in required and (goal, failed, recovery) in RULES

        paths = [pair for pair in paths if relevant(*pair)]
        # Acquire the writer before checking evidence so a concurrent withdrawal cannot win the gap.
        writing = validate is not None or any(recovery in steps for _, recovery in paths)
        with self.timeline.store.tx(write=writing) as db:
            # A patient can pause check-ins without changing the timeline snapshot.
            if "agenda" in steps and steps["agenda"] != self._execute("agenda", *args):
                raise WorkflowError(409, STALE)
            authority, current = self.timeline.read(*args)
            if scope != authority or snapshot != current["snapshot"]:
                raise WorkflowError(409, STALE)
            if (followup == "earlier" and "earlier" in steps and mode != "manual"
                    and self.learning.approved(goal, earlier_gap) != "earlier"):
                raise WorkflowError(409, STALE)
            if "reports" in checks and self._execute("reports", *args) != steps["reports"]:
                raise WorkflowError(409, STALE)
            # Other checks can block. Read patient sharing last, including after an initially empty result.
            if "history" in steps and steps["history"]["state"] != "unavailable":
                fresh = self._history(*args)
                if fresh["state"] == "unavailable":
                    steps["history"] = fresh
                elif steps["history"] != fresh:
                    raise WorkflowError(409, STALE)

            if validate is not None:
                validate(db)
            history = steps.get("history", {}).get("state")
            partial = history == "unavailable"
            offers, discovery = [], []
            feedback = ""
            binding = ""
            if goal == "visit" and "replies" in steps:
                binding = self.feedback_context(*args, scope, snapshot, context, steps["replies"],
                                                history=steps.get("history"))
            expires = int(time.time()) + 300
            # Recheck prior optional sources on a supplement. A patient should not lose
            # a result or generate new evidence simply by replaying a previous lookup.
            replay = tuple(tool for tool in OPTIONAL.get(goal, ())
                           if tool in steps and steps[tool]["state"] != "unavailable")

            def receipt(failed: str, recovery: str) -> str:
                bound = binding if failed in EARLIER_GAPS else context
                if failed == REPORTS_UNRESOLVED:
                    bound = self._report_context(context, steps["reports"], steps.get("history"))
                return self._receipt(db, scope, snapshot, goal, failed, recovery, expires, replay, bound)

            for failed, recovery in paths:
                discovered = (goal, failed, recovery) not in RULES
                if (failed == "history_unavailable" and history == "empty") or (discovered and partial):
                    continue
                if recovery not in steps:
                    if followup and recovery != "earlier":
                        continue
                    if recovery == "history" and not self.timeline.namespace:
                        continue
                    if not any(row["tool"] == recovery for row in offers + discovery):
                        target = discovery if discovered else offers
                        target.append({"tool": recovery, "failed": failed, "retry": receipt(failed, recovery)})
                    continue
                if failed != "history_unavailable" and steps[recovery]["state"] == "unavailable":
                    continue
                decision = checks.get(recovery, {}).get("status")
                if failed in EARLIER_GAPS and decision != "supported":
                    self.learning.observe(db, *args, goal, failed, recovery, False, namespace=self.timeline.namespace,
                                          selected=mode == "manual", cause=earlier_failure or "uncertain")
                    continue
                if decision == "uncertain":
                    continue
                found = decision == "supported" if decision else bool(steps[recovery]["items"])
                self.learning.observe(db, *args, goal, failed, recovery, found, namespace=self.timeline.namespace,
                                      selected=mode == "manual", context=binding,
                                      action_example=action_example if failed == ACTION_GAP else None)
                rule = (goal, failed, recovery)
                if found and rule in FEEDBACK_RULES:
                    feedback = self.learning.feedback_basis(db, *args, namespace=self.timeline.namespace,
                                                            context=binding, rule=rule)
            if "replies" in steps:
                steps["replies"].pop("_next", None)
            for tool, check in checks.items():
                if steps[tool]["state"] != "unavailable":
                    steps[tool]["resolution"] = check
            result = {"mode": mode, "steps": list(steps.values()), "snapshot": snapshot, "offers": offers,
                      "partial": partial, "recovered": retried and history == "found"}
            if followup in ("document", "task"):
                result["clarify"] = followup
            if feedback:
                result["feedback"] = ("h." if "history" in steps else "") + feedback
            if discovery:
                result["discovery"] = discovery
            if partial:
                result["retry"] = receipt("history_unavailable", "history")
            return result

    async def ask(self, token: str, visit: str, revision: int, goal: str, retry: str = "", *,
                  required: tuple[str, ...] = (), validate: Callable[[sqlite3.Connection], None] | None = None,
                  context: str = "", question: str = "", deadline: float | None = None, intent: str = "") -> dict:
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
        pending.extend(t for t in required if t in tools and t not in pending)
        mode = "model" if self.planner else "local"
        attempts = set()
        retried = False
        missing = ""
        # Replaying a prior optional lookup must not turn it into an explicit patient request.
        review_reports = goal == "visit" and bool(context) and "reports" in required
        reports_unresolved = False
        if retry:
            failed, recovery, replay = await run_in_threadpool(self._verify_retry, scope, snapshot, goal, retry, context, args)
            retried = failed == "history_unavailable"
            if failed == REPORTS_UNRESOLVED and (not review_reports or "replies" in required):
                raise WorkflowError(409, STALE)
            # The earlier page is conditional on a fresh assessment of the
            # current page. Never add it to the general planner's choices.
            if failed in EARLIER_GAPS:
                requested = replay
            else:
                if not retried and failed != REPORTS_UNRESOLVED and failed not in pending:
                    raise WorkflowError(409, STALE)
                requested = (*replay, recovery)
            if any(t not in tools for t in requested):
                raise WorkflowError(409, STALE)
            required = (*required, *requested)
            pending.extend(t for t in requested if t not in pending)
            attempts.add((failed, recovery))
            if not retried:
                missing, mode = failed, "manual"

        if deadline is None:
            deadline = time.monotonic() + MODEL_BUDGET
        steps: dict[str, dict] = {}
        checks: dict[str, dict] = {}
        evidence: dict = {}

        def observation(name: str) -> dict:
            state = steps[name]["state"]
            # Keep corrected/unavailable distinct. A successful read may still be unhelpful.
            if name in checks and (name == "replies" or (intent and state == "found")):
                decision = checks[name]["status"]
                if decision != "supported":
                    state = "unresolved" if decision == "unsupported" else "uncertain"
            return {"tool": name, "state": state}

        while tools:
            tool = None
            if mode == "model" and self.planner and (len(tools) > 1 or not pending):
                available = tools if pending else [*tools, "finish"]
                observations = {"goal": goal, "available": available.copy(), "required": pending.copy(),
                                "results": [observation(name) for name in steps]}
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
            if goal == "visit" and step["items"] and (tool == "replies" or (question and tool in ("history", "reports"))):
                checks[tool] = await assess(question, step, self.reviewer, self.slots, deadline, intent=intent,
                                            evidence=evidence if tool == "replies" else None)
            failed = tool if step["state"] == "empty" and recovery_tools(goal, tool) else ""
            # Wait for the requested report before applying the broader previous-visit
            # rule. Otherwise tool order alone can preempt a patient's supplement.
            if review_reports and failed == "previous" and "reports" in tools:
                failed = ""
            if review_reports and tool == "reports":
                reports_unresolved = checks.get(tool, {}).get("status") == "unsupported"
                if missing == REPORTS_UNRESOLVED and not reports_unresolved:
                    raise WorkflowError(409, STALE)
                if steps.get("previous", {}).get("state") == "empty":
                    failed = "previous"
                if (reports_unresolved and not retry and "replies" in tools and "replies" not in required
                        and await run_in_threadpool(self.learning.approved, goal, REPORTS_UNRESOLVED) == "replies"):
                    attempts.add((REPORTS_UNRESOLVED, "replies"))
                    if "replies" not in pending:
                        pending.append("replies")
            if tool == missing and step["state"] != "empty":
                raise WorkflowError(409, STALE)
            if mode != "manual" and failed:
                approved = await run_in_threadpool(self.learning.approved, goal, failed)
                if failed == "previous" and reports_unresolved and approved in ("reports", "replies"):
                    approved = None
                if approved and (failed != "history" or self.timeline.namespace):
                    if approved in tools or steps.get(approved, {}).get("state") == "empty" or (
                            checks.get(approved, {}).get("status") == "unsupported"):
                        attempts.add((failed, approved))
                    if approved in tools and approved not in pending:
                        pending.append(approved)
            steps[tool] = step
        followup = evidence.get("clarify", "")
        page = steps.get("replies", {}).get("_next")
        earlier_failure = ""
        current_check = checks.get("replies", {})
        action_example = missing_action(current_check, evidence)
        earlier_gap = ACTION_GAP if action_example else REPLIES_GAP
        manual = missing in EARLIER_GAPS
        if manual and missing != earlier_gap:
            raise WorkflowError(409, STALE)
        if context and page and conflicting_replies(question, steps["replies"]["items"], page):
            if manual:
                raise WorkflowError(409, STALE)
            followup = "conflict"
            steps["earlier"] = {"tool": "earlier", "state": "found", "items": page}
            checks["earlier"] = checks["replies"] = {"status": "uncertain", "reason": "conflict", "mode": "local"}
        elif (context and page and self.reviewer
                and (action_example or can_expand(current_check, evidence))
                and not any(s["state"] == "unavailable" for s in steps.values())):
            followup = "earlier" if manual else await recommend(self.reviewer, evidence, self.slots, deadline)
            # Approval authorizes execution only when the current lookup still
            # calls for it. A different patient may need clarification instead.
            if followup == "earlier" and (manual or (
                not retry and await run_in_threadpool(self.learning.approved, goal, earlier_gap) == "earlier"
            )):
                combined = {"tool": "replies", "items": steps["replies"]["items"] + page}
                combined_evidence: dict = {}
                checks["earlier"] = await assess(question, combined, self.reviewer, self.slots, deadline,
                                                 intent=intent, evidence=combined_evidence)
                earlier_failure = failure_cause(checks["earlier"], combined_evidence)
                if (action_example and checks["earlier"]["status"] == "unsupported"
                        and missing_action(checks["earlier"], combined_evidence) == action_example):
                    earlier_failure = "source"
                steps["earlier"] = {"tool": "earlier", "state": "found", "items": page}
                attempts.add((earlier_gap, "earlier"))
        elif manual:
            raise WorkflowError(409, STALE)
        return await run_in_threadpool(self._finish, *args, scope, snapshot, goal, steps, mode, retried,
                                       checks=checks, required=required, attempts=frozenset(attempts),
                                       reports_unresolved=reports_unresolved, validate=validate, context=context,
                                       followup=followup, earlier_failure=earlier_failure,
                                       earlier_gap=earlier_gap, action_example=action_example)
