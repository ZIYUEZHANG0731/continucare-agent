"""Generated checks for patient history through the pilot's normal HTTP routes."""

from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zoneinfo import ZoneInfo

from hypothesis import event, example, given, seed, settings
from hypothesis import strategies as st
from starlette.testclient import TestClient

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

ORIGIN = "http://127.0.0.1:8787"
DOCTOR = "合成签发医生"
SHANGHAI = ZoneInfo("Asia/Shanghai")
PAGE_SIZE = 5
SEED = 20261203
EXAMPLES = 24


def clock():
    return datetime.now(UTC)


def check_time(value, start, end):
    stamp = datetime.fromisoformat(value)
    assert stamp.utcoffset() == timedelta(0)
    assert start - timedelta(milliseconds=1) <= stamp <= end


def signing_fields(day, revision):
    return {
        "kind": "check-appointment",
        "appointment": day,
        "instruction": f"合成签发第 {revision} 版。请准备纸面材料。",
        "provenance": f"已核对合成纸面记录第 {revision} 版",
        "contact": "随访工作日联系科室",
    }


@dataclass(frozen=True)
class Question:
    text: str
    asked_at: str


@dataclass(frozen=True)
class Reply:
    revision: int
    original_question: Question
    text: str
    signed_at: str

    def expected_row(self):
        return {
            "revision": self.revision,
            "question": self.original_question.text,
            "asked_at": self.original_question.asked_at,
            "reply": self.text,
            "signed_at": self.signed_at,
            "role": "doctor",
            "author": DOCTOR,
        }


@dataclass(frozen=True)
class Signing:
    revision: int
    day: str
    started: datetime
    ended: datetime


@dataclass
class InvitationHistory:
    displayed: dict[int, Signing] = field(default_factory=dict)
    opened: list[Reply] = field(default_factory=list)

    def days_before(self, revision):
        return [self.displayed[n] for n in sorted(self.displayed, reverse=True) if n < revision][:PAGE_SIZE]

    def replies_before(self, revision):
        return [reply.expected_row() for reply in reversed(self.opened) if reply.revision < revision]


