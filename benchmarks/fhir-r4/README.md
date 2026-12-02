# 用 HAPI FHIR R4 核对签发、取证和归档

这项集成演练会创建合成患者、就诊、地点、预约、出院记录和随访问卷，并把一份合成的已签小结归档到同一服务。请为演练启动单独的本机内存实例。每次运行使用新资源和临时 ContinuCare 数据库。医院端的真实鉴权、术语配置和临床工作量须在院方环境验证。

在已安装 Docker 的机器运行以下命令。示例的 Java 服务是 HAPI FHIR 9.0.0，R4 版本为 4.0.1，使用官方 Starter 镜像 v9.0.0-1 的固定摘要。HAPI FHIR 与 Starter 均为 Apache-2.0 许可。[官方镜像发布记录](https://github.com/hapifhir/hapi-fhir-jpaserver-starter/releases/tag/image%2Fv9.0.0-1) · [HAPI FHIR 项目与许可](https://github.com/hapifhir/hapi-fhir)

```sh
docker run --rm -d --name continucare-fhir-rehearsal --memory 1600m \
  -p 127.0.0.1:18793:8080 \
  -e 'JAVA_TOOL_OPTIONS=-Xms256m -Xmx900m -XX:ActiveProcessorCount=2' \
  hapiproject/hapi@sha256:08afec00897a5813b165ff2e8b03ca075986493518bd7a279b9f7c0b89de152f
```

等本机的 `/fhir/metadata` 返回能力声明后，从仓库根目录使用已安装项目开发依赖的 Python 环境执行。HAPI 接收真实的 TCP 请求，ContinuCare 的四个角色使用 Starlette 患者及医护 API。

```sh
PYTHONPATH=. python benchmarks/fhir-r4/workflow.py --base http://127.0.0.1:18793/fhir
docker stop continucare-fhir-rehearsal
```

脚本先查一次空预约，再创建预约，由医生预览、签发，护士发邀请，患者查时间地点并提交近况。医生从同一报告读取病历附件和随访问卷的逐字引用及资源版本。把测试建立的病历更新后，下一次查证应读到第 2 版。医生签署小结并重试条件归档，最后按唯一标识直接核实院内仅有一份，且患者与预约绑定正确。患者查医生证据返回 403，医生的范围撤回后再次查询返回 404。

HAPI JPA 默认可复用一分钟内的搜索。在 4 个合成预约和 4 份合成小结中，已有空结果的同一搜索紧接着创建资源时，常规查询仍全为空。要求服务器重新验证缓存后，8 次均返回新记录。应用在查询当前院内来源和复核归档回执时使用 `Cache-Control: no-cache`。上游若仍未提供可核实的回执，界面继续显示待核对。[HAPI 搜索缓存说明](https://hapifhir.io/hapi-fhir/docs/server_jpa/configuration.html#search-result-caching) · [FHIR R4 条件创建](https://hl7.org/fhir/R4/http.html#ccreate)

## 与独立合成病历生成器核对

Synthea 4.0.0 在启用 US Core 的 R4 输出中生成就诊病史与检查记录。两次用相同种子、参考日和结束日生成，均得到 5 个患者包和 316 份 DocumentReference。每份附件都标记 `text/plain; charset=utf-8`。两种类型编码为 34117-2 和 51847-2，各出现 316 次。这组输入没有预约、随访问卷或出院小结类型 18842-5。[Synthea 发布及固定版本](https://github.com/synthetichealth/synthea/releases/tag/v4.0.0) · [生成器说明与 Apache-2.0 许可](https://github.com/synthetichealth/synthea)

此前集成夹具只覆盖裸 `text/plain`。把合成出院记录的附件换为生成器实际使用的字符集参数，医生查证原本返回空出处。修正后同一入口按原文段落返回附件引用，资源更新后取得第 2 版。系统仍按授权患者和原有出院小结类型读取。整个 Synthea 病史没有导入患者随访计划。[FHIR R4 附件类型与字符集参数](https://hl7.org/fhir/R4/datatypes-definitions.html#Attachment.contentType)

用带依赖的 v4.0.0 官方 JAR 和 Java 21，在空的工作目录复跑。JAR 的 SHA-256 为 `ed43c20ad40ba5c3bc724503a5af032715fe3c491620b766148e7c2361e6ecc1`。下列统计脚本只输出类型和计数。

```sh
java -XX:ActiveProcessorCount=1 -Xmx1g -jar "$SYNTHEA_JAR" -s 42 -cs 43 -r 20260101 -e 20261202 -p 4 --exporter.baseDirectory="$RUN_DIR" --exporter.fhir.use_us_core_ig=true
python "$CONTINUCARE_REPO/benchmarks/fhir-r4/sample_formats.py" "$RUN_DIR/fhir"
```
