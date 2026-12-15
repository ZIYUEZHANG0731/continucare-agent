import argparse
import os
from functools import partial
from pathlib import Path

import uvicorn

from .alignment import CompatibleFocus
from .dialogue import DEFAULT_ENV, CompatibleDialogue, DeepSeekDialogue, deepseek_key
from .discharge import hospital_namespace
from .handoff import DEFAULT_FOLLOWUP_FORM, HospitalReader
from .handoff_app import agent_key, create_handoff_app
from .lesson_review import load_review
from .models import ChatRanker, hosted_lingsante
from .ocr import DEFAULT_OCR, LocalOCR
from .pilot import create_pilot_app
from .pilot_admission import HTTP_CONNECTION_LIMIT, pilot_admission
from .pilot_evidence_planning import EvidencePlanning
from .pilot_push import web_push_transport
from .pilot_store import PilotStore
from .pilot_summary_archive import HospitalSummaryArchive
from .previsit_skill import RELEASED_SKILL, load_previsit_skill
from .server import create_app
from .store import WorkflowError
from .voice import LocalVoice


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the local synthetic ContinuCare workspace.")
    parser.add_argument("--pilot-previsit-skill", default=str(RELEASED_SKILL), metavar="FILE|off",
                        help="使用经合成回放验收的诊前提示技能；off 恢复原提示。")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--db", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--pilot", action="store_true", help="Run the authenticated comparison workspace.")
    modes.add_argument("--agent", action="store_true", help="Run the handoff agent workbench.")
    parser.add_argument("--his-base-url", default=os.environ.get("CONTINUCARE_HIS_BASE_URL"))
    parser.add_argument("--his-cache-hours", type=int, default=os.environ.get("CONTINUCARE_HIS_CACHE_HOURS", "0"),
                        help="Keep at most this many hours of same-case hospital history for outages (0–24).")
    parser.add_argument("--agent-key-file", type=Path, default=None)
    parser.add_argument("--pilot-terminal-gzip-level", type=int, choices=range(10), default=0, metavar="0–9",
                        help="医院终端大列表的 gzip 压缩级别，0 关闭，窄带链路可选 1。")
    parser.add_argument("--pilot-bounded-http", action="store_true",
                        help="兼容旧启动命令，--pilot 已默认限制活动请求和排队容量。")
    parser.add_argument("--pilot-origin", help="Canonical HTTPS origin behind a local reverse proxy.")
    parser.add_argument("--patient-passkeys", action="store_true", help="Enable optional patient passkeys on the pilot HTTPS origin.")
    parser.add_argument("--pilot-guide-improvements", action="store_true",
                        help="Enable reviewed local improvements to public education retrieval wording.")
    parser.add_argument("--pilot-routine-checkins", action="store_true",
                        help="Allow doctors to opt into routine check-in summaries in an approved department.")
    parser.add_argument("--pilot-clinical-evidence", action="store_true",
                        help="Allow evidence lookups against an approved clinical HIS endpoint in --pilot.")
    parser.add_argument("--pilot-evidence-planning", action="store_true",
                        help="Enable bounded repair for incomplete cross-source clinical evidence.")
    parser.add_argument("--pilot-timeline-planning", action="store_true",
                        help="Let the configured model select read-only patient timeline tools.")
    parser.add_argument("--pilot-routing-lesson", nargs=2, metavar=("FILE", "SHA256"),
                        help="为误分到其他任务的复诊问题加载经审核的意图复核策略。")
    parser.add_argument("--pilot-semantic-lessons", nargs=2, metavar=("FILE", "SHA256"),
                        help="仅为署名回复核验加载经复测和人工审核的核对策略或合成纠错示例。")
    parser.add_argument("--pilot-timeline-progress-url", default="",
                        help="Use the local Java timeline bookmark service instead of SQLite.")
    parser.add_argument("--pilot-reply-task-url", default="",
                        help="Use local Java/PostgreSQL for confirmations of signed follow-up preparation tasks.")
    parser.add_argument("--pilot-summary-archive", action="store_true",
                        help="Allow a doctor to explicitly submit a signed summary to the configured FHIR inbox.")
    evidence_roles = ("planner", "reviewer")
    for role in evidence_roles:
        prefix = f"CONTINUCARE_EVIDENCE_{role.upper()}"
        parser.add_argument(f"--evidence-{role}-base-url", default=os.environ.get(f"{prefix}_BASE_URL"))
        parser.add_argument(f"--evidence-{role}-model", default=os.environ.get(f"{prefix}_MODEL"))
    parser.add_argument("--model-base-url", default=os.environ.get("CONTINUCARE_MODEL_BASE_URL"))
    parser.add_argument("--model", default=os.environ.get("CONTINUCARE_MODEL_NAME"))
    operator = parser.add_mutually_exclusive_group()
    operator.add_argument("--issue-coordinator", metavar="NAME")
    operator.add_argument("--issue-staff", nargs=2, metavar=("ROLE", "NAME"))
    operator.add_argument("--revoke-account", metavar="ID")
    operator.add_argument("--rotate-coordinator", metavar="ID")
    operator.add_argument("--transfer-visit", nargs=2, metavar=("VISIT_ID", "COORDINATOR_ID"))
    operator.add_argument("--backup-to", type=Path, metavar="FILE")
    operator.add_argument("--grant-followup", nargs=3, metavar=("STAFF_ID", "PATIENT_REF", "LABEL"))
    operator.add_argument("--remove-followup", nargs=2, metavar=("STAFF_ID", "PATIENT_REF"))
    parser.add_argument(
        "--local-qwen", action="store_true", help="Enable the local Ollama qwen3:4b classifier."
    )
    parser.add_argument(
        "--evidence-model", choices=("offline", "lingsante", "local"), default="offline",
        help="Evidence ordering mode. All medical content comes from the local knowledge release.",
    )
    parser.add_argument("--local-model", default="qwen3:4b")
    parser.add_argument("--local-model-port", default=11434, type=int)
    parser.add_argument("--dialogue-model", choices=("offline", "compatible", "deepseek"), default="offline",
                        metavar="{offline,compatible}",
                        help="Organize approved public education using the configured Chat Completions endpoint.")
    parser.add_argument("--deepseek-env", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--ocr-binary", type=Path, default=DEFAULT_OCR)
    parser.add_argument("--browser-ocr-assets", type=Path, help="Directory containing the optional browser OCR bundle for --pilot.")
    parser.add_argument("--voice-model", type=Path, help="Enable Mandarin dictation with a local Zipformer model in --pilot.")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")
    operator_action = any((
        args.issue_coordinator, args.issue_staff, args.revoke_account, args.rotate_coordinator, args.transfer_visit, args.backup_to, args.grant_followup, args.remove_followup,
    ))
    if not args.pilot and (args.pilot_origin or args.voice_model or args.browser_ocr_assets or
                           args.pilot_clinical_evidence or args.patient_passkeys or args.pilot_guide_improvements
                           or args.pilot_routine_checkins or args.pilot_terminal_gzip_level or args.pilot_bounded_http
                           or args.pilot_timeline_progress_url or args.pilot_reply_task_url or args.pilot_timeline_planning or operator_action):
        parser.error("pilot options require --pilot")
    if operator_action and args.pilot_bounded_http:
        parser.error("HTTP admission requires running the pilot server")
    if args.pilot_routing_lesson and not args.pilot_timeline_planning:
        parser.error("routing lessons require --pilot-timeline-planning")
    if args.pilot_semantic_lessons and not args.pilot_timeline_planning:
        parser.error("semantic lessons require --pilot-timeline-planning")
    if args.pilot_timeline_planning and not (args.model_base_url and args.model):
        parser.error("timeline planning requires a model endpoint and model name")
    if args.pilot_clinical_evidence and not args.his_base_url:
        parser.error("pilot clinical evidence requires an authorized HIS endpoint")
    if args.pilot_summary_archive and not (args.pilot and args.his_base_url):
        parser.error("pilot summary archive requires --pilot and an authorized HIS endpoint")
    if args.pilot_evidence_planning and not (args.pilot and args.pilot_clinical_evidence):
        parser.error("pilot evidence planning requires --pilot and --pilot-clinical-evidence")
    evidence_settings = {
        role: (getattr(args, f"evidence_{role}_base_url"), getattr(args, f"evidence_{role}_model"))
        for role in evidence_roles
    }
    for role, (url, model) in evidence_settings.items():
        if (url or model) and not (url and model and args.pilot_evidence_planning):
            parser.error(f"evidence {role} needs an endpoint, a model, and --pilot-evidence-planning")
    if args.pilot and (args.local_qwen or args.evidence_model == "lingsante"):
        parser.error("pilot supports the scoped knowledge assistant with offline or local ranking")
    if (args.model_base_url or args.model) and not ((args.pilot or args.agent) and args.model_base_url and args.model):
        parser.error("configure both a model endpoint and model name for the chosen workspace")
    if not (args.pilot or args.agent) and args.his_base_url:
        parser.error("hospital endpoint requires --pilot or --agent")
    if not args.agent and (args.agent_key_file or args.his_cache_hours):
        parser.error("workstation cache options require --agent")
    if args.agent and args.dialogue_model != "offline":
        parser.error("configure the agent model via its endpoint and model name")
    if args.dialogue_model == "compatible" and (not args.pilot or not args.model_base_url or not args.model):
        parser.error("compatible dialogue requires --pilot, --model-base-url and --model")
    if args.dialogue_model == "compatible" and args.deepseek_env:
        parser.error("set CONTINUCARE_MODEL_API_KEY for a compatible dialogue endpoint")
    if args.agent and args.deepseek_env and not args.model_base_url:
        parser.error("configure the official model endpoint before supplying its key file")
    filename = "agent.sqlite" if args.agent else "pilot.sqlite" if args.pilot else "followup.sqlite"
    database = args.db or Path("data/v2") / filename
    if operator_action:
        try:
            store = PilotStore(database)
            if args.issue_coordinator:
                account, credential = store.coordinator(args.issue_coordinator)
                print(f"Account ID: {account}\nAccess code: {credential}")
            elif args.issue_staff:
                role, name = args.issue_staff
                account, credential = store.issue_staff(name, role)
                print(f"Account ID: {account}\nAccess code: {credential}")
            elif args.grant_followup or args.remove_followup:
                if not args.his_base_url:
                    raise ValueError("设置随访名册前，请配置院内接口地址。")
                reader = HospitalReader(args.his_base_url)
                fields = args.grant_followup or [*args.remove_followup, ""]
                account, subject, label = fields
                if args.grant_followup and not label.strip():
                    raise ValueError("请填写患者称呼。")
                store.set_hospital_scope(account, hospital_namespace(reader.base), subject, label.strip())
                print("Follow-up scope updated.")
            elif args.revoke_account:
                store.revoke(args.revoke_account)
                print("Account revoked.")
            elif args.rotate_coordinator:
                print(f"Access code: {store.rotate_coordinator(args.rotate_coordinator)}")
            elif args.transfer_visit:
                store.transfer(*args.transfer_visit)
                print("Visit assigned.")
            else:
                store.backup(args.backup_to)
                print("Backup integrity check passed.")
        except (OSError, ValueError, WorkflowError) as exc:
            parser.error(str(exc))
        return
    ranker = None
    dialogue = None
    try:
        if args.dialogue_model == "deepseek":
            dialogue = DeepSeekDialogue(deepseek_key(args.deepseek_env or DEFAULT_ENV))
        elif args.dialogue_model == "compatible":
            dialogue = CompatibleDialogue(args.model_base_url, args.model, os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
        if args.evidence_model == "lingsante":
            ranker = hosted_lingsante(os.environ.get("CONTINUCARE_COMPUTRIX_API_KEY", ""))
        elif args.evidence_model == "local":
            ranker = ChatRanker(args.local_model, port=args.local_model_port)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        ocr = LocalOCR(args.ocr_binary)
        focus = CompatibleFocus.configured(
            args.model_base_url, args.model, os.environ.get("CONTINUCARE_MODEL_API_KEY", ""),
            deepseek_env=args.deepseek_env if args.agent else None,
        ) if args.model_base_url and args.model else None
        timeline_planner = focus if args.pilot_timeline_planning else None
        if timeline_planner and args.pilot_routing_lesson:
            from .route_lesson import load_route

            timeline_planner = load_route(timeline_planner, args.model, *args.pilot_routing_lesson)
        semantic_reader = focus.for_classification() if args.pilot_timeline_planning and focus else None
        reviewer = (load_review(semantic_reader, args.model, *args.pilot_semantic_lessons)
                    if semantic_reader and args.pilot_semantic_lessons else semantic_reader)
        evidence_planning = None
        if args.pilot_evidence_planning:
            evidence_models = {
                role: CompatibleFocus(url, model, os.environ.get(f"CONTINUCARE_EVIDENCE_{role.upper()}_API_KEY", ""))
                for role, (url, model) in evidence_settings.items() if url
            }
            evidence_planning = EvidencePlanning(**evidence_models)
        hospital = HospitalReader(
                args.his_base_url, os.environ.get("CONTINUCARE_HIS_TOKEN", ""),
                followup_form=os.environ.get("CONTINUCARE_HIS_FOLLOWUP_FORM", DEFAULT_FOLLOWUP_FORM),
        ) if args.his_base_url else None
        if args.agent:
            keyfile = args.agent_key_file or database.with_suffix(".access.local")
            app = create_handoff_app(
                database, port=args.port, key=agent_key(keyfile), hospital=hospital, focus=focus, ocr=ocr, planner=focus,
                clinical_cache_hours=args.his_cache_hours,
            )
            print(f"Workspace access file: {keyfile}")
        elif args.pilot:
            origin = args.pilot_origin or f"http://127.0.0.1:{args.port}"
            voice = LocalVoice(args.voice_model) if args.voice_model else None
            if voice and not voice.ready:
                raise ValueError("语音模型文件或 sherpa-onnx 未安装。请核对 --voice-model。")
            push_key = os.environ.get("CONTINUCARE_PUSH_KEY_FILE", "")
            push_contact = os.environ.get("CONTINUCARE_PUSH_CONTACT", "")
            transport = None
            if push_key or push_contact:
                if not push_key or not push_contact or not origin.startswith("https://"):
                    raise ValueError("设备提醒需要 HTTPS、推送私钥文件和运营方联系地址。")
                transport = web_push_transport(push_key, push_contact)
            archive = HospitalSummaryArchive(
                hospital, os.environ.get("CONTINUCARE_HIS_SUMMARY_TOKEN", ""),
            ) if args.pilot_summary_archive and hospital else None
            skill_path = None if args.pilot_previsit_skill == "off" else Path(args.pilot_previsit_skill)
            paper_skill = None if skill_path and skill_path.resolve() == RELEASED_SKILL.resolve() else load_previsit_skill(skill_path)
            app = create_pilot_app(
                database, origin=origin, dialogue=dialogue, ocr=ocr, ranker=ranker, focus=focus, hospital=hospital,
                push_transport=transport, voice=voice, enable_his_evidence=args.pilot_clinical_evidence,
                browser_ocr_assets=args.browser_ocr_assets, patient_passkeys=args.patient_passkeys,
                enable_guide_improvements=args.pilot_guide_improvements, evidence_planning=evidence_planning,
                enable_routine_checkins=args.pilot_routine_checkins,
                summary_archive=archive,
                timeline_planner=timeline_planner,
                timeline_reviewer=reviewer,
                timeline_interpreter=semantic_reader,
                timeline_progress_url=args.pilot_timeline_progress_url, reply_task_url=args.pilot_reply_task_url,
                previsit_skill=paper_skill, terminal_gzip_level=args.pilot_terminal_gzip_level,
            )
        else:
            app = create_app(
                database, port=args.port, enable_qwen=args.local_qwen, ranker=ranker,
                dialogue=dialogue, ocr=ocr,
            )
    except ValueError as exc:
        parser.error(str(exc))
    serve = partial(uvicorn.run, timeout_keep_alive=25) if args.pilot else uvicorn.run
    serve(
        pilot_admission(app, local=not args.his_base_url) if args.pilot else app,
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        proxy_headers=False,
        ws="none",
        limit_concurrency=HTTP_CONNECTION_LIMIT if args.pilot else 32,
        server_header=False,
    )


if __name__ == "__main__":
    main()
