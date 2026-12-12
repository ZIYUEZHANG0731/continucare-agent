"""Observe real synthetic patient commands and optionally inject one local test condition."""

import argparse
import json
import re
import runpy
import sys
from importlib import import_module
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx

PAPER = ("paper_title", "paper_date", "paper_text")
TARGETS = {
    "discover": "continucare_v2.previsit_adaptive",
    "audit": "continucare_v2.previsit_audit.field_combinations",
}


def mask(doc):
    return sum(
        1 << bit for bit, field in enumerate(PAPER) if doc.get(field, "").strip()
    )


def real_receipt(response, requested, version):
    if response.status_code != 200:
        return False
    body = response.json()
    return (
        body.get("stage") == "submitted"
        and mask(body["intake"]) == requested
        and body["version"] == version
    )


def classify(response):
    if response.status_code in (401, 403):
        return "permission"
    if response.status_code == 400:
        message = response.json().get("error", "")
        if "纸面资料需要" in message:
            return "paper_incomplete"
        if "复诊的情况" in message:
            return "core_incomplete"
        return "other_400"
    return "submitted" if response.status_code == 200 else "unexpected_status"


def main():
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("--app", type=Path, required=True)
    options.add_argument("--ledger", type=Path, required=True)
    options.add_argument("--command", choices=tuple(TARGETS), required=True)
    options.add_argument("--allow", type=int, choices=range(1, 7))
    options.add_argument("--fault", choices=("core", "authorization", "receipt"))
    options.add_argument("--fault-at", type=int, choices=range(1, 7))
    options.add_argument("arguments", nargs=argparse.REMAINDER)
    cfg = options.parse_args()
    if cfg.ledger.exists() or bool(cfg.fault) != (cfg.fault_at is not None):
        options.error(
            "Supply a new ledger path and an explicit mask for any local fault."
        )
    root = cfg.app.resolve()
    sys.path.insert(0, str(root))

    from starlette.testclient import TestClient

    from continucare_v2 import previsit_rehearsal

    if (root / "continucare_v2/previsit.py").exists():
        from continucare_v2.previsit import Previsit
    else:
        Previsit = import_module("continucare_v2.ortho_previsit").OrthoPrevisit

    assert Path(previsit_rehearsal.__file__).resolve().parents[1] == root
    replay, request = previsit_rehearsal.replay, TestClient.request
    check_paper = Previsit._paper_valid
    invocation = []
    current = []
    pending = {}
    fault_applied = False

    def local_rule(data, *, complete):
        check_paper(
            data, complete=complete and (cfg.allow is None or mask(data) != cfg.allow)
        )

    def observe_replay(cases, skill):
        labels = list(cases)
        phase = (
            cfg.command
            if all(re.fullmatch(r"paper-[0-7]", key) for key in labels)
            else "fixed"
        )
        slot = {
            "phase": phase,
            "cases": labels,
            "skill": list(skill),
            "calls": [],
            "submissions": [],
            "receipts": [],
        }
        invocation.append(slot)
        current.append(slot)
        try:
            return replay(cases, skill)
        finally:
            assert current.pop() is slot

    def observe_request(client, method, url, *args, **kwargs):
        nonlocal fault_applied
        if not current:
            return request(client, method, url, *args, **kwargs)
        place = urlsplit(str(url)).path
        matched = re.fullmatch(r"(/api/visits/[^/]+/previsit)(?:/(\w+))?", place)
        category = (
            (matched[2] or "read")
            if matched
            else "session"
            if place in ("/api/login", "/api/invite")
            else "other"
        )
        slot = current[-1]
        if matched and category == "submit":
            form = kwargs["json"]
            intended = mask(form)
            if (
                slot["phase"] == "audit"
                and intended == cfg.fault_at
                and not fault_applied
            ):
                if cfg.fault == "core":
                    # Deliberately alter one test request so non-paper validation executes in the real app.
                    form = {**form, **dict.fromkeys(PAPER, ""), "daily": ""}
                    kwargs["json"] = form
                    fault_applied = True
                elif cfg.fault == "authorization":
                    client.cookies.clear()
                    fault_applied = True
            response = request(client, method, url, *args, **kwargs)
            slot["submissions"].append(
                {
                    "intended_mask": intended,
                    "delivered_mask": mask(form),
                    "status": response.status_code,
                    "outcome": classify(response),
                }
            )
            if response.status_code == 200:
                pending[(id(client), matched[1])] = intended, response.json()["version"]
        else:
            response = request(client, method, url, *args, **kwargs)
        actual_length = len(response.content)
        if method == "GET" and (key := (id(client), place)) in pending:
            intended, version = pending.pop(key)
            agrees = real_receipt(response, intended, version)
            returned = agrees
            if (
                slot["phase"] == "audit"
                and intended == cfg.fault_at
                and cfg.fault == "receipt"
                and not fault_applied
            ):
                fault_applied = True
                # Withhold only this receipt view. The application has already saved and served the real receipt.
                body = response.json()
                body["stage"] = "draft"
                response = httpx.Response(200, request=response.request, json=body)
                returned = False
                verified = request(client, method, url, *args, **kwargs)
                slot["calls"].append(
                    {
                        "method": method,
                        "category": "independent_reread",
                        "status": verified.status_code,
                        "body_bytes": len(verified.content),
                    }
                )
                assert real_receipt(verified, intended, version)
            slot["receipts"].append(
                {
                    "mask": intended,
                    "ordinary_app_receipt": agrees,
                    "delivered_to_audit": returned,
                }
            )
        slot["calls"].append(
            {
                "method": method,
                "category": category,
                "status": response.status_code,
                "body_bytes": actual_length,
            }
        )
        return response

    argv = cfg.arguments[1:] if cfg.arguments[:1] == ["--"] else cfg.arguments
    sys.argv = [TARGETS[cfg.command], *argv]
    try:
        with (
            patch.object(previsit_rehearsal, "replay", observe_replay),
            patch.object(TestClient, "request", observe_request),
            patch.object(Previsit, "_paper_valid", staticmethod(local_rule)),
        ):
            runpy.run_module(TARGETS[cfg.command], run_name="__main__")
    finally:
        with cfg.ledger.open("x") as file:
            json.dump(
                {"invocations": invocation, "fault_applied": fault_applied},
                file,
                ensure_ascii=False,
                indent=2,
            )
            file.write("\n")


if __name__ == "__main__":
    main()
