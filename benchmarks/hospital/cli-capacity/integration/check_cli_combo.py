"""Use the ordinary CLI to check bound admission, terminal gzip, and sessions."""

import asyncio
import gzip
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import timedelta
from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

import httpx
from playwright.async_api import async_playwright, expect
from replay_current import BOUNDED, SOURCE, arguments, launcher

FLAGS = (BOUNDED, "--pilot-terminal-gzip-level", "1")
LABEL = "合成集成计划"


def prepare(store, today):
    _, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse, nurse_code = store.issue_staff("合成护士", "nurse")
    _, terminal_code = store.issue_staff("合成医院终端", "terminal")
    doctor, nurse_token = store.login(doctor_code), store.login(nurse_code)
    fields = {"kind": "check-appointment", "label": LABEL, "instruction": "合成计划供本机集成核对。",
              "provenance": "合成签发", "contact": "合成随访科室", "appointment": (today + timedelta(days=3)).isoformat()}
    cases = [store.publish(doctor, fields, uuid4().hex, nurse=nurse)["id"] for _ in range(32)]
    visit = cases[-1]
    return terminal_code, store.release_invitation(nurse_token, visit, 1, uuid4().hex), visit


async def session(client, endpoint, code):
    response = await client.post(endpoint, json={"code": code})
    response.raise_for_status()
    return response.json()["account"], client.cookies["continucare_pilot"]


def auth(account):
    actor, token = account
    return {"Cookie": f"continucare_pilot={token}", "X-Continu-Actor": actor}


async def verify_http(client, terminal, patient, visit):
    headers = auth(terminal)
    plain = await client.get("/api/terminal", headers=headers | {"Accept-Encoding": "identity"})
    gzip = await client.get("/api/terminal", headers=headers | {"Accept-Encoding": "gzip"})
    assert plain.status_code == gzip.status_code == 200
    assert len(plain.content) > 1024 and gzip.num_bytes_downloaded < plain.num_bytes_downloaded
    assert "content-encoding" not in plain.headers and gzip.headers["content-encoding"] == "gzip"
    assert gzip.headers["vary"] == "Accept-Encoding"
    assert gzip.headers["etag"] == plain.headers["etag"] and gzip.headers["etag"].startswith("W/")
    original, decoded = plain.json(), gzip.json()
    assert original.pop("as_of") and decoded.pop("as_of")
    assert original == decoded and len(original["visits"]) == 32
    validate = {"If-None-Match": gzip.headers["etag"], "Accept-Encoding": "gzip"}
    conditional = await client.get("/api/terminal", headers=headers | validate)
    assert conditional.status_code == 304 and conditional.content == b""
    assert conditional.headers["etag"] == gzip.headers["etag"]
    assert conditional.headers["vary"] == "Accept-Encoding" and "content-encoding" not in conditional.headers
    stale = await client.get("/api/terminal", headers=headers | validate | {"X-Continu-Actor": patient[0]})
    assert stale.status_code == 401 and stale.json()["code"] == "session_changed"
    desk = await client.get("/api/visits", headers=headers | {"Accept-Encoding": "gzip"})
    summary = await client.get(f"/api/visits/{visit}", headers=auth(patient) | {"Accept-Encoding": "gzip",
                                                                            "X-Continu-View": "patient-current-plan"})
    assert desk.status_code == summary.status_code == 200
    assert all("content-encoding" not in response.headers for response in (stale, desk, summary))
    assert summary.json()["id"] == visit and summary.json()["revision"] == 1
    return {"terminal_identity": plain.status_code, "terminal_gzip": gzip.status_code, "terminal_cases": 32,
            "terminal_identity_wire_bytes": plain.num_bytes_downloaded, "terminal_gzip_wire_bytes": gzip.num_bytes_downloaded,
            "weak_etag_matched": True, "conditional_status": conditional.status_code, "conditional_body_bytes": 0,
            "stale_actor_status": stale.status_code, "legacy_session_desk_status": desk.status_code,
            "legacy_session_patient_status": summary.status_code, "nonterminal_content_encoding": "identity"}


