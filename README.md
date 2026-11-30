# ContinuCare

**患者出院后，有地方报近况、问问题，也能看到是谁接手、医护怎么回复。**

ContinuCare 是一个面向院外随访的 Agent。医生签署随访计划后，Agent 按计划主动询问。患者可以填签到、描述不适，或询问复诊需要准备什么。还没填写时，Agent 按计划补问，到截止时间把未回复的患者交给当班护士。护士在原记录上核对和转交，医生可以编辑系统拟写的回复并签署。患者回到同一条近况查看署名原文。

| 谁在用 | 可以完成什么 |
| --- | --- |
| 患者 | 在手机或网页查复诊、报近况、按日期找回原报告，查看处理进度与医护回复 |
| 护士 | 看待核对近况、未签到回访和约定回拨，保留患者原话并转交医生 |
| 医生 | 核对院内安排和随访依据，签署主动随访计划，修改并确认发给患者的回复 |
| 医院终端 | 发放医护账号，查看当班待办，交接责任人，检查哪次回访仍待处理 |

## 本机跑一遍

使用 Python 3.11 或更新版本。本项目在 Python 3.13 上完成全量验证。默认使用 SQLite 和本地知识，可以用合成病例完成四角色流程。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-v2.txt
python -m continucare_v2 --pilot --issue-staff terminal '院内运维'
python -m continucare_v2 --pilot --port 8789
```

1. 打开 [本机随访工作台](http://127.0.0.1:8789/)，输入 `--issue-staff` 命令输出的终端访问码。在「创建医护账号」分别创建医生和护士。
2. 在独立浏览器会话中以医生身份登录，使用合成信息填写纸质复诊安排，选择护士，点「签署纸质安排并交给护士」。
3. 以护士身份打开病例，点「生成患者邀请」。用另一个浏览器会话打开邀请，作为患者提交一条近况。
4. 护士核对并转交这条近况，医生打开同一条记录并签署回复。回到患者页面，点「查看近况回复」核对署名和正文。
5. 想体验主动随访时，在医生的「按计划跟进」里签署签到日程。想试换班时，在终端另建一名护士，再把病例交给她。

服务默认在本机运行，数据保存在 `data/v2/pilot.sqlite`。可以用 `--db` 指定独立的演练数据库。完整入口、随访时序及纸质安排的说明见 [四角色操作手册](docs/pilot.md)。

床边给了纸面交代、预约还有待核对时，护士可以登记「复诊待补告知」。待办随病例交班，保留上次联络记录。院内恢复后，护士读取最新签发安排，向患者说明后登记结果。

## 院内接入与模型选择

- **院内系统是主路径。** 可配置获准的 FHIR R4 接口，读取预约、出院病历摘要和随访问卷。医院接口暂时不可用时，患者仍能报近况、读医护回复和查可用的本地资料。纸质安排由医护核对后签发。
- **本地知识可查出处。** 中文资料卡保留发布机构、原文链接和版本，涵盖复诊准备、术后观察、家庭体温、血压与指尖血糖、心衰和脑卒中出院后的记录准备。照片取字和普通话转写是可选入口，识别结果先交给本人核对。
- **模型由部署方选择。** 默认使用本地规则、检索和资料卡。可切换到支持 Chat Completions 的 API 或本机兼容模型。模型服务异常时回退至本地资料。患者提交、护士转交和医生签发由各自确认。

如需接入自选模型，在服务进程环境中配置 `CONTINUCARE_MODEL_API_KEY`，然后指定地址与模型名称：

```bash
python -m continucare_v2 --pilot --port 8789 --dialogue-model compatible \
  --model-base-url https://model.your-institution.example/v1 \
  --model your-model-name
```

医生的多来源查证可以开启 Plan & Execute。院内来源暂时读不到时，系统保留已核对的出处，最多补查一次。两个来源都中断时，可分别配置规划和复核模型。查询较多时可用原问题和原依据直接重查。本机和机构部署使用同一套模型接口。

本机模型可指定诸如 `http://127.0.0.1:11434/v1` 的兼容服务地址。配置、工作流与证据读取方式见 [Agent 架构](docs/agent-v2.1.md)。

### 本地启用照片取字

