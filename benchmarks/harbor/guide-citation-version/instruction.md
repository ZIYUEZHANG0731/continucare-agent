# 修复随访问答中缺失的资料版本

一名患者拿着之前保存的随访问答，请护士核对当时引用的是哪一版资料。患者能看到出处和复核日期，引用里却少了条目版本。请修复 `/app` 中的 ContinuCare 服务。

患者从 `POST /api/visits/{visit}/guide` 得到的每条引用，都应在现有 `reference`、`summary`、`url`、`section`、`checked_on`、`review_by` 等字段之外提供字符串字段 `version`。值取自**当次回答引用的资料条目**。一份资料包可以含有多个条目版本。患者重试同一请求或通过 `GET /api/visits/{visit}/guide?revision=1` 重开已保存的回答时，也应看到当时对应的版本。

无资料可引的回答应继续返回空的 `citations` 和向医护提问的入口。紧急提醒沿用现有提示。请沿用本机问答、现有资料内容和患者端的字段范围。
