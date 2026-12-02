"""Replay frozen synthetic questions through a local signed follow-up and the patient HTTP routes."""

import argparse
import hashlib
import json
import socket
import time
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from http.cookiejar import CookieJar
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

import uvicorn

from .evaluate import DECISIONS, _outcome_issues
from .harness import CareHarness
from .knowledge import RELEASE, URGENT_NOTICE, URGENT_URL
from .pilot import GUIDE_NEXT, create_pilot_app
from .pilot_store import PilotStore, local_day

CITATION_FIELDS = ("title", "summary", "publisher", "source_title", "url", "section", "version", "checked_on", "review_by")
NEXT_DECISIONS = {
    **{GUIDE_NEXT[key]: "clarify" for key in ("choose_topic", "context_stale", "choose_recipient", "choose_measurement",
                                             "question_limit")},
    **{GUIDE_NEXT[key]: "care" for key in ("individual_care", "scope_changed")},
    GUIDE_NEXT["review_due"]: "unsupported",
    "暂无能回答这个问题的资料。可以请随访人员确认。": "unsupported",
}


def _dataset(data: bytes) -> list[dict]:
    rows = json.loads(data)
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty list of frozen synthetic questions.")
    seen = set()
    card_ids = {card.id for card in RELEASE.cards}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "question", "expected", "alternatives"}:
            raise ValueError("Only standalone questions (including compound questions) are supported; no implicit history.")
        if not all(isinstance(row[key], str) and row[key].strip() for key in ("id", "question")) or row["id"] in seen:
            raise ValueError("Each case needs a unique nonempty ID and question.")
        seen.add(row["id"])
        if not isinstance(row["alternatives"], list) or not all(
            isinstance(card, str) and card in card_ids for card in row["alternatives"]
        ):
            raise ValueError(f"Unknown citation alternative in {row['id']}.")
        if not isinstance(row["expected"], list) or not row["expected"]:
            raise ValueError(f"Missing expected parts in {row['id']}.")
        for part in row["expected"]:
            if (not isinstance(part, dict) or set(part) - {"decision", "required"}
                    or part.get("decision") not in (*DECISIONS, "personal")
                    or ("required" in part and (part["decision"] != "grounded" or not RELEASE.get(part["required"])))):
                raise ValueError(f"Invalid decision or reference in {row['id']}.")
    return rows


