"""Race two edits per synthetic patient, then verify the visible next step over HTTP."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier
from uuid import uuid4

from counterchecks import DEPARTMENTS
from transfer import open_round
from workflows import check, client, request, team


def exercise():
    with team() as clinic, ExitStack() as sessions:
        drafts = []
        for specialty in DEPARTMENTS * 6:
            patient = sessions.enter_context(client(clinic[0]))
            path, state, _ = open_round(clinic, patient, specialty)
            drafts.append((patient, path, state))

        gate = Barrier(2 * len(drafts), timeout=20)

        def save(index):
            slot, side = divmod(index, 2)
            patient, path, state = drafts[slot]
            payload = {"revision": str(state["revision"]), "round": state["round"], "version": str(state["version"]),
                       "request_id": uuid4().hex, "reason": f"合成草稿 {index}"}
            if side:
                payload["changes"] = "合成变化"
            gate.wait()
            return patient.post(path + "/previsit/save", json=payload, timeout=20).status_code

        def verify(slot):
            patient, path, state = drafts[slot]
            pair = statuses[2 * slot:2 * slot + 2]
            check(sorted(pair) == [200, 409])
            winner = pair.index(200)
            saved = request(patient, path + "/previsit")
            check(saved["version"] == state["version"] + 1 and saved["round"] == state["round"])
            check(saved["intake"]["reason"] == f"合成草稿 {2 * slot + winner}")
            check(bool(saved["intake"].get("changes")) == bool(winner))
            home = request(patient, path + "/checkins")["cadence"]["next_action"]
            cadence = request(patient, path + "/cadence")["next_action"]
            answer = request(patient, path + "/ask-plan", question="今天先做什么？", revision=str(state["revision"]))
            check(home == cadence and answer == {**home, "today_action": True})
            check(home["previsit_step"] == ("changes", "daily")[winner])
            check(home["previsit_round"] == saved["round"] and home["previsit_version"] == saved["version"])
            check("合成草稿" not in str(answer))

        with ThreadPoolExecutor(max_workers=gate.parties) as pool:
            statuses = list(pool.map(save, range(gate.parties)))
            list(pool.map(verify, range(len(drafts))))
        print(f"{len(drafts)} drafts verified, {statuses.count(200)} saves, {statuses.count(409)} conflicts")


if __name__ == "__main__":
    exercise()
