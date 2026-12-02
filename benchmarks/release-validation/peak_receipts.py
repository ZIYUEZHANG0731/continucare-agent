"""Independently classify transport failures and inspect synthetic receipt persistence."""

import json
import os
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import httpx
import pytest

OUT = Path(os.environ["CC_NONBROWSER_OUT"])
SEND = httpx.AsyncClient.send
LOOKUP = {}
ATTEMPTS = {}
READ_ISSUES = []
DATABASE = None


def receipt_attempt(req, *, streamed):
    path = req.url.path.split("/")
    if len(path) != 5 or path[1:3] != ["api", "visits"] or req.method != "POST":
        return None
    visit, operation = path[3:]
    if operation not in {"checkins", "checkin-receipt"}:
        return None
    payload = json.loads(req.content)
    tag = visit, payload["request_id"]
    if operation == "checkin-receipt":
        return tag, operation, None
    data = ATTEMPTS.setdefault(
        tag,
        {
            "payload": payload,
            "same_original": True,
            "observations": [],
            "ever_stream": False,
        },
    )
    data["same_original"] &= payload == data["payload"]
    data["ever_stream"] |= streamed
    return tag, operation, data


def durable_now(tag):
    if DATABASE is None or not DATABASE.is_file():
        return None
    try:
        with closing(
            sqlite3.connect(f"{DATABASE.as_uri()}?mode=ro", uri=True, timeout=0.25)
        ) as source:
            return source.execute(
                "SELECT count(*) FROM followup_checkins WHERE visit_id=? AND request_id=?",
                tag,
            ).fetchone()[0]
    except sqlite3.OperationalError:
        return None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    global DATABASE
    DATABASE = item.funcargs["tmp_path"] / "team.sqlite"
    yield


async def watched(self, request, *args, **kwargs):
    streamed = kwargs.get("stream", False)
    witness = receipt_attempt(request, streamed=streamed)
    try:
        response = await SEND(self, request, *args, **kwargs)
    except httpx.TransportError as exc:
        if witness and witness[2] is not None:
            witness[2]["observations"].append(
                {"transport": type(exc).__name__, "streamed": streamed}
            )
        else:
            READ_ISSUES.append(
                {
                    "method": request.method,
                    "transport": type(exc).__name__,
                    "route_class": "open_case"
                    if request.url.path.startswith("/api/visits/")
                    and len(request.url.path.split("/")) == 4
                    else "other",
                }
            )
        raise
    sample = {"status": response.status_code, "streamed": streamed}
    if response.status_code == 503:
        await response.aread()
        try:
            backend = response.json().get("code")
        except (AttributeError, ValueError):
            backend = None
        sample["code"] = (
            backend if backend in ("storage_busy", "pilot_overloaded") else "other_503"
        )
        if not witness:
            READ_ISSUES.append({"method": request.method, **sample})
    if witness:
        tag, operation, check = witness
        if operation == "checkin-receipt" and response.status_code == 200:
            LOOKUP[tag] = response.json().get("state")
        if check is not None:
            if response.status_code == 503:
                sample["durable_rows_before_possible_retry"] = durable_now(tag)
            check["observations"].append(sample)
    return response


def pytest_configure(config):
    httpx.AsyncClient.send = watched


def pytest_unconfigure(config):
    httpx.AsyncClient.send = SEND


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    yield
    if call.when != "call":
        return
    db = item.funcargs["tmp_path"] / "team.sqlite"
    witnesses = []
    summary = Counter()
    if db.is_file():
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as source:
            for tag, datum in ATTEMPTS.items():
                rows = source.execute(
                    "SELECT revision,trend,body FROM followup_checkins WHERE visit_id=? AND request_id=?",
                    tag,
                ).fetchall()
                expected = datum["payload"]
                expected_fields = (
                    int(expected["revision"]),
                    expected["trend"],
                    expected["body"],
                )
                observation = datum["observations"]
                summary["request_numbers"] += 1
                summary["duplicate_attempts"] += max(len(observation) - 1, 0)
                summary["durable_rows"] += len(rows)
                summary["durable_rows_matching_payload"] += sum(
                    row == expected_fields for row in rows
                )
                if datum["ever_stream"] or any(
                    "code" in hit or "transport" in hit for hit in observation
                ):
                    witnesses.append(
                        {
                            "attempts": observation,
                            "streaming_test": datum["ever_stream"],
                            "same_original": datum["same_original"],
                            "normal_lookup": LOOKUP.get(tag),
                            "durable_rows": len(rows),
                            "payload_matches": all(x == expected_fields for x in rows),
                        }
                    )
    (OUT / "receipt-witness.json").write_text(
        json.dumps(
            {
                "counts": dict(summary),
                "candidate_issues": READ_ISSUES,
                "samples": witnesses,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