async def verify_browser(origin, terminal, patient, visit):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            desk = await browser.new_context(viewport={"width": 1280, "height": 800})
            phone = await browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            for context, account in ((desk, terminal), (phone, patient)):
                await context.add_cookies([{"name": "continucare_pilot", "value": account[1], "url": origin,
                                            "httpOnly": True, "sameSite": "Strict"}])
            window = await desk.new_page()
            async with window.expect_response(lambda r: r.url == origin + "/api/terminal" and r.status == 200) as collection:
                await window.goto(origin + "/preparation")
            board = await collection.value
            await expect(window.locator("#terminal-appointment-read")).to_be_visible()
            assert (await board.all_headers())["content-encoding"] == "gzip"
            patient_screen = await phone.new_page()
            async with patient_screen.expect_response(lambda r: r.url == origin + f"/api/visits/{visit}" and r.status == 200) as detail:
                await patient_screen.goto(origin + "/preparation")
            response = await detail.value
            await expect(patient_screen.get_by_role("heading", name=LABEL, exact=True)).to_be_visible()
            assert "content-encoding" not in await response.all_headers()
            assert await patient_screen.evaluate("document.documentElement.scrollWidth <= innerWidth")
            return {"engine": "chromium", "terminal_board_visible": True, "terminal_browser_encoding": "gzip",
                    "patient_plan_visible": True, "phone_identity": True, "phone_width_px": 390}
        finally:
            await browser.close()


async def run(args):
    archive, output = args.archive.resolve(), args.output.resolve()
    sys.path[:0] = [str(archive), str(args.cli_harness.resolve())]
    import run_cli_capacity as cli

    from continucare_v2.pilot_store import PilotStore, local_day

    output.mkdir(parents=True)
    database = output / "ward.sqlite"
    terminal_code, invitation, visit = prepare(PilotStore(database), local_day())
    async with (cli.cli(archive, output) as origin,
                httpx.AsyncClient(base_url=origin, headers={"Origin": origin}, trust_env=False) as client):
        terminal = await session(client, "/api/login", terminal_code)
        client.cookies.clear()
        patient = await session(client, "/api/invite", invitation)
    (output / "service.log").rename(output / "ordinary-session-service.log")

    backup = output / "backup"
    backup.mkdir()
    backup_file = backup / "ward.sqlite"
    start = asyncio.create_subprocess_exec
    flagged = launcher(FLAGS)

    async def start_server_or_browser(*argv, **kwargs):
        selected = flagged if argv[1:3] == ("-m", "continucare_v2") else start
        return await selected(*argv, **kwargs)

    with patch.object(asyncio, "create_subprocess_exec", start_server_or_browser):
        async with cli.cli(archive, output) as origin, httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            http = await verify_http(client, terminal, patient, visit)
            browser = await verify_browser(origin, terminal, patient, visit)
            env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ", "TMPDIR") if k in os.environ}
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            exporter = await start(sys.executable, "-m", "continucare_v2", "--pilot", "--db", str(database),
                                   "--backup-to", str(backup_file), cwd=archive, env=env,
                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            report, _ = await asyncio.wait_for(exporter.communicate(), timeout=20)
            assert exporter.returncode == 0 and b"Backup integrity check passed." in report
            assert (await client.get("/api/terminal", headers=auth(terminal))).status_code == 200
        with closing(sqlite3.connect(backup_file.as_uri() + "?mode=ro", uri=True)) as sql:
            assert sql.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert sql.execute("PRAGMA foreign_key_check").fetchall() == []
            assert sql.execute("SELECT count(*) FROM account_sessions").fetchone()[0] == 0
            assert sql.execute("SELECT withdrawn FROM visits WHERE id=?", (visit,)).fetchone() == (1,)
        async with cli.cli(archive, backup) as origin, httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            terminal_denied = await client.get("/api/terminal", headers=auth(terminal))
            patient_denied = await client.get(f"/api/visits/{visit}", headers=auth(patient))
            assert [terminal_denied.status_code, patient_denied.status_code] == [401, 401]
    result = {"app_source": SOURCE, "patch_sha256": sha256(gzip.decompress((args.cli_harness / "admission.patch.gz").read_bytes())).hexdigest(),
              "cli_options": FLAGS, "http": http, "browser": browser,
              "backup": {"cli_operator_exit": 0, "source_terminal_session_after_backup": 200,
                         "integrity_check": "ok", "foreign_key_errors": 0, "backup_session_rows": 0,
                         "original_visit_marked_withdrawn": True, "backup_terminal_old_session": 401,
                         "backup_patient_old_session": 401}}
    (output / "combo.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    asyncio.run(run(arguments()))