class Followup:
    def __init__(self, stack, database):
        self.connection = stack.enter_context(ExitStack())
        self.database = database
        store = PilotStore(database)
        self.staff = {}
        for role, label in (("doctor", DOCTOR), ("nurse", "合成护士"), ("terminal", "合成终端")):
            self.staff[role] = store.issue_staff(label, role)
        self.revision = 1
        self.center = datetime.now(SHANGHAI).date() + timedelta(days=8)
        self.history = InvitationHistory()
        self.pending = None
        self.latest = None
        self.invitation = None
        self.serial = 0
        self.connect()
        self.signing = self.sign(self.center.isoformat(), first=True)

    def connect(self, *, rotate=False, preserve_patient=False):
        cookies = self.patient.cookies if preserve_patient else None
        self.connection.close()
        app = create_pilot_app(self.database, origin=ORIGIN)
        self.clients = {
            "patient": self.connection.enter_context(TestClient(app, base_url=ORIGIN)),
        }
        for role, (identity, code) in self.staff.items():
            if rotate:
                code = PilotStore(self.database).rotate_coordinator(identity)
                self.staff[role] = (identity, code)
            client = TestClient(app, base_url=ORIGIN)
            self.connection.callback(client.close)
            self.clients[role] = client
            self.write(role, "/api/login", code=code)
        self.patient = self.clients["patient"]
        if cookies is not None:
            self.patient.cookies.update(cookies)

    def write(self, role, path, *, status=200, headers=None, **body):
        response = self.clients[role].post(path, json=body, headers={"Origin": ORIGIN, **(headers or {})})
        assert response.status_code == status, (role, path, response.status_code, response.text)
        return response.json() if response.content else None

    def read(self, role, path, *, status=200, headers=None, **query):
        response = self.clients[role].get(path, params=query, headers=headers)
        assert response.status_code == status, (role, path, response.status_code, response.text)
        return response

    @property
    def path(self):
        return "/api/visits/" + self.visit

    def sign(self, day, *, first=False, resume=False, basis=""):
        fields = signing_fields(day, self.revision + int(not first))
        started = clock()
        if first:
            published = self.write(
                "doctor", "/api/visits", status=201, label="合成签发历史病例",
                request_id=uuid4().hex, nurse=self.staff["nurse"][0], **fields,
            )
            self.visit = published["id"]
        else:
            self.write(
                "doctor", self.path + "/revise", revision=str(self.revision), was_withdrawn=str(int(resume)),
                recovery_basis=basis, **fields,
            )
            self.revision += 1
            self.latest = None
        signing = Signing(self.revision, day, started, clock())
        self.signing = signing
        return signing

    def invite(self, *, check_prior=True):
        prior = self.invitation
        self.invitation = self.write(
            "nurse", self.path + "/deliver", revision=str(self.revision), request_id=uuid4().hex,
        )["access_code"]
        if prior and check_prior:
            self.assert_histories(status=401)
            self.write("patient", "/api/invite", status=401, code=prior)
        self.write("patient", "/api/invite", code=self.invitation)
        self.history = InvitationHistory()

    def display(self, *, seen):
        state = self.read(
            "patient", self.path, headers={"X-Continu-View": "patient-current-plan"},
        ).json()
        assert state["revision"] == self.revision
        assert state["slot"]["day"] == self.signing.day
        if seen:
            self.write(
                "patient", self.path + "/plan-history", status=204,
                revision=str(self.revision), proof=state["plan_display_proof"],
            )
            self.history.displayed[self.revision] = self.signing

    def ask(self):
        assert self.pending is None
        self.serial += 1
        text = f"合成留言 {self.serial}，请核对复诊要带的纸面材料。"
        state = self.read("patient", self.path).json()
        request_id = uuid4().hex
        started = clock()
        self.write(
            "patient", self.path + "/action", action="ask", detail=text, request_id=request_id,
            revision=str(self.revision), version=str(state["task"]["version"]),
        )
        result = self.read("patient", self.path + "/question-receipt", request_id=request_id).json()
        assert result["saved"]
        check_time(result["at"], started, clock())
        self.pending = Question(text, result["at"])

    def answer(self, *, opened):
        assert self.pending is not None
        text = f"合成答复 {self.serial}：请保留这份核对单，现场核对。"
        nurse = self.read("nurse", self.path).json()
        version = nurse["task"]["version"]
        self.write(
            "nurse", self.path + "/escalate", revision=str(self.revision), version=str(version),
            assignment=nurse["reply_draft_scope"],
        )
        doctor = self.read("doctor", self.path).json()
        request_id = uuid4().hex
        started = clock()
        self.write(
            "doctor", self.path + "/action", action="answer", detail=text, request_id=request_id,
            revision=str(self.revision), version=str(version), assignment=doctor["reply_draft_scope"],
        )
        receipt = self.read("doctor", self.path).json()
        assert any(event["detail"] == text for event in receipt["task"]["events"])
        signed = self.write("doctor", self.path + "/question-answer-receipt", request_id=request_id)
        assert (signed["revision"], signed["sequence"]) == (self.revision, version + 1)
        check_time(signed["at"], started, clock())
        self.latest = Reply(self.revision, self.pending, text, signed["at"]), version + 1
        self.pending = None
        if opened:
            self.open_reply()
        return request_id

    def open_reply(self):
        assert self.latest is not None
        reply, sequence = self.latest
        state = self.read("patient", self.path, headers={"X-Continu-View": "patient-opening"}).json()
        assert state["revision"] == self.revision
        assert any(event["detail"] == reply.text for event in state["task"]["events"])
        result = self.write(
            "patient", self.path + "/question-answer-open", revision=str(self.revision), version=str(sequence),
            proof=state["inbox"]["answer_open_proof"], headers={"X-Continu-Receipt-Scope": state["report_receipt_scope"]},
        )
        assert result == {"opened": True}
        if reply not in self.history.opened:
            self.history.opened.append(reply)

    def stop_and_resume(self):
        day = self.signing.day
        self.write("doctor", self.path + "/cancel", revision=str(self.revision))
        self.assert_histories(status=409)
        self.sign(day, resume=True)
        self.assert_histories()

    def export_and_resume(self):
        prior = self.invitation
        backup = self.database.with_name("export.sqlite")
        PilotStore(self.database).backup(backup)
        self.database = backup
        self.connect(rotate=True)
        self.write("patient", "/api/invite", status=401, code=prior)
        self.assert_histories(status=401)
        terminal = self.read("terminal", "/api/terminal").json()
        row = next(case for case in terminal["visits"] if case["id"] == self.visit)
        self.write(
            "terminal", "/api/terminal/recovery", visit=self.visit, basis=row["recovery"]["basis"],
            decision="resume", request_id=uuid4().hex,
        )
        doctor = self.read("doctor", self.path).json()
        self.sign(self.signing.day, resume=True, basis=doctor["recovery"]["basis"])
        self.invite(check_prior=False)
        self.assert_histories()

    def assert_histories(self, *, status=200):
        dates = self.read("patient", self.path + "/plan-history", status=status, revision=self.revision)
        questions = self.read("patient", self.path + "/question-history", status=status, revision=self.revision)
        if status != 200:
            return
        assert dates.headers["cache-control"] == questions.headers["cache-control"] == "no-store"
        expected_dates = self.history.days_before(self.revision)
        actual_dates = dates.json()["entries"]
        assert [(row["revision"], row["appointment"], row["source"]) for row in actual_dates] == [
            (signing.revision, signing.day, "manual") for signing in expected_dates
        ]
        for row, signing in zip(actual_dates, expected_dates, strict=True):
            assert set(row) == {"revision", "appointment", "source", "published_at"}
            check_time(row["published_at"], signing.started, signing.ended)
        expected_replies = self.history.replies_before(self.revision)
        cursor = None
        for index in range(0, max(1, len(expected_replies)), PAGE_SIZE):
            if index:
                questions = self.read(
                    "patient", self.path + "/question-history", revision=self.revision, before=cursor,
                )
            payload = questions.json()
            assert payload["entries"] == expected_replies[index:index + PAGE_SIZE]
            cursor = payload["before"]
            assert bool(cursor) == (index + PAGE_SIZE < len(expected_replies))
        self.assert_pending()

    def assert_pending(self):
        state = self.read("patient", self.path).json()
        assert state["revision"] == self.revision
        task = state["task"]
        if self.pending:
            assert task["status"] == "waiting"
            ask = next(event for event in reversed(task["events"]) if event["action"] == "ask")
            assert (ask["detail"], ask["occurred_at"]) == (self.pending.text, self.pending.asked_at)
        else:
            assert task["status"] != "waiting"