macOS 安装 Xcode Command Line Tools 后，可以编译 Apple Vision 助手，然后用 `--ocr-binary` 启动：

```bash
mkdir -p tmp/continucare-ocr
swiftc -O continucare_v2/native/Recognize.swift -o tmp/continucare-ocr/recognize
python -m continucare_v2 --pilot --port 8789 --ocr-binary tmp/continucare-ocr/recognize
```

浏览器取字和普通话口述的配置见 [四角色操作手册](docs/pilot.md)。

macOS 工作区选图后即可对照原图手填。取字失败时原图仍可核对，重试成功也会保留已填写的文字。

## 验证

当前版本通过了 **774 项测试**。同一份合成病例在 Chromium 和 WebKit 都走完了患者两次断网、中途换班、护士核对与转交、医生署名和患者重连后查看原回复。第二份尚未发送的草稿及选区保留在原页面。另用 10 个同组故障场景对照初版和当前版，覆盖列表读不到、响应挂起、交接后旧请求到达。独立近况回执延迟期间保留当天签到选择，恢复后两份各记录一次。纸面指引、未接通跨班和提醒发送状态也在两种浏览器复测。

患者手机首屏会显示当前可办的随访事项。读完指定的医生署名回复，可以直接继续今天的签到或查看到时回访。护士从回访卡可打开结束该回访的患者补填，即使之后又收到其他近况。院内接口中断时，患者追问可沿用已打开的公开资料，医生则可保留草稿并重读院内依据。

医院终端从时段清单进入病例交班后，可重读原时段并接着核对下一例。两种浏览器均跑过正常换班、负责人停用和读取中断，恢复后原时段及交接结果都有记录。

心衰和脑卒中康复记录的固定问法与安全对照覆盖 11 项，本地资料更新后从通过 5 项提升到 10 项。含「中风」的一条既往病史问法仍会触发急症提示。

同一套合成纸面用实际 Apple Vision 和浏览器取字引擎核对了日期、时间、地点和电话。Apple Vision 在三张合成印刷图上读全四项。浏览器版地点未读准，带模拟印章的图也未读准时间。浏览器载入识别资源后，两种浏览器均在断网时取字，未上传原图。手机实拍和真实手写样张仍需验证。

浏览器取字用另一套合成纸面复测。在两套对照中，空白样张约 0.2 秒提示换图或手填，之前正确识别的字段继续匹配。医生的分别取证和按序号重查也在两种浏览器走通，回复草稿和选区同时保留。血糖查证保留空腹、餐后及餐后两小时的限定，展开引用可核对原始写法。

用合成 FHIR 随访问卷复测了实时报文和离线导入，保留数值的原始精度、比较符、单位和字段位置。Chromium 和 WebKit 都确认了医生在原草稿旁读取该证据，以及患者按口语日期找回原近况和署名答复。

```bash
python -m pip install -r requirements-v2-dev.txt \
  -r requirements-v2-passkeys.txt -r requirements-v2-push.txt
python -m playwright install chromium webkit
python -m pytest -q
```

复跑四角色链路、医生回复恢复和护士回执：

```bash
CONTINUCARE_V2_BROWSER_ENGINE=webkit python -m pytest -q \
  tests_v2/test_four_role_continuity.py tests_v2/test_patient_review_status.py \
  tests_v2/test_nurse_checkin_actions.py
```

复跑医生查证的来源缺失、超时、补查和签署依据核对：

```bash
python -m pytest -q tests_v2/test_pilot_evidence_planning.py \
  tests_v2/test_pilot_evidence.py tests_v2/test_doctor_evidence_plan_browser.py
```

上述结果来自合成病例、受控院内接口和本地浏览器。接入真实医院、手机扫码和锁屏通知仍需在机构环境验收。患者可以主动保存近况草稿，再从另一台设备继续写。断网时，最新内容留在当前页面。临床判断与签发由医护负责。

## 作者与使用

Ziyue Zhang 基于早期合作探索的思路，从头重新设计并实现了 ContinuCare Agent，并负责维护这个独立项目。早期原型的合作记录见[作者与项目来源](AUTHORS.md)。源码公开展示。商业使用须另行获得相应权利人的授权。见[版权说明](NOTICE.md)。
