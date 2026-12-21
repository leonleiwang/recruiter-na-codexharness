# 上线前环境核验与解析适配（未发布）

## 实测结论

- 通过现有受限 SSH 的数据库 TCP 转发读取 MySQL greeting，只读取版本字段并关闭连接。返回 8.0.46-0ubuntu0.24.04.4，满足方案的 8.0.17 版本门槛。未登录数据库、未读业务表、未执行 DDL/DML。生产账号权限及数据库实际配置仍需核验，不能把握手视为登录或迁移成功。
- 263 使用已有本地凭据执行只读 EXAMINE、UID SEARCH、BODY.PEEK[HEADER]，近 20 封中 3 封为 BOSS 发件域名，3 封均命中历史 BOSS 主题模板。没有可信 Authentication-Results。3 封签名域均为 service.bosszhipin.com，所需 From、Subject、Date 和 MIME 关键头均被签名，未出现部分正文长度标记。
- 使用完整邮件字节在内存中验证 DKIM，未保存、重新采集入库、发送外部解析或输出原件。3/3 验签通过，3/3 已读状态未变。第一次 Python DNS 查询返回 NoNameservers，Windows 系统 DNS 查询取得一个公开 TXT 密钥；使用系统 DNS 回退复测成功。服务器 Linux 的 DNS 访问仍需单独验证。
- 3 封邮件的正文未出现独立的应聘职位、岗位名称或投递编号等已知字段标签。已观察到主题含应聘字段及 BOSS 标记，但未确认候选人信息、岗位、附加信息和公司之间的准确分隔规则。当前 DKIM 校验器返回真实来源证据，未猜测岗位或平台投递 ID。需 HR 提供两三种已核验的脱敏主题与实际岗位对应样例后才能启用自动落岗，否则按 P3 契约保留空岗位。

## 适配改动

- source_auth.py 使用 dkimpy 验证与 From 对齐的 BOSS 签名域及完整邮件正文，要求关键头被签名，拒绝重复关键头及 l= 部分正文签名。遇 DNS 不可用或无匹配签名时不放行。依据 RFC 6376 https://www.rfc-editor.org/rfc/rfc6376。
- cloud_adapter.py 复用已有 ResumeSDK 传输和百炼 StructuredModel，手工固定供应商/模型，不使用自动模型回退。专用解析端点收原件必须有独立授权；通用模型只接收经现有脱敏与原文身份替换的文本。继续保留引用核验、完整性和核心经历条件。
- ResumeSDK 官网接口说明 https://www.resumesdk.com/docs/rs-parser.html 核对原件 Base64 请求与 raw_text 响应字段。实际付费接口及完整性尚未联调，只有经合成样本、受控授权样本确认完整性的配置才能启用连续真实原件处理。
- 结构化和原件解析派发前记录状态，结果未知不自动重发。429、可确认连接超时、配置拒绝、响应歧义等按 P2 状态区分。云端适配器在 reparse 前重新校验源邮件认证。
- 既有实验脚本 extract_mock 保持网络拒绝。正式 factory 独立显式配置，原来部署开关均默认关闭。

## 验证与尚缺资源

- 现有本地百炼工作空间 URL、API Key 环境变量有值（仅检查存在性，未读取或显示凭据）。RN_INTAKE_STRUCTURED_MODEL 缺失，需指定精确模型并批准一次合成文本结构化测试。
- .env.resume-parser 中 RN_RESUME_PARSER_URL 已配置，RN_RESUME_PARSER_APPCODE 为空。需配置授权 AppCode，并批准用合成 PDF 进行一次真实接口测试。真实候选原件上云另需批准，禁止用配置存在性代替授权。
- 默认 RN_INTAKE_LIVE_STRUCTURED_AUTHORIZED=false、RN_INTAKE_ORIGINAL_PARSER_AUTHORIZED=false、RN_INTAKE_RESUMESDK_FULL_TEXT_VERIFIED=false、RN_INTAKE_TEXT_PROVIDER=local。未来经授权确认后独立 Worker 使用 rn.resume_intake.cloud_adapter:factory。生产启动和数据库建库未执行。
- 24 个端点契约、脱敏、DKIM 合成及实验回归用例通过；6 个隔离 MySQL P3 相关用例通过。另有完整五阶段云端 Mock 适配集成测试单独运行。
- dkimpy 1.1.8 / dnspython 2.9.2 本地安装时构建 wheel 长时间未结束，改用 PyPI 下载的包源码及 DNS wheel 在 Git 忽略的本地目录解包测试；生产依赖已在 requirements.txt 声明 dkimpy>=1.1,<2。目标机依赖安装尚未执行。

未调用真实云端模型/解析 API，未修改生产 MySQL、未部署、未提交或推送。实际服务联调等待上述资源及授权。

最终独立云端适配集成组 5 项全部通过（含前述 4 项单元用例）。其中新增隔离 MySQL 五阶段测试实际验证原件解析派发前 REMOTE_UNKNOWN 留痕、模拟 ResumeSDK 返回原文、模拟网络模型收到脱敏文本并完成 T3。合计 31 个不同用例通过；未进行真实付费调用。