rounds_strategy = st.lists(
    st.tuples(
        st.booleans(), st.integers(min_value=0, max_value=2),
        st.lists(st.booleans(), min_size=0, max_size=3), st.booleans(),
    ),
    min_size=3, max_size=9,
)


@seed(SEED)
@settings(max_examples=EXAMPLES, deadline=None, database=None, print_blob=True)
@example(rounds=[(True, 0, [True, True], False)] * 8, barrier="restart")
@example(rounds=[(False, 0, [False, True, False], True)] * 4, barrier="reissue")
@example(rounds=[(True, 1, [True, True], True)] * 5, barrier="backup")
@example(rounds=[(True, 0, [True], True)] * 3, barrier="stop")
@example(rounds=[(False, 0, [False], False)] * 4, barrier="restart")
@given(rounds=rounds_strategy, barrier=st.sampled_from(["restart", "reissue", "stop", "backup"]))
def test_generated_histories(rounds, barrier):
    event(f"Lifecycle transition: {barrier}")
    event(f"Script length: {len(rounds)} rounds")
    with TemporaryDirectory(prefix="continu-history-") as folder, ExitStack() as stack:
        case = Followup(stack, Path(folder) / "pilot.sqlite")
        # The initial signing never reaches the patient's invitation.
        case.sign(case.center.isoformat())
        case.invite()
        case.assert_histories()
        for index, (seen, shift, replies, keep_pending) in enumerate(rounds):
            case.display(seen=seen)
            if not seen:
                # A regular open, without the display acknowledgement, is not a historical display.
                case.read("patient", case.path)
            for opened in replies:
                if case.pending is None:
                    case.ask()
                case.answer(opened=opened)
            if keep_pending and case.pending is None:
                case.ask()
            case.assert_histories()

            if index == len(rounds) // 2:
                if barrier == "restart":
                    case.connect(preserve_patient=True)
                    case.assert_histories()
                elif barrier == "reissue":
                    case.invite()
                    case.assert_histories()
                    if case.latest is not None:
                        case.open_reply()
                elif barrier == "stop":
                    case.stop_and_resume()
                else:
                    case.export_and_resume()

            case.sign((case.center + timedelta(days=shift)).isoformat())
            case.assert_histories()
