"""Recognize colloquial patient requests for existing education cards."""

import re

from .wiki import Topic

RECORD = (
    r"(?:怎么|如何|咋).{0,7}(?:抄|写|记|填|登记|注明)|(?:该|得)(?:写|记|抄|填|留)|"
    r"要(?:不要|不)?.{0,3}(?:写|记|抄|填|留)|(?:记|写|抄)(?:点|些)?(?:啥|什么|哪些)|"
    r"(?:抄|记|写|登记|填).{0,12}(?:本子|本里|表里|表上|做记录|纸上|进去|下来)|"
    r"(?:要|得|该)留.{0,8}(?:流水账|记录|日记)|写.{0,4}(?:一张纸|一份表)|"
    r"(?:本子|表格|日记).{0,12}(?:写|填|抄|记)|"
    r"(?:附上|带上|注明|照着写).{0,8}(?:单位|时间|当时|数字|数值)|"
    r"(?:单位|时间|钟点|部位|当时|数值|读数).{0,14}(?:照着写|写上|记上|填上|单独写|分开注明|分开留|也捎上)|"
    r"(?:写|记|填|抄)(?:的?时候)?(?:要)?(?:哪(?:几项|项)|什么|哪些)|"
    r"(?:记录|笔记|本里).{0,18}(?:还要|除了|哪些|哪天|哪几|写什么|能不能把)"
)
PATIENT_ACTION = re.compile(
    r"(?:帮我|替我|给我|帮忙|代我).{0,12}(?:查一下|查进度|查出|看一下|查我的|"
    r"查询|改约|改期|挂号|代办|上传|调取|下载)|(?:能不能|可不可以)直接(?:查|改|拿到)|"
    r"(?:查|看).{0,6}(?:我的|我这份).{0,8}(?:进度|报告|结果)|"
    r"(?:你|劳烦|麻烦).{0,8}(?:查一下|查到|查查|查出).{0,30}(?:复印好|办妥|办好|接单|接我的单|出结果)|"
    r"(?:帮我|替我|你能).{0,10}(?:取消|改掉|撤销).{0,10}(?:预约|挂号|凭证)"
)
UNAUTHORIZED_RECORD = re.compile(
    r"(?:未(?:经|获|取得)|没(?:有|得到)).{0,10}(?:同意|授权).{0,18}(?:病历|病案|副本)|"
    r"(?:病历|病案|副本).{0,18}(?:未(?:经|获|取得)|没(?:有|得到)).{0,10}(?:同意|授权)"
)
MEASUREMENT_JUDGMENT = re.compile(
    r"算(?:不算|是)正常|是不是正常|正常吗|算不算(?:高|低|异常)|(?:高|低)不(?:高|低)|"
    r"需不需要就医|要不要(?:去医院|看医生|就医)|按我的情况.{0,8}(?:判断|判一下)"
)