## 最新解析服务决策：MinerU（覆盖前文 ResumeSDK 方案）

用户确认原件解析使用 MinerU，正式 cloud_adapter 不再接入 ResumeSDK。历史实验客户端仍保留，仅供历史回归。当前采用 MinerU v4 精准解析 API，默认 vlm，可显式设置 pipeline。官方契约见 https://mineru.net/apiManage/docs 。

- 本地文件以单件批次申请签名上传链接、PUT 上传、按 batch_id 轮询并下载 ZIP。无须对外公开原件下载 URL。Bearer Token 仅发送到固定 MinerU API 域，签名上传及结果下载不带 Token，拒绝重定向和未批准域名。压缩包只在内存中读取有界的 Markdown 与页面布局元数据，禁止解压任意路径。
- 请求和结果均绑定源文件 SHA-256（data_id），取得 batch_id 后先存入当前任务检查点再上传。查询异常有限重试同一批次，结果未知停止自动派发。PDF 以源页数核验布局连续性；DOC/DOCX 实际完整性仍需联调。
- 本地密钥配置 .env.mineru（已被 Git 忽略）：RN_MINERU_API_TOKEN、RN_MINERU_MODEL=vlm。用户在本机补 Token，不记录或输出密钥。后续经用户授权可单独运行 python -m rn.resume_intake.mineru_api --smoke --env-file .env.mineru，仅生成一份合成 PDF，检查返回页数与四个正文标记，无需生产数据库、邮箱或通用模型配置。
- 正式连续 Worker 使用 RN_INTAKE_TEXT_PROVIDER=mineru、RN_INTAKE_ORIGINAL_PARSER_AUTHORIZED=true、RN_INTAKE_MINERU_FULL_TEXT_VERIFIED=true，后两个只在真实数据处理授权和样本完整性确认后设置。通用结构化模型仍按独立的既有脱敏事实契约配置。
- 分离的 17 项 MinerU、DKIM、结构化和隔离 MySQL 测试通过。尚未进行真实 MinerU 调用；需 Token 和合成文件单次调用授权。先前 MySQL 和 BOSS DKIM 核验结果继续有效。

### 真实 MinerU 接口首轮联调

用户已完成本地 Token 配置并同意联调。使用 .env.mineru 调用 MinerU v4 单页合成 PDF 一次，默认 vlm，真实申请上传链接、上传、等待解析、下载 ZIP 并核对页数。实际结果 status=ok、pages=1、markers_matched=4/4，进程退出码 0。未接触真实候选人文档、邮箱或数据库。该结果确认本地凭据与 API 路径可用，尚不能证明复杂多页、扫描件和 DOC/DOCX 的完整性，不自动开启正式原件解析开关。

### 真实百炼结构化模型首轮联调（deepseek-v4.1-flash-1017）

用户确认结构化提取与 policy-evidence 统一使用 `deepseek-v4.1-flash-1017`。已将 `policy_model_bridge.py` 无配置默认模型以及 `.env.example`、`deploy/recruiter-na.env.example` 中的 `RN_INTAKE_STRUCTURED_MODEL` 统一改为 `deepseek-v4.1-flash-1017`。使用纯合成中文简历文本经 `cloud_adapter.factory` 真实调用一次百炼接口：耗时 2.09 秒，`validated=true`，脱敏防泄漏、逐字引用校验、日期完整性校验和教育摘要投影全部通过（教育 1、工作 1、项目 1、证书 1、技能 3，原文姓名/电话独立提取成功）。未接触真实简历、邮箱或生产数据库。

### BOSS 主题自动落岗规则与 DOCX/DOC 联调

- **BOSS 主题规则**（`source_auth.py::extract_boss_title`）：只读 `BODY.PEEK[HEADER]` 探测 263 最近 30 封邮件中的 4 封 BOSS 邮件（`seen_before == seen_after` 未改已读状态），脱敏结构 4/4 统一为 `<姓名> | <经验>，应聘<岗位名称> | <城市>-<薪资>【BOSS直聘】`（岗位名可含 `-`、`/`、`（...）`）。已接入 `verify_boss_dkim()`，验签通过后写入 `title` 与 `title_source="boss_subject/1"`，无法确定匹配时返回 `None` 保留空岗位。
- **日期完整性校验**（`mineru_api.py` + `processing.py`）：PDF 和 DOCX 均比对源文档文本层日期区间与解析文本，防止漏日期静默通过；结构化入库前检查漏抽 `start_date`/`end_date`、起止倒置及正文未归属日期区间。
- **MinerU 多格式联调**：纯合成带 1x1 PNG 图片 `.docx` 真实调用 MinerU v4 `vlm` 一次，结果 `status=ok`、`pages=1`、`markers_matched=4/4`、`date_ranges_checked=1`、耗时 26.78 秒。本机未安装 LibreOffice，暂无法生成合成旧版 `.doc` 二进制做在线实测；代码侧 `MinerUText` 已放行 `.doc` 格式透传至 MinerU v4，留待授权样本或服务器环境补测。
