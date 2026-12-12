from dataclasses import asdict, dataclass
from typing import Literal

from .store import WorkflowError

LEGACY_SPECIALTY = "orthopedics"
Role = Literal["value", "when", "context"]
ROLES: tuple[Role, ...] = ("value", "when", "context")
REQUIRED = ("reason", "changes", "daily")


@dataclass(frozen=True)
class Field:
    name: str
    role: Role
    label: str
    prompt: str


@dataclass(frozen=True)
class Specialty:
    code: str
    label: str
    category: str
    report_label: str
    prompts: dict[str, str]
    fields: tuple[Field, ...]
    version: int = 1

    def describe(self) -> dict:
        return asdict(self)


def _profile(code: str, label: str, category: str, report: str, changes: str, daily: str,
             prefix: str, value: str, when: str, context: str) -> Specialty:
    prompts = {"reason": "这次复诊，你最想解决什么？", "changes": changes, "daily": daily}
    fields = tuple(Field(f"{prefix}_{role}", role, title, f"如果方便，可以补充{title}。不清楚也可以直接提交。")
                   for role, title in zip(ROLES, (value, when, context), strict=True))
    return Specialty(code, label, category, report, prompts, fields)


PROFILES = {p.code: p for p in (
    _profile(LEGACY_SPECIALTY, "骨科", "RAD", "影像报告",
             "上次见医生之后，你留意到哪些变化？没有变化也可以直接说明。",
             "走路、上下楼或其他日常活动有什么变化？没有变化或暂不清楚也可以说明。",
             "activity", "一次活动或疼痛的记录", "活动或不适发生的时间", "当时在做什么"),
    _profile("cardiology", "心内科", "EC", "心电报告",
             "最近的感受或家中记录有哪些变化？没有变化也可以直接说明。",
             "平常走路、做家务时的感受有什么变化？不清楚也可以说明。",
             "pressure", "一次家庭血压、心率或体重读数", "这次测量的时间", "测量时的活动或休息情况"),
    _profile("endocrinology", "内分泌科", "LAB", "检验报告",
             "上次就诊后，血糖记录或身体感受有什么变化？没有记录也可以说明。",
             "日常饮食、作息或活动有没有变化？不清楚也可以说明。",
             "glucose", "一次血糖读数和原有单位", "这次血糖测量的时间", "与进餐的时间关系"),
    _profile("respiratory", "呼吸科", "PF", "肺功能报告",
             "呼吸、咳嗽或家中记录有什么变化？没有变化也可以直接说明。",
             "日常活动或夜间休息有没有受到影响？不清楚也可以说明。",
             "breathing", "一次呼吸情况、血氧或峰流速记录", "观察或测量的时间", "当时的活动情况"),
    _profile("nephrology", "肾内科", "LAB", "检验报告",
             "最近的体重、身体感受或复查记录有哪些变化？没有记录也可以说明。",
             "饮食、睡眠或日常活动有什么变化？不清楚也可以说明。",
             "weight", "一次体重记录和原有单位", "这次称重的时间", "称重时的情况"),
)}
OBSERVATIONS = {field.name: 200 for profile in PROFILES.values() for field in profile.fields}


def pinned_profile(code: str, version: int) -> Specialty:
    profile = PROFILES.get(code)
    if profile is None or profile.version != version:
        raise WorkflowError(409, "本次接诊的专科版本暂时无法读取，请联系随访团队。")
    return profile