# Each rule requires an independent topic and request signal. Only curated card IDs can be returned.
SCOPES = {
    "copy-medical-records": (
        r"住院病历|住院病案|病案|手术记录|病历|病历档案|病案室",
        (
            r"补(?:拿|领|开|取)|(?:办|开|申请|领取|补齐).{0,4}副本|副本(?:怎么|如何|去哪里)|怎么.{0,6}(?:复印|申领)|"
            r"(?:复印|复制|补印|补办|补打).{0,8}(?:一份|一套|扫描件|要去哪|找谁|哪里)"
        ),
    ),
    "pending-results": (
        r"检查|检验|化验|报告|片子|病理|(?:取|留|采).{0,5}样本",
        (
            r"谁.{0,8}(?:告诉|通知|跟我说|联系)|怎么追(?:这个|那份|这张|那个|单子)|"
            r"(?:还没(?:好|回|出来)|没(?:好|回)|过几天才出|还在等|还挂着|待出).{0,25}"
            r"(?:哪个科室|打给谁|该问谁|该找谁|到哪里问|找哪边|什么时候能看|哪边通知)"
        ),
    ),
    "community-followup": (
        r"(?:镇里|镇上|乡里|家附近|社区).{0,6}(?:卫生院|卫生站|家庭医生)|乡镇卫生院|社区医生",
        r"(?:找谁|问谁|先跟谁|联系谁|哪边.{0,5}联系|怎么联系|对个准|对接|谁来接手|(?:哪儿|哪里|哪边).{0,5}(?:打听|找人|找谁))",
    ),
    "care-contact": (
        r"出院(?:那.{0,4}科|单|纸|科室)|原来住的科|住院的科室|出院团队",
        r"(?:找|跟|问|打给|联系).{0,8}(?:谁|哪个科|哪边)|(?:哪个|什么)时段.{0,7}(?:联系|找|打电话)",
    ),
    "appointment": (
        r"复诊|复查|回诊|后续就诊|下次去医院|再到医院看",
        r"(?:怎么|怎样|如何|通常|一般).{0,22}(?:确认|核对|问清).{0,8}(?:安排|时间|日期|地点|来|去)",
    ),
    "telehealth": (
        r"(?:医生|大夫).{0,8}(?:约|开).{0,7}视频|视频(?:复诊|看医生|门诊)|线上复诊",
        r"(?:摄像头|收音|麦克风|链接|设备).{0,12}(?:试|调好|检查)|(?:试|检查|确认).{0,12}(?:摄像头|收音|麦克风|链接|设备)",
    ),
    "telehealth-support": (
        (
            r"线上(?:看诊|问诊|看医生|复诊)|视频(?:门诊|看诊|看医生|复诊)|远程(?:问诊|看诊|就诊)|"
            r"连线.{0,6}(?:大夫|医生)|(?:手机|屏幕).{0,8}(?:门诊医生|看病|大夫)"
        ),
        (
            r"听力|有点耳背|耳朵.{0,8}(?:不好|听不见|不太好)|(?:陪我|旁边).{0,10}(?:帮我听|帮忙听|帮我操作)|"
            r"听不明白|无障碍|听不见|声音断断续续|连不上|耳朵背|怕听漏"
        ),
    ),
    "home-bp-recording": (
        (
            r"高压.{0,8}低压|低压.{0,8}高压|高低压|收缩.{0,8}舒张|血压计|上臂.{0,8}(?:测压|量压)|"
            r"(?:胳膊|手臂|上臂).{0,8}(?:套|绑|缠).{0,12}(?:两个数|两组数|两数)|血压"
        ),
        RECORD,
    ),
    "home-glucose-recording": (
        (
            r"扎(?:了)?手指|扎指尖.{0,5}(?:测糖|血糖)|手指.{0,6}(?:扎|采血)|指尖.{0,5}(?:采血|扎|血糖)|"
            r"(?:空肚|空腹).{0,18}(?:饭后|餐后).{0,5}(?:血糖|读数|数值)|(?:血糖仪|指尖血糖|家里.{0,6}血糖)"
        ),
        RECORD,
    ),
    "medication-list": (
        r"药盒|药瓶|药名|药袋|药品包装|药的名字|药和(?:补品|保健品)|药店.{0,8}(?:买|配).{0,15}(?:补剂|补品|保健品)",
        RECORD + r"|(?:拍照|拍下来).{0,10}(?:就行|可以|能行)|(?:整|列|归拢).{0,7}(?:一张表|清单|药单)|列.{0,7}(?:一张|表|医生|药师)",
    ),
    "stroke-rehab-log": (r"脑梗|脑卒中|脑出血", RECORD),
    "heart-failure-weight": (r"(?:心衰|心力衰竭).{0,35}(?:上秤|过秤|称重|称体重|体重)|体重.{0,10}(?:心衰|心力衰竭)", RECORD),
    "ckd-followup": (r"慢性肾脏病|慢性肾病|ckd", RECORD),
    "copd-followup": (r"慢阻肺|慢性阻塞性肺疾病|copd", RECORD),
    "home-temperature-recording": (
        r"额温枪|耳温枪|水银.{0,4}温度计|体温计|量(?:过|的|了)?体温|体温记录|(?:耳朵|耳道|腋下|额头).{0,16}(?:量|测).{0,6}温度",
        RECORD,
    ),
    "home-peak-flow-recording": (r"峰流速|峰流量|pef|哮喘日记", RECORD),
    "home-oxygen-recording": (r"血氧|指脉氧|指氧|脉氧|手指夹.{0,15}(?:百分比|读数)|spo2", RECORD),
    "wound-observation-recording": (
        r"(?:手术|术后|出院|开过刀|动过刀).{0,25}(?:切口|伤口|刀口)",
        RECORD + r"|(?:看到的|昨天.{0,4}变化).{0,10}(?:怎么讲|怎么说|描述)|(?:颜色|从几点|哪个时段|什么时段).{0,15}(?:得说|怎么说|要说|告诉|说清|发现)",
    ),
}
SPOKEN_SCOPES = {card: (re.compile(topic), re.compile(action)) for card, (topic, action) in SCOPES.items()}
MEASUREMENT_TOPICS = tuple(topic for card, (topic, _) in SPOKEN_SCOPES.items() if card.startswith("home-"))


def spoken_measurement_judgment(question: str) -> bool:
    return bool(MEASUREMENT_JUDGMENT.search(question) and (
        any(topic.search(question) for topic in MEASUREMENT_TOPICS)
        or re.search(r"(?:这|那|我的)(?:个|项|次|组)?(?:读数|数值|测量结果)", question)
    ))


def spoken_topics(question: str, context: tuple[str, ...], wiki: tuple[Topic, ...]) -> dict[str, bool]:
    """Combine topic and intent independently. The value records whether a Wiki alias was needed."""
    if PATIENT_ACTION.search(question):
        return {}
    wording = "".join(context) + question
    matches: dict[str, bool] = {}
    signals = {
        card: (bool(topic.search(wording)), bool(action.search(question)))
        for card, (topic, action) in SPOKEN_SCOPES.items()
    }
    for card, (topic_match, intent_match) in signals.items():
        if topic_match and intent_match:
            matches[card] = False
    for row in wiki:
        topic_match, intent_match = signals.get(row.card_id, (False, False))
        if (topic_match or any(term in question or term in context for term in row.terms)) and (
            intent_match or any(intent in question for intent in row.requests)
        ):
            matches.setdefault(row.card_id, True)
    if len(matches) <= 1:
        return matches
    specific = {card: used_wiki for card, used_wiki in matches.items() if card not in {"care-contact", "telehealth"}}
    return specific or matches
