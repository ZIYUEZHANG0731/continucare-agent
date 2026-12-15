"""Clinical handoff previews and the exact copies physicians sign."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from html import escape
from uuid import uuid4

from .pilot_cadence import SHANGHAI, stamp
from .pilot_reply_tasks import require_receipts
from .pilot_store import PilotStore, local_day
from .store import WorkflowError, utc_now

MAX_DAYS = 7
TRENDS = {"better": "好些了", "same": "差不多", "worse": "变重了", "unsure": "说不清"}
EVENTS = {
    "no_answer": "护士登记未联系上", "reached": "护士登记已接通，需继续",
    "contacted": "护士登记已完成回访", "declined": "护士登记患者暂不接受回访",
    "booking": "登记回拨时间", "original_reply": "原近况的医生回复",
    "amended_reply": "更正版本的医生回复", "trend_reply": "连续变化复核后的医生回复",
    "question_reply": "随访留言回复",
}
PREPARATION_STATES = {
    "pending": "待患者核对", "completed": "患者已确认核对",
    "expired": "核对期限已过", "superseded": "已由新安排替代",
}


@dataclass(frozen=True)
class SummaryWindow:
    start: date
    end: date

    @classmethod
    def parse(cls, start: str, end: str) -> "SummaryWindow":
        today = local_day()
        if not (start or end):
            return cls(today - timedelta(days=MAX_DAYS - 1), today)
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            if first.isoformat() != start or last.isoformat() != end or not 0 <= (last - first).days < MAX_DAYS or last > today:
                raise ValueError
        except (ValueError, OverflowError):
            raise WorkflowError(400, "请选择今天或之前的日期，每份小结最多覆盖七天。") from None
        return cls(first, last)

    def bounds(self, visit: str) -> dict[str, str]:
        return {"visit": visit, "first": stamp(datetime.combine(self.start, time.min, SHANGHAI)),
                "last": stamp(datetime.combine(self.end + timedelta(days=1), time.min, SHANGHAI))}


def _fingerprint(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _source_rows(db: sqlite3.Connection, bounds: dict[str, str]) -> list[dict]:
    return [dict(row) for row in db.execute(
        """WITH recorded(id,kind,target,version,actor_id,at,note,next_at) AS (
               SELECT a.id,a.outcome,t.id,NULL,a.actor_id,a.at,NULL,NULL
               FROM followup_cadence_actions a JOIN followup_cadence_tasks t ON t.id=a.task_id
               WHERE t.visit_id=:visit AND t.kind='contact' AND a.outcome IN ('no_answer','reached','contacted','declined')
               UNION ALL
               SELECT b.id,'booking',t.id,NULL,b.nurse_id,b.at,NULL,b.next_at
               FROM followup_cadence_callbacks b JOIN followup_cadence_tasks t ON t.id=b.task_id
               WHERE t.visit_id=:visit AND t.kind='contact'
               UNION ALL
               SELECT f.id,'original_reply',f.id,NULL,r.doctor_id,r.at,r.body,NULL
               FROM followup_checkin_replies r JOIN followup_checkins f ON f.id=r.checkin_id WHERE f.visit_id=:visit
               UNION ALL
               SELECT c.id,'amended_reply',f.id,c.id,r.actor_id,r.at,r.body,NULL
               FROM followup_amendment_actions r JOIN followup_checkin_amendments c ON c.id=r.amendment_id
               JOIN followup_checkins f ON f.id=c.checkin_id WHERE f.visit_id=:visit AND r.kind='reply'
               UNION ALL
               SELECT r.id,'trend_reply',t.id,NULL,r.actor_id,r.at,r.message,NULL
               FROM followup_cadence_actions r JOIN followup_cadence_tasks t ON t.id=r.task_id
               WHERE t.visit_id=:visit AND t.kind='trend' AND r.outcome='reviewed' AND r.message!=''
               UNION ALL
               SELECT a.request_id,'question_reply',a.request_id,NULL,a.actor_id,a.occurred_at,a.detail,NULL
               FROM actions a WHERE a.visit_id=:visit AND a.action='answer'
           )
           SELECT e.id,e.kind,e.target,e.version,a.label AS author,e.at,e.note,e.next_at
           FROM recorded e JOIN accounts a ON a.id=e.actor_id
           WHERE e.at>=:first AND e.at<:last
           ORDER BY e.at,CASE WHEN e.kind='booking' THEN 1 ELSE 0 END,e.kind,e.id""", bounds,
    )]


def _snapshot(db: sqlite3.Connection, row: sqlite3.Row, window: SummaryWindow, receipts: dict[str, str]) -> dict:
    visit, revision = row["id"], row["revision"]
    bounds = window.bounds(visit)
    reports = [dict(item) for item in db.execute(
        """SELECT f.id,f.at,f.revision,f.original_trend,f.original_body,f.amendment_id,f.amended_at,f.trend,f.body,
                  s.mode,s.day AS observation_day,f.routine AND f.reviewed_at IS NULL AS routine_unreviewed
           FROM followup_checkin_work f LEFT JOIN followup_checkin_submissions s ON s.checkin_id=f.id
           WHERE f.visit_id=:visit AND f.at>=:first AND f.at<:last ORDER BY f.at,f.id""", bounds,
    )]
    related = PilotStore._signed_reply_contexts(db, visit, row["patient_id"], [report["id"] for report in reports])
    for report in reports:
        if not report["routine_unreviewed"]:
            report.pop("routine_unreviewed")
        if report["id"] in related:
            report["reply_context"] = related[report["id"]]
    open_reports = [dict(item) for item in db.execute(
        """SELECT id,at,amendment_id,amended_at,doctor_pending FROM followup_checkin_work
           WHERE visit_id=? AND (needs_review OR doctor_pending) ORDER BY at,id""", (visit,),
    )]
    tasks = [dict(item) for item in db.execute(
        """SELECT t.id,t.kind,t.opened_at,t.day,c.next_callback,c.missing_days,c.last_attempt_outcome
           FROM followup_cadence_tasks t LEFT JOIN followup_cadence_contact_state c ON c.id=t.id
           WHERE t.visit_id=? AND t.closed_at IS NULL ORDER BY t.opened_at,t.id""", (visit,),
    )]
    unrecorded = [dict(item) for item in db.execute(
        """SELECT day,cutoff_at FROM followup_cadence_pending_slots WHERE visit_id=? AND cutoff_at<=?
           ORDER BY cutoff_at""", (visit, utc_now()),
    )]
    inquiry = db.execute(
        """SELECT action,request_id,occurred_at FROM actions
           WHERE visit_id=? AND revision=? AND action IN ('ask','answer','withdraw','finish') ORDER BY sequence DESC LIMIT 1""",
        (visit, revision),
    ).fetchone()
    preparation = []
    today = local_day().isoformat()
    for item in db.execute(
        """SELECT t.*, f.amendment_id AS latest_amendment, r.at AS signed_at
           FROM followup_checkin_reply_tasks t
           JOIN followup_checkin_current f ON f.id=t.checkin_id
           JOIN followup_signed_checkin_versions r
             ON r.checkin=t.checkin_id AND coalesce(r.amendment,'')=t.amendment
           WHERE t.visit_id=:visit
           ORDER BY t.due_day,r.at,t.checkin_id,t.amendment""", bounds,
    ):
        task = PilotStore._project_checkin_reply_task(item, row, item["latest_amendment"], today, receipts)
        if (bounds["first"] <= item["signed_at"] < bounds["last"]
                or bounds["first"] <= (task["completed_at"] or "") < bounds["last"]
                or (not task["completed_at"] and item["due_day"] >= today and item["revision"] == revision
                    and item["amendment"] == (item["latest_amendment"] or ""))):
            preparation.append({"checkin": item["checkin_id"], "amendment": item["amendment"], **task})
    return {
        "visit": visit, "label": row["label"], "revision": revision,
        "from_day": window.start.isoformat(), "through_day": window.end.isoformat(),
        "plan": {"published_at": row["published_at"], "provenance": row["provenance"], "date": row["appointment"],
                 "withdrawn": bool(row["withdrawn"]), "doctor": row["doctor"], "nurse": row["coordinator"]},
        "reports": reports, "events": _source_rows(db, bounds), "open_reports": open_reports, "open_tasks": tasks,
        "overdue_cutoffs": unrecorded,
        "open_question": dict(inquiry) if inquiry and inquiry["action"] == "ask" else None,
        **({"preparation": preparation} if preparation else {}),
    }


class HandoffSummaries:
    def __init__(self, store: PilotStore):
        self.store = store

    def _prepare(self, db: sqlite3.Connection, actor: sqlite3.Row, row: sqlite3.Row, window: SummaryWindow,
                 receipts: dict[str, str] | None) -> tuple[dict, str]:
        self.store._require_recovered_plan(db, row)
        snapshot = _snapshot(db, row, window, require_receipts(receipts))
        bound = self.store._bound_source(db, row["id"], row["revision"])
        if bound:
            snapshot["plan"]["hospital_appointment"] = bound["reference"]
        assignment = self.store._reply_draft_scope(db, actor, row["id"], bound)
        transfer = db.execute(
            """SELECT coalesce(max(sequence),0) FROM followup_staff_transfers
               WHERE visit_id=? AND previous_owner<>new_owner""", (row["id"],),
        ).fetchone()[0]
        team = [row["coordinator_id"], row["nurse_id"], row["coordinator_active"], row["doctor_active"], transfer]
        return snapshot, _fingerprint([actor["id"], assignment, team, snapshot])

    def preview(self, token: str, visit: str, start: str, end: str, *, archive_namespace: str = "") -> dict:
        receipts = self.store.reply_task_receipts(token, visit, ("doctor", "nurse"))
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, ("doctor", "nurse"))
            row = self.store._visit(db, actor, visit)
            window = SummaryWindow.parse(start, end)
            snap, basis = self._prepare(db, actor, row, window, receipts)
            signed = [dict(item) for item in db.execute(
                """SELECT id,author,signed_at,revision FROM followup_signed_summaries
                   WHERE visit_id=? ORDER BY rowid DESC LIMIT 6""", (visit,),
            )]
            self.store._audit(db, actor["id"], visit, "previewed_followup_summary")
            result = {"snapshot": snap, "basis": basis, "signed": signed, "can_sign": actor["role"] == "doctor"}
            if archive_namespace and result["can_sign"]:
                binding = self.store._bound_source(db, visit, row["revision"])
                if binding and binding["namespace"] == archive_namespace:
                    result["can_archive"] = True
                    for item in signed:
                        if item["revision"] != row["revision"]:
                            historical = self.store._bound_source(db, visit, item["revision"])
                            if not historical or (historical["namespace"], historical["subject"]) != (
                                binding["namespace"], binding["subject"],
                            ):
                                continue
                        receipt = db.execute(
                            "SELECT state,document,checked_at FROM followup_summary_archives WHERE summary_id=?",
                            (item["id"],),
                        ).fetchone()
                        if receipt:
                            item["archive"] = dict(receipt)
            return result

    def sign(self, token: str, visit: str, start: str, end: str, request_id: str,
             basis: str, revision: int, note: str) -> dict:
        receipts = self.store.reply_task_receipts(token, visit, "doctor")
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "doctor")
            row = self.store._visit(db, actor, visit)
            self.store._require_recovered_plan(db, row)
            fingerprint = _fingerprint([start, end, revision, basis, note])
            saved = db.execute(
                """SELECT s.id,s.author_id,s.author,s.signed_at,s.revision,s.fingerprint FROM followup_summary_requests r
                   JOIN followup_signed_summaries s ON s.visit_id=r.visit_id AND s.id=r.summary_id
                   WHERE r.visit_id=? AND r.request_id=?""", (visit, request_id),
            ).fetchone()
            if saved:
                if saved["author_id"] != actor["id"] or saved["fingerprint"] != fingerprint:
                    raise WorkflowError(409, "这次请求已用于另一份小结。请打开已签记录。")
                return {key: saved[key] for key in ("id", "author", "signed_at", "revision")}
            window = SummaryWindow.parse(start, end)
            snapshot, current = self._prepare(db, actor, row, window, receipts)
            if not (start and end) or revision != row["revision"] or current != basis:
                raise WorkflowError(409, "随访依据有变化。请先核对最新小结，补充说明可以继续使用。")
            same = db.execute(
                """SELECT id,author,signed_at,revision FROM followup_signed_summaries
                   WHERE visit_id=? AND author_id=? AND fingerprint=? ORDER BY rowid DESC LIMIT 1""",
                (visit, actor["id"], fingerprint),
            ).fetchone()
            if same:
                db.execute("INSERT INTO followup_summary_requests VALUES (?,?,?)", (visit, request_id, same["id"]))
                return dict(same)
            summary, signed_at = uuid4().hex, utc_now()
            db.execute(
                """INSERT INTO followup_signed_summaries VALUES (?,?,?,?,?,?,?,?,?)""",
                (summary, visit, revision, actor["id"], actor["label"], signed_at, fingerprint, note,
                 json.dumps(snapshot, ensure_ascii=False)),
            )
            db.execute("INSERT INTO followup_summary_requests VALUES (?,?,?)", (visit, request_id, summary))
            self.store._audit(db, actor["id"], visit, "signed_followup_summary")
            return {"id": summary, "author": actor["label"], "signed_at": signed_at, "revision": revision}

    def signed_page(self, token: str, visit: str, summary: str, *, render: bool = True) -> str | None:
        with self.store.tx(write=render) as db:
            actor = self.store._actor(db, token, ("doctor", "nurse"))
            self.store._require_recovered_plan(db, self.store._visit(db, actor, visit))
            saved = db.execute(
                "SELECT * FROM followup_signed_summaries WHERE visit_id=? AND id=?", (visit, summary),
            ).fetchone()
            if saved is None:
                raise WorkflowError(404, "找不到可以查看的随访小结。")
            if not render:
                return None
            self.store._audit(db, actor["id"], visit, "opened_signed_followup_summary")
            data = dict(saved)
        return printable(data, actor["id"])


def _shown_at(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")


def _section(title: str, paragraphs: list[str], empty: str) -> str:
    body = "".join("<p>" + escape(line) + "</p>" for line in (paragraphs or [empty]))
    return "<section><h2>" + escape(title) + "</h2>" + body + "</section>"


def printable(record: dict, reader: str | None) -> str:
    source = json.loads(record["snapshot"])
    reports = []
    for item in source["reports"]:
        related = item.get("reply_context")
        title = "患者对医生回复的补充" if related else f"收到患者自报 · {TRENDS[item['original_trend']]}"
        row = (f"{_shown_at(item['at'])}　{title}\n"
               f"{item['original_body'] or '本次只选了变化。'}\n近况记录 {item['id'][:12].upper()} · 原提交计划第 {item['revision']} 版")
        if item["observation_day"]:
            label = "签到日期" if item["mode"] == "scheduled" else "原填写日期"
            row += f" · {label} {item['observation_day']}"
        if item.get("routine_unreviewed"):
            row += "\n例行签到 · 尚未人工核对"
        if item["amendment_id"]:
            stamp = _shown_at(item["amended_at"])
            label = "本期记录的期后更正" if stamp[:10] > source["through_day"] else "患者最新更正"
            trend = "" if related else f" · {TRENDS[item['trend']]}"
            row += (f"\n{stamp}　{label}{trend}\n"
                    f"{item['body'] or '本次只选了变化。'}\n更正版本 {item['amendment_id'][:12].upper()}")
        if related:
            if historical := related.get("signed_source"):
                trend = historical["trend"]
                label = "患者自述" if trend else "患者补充"
                detail = f" · {TRENDS[trend]}" if trend else ""
                text = historical["body"] or ("本次只选了变化。" if trend else "暂无原补充文字。")
                row += f"\n签发时对应的{label}　{_shown_at(historical['at'])}{detail}\n{text}"
            row += (f"\n对应医生原回复　{_shown_at(related['at'])} · {related['author']}\n"
                    f"{related['body']}\n原记录 {related['checkin'][:12].upper()}")
            if related["amendment"]:
                row += f" · 更正版本 {related['amendment'][:12].upper()}"
        reports.append(row)
    events = []
    for item in source["events"]:
        line = f"{_shown_at(item['at'])}　{EVENTS[item['kind']]} · {item['author']}\n记录 {item['target'][:12].upper()}"
        if item["version"]:
            line += "　更正版本 " + item["version"][:12].upper()
        if item["next_at"]:
            line += "\n登记时约定 " + _shown_at(item["next_at"])
        if item["note"]:
            line += "\n" + item["note"]
        events.append(line)
    pending = []
    for item in source["open_tasks"]:
        line = f"{_shown_at(item['opened_at'])}　{'护士回访' if item['kind'] == 'contact' else '医生复核'}待处理"
        if item["missing_days"]:
            line += "\n缺报日期 " + item["missing_days"].replace(",", "、")
        if item["next_callback"]:
            line += "\n当前约定回拨 " + _shown_at(item["next_callback"])
        pending.append(line + "\n事项 " + item["id"][:12].upper())
    for item in source["open_reports"]:
        pending.append(f"{_shown_at(item['amended_at'] or item['at'])}　"
                       f"{'已有医生待复核' if item['doctor_pending'] else '近况待核对'}　记录 {item['id'][:12].upper()}")
    for item in source.get("overdue_cutoffs", []):
        pending.append(f"{_shown_at(item['cutoff_at'])}　签到截止已过，待系统登记")
    if reply := source["open_question"]:
        pending.append(f"{_shown_at(reply['occurred_at'])}　有随访留言待回复")
    preparation = []
    for item in source.get("preparation", []):
        line = (f"核对本次复诊安排 · 期限 {item['due_day']} · {PREPARATION_STATES[item['state']]}"
                f"\n近况记录 {item['checkin'][:12].upper()}")
        if item["amendment"]:
            line += " · 更正版本 " + item["amendment"][:12].upper()
        if item["completed_at"]:
            line += "\n患者确认时间 " + _shown_at(item["completed_at"])
        preparation.append(line)
        if item["state"] == "pending":
            pending.append(f"{item['due_day']}　复诊准备待患者核对　记录 {item['checkin'][:12].upper()}")
    plan = source["plan"]
    overview = (f"患者称呼 {source['label']}　随访 {source['visit'][:12].upper()}\n"
                f"日期范围 {source['from_day']} 至 {source['through_day']}，含首尾两日（上海时间）\n"
                f"已签计划第 {source['revision']} 版 · {_shown_at(plan['published_at'])}\n"
                f"计划记录的复诊日期 {plan['date']} · {'已撤下' if plan['withdrawn'] else '签署记录'}\n"
                f"计划出处 {plan['provenance']}")
    if appointment := plan.get("hospital_appointment"):
        overview += "\n已签计划对应的院内预约 " + appointment
    signoff = f"{record['author']}　{_shown_at(record['signed_at'])}\n本次小结 {record['id'][:12].upper()}"
    assets = ('<link rel="stylesheet" href="/styles.css"><script type="module" src="/print-followup.js"></script>'
              if reader is not None else '<style>p{white-space:pre-wrap}body{font-family:sans-serif}</style>')
    print_notice = '<p class="summary-print-instruction">请在随访小结页面核对权限后打印。</p>'
    print_button = '<button type="button" class="primary" id="print-followup">打印或另存 PDF</button>'
    marker = ' data-preview-actor="' + escape(reader, quote=True) + '"' if reader is not None else ""
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,'
        'initial-scale=1"><title>已签院外随访小结</title>' + assets + '</head>'
        '<body class="summary-print">' + (print_notice if reader is not None else "") + '<main' + marker + '>'
        '<header><div><p>ContinuCare · 供院内归档</p><h1>院外随访小结</h1></div>'
        + (print_button if reader is not None else "") + '</header>'
        + _section("随访信息", [overview], "")
        + _section("本期患者提交", reports, "这段时间没有查到已提交的近况。")
        + _section("本期医护记录", events, "这段时间没有回访登记或已签回复。")
        + (_section("医生签发的复诊准备", preparation, "") if preparation else "")
        + _section("签署时仍未结", pending, "签署时没有仍未结的随访事项。")
        + (_section("医生补充", [record["note"]], "") if record["note"] else "")
        + _section("签署", [signoff], "") + "</main></body></html>"
    )