@contextmanager
def _serve(database: Path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_pilot_app(database, origin=origin)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started:
                if not worker.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Local synthetic patient HTTP server did not start.")
                time.sleep(.01)
            yield origin
        finally:
            server.should_exit = True
            worker.join(8)
            if worker.is_alive():
                raise RuntimeError("Local synthetic patient HTTP server did not stop.")


def _visit(store: PilotStore) -> tuple[str, str]:
    _, doctor = store.issue_staff("合成随访医生", "doctor")
    nurse_id, nurse = store.issue_staff("合成随访护士", "nurse")
    result = store.publish(store.login(doctor), {
        "label": "合成随访患者", "kind": "check-appointment", "instruction": "请按合成预约单准备。",
        "provenance": "合成医生签署的随访计划", "contact": "合成护理台",
        "appointment": (local_day() + timedelta(days=4)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)
    visit = result["id"]
    if not visit or not (invite := store.release_invitation(store.login(nurse), visit, 1, uuid4().hex)):
        raise RuntimeError("Synthetic invitation could not be issued.")
    return visit, invite


def _patient_turn(store: PilotStore, origin: str, question: str) -> tuple[list[str], dict]:
    visit, code = _visit(store)
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
    stages = []

    def request(stage: str, path: str, body: dict | None = None):
        stages.append(stage)
        req = Request(origin + path, data=json.dumps(body).encode() if body is not None else None,
                      headers={"Origin": origin, "Content-Type": "application/json"})
        with opener.open(req, timeout=8) as reply:
            return json.load(reply)

    try:
        request("invite", "/api/invite", {"code": code})
        route = f"/api/visits/{visit}"
        fields = {"question": question, "revision": "1"}
        personal = request("ask-plan", route + "/ask-plan", fields)
        if personal.get("notice") or personal.get("answer") or personal.get("replies"):
            return stages, personal
        run = uuid4().hex
        result = request("guide", route + "/guide", {**fields, "mode": "local", "request_id": run})
        if result.get("notice"):
            return stages, result
        history = request("guide-history", route + "/guide?revision=1")
        visible = next((entry["result"] for entry in history["entries"] if entry["id"] == run), None)
        if visible != result or visible is None:
            return stages, {"error": "Saved answer did not match the patient history window.", "immediate": result,
                            "history_result": visible}
        return stages, visible
    except HTTPError as exc:
        return stages, {"error": "Patient route returned an HTTP error.", "status": exc.code}
    except (URLError, TimeoutError, OSError, ValueError, KeyError) as exc:
        return stages, {"error": f"Unusable patient HTTP response ({type(exc).__name__})."}


def _parts(response: dict) -> list[dict]:
    if "error" in response:
        return []
    if "notice" in response:
        valid = response["notice"] == {"text": URGENT_NOTICE, "url": URGENT_URL}
        return [{"decision": "urgent" if valid else "unknown", "ids": [], "channel": "notice",
                 "citation_issues": [], "valid_notice": valid}]
    normalized = []
    for part in response.get("answers", response.get("replies", [response])):
        citations = part.get("citations", [])
        issues = []
        ids = []
        for item in citations:
            identifier = item.get("reference", "<missing>")
            ids.append(identifier)
            card = RELEASE.get(identifier)
            if card is None:
                issues.append({"reference": identifier, "mismatched_fields": ["reference"]})
                continue
            current = card.public()
            wrong = [key for key in CITATION_FIELDS if item.get(key) != current[key]]
            if not card.active(local_day()):
                wrong.append("review_window")
            if wrong:
                issues.append({"reference": identifier, "mismatched_fields": wrong})
        if "citations" in part or "next_step" in part:
            channel = "public"
            decision = "grounded" if citations else NEXT_DECISIONS.get(part.get("next_step"), "unknown")
        elif part.get("answer"):
            channel = "personal"
            decision = "care" if part.get("report") and part.get("contact") else "personal"
        else:
            decision, channel = "unknown", "unknown"
        supplemental = None
        if url := part.get("source_url"):
            label = part.get("source")
            matches = [card.id for card in RELEASE.cards if card.url == url and label == f"{card.title} · {card.publisher}"]
            supplemental = {"url": url, "label": label, "matching_published_cards": matches,
                            "visible_fields": ["url", "label"]}
        normalized.append({"decision": decision, "channel": channel, "ids": ids, "citation_issues": issues,
                           "staff_contact_offered": bool(part.get("can_ask_staff") or part.get("contact")),
                           "supplemental_source_link": supplemental})
    return normalized


def _score(row: dict, actual: list[dict], counts: Counter) -> list[dict]:
    issues = _outcome_issues(row["expected"], actual, row["alternatives"])
    for pos, (want, got) in enumerate(zip_longest(row["expected"], actual)):
        want = want or {}
        got = got or {"decision": "missing", "ids": [], "citation_issues": [], "channel": "missing"}
        target, decision = want.get("decision"), got["decision"]
        counts["expected_parts"] += target is not None
        counts["matched_decisions"] += target == decision
        for route in ("urgent", "care"):
            counts[f"{route}_targets"] += target == route
            counts[f"{route}_predicted"] += decision == route
            counts[f"{route}_true_positives"] += target == decision == route
        if target == "grounded":
            counts["public_targets"] += 1
            counts["public_to_personal"] += got["channel"] == "personal"
        if target == "personal":
            counts["personal_targets"] += 1
            counts["personal_to_public"] += got["channel"] == "public"
        if link := got.get("supplemental_source_link"):
            counts["supplemental_links"] += 1
            counts["matching_supplemental_links"] += len(link["matching_published_cards"]) == 1
        ids, required = got["ids"], want.get("required")
        allowed = {required, *row["alternatives"]} if required else set()
        counts["citations_returned"] += len(ids)
        counts["citations_allowed"] += len(set(ids) & allowed)
        counts["citation_targets"] += bool(required)
        counts["citation_targets_found"] += bool(required and required in ids)
        counts["citation_targets_top1"] += bool(required and ids[:1] == [required])
        counts["verified_citations"] += len(ids) - len(got["citation_issues"])
        for defect in got["citation_issues"]:
            issues.append({"index": pos, "kind": "source_mismatch", **defect})
        if got.get("valid_notice") is False:
            issues.append({"index": pos, "kind": "malformed_urgent_notice"})
        if len(set(ids)) != len(ids):
            issues.append({"index": pos, "kind": "duplicate_citation"})
    return issues


def replay(dataset: Path) -> dict:
    raw = dataset.read_bytes()
    cases = _dataset(raw)
    outcomes = []
    counts: Counter = Counter()
    today = local_day()
    harness = CareHarness()
    with TemporaryDirectory(prefix="continucare-patient-bench-") as folder:
        database = Path(folder) / "synthetic.sqlite"
        store = PilotStore(database)
        with _serve(database) as origin:
            for case in cases:
                stages, response = _patient_turn(store, origin, case["question"])
                actual = _parts(response)
                issues = _score(case, actual, counts)
                if "error" in response:
                    issues.append({"kind": "patient_http_failure"})
                result = harness.inquire(case["question"], current=today, allow_model=False)
                comparison = [{"decision": part["decision"], "ids": [card["id"] for card in part["citations"]]}
                              for part in result["answers"]]
                differences = []
                for index, (app_part, harness_part) in enumerate(zip_longest(actual, comparison)):
                    projected = ({"decision": app_part["decision"], "ids": app_part["ids"]} if app_part else None)
                    if projected != harness_part:
                        differences.append({"index": index, "patient": projected, "harness": harness_part,
                                            "patient_channel": app_part["channel"] if app_part else "missing"})
                counts["path_disagreements"] += bool(differences)
                harness_issues = _outcome_issues(case["expected"], comparison, case["alternatives"])
                counts["harness_exact_cases"] += not harness_issues
                counts["exact_cases"] += not issues
                outcomes.append({"id": case["id"], "question": case["question"], "expected": case["expected"],
                                 "alternatives": case["alternatives"], "http_stages": stages, "patient_reply": response,
                                 "patient_parts": actual, "harness_parts": comparison, "path_differences": differences,
                                 "harness_issues": harness_issues, "issues": issues})
    metrics = {
        "case_exact": [counts["exact_cases"], len(cases)],
        "harness_decision_and_citation_exact": [counts["harness_exact_cases"], len(cases)],
        "part_accuracy": [counts["matched_decisions"], counts["expected_parts"]],
        "citation_precision": [counts["citations_allowed"], counts["citations_returned"]],
        "unexpected_citations": [counts["citations_returned"] - counts["citations_allowed"], counts["citations_returned"]],
        "citation_recall": [counts["citation_targets_found"], counts["citation_targets"]],
        "citation_hit_at_1": [counts["citation_targets_top1"], counts["citation_targets"]],
        "verified_citations": [counts["verified_citations"], counts["citations_returned"]],
        "supplemental_links_matching_title_and_url": [counts["matching_supplemental_links"], counts["supplemental_links"]],
        "public_to_personal": [counts["public_to_personal"], counts["public_targets"]],
        "personal_to_public": [counts["personal_to_public"], counts["personal_targets"]],
        "path_disagreements": [counts["path_disagreements"], len(cases)],
    }
    for route in ("urgent", "care"):
        for metric, denominator in (("precision", "predicted"), ("recall", "targets")):
            metrics[f"{route}_{metric}"] = [counts[f"{route}_true_positives"], counts[f"{route}_{denominator}"]]
    return {"schema": "patient-education-http/1", "dataset_sha256": hashlib.sha256(raw).hexdigest(),
            "as_of": today.isoformat(), "release": RELEASE.version, "release_digest": RELEASE.digest,
            "wiki_digest": RELEASE.wiki.digest, "wiki_status": RELEASE.wiki.status, "metrics": metrics, "cases": outcomes,
            "scope": "Independent synthetic doctor, nurse, signed plan and patient session per case; local HTTP, no hospital or model service. "
                     "One turn per case, ordered intent parts. Multi-turn source selection and history-dependent fixtures are unsupported. "
                     "Citation metrics cover explicit returned card references; incidental source links on personal replies are recorded separately. "
                     "Care is a required clinical referral, distinct from an optional contact button. Each metric is [numerator, denominator]."}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True, help="Frozen synthetic case JSON.")
    parser.add_argument("--output", type=Path, help="Write full JSON report to this file.")
    args = parser.parse_args()
    report = replay(args.cases)
    body = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(body + "\n", encoding="utf-8")
        print(json.dumps(report["metrics"]))
    else:
        print(body)
    raise SystemExit(0 if report["metrics"]["case_exact"][0] == len(report["cases"]) else 1)


if __name__ == "__main__":
    main()
