# 招聘娜｜邮件简历采集、入库与多岗位召回开发方案

交给本地 Codex 的独立任务书 · 2026-12-18 · 评审基线 v1.0

**首次执行只做 P0。** 在当前工作区核对现有实现，产出适配审计报告，列出需要用户决定的问题，然后停在评审点。此时不改业务代码、不执行迁移、不操作真实邮箱或生产库、不上传附件。后续按用户指定的阶段执行。本文包含全部必要业务背景，无需依赖聊天记录。

## 1. 交付目标与阶段

在招聘娜仓库内完成从 263 企业邮箱到岗位筛选及原件交付的闭环，随主项目部署。保留现有采集能力和匹配算法。用户希望直接查看处理结果，无需新增人工标注流程、初筛对照实验或 HR 档案编辑页面。

| 阶段 | 任务 | 交付和验收 |
| --- | --- | --- |
| P0 现有适配审计 | 对照本地代码、旧库和下文目标，逐项核对影响 | 有路径和调用证据的差异表、待决问题、修订后的实施顺序。仅写报告 |
| P1 MySQL 数据层与岗位池 | 七表、迁移脚本、数据访问、身份与版本、投递和岗位查询 | 隔离 MySQL 建库与回滚演练，合成数据验证业务约束和岗位池 |
| P2 邮件采集与任务恢复 | 将采集状态迁至 MySQL，补齐 EML、正文、文件、任务与恢复 | 模拟 IMAP 验证断点续采、重放、故障恢复，钉钉 SQLite 不受影响 |
| P3 识别、解析与正式入库 | BOSS 规则、投递创建、解析适配、质量校验、原子写入 | 离线贯通邮件到有效简历，输出可核对清单。真实服务联调单列 |
| P4 招聘娜接入与发布验证 | 按岗位约束召回、快照、原件回查、回归、压测和切换演练 | 一次任务从岗位到正确原件可追溯，有部署及回退手册 |

**架构边界**

- 原有钉钉 SQLite 继续服务钉钉请求、上下文和事件。采集、任务状态、正式业务数据统一进入 MySQL。MySQL 故障时暂停采集和新任务，恢复后自动补采。取消采集 SQLite 与 MySQL 双写和离线排队设计。
- 以现有 piclaw 为逻辑业务库，旧数据归档，新数据使用新结构。先在隔离环境并行验证。旧表同名不能覆盖，历史数据不默认导入新池。不能误删旧采集 SQLite、附件或历史引用。
- 一套共享表按实际投递岗位划分逻辑池。先实时查询，性能不足再评估物化岗位池。首期不分表分库，不新增向量服务，不改 JD、Policy、评分或证据核验逻辑。
- 邮件、原件、解析中间文件放受控服务器磁盘，MySQL 存相对引用。预留对象存储接口。首期不做自动删除，也不接钉钉多维表中转。

## 2. P0 执行指令

审计基准为 [feat/resume-intake 快照 3432f92](https://github.com/leonleiwang/recruiter-na-codexharness/tree/3432f92a827557d51e41ea251cce31bb1bd23abc)，参考 v0.3 提交 e9da4b792686befc66c7857da84f862c5f906f3b。以下线索来自该快照静态检查，均需在本地复核。以本地实际行为判断现状，以本文已确认决策判断目标。历史 P1、P1.5 文档只用于追溯。

1. 读取适用的 AGENTS.md、项目说明、部署入口、测试约定。记录分支、HEAD、工作区改动、与基准的差异。禁止切分支、重置、清理、覆盖已有修改、自动提交或推送。缺参考提交就注明，继续检查本地。
2. 从命令入口追到数据库写入，再从筛选任务反查数据来源、索引及文件交付。查找全部读写方，包括脚本、缓存、回退、重试、历史任务、测试和配置。区分主链已调用、独立脚本、仅测试、仅文档。
3. 检查仓库可用的旧 DDL、脱敏样例或授权的离线副本。不要输出真实数据、连接串、邮件地址、文件名或密码。缺资料时列出缺少的证据及最小补充项。禁止根据表名猜测实际依赖。
4. 根据仓库说明执行安全的离线基线测试，先确认无联网、真实凭据或真实写入副作用。用临时目录、假邮箱、模拟解析器。记录命令、通过数、跳过及失败原因。依赖不足时继续静态审计，不虚报通过。

### 必查清单

下表路径以 runtime/rn/ 为根。每项都要给出实际调用者、被调用者、输入输出和受影响测试。不要只查新增模块。

| 入口或文件 | 快照中的线索 | P0 应回答的问题 |
| --- | --- | --- |
| resume_intake/__main__.py、config.py、pipeline.py、collector.py、scheduler.py | check、once、watch 及抽样入口，采集 SQLite 和本地调度锁 | 哪些连接和锁要替换？服务多实例怎样避免重复轮询？哪些配置仍适用？ |
| resume_intake/state.py、协议实现 | 账户指纹、冻结历史上界、分窗游标、UID 异常恢复和旧记录归档 | 新表能否保留每一项恢复能力？逐个映射旧表和状态，包含跳过、源邮件消失、UIDNEXT 缺失 |
| resume_intake/screened_fetch.py、storage.py | 先看邮件头，渠道不符可能提前返回，按 MIME 部分下载 | 如何做到先确认有附件再按渠道分流？完整 EML、正文、嵌套附件和大小上限怎么处理？ |
| resume_intake/recognition/features.py、screening.py | 正文标为缺失，历史默认规则还含 campus_jysd | 找全默认值和覆盖处，确保仅 BOSS 可自动解析。From 声称的域名不能单独证明来源 |
| recognition 下的 local_parse.py、parse_batch.py、extract.py | 离线批次绑定清单和 26 条，云端批次另有 SQLite 台账，模拟抽取不联网 | 哪些是实验入口？如何保留授权保护并解除生产批量限制？现有字段哪些缺失？ |
| resume_screening/ingest、parsing/resume_mysql.py、parsing/resume_repository.py | 旧读写依赖 candidate_info、raw_json、旧经历键名，可能截断文本、填默认值、先 LIMIT 后过滤 | 列全旧 SQL、缓存、单条及批量读取、导入入口和对象映射。谁会绕过岗位过滤或写旧结构？ |
| resume_screening/decision/screening_v5.py、vector_recall.py | 关键词、混合召回、空词兜底、离线向量排名和指纹检查 | 哪一层先截断？怎样让岗位限制在截断前生效？新简历未建索引时如何保证可见？ |
| resume_delivery.py、钉钉任务读写方 | source_resume_ref、数字 ID、姓名回查和原文件路径 | 旧任务怎样区分新旧库？同版不同文件如何交付本次投递的正确原件？ |

### P0 最容易遗漏的设计冲突

下面是**建议修订，尚未批准**。优先找已有实现或测试证据，无法确定的业务取舍集中提问。每个问题先解释具体失败案例，再给选项、建议、代价和受影响阶段。

1. **同一 UIDVALIDITY 下 UID 被复用。** 旧恢复逻辑可能归档后删除重建。新表四列唯一键和 RESTRICT 外键会阻止重建，也不能让旧投递改指新邮件。建议首期隔离异常邮箱目录并报警，保留旧记录，受控核对后恢复。若要求完全自动恢复，评估增加映射代次并修订唯一键。普通 UIDVALIDITY 变化仍应自动恢复。
2. **同步信息不足。** 核对账户指纹、冻结历史 UID 上界、跳过无附件 UID、邮件消失和失败恢复。建议补齐缺失的持久化信息，区分扫描进度与业务邮件。无附件 UID 不得因缺少业务行被反复判作异常。明确失败任务由哪个表接管，不能让游标跨过无记录的失败。
3. **MIME 标识。** 旧 part_number 可能为 2.1 等嵌套路径。建议将 attachment_index 改成稳定字符串 mime_part_number 并沿用邮件内唯一约束。若保留整数，要说明如何稳定重放和定位原件。
4. **采集与解析的界限。** 按最终决策保存带附件邮件，非 BOSS 不自动送模。核对能否可靠识别发件来源、内嵌图片及多附件，说明超限邮件和未知类型如何留痕。无法确定安全边界时默认不外发。
5. **解析字段与授权。** 检查本地 OCR、仓库已有解析器、公司云端简历服务和通用 LLM 的独立能力与配置。现有脱敏抽取可能没有姓名、联系方式、地址等身份字段。建议在受控环境单独提取身份事实，明确谁会收到原件。合成文件名和 Base64 都不等于脱敏。
6. **旧任务可能取错人。** 旧库 ID 42 和新库 ID 42 可能指向不同简历。建议引用携带来源版本及投递、简历、附件 ID。历史裸 ID 仅走受控旧库读取，无法确认时拒绝交付。检查旧姓名哈希、数字 ID、_mysql_uid、candidate_id、resume_id 的全部用途。
7. **字段与参数缺口。** 列出无法从下文和现有测试唯一确定的规则，尤其是核心质量门槛、工作年限边界、JSON 子键、事件去重证据、停用岗位历史查询和解析失败后的重试。禁止把推测写成已批准规格。

**唯一必交文件**建议放在 docs/superpowers/plans/resume-intake-p0-audit.md，遵循仓库实际目录约定。报告包括基线、实际调用链、逐项差异表、七表字段及索引修订建议、阻塞问题、回归基线、P1 至 P4 修改范围和验收映射。差异表每行包含“现状证据（文件、符号、行号）｜目标｜影响｜复用或修改｜阶段｜验证用例”。结尾列出已验证、未验证、需用户决定三类事项。完成后汇报文档路径和优先问题，等待用户确认。

## 3. P1 数据模型与查询契约

下列是前六轮评审形成的逻辑基线，共 7 表、161 个字段。表名及字段用于对齐含义，类型长度、JSON 子结构、精确 CHECK 和缺口以 P0 评审后的数据字典为准。不得为了凑数量丢失功能。P1 先落数据字典、关系图、状态转换表、版本化迁移及回退脚本，再写数据访问和业务测试。

### 七表字段清单

```text
positions (7)
  id, position_name, normalized_name, aliases, status, created_at, updated_at

candidates (12)
  id, name, phone, email, phone_observed_at, email_observed_at,
  identity_status, identity_conflict_detail, first_seen_at, last_seen_at, created_at, updated_at

candidate_resume (45)
  id, candidate_id, content_sha256, current_text_sha256, hash_version, current_hash_version,
  name, gender, phone, email, address_raw, address_norm, current_city, degree, college,
  major, grad_time, work_year, work_company, work_position, work_start_time, expected_salary,
  expected_city, work_year_reported, work_year_basis, work_year_as_of,
  education_objs, job_exp_objs, proj_exp_objs, skills_objs, cert_objs, lang_objs,
  training_objs, social_exp_objs, expect_job_objs, raw_text, raw_json, quality_status,
  parser_engine, parser_model, parser_version, schema_version, resume_parse_time, created_at, updated_at

applications (16)
  id, resume_id, position_id, source_mail_id, source_channel, source_account_id,
  external_application_id, event_key, applied_position_raw, position_evidence,
  status, status_reason, submitted_at, submitted_at_source, created_at, updated_at

mail_receive_log (28)
  id, mailbox_id, folder, uid_validity, mail_uid, message_id, subject, sender, sender_name,
  mail_date, server_received_at, receive_time, source_channel, body_text, eml_storage_key,
  eml_sha256, attachment_count, fetch_status, retry_count, next_retry_at, last_error_code,
  last_error, fetched_at, created_at, updated_at, eml_storage_status, eml_retention_until, eml_deleted_at

mail_attachments (35)
  id, mail_id, attachment_index, application_id, resume_id, original_filename, storage_key,
  file_sha256, file_size, mime_type, attachment_type, classification_reason, classification_version,
  process_status, process_stage, completed_at, extracted_text_key, structured_result_key,
  checkpoint_meta, retry_count, stage_retry_count, next_retry_at, last_error_code, last_error,
  worker_id, lease_token, lease_expires_at, processing_started_at, storage_status,
  retention_until, file_deleted_at, detected_file_type, validation_summary, created_at, updated_at

mailbox_sync_state (18)
  id, mailbox_id, folder, uid_validity, last_discovered_uid, initial_sync_completed,
  initial_sync_since, sync_status, last_sync_started_at, last_sync_finished_at,
  last_success_at, last_error_code, last_error, worker_id, lease_token, lease_expires_at,
  created_at, updated_at
```

### 关系、约束与索引

- 主键统一 BIGINT UNSIGNED AUTO_INCREMENT。7 条物理外键均 ON DELETE RESTRICT、ON UPDATE RESTRICT。简历指候选人，投递指岗位、简历和来源邮件，附件指邮件、投递和简历。投递可先缺岗位或简历，附件可暂缺投递或简历。投递不冗余 candidate_id。
- 状态用 VARCHAR、数据库 CHECK、Python Enum 同步定义。缺失标量用 NULL，已确认没有条目的集合用 []，未知与空集合分开。基础一致性由 CHECK 限制，跨表一致性在事务中验证。时间用 UTC DATETIME(6)，展示与月界按 Asia/Shanghai。
- 先核验目标 MySQL 版本、存储引擎、字符集、排序规则、CHECK 实际生效、窗口函数和 SKIP LOCKED 支持情况。枚举和哈希比较避免非预期的大小写或字符折叠。
- 初始预算 7 个主键、6 个唯一索引、14 个普通索引。检查外键隐式索引和联合索引左前缀，按实际 SQL 与 EXPLAIN 调整，记录差异。首期不建 JSON 专用、MySQL 全文或向量索引。

| 表 | 唯一键（除主键） | 普通索引候选，每组括号为一个索引 |
| --- | --- | --- |
| positions | (normalized_name) | 无 |
| candidates | 无 | (phone)、(email) |
| candidate_resume | (candidate_id, hash_version, content_sha256) | (phone)、(email)、(candidate_id, current_hash_version, current_text_sha256) |
| applications | (event_key) | (position_id, status, submitted_at DESC, id DESC)、(resume_id)、(source_mail_id) |
| mail_receive_log | (mailbox_id, folder, uid_validity, mail_uid) | (fetch_status, next_retry_at, id) |
| mail_attachments | (mail_id, attachment_index) | (file_sha256)、(application_id)、(resume_id)、(process_status, next_retry_at, id)、(process_status, lease_expires_at, id) |
| mailbox_sync_state | (mailbox_id, folder) | 无 |

### 岗位、身份与简历

- 自行维护岗位 ID。按明确的实际投递名称建岗，去除确定的非职责修饰，保留职级。同名统一分池，别名用 JSON。新增、改名和别名检查在同一命名锁保护下完成，改名保留 ID 并收录旧名。ACTIVE / INACTIVE 可切换，停用仍收投递，不自动启用。识别不清保留证据和空岗位，不用期望岗位、最近工作或 LLM 猜测归属。
- 候选人全局统一。归一化后姓名一致且手机或邮箱一致，查询当前与历史简历联系方式。只有指向唯一且无矛盾身份才合并。证据不足为 UNVERIFIED，相互冲突建临时 CONFLICT 并记录原因，证据明确为 NORMAL。三态都可参与筛选。冲突身份仅在同一冲突证据可唯一复现时复用。禁止只凭姓名、文件哈希或共享号码合并。手机号和邮箱各按有效来源时间更新，空值不覆盖，乱序补采不回退，历史简历保留原值。HR 无编辑入口，预留管理员受控纠正。
- 附件字节 SHA-256 只负责文件复用。简历按同一候选人、标准化文本及算法版本去重。保留原文和标准化规则测试，避免删掉日期、数字等有效差异。空文本不能作为去重依据。相同内容跨 PDF、DOC 复用版本，各次真实投递和文件关联保留。内容变化新增版本。
- 同一版本重新解析，校验成功才覆盖解析结果。初始内容哈希和算法版本不变，更新当前文本哈希与版本。重解析若出现身份变化、哈希冲突或质量下降，保留原有效结果并待检查，不自动换人。
- 简历只保存事实、归一化和确定性计算。保留 gender，移除 race、surname、age_inf。两份地址 JSON 区分居住地、户籍等语义，current_city 为摘要。经历、教育、项目等使用版本化 JSON 数组，摘要可由规则重建。保留日期原始精度，不能默认缺失结束日期为至今，不能硬填行业或性别。工作年限用 DECIMAL(5,2)，全职区间合并去重，排除实习兼职，另存自报值、依据和截至时间。缺失不等于 0。
- 质量状态 VALID / TEXT_ONLY / INVALID。核心门槛经 P0 确认，非关键缺失允许通过。仅有全文默认等待完整解析，预留降级但不开启。无主观评分、推断标签或匹配结论写入事实表。

### 投递和岗位池

识别到真实投递后先创建 PENDING，再关联简历。事件键优先用带渠道与账号作用域的可靠平台投递 ID，缺失时只对可证明重复的事件去重。Message-ID 辅助判断，不能按同人同岗、同文件或相近时间直接去重。保留原岗位、识别证据和时间来源。时间优先级为 PLATFORM > MAIL_DATE > MAIL_RECEIVED > COLLECTED。业务状态为 PENDING / RECORDED / REVIEW_REQUIRED / VOID。多附件仅在依据明确时选定主简历，歧义待检查。附件和投递必须属于同一来源邮件，主附件简历与投递简历一致。

每次任务冻结查询时刻和时间窗。默认向前 6 个日历月，可调整或查全部。先按岗位、状态、时间、质量过滤，再取每位候选人最近一次有效投递。以下 SQL 为语义示例，时间边界先在应用层按业务时区计算再转 UTC。全量模式去掉下界。

```sql
WITH eligible AS (
  SELECT a.id AS application_id, a.position_id, a.resume_id, r.candidate_id,
         ROW_NUMBER() OVER (
           PARTITION BY a.position_id, r.candidate_id
           ORDER BY a.submitted_at DESC, a.id DESC
         ) AS rn
  FROM applications a
  JOIN candidate_resume r ON r.id = a.resume_id
  JOIN positions p ON p.id = a.position_id
  WHERE a.position_id = :position_id AND p.status = 'ACTIVE'
    AND a.status = 'RECORDED' AND r.quality_status = 'VALID'
    AND a.submitted_at >= :start_utc AND a.submitted_at <= :as_of_utc
)
SELECT position_id, candidate_id, application_id, resume_id
FROM eligible WHERE rn = 1
```

不设全局 is_current。任务快照保存本次有效集合及可验证的版本引用，任务内重试不重新选人。最新解析失败时保留窗口内上一份有效投递，后台重试。旧版重新投递成功就选旧版。其他岗位互不影响。

## 4. P2 采集、调度和文件恢复

### 邮箱与进度

- 263 IMAP 只读访问，首轮回溯 1 个日历月，之后每 3600 秒增量采集。按邮箱与目录隔离，凭据通过受控配置注入。保留检查、单次、历史初始化、持续运行和受控抽样能力。默认关闭生产轮询。不能靠多次初始化实现重试。
- 首次扫描冻结时间和上界。保留无 UIDNEXT 时获取可见最高 UID 的兼容路径，按窗口扫描并考虑空洞、新邮件和服务中断。仅带附件邮件正式采集，保存元数据、纯文本正文、独立原始 EML 及附件。按 P0 结论区分无附件、超限、源邮件消失和待重试。
- **事务 T1** 将已发现任务或可恢复失败记录与本窗口扫描进度一起提交。扫描进度表示已完成发现和持久化交接，不能代表全部解析成功。进度前移后仍能按任务独立恢复。邮件状态 PENDING / FETCHING / FETCHED / FAILED。明确 FETCHING 异常退出后由谁接管。
- UIDVALIDITY 变化时保留旧来源，建立新扫描范围并重核重复事件。相同 UIDVALIDITY 下的异常按 P0 决议处理。MySQL 不可用立即暂停领取，停止推进游标，恢复后从已提交进度重连补采，过期任务重新领取。旧采集器切换时单写，核对账号、目录和进度，选择受控导入或重扫，不直接沿用未验证游标。

### 调度与容错

- 采集与解析独立调度，MySQL 共享状态。邮箱目录互斥，附件用短事务 SELECT ... FOR UPDATE SKIP LOCKED 领取。建议初始 2 个 Worker、空闲间隔 5 秒、OCR 并发 1、模型并发 2。领取时写 worker_id、lease_token、lease_expires_at、processing_started_at。
- 初始租约 300 秒，心跳与过期检查每 30 秒，单任务上限 30 分钟。用数据库时间，续租、检查点、成功、失败和最终业务写入都校验当前 Token 和有效期，失去租约即停止写入。不同尝试用独立临时路径。网络和 OCR 调用放事务外。
- 区分瞬时故障、永久输入错误、业务歧义和系统依赖故障。瞬时有限退避，永久错误停止自动重试，歧义待检查，依赖故障暂停相应链路并探测恢复。阶段重试初值为下载 5、分类 2、文字提取 2、模型 3、校验 2、持久化 5，附件累计重试上限 10。下载按邮件任务单独计数。退避 1、2、4、8、16 分钟封顶并加入抖动。区分首次尝试、任务重试和事务内部重试，避免层层放大外部请求。
- 按源文件哈希、阶段、解析配置与 Schema 版本、产物校验值验证检查点。失败从最早失效阶段恢复。提供受控 CLI 查询进度、失败原因、重试、重新解析、补采及一致性检查。记录操作者、范围和结果，批量操作支持预览。

### 文件与安全

文件按内容哈希寻址，任务中间结果独立存储。统一接口只接受受控相对 key，禁止用邮件文件名拼接路径。检查真实类型、大小、路径越界和链接跳转。沿用项目已验证的限制并记录配置。临时文件与目标同盘，校验、刷盘、原子落位，再提交数据库引用。处理文件已落盘而数据库回滚的孤立文件，以及引用丢失、损坏、共享文件和并发写入。

EML 与附件分别记录存储状态、保留截止、删除时间。状态基线 AVAILABLE / DELETED / MISSING / DELETE_PENDING。首期只报告和受控恢复，禁止自动清理。后续清理必须检查所有共享引用和 EML 内仍含附件的情况。备份和恢复需同时验证数据库及文件。

## 5. P3 规则、解析与正式写入

1. **规则分流。** 仅可靠识别为 BOSS 直聘投递且附件符合简历条件时进入自动解析。Moka、campus_jysd 和未知来源均不自动送模。明确非简历排除，未知待检查。同封证书、图片等不能因邮件命中而全部送模。保存规则版本、渠道证据和原因。禁止用附件初筛 LLM 替代规则。
2. **事务 T2。** 确认真正投递事件后幂等写入投递，解析岗位并关联附件。岗位不明可继续解析，投递保留空岗位。若无法确定哪份是主简历，保留异常和证据，不任意选择。
3. **解析适配。** 优先复用仓库可用的文本提取、OCR、脱敏和校验模块。定义统一输入、输出、错误和版本契约。生产流程必须支持任意批量及持续任务，不能依赖手工 Excel 清单或固定 26 条。实验脚本保留原有授权和样本限制。云端专用简历解析服务与通用 LLM 分开核验配置、数据边界和调用权限。未经明确授权不把真实邮件或原件发送到外部。仅在已获准处理原件的解析服务上允许原件解析，后续通用模型使用脱敏内容。缺配置时用模拟服务完成离线闭环，明确记录真实联调缺口，禁止静默更换供应商。
4. **校验。** 记录原文、结构化事实、引用依据、解析器及 Schema 版本，检查类型、原文一致性、核心门槛及摘要。识别冲突或质量不合格时给出原因。保护原始身份数据，不能让脱敏占位符参与身份匹配或内容哈希碰撞合并。
5. **事务 T3。** 有效租约下锁定任务并复核状态，在同一事务中完成身份识别或创建、联系方式更新、简历版本复用或新增、投递关联、附件关联和完成状态。失败整体回滚。新模块使用 READ COMMITTED。联系方式归一化后取摘要，按固定顺序取得命名锁，并在同一连接上复查和加候选人行锁。岗位锁同样需显式释放，连接回池前清理。短事务遇死锁等最多尝试 3 次，提交结果未知先查事件键和已落状态，禁止盲目重写。
6. **结果核对。** 导出受控本地清单，按邮件、附件和投递分别统计。每条可查渠道、规则原因、处理阶段、异常、岗位、脱敏身份 ID、简历版本、投递 ID、是否进入岗位池及原因。原件链接仅在本地授权范围内提供。真实样本和清单不提交 Git。

| 维度 | 枚举基线 |
| --- | --- |
| 附件类型 | UNCLASSIFIED / RESUME / SUPPORTING / NON_RESUME / UNKNOWN |
| 总体状态 | COLLECTED / PENDING / PROCESSING / COMPLETED / FAILED / EXCLUDED / REVIEW_REQUIRED |
| 当前阶段 | CLASSIFICATION / TEXT_EXTRACTION / STRUCTURED_EXTRACTION / VALIDATION / PERSISTENCE / DONE |

阶段与状态独立。失败保留失败阶段，重试从有效检查点继续。不可领取已完成、排除、待检查或耗尽重试的任务。为可领取任务定义明确的 next_retry_at 初始值，避免 NULL 比较造成永久遗漏。

## 6. P4 接入招聘娜与上线验收

### 主链适配

- 将实际岗位 ID 和时间范围从请求传到候选集合查询。岗位缺失或不明确时给出可操作提示，禁止自动退回全库。所有关键词、混合、向量、补量、详情和重试分支共享同一任务快照。先限制可选简历再排名和截断。空池返回空结果。
- 明确区分候选人、投递、简历版本和文件。替换旧姓名派生 ID，审计旧数据转换逻辑。新旧 JSON 做显式映射，保留小数年限、日期精度、未知值和全文。禁止按姓名猜人、用当前岗位代替投递岗位、把旧 candidate_info 直接覆盖新版本事实。
- 若启用已有离线向量召回，验证新增、修改、过期、索引缺失和指纹不一致时的行为。索引按版本识别，限制在有效集合内再取 Top K。降级也只能使用当前岗位集合，记录降级原因。禁止无提示漏掉未索引的新简历。
- 交付时验证任务资格、岗位、投递、简历版本、主附件归属、授权根目录和文件 SHA-256。同版多文件返回该次投递原件。来源不明、旧引用冲突、文件缺失或校验失败时停止交付并报告。重解析覆盖后若任务文本指纹变化，禁止静默替换本次匹配依据。

### 最少验收用例

| 输入或故障 | 必须观察到的结果 |
| --- | --- |
| 同人同岗先投 PDF 再投文本相同的 DOC | 1 人、1 简历版本、2 次投递、2 份原件。池内 1 条，交付第二份 DOC |
| 依次投 A、B、A，随后 C 解析失败 | 两个有效内容版本，选择最后一次成功的 A。C 重试成功后新任务选 C，旧任务快照不变 |
| 窗口内仅失败记录，窗口外有有效记录 | 默认池为空。扩大范围后才可选旧记录。测试月末、闰年、同时间投递 |
| 同人跨岗位、岗位改名、停用和未知岗位 | 全局同一身份，岗位独立选版。改名不换 ID，停用收件不启用，未知不混池 |
| 同名不同人、手机邮箱指向不同人、旧邮件晚到 | 不错误合并，冲突可筛选，旧联系方式不覆盖新值 |
| 相同邮件重放、真实重复投递、嵌套 MIME、多主附件 | 重放幂等，真实投递保留，附件定位稳定，歧义待检查 |
| 无附件、未知来源、BOSS 同封附证书、伪造来源 | 无附件不入业务库，未通过规则的附件外发调用数为零 |
| UIDNEXT 缺失、UIDVALIDITY 变化、同代 UID 异常、数据库中断 | 续采可解释，无静默漏采、错绑或无限重扫，已关联历史不变 |
| 双 Worker、心跳丢失、过期重领、提交回包丢失 | 旧 Token 无权写，正式结果唯一，失败恢复不会重复创建身份和投递 |
| 文件落盘后宕机、共享文件、文件损坏 | 无未落盘的有效引用，孤立文件可核查，共享文件不误删，损坏原件不交付 |
| 其他岗位占满全局 Top K、无索引新简历、岗位零命中 | 目标岗位仍可召回，空池不串岗，新简历可查 |
| 新旧库数字 ID 相同、旧钉钉请求回放 | 不会取到新库同号简历。钉钉 SQLite 既有功能回归通过 |

如本地仍有既有 69 个附件及 26 条 BOSS 模板命中记录，可在授权范围离线回放并解释差异。26 是历史观察值，不能硬编码，也不能视为解析成功数。无真实样本时用合成样本，报告证据范围。严禁把模拟测试描述为真实云端、263 或生产验证。

### 性能、发布和回滚

- 使用合成数据按 1 万、10 万、100 万规模和 1、5、10 并发测量，记录环境、岗位倾斜、热冷缓存、P50/P95、扫描行数及执行计划。参考目标为单键 P95 20 ms、身份查询或任务领取 50 ms、岗位池 500 ms。说明是否包含结果传输。先优化 SQL 和索引，有数据证明不足再提出物化方案，不直接分库。
- 配置按模块最小权限，迁移和运行账号分离，凭据不进仓库、日志或报告。限制原件、正文、联系方式及模型产物访问，使用基础设施加密。监控最近成功采集、同步滞后、队列积压、解析失败、待检查、过期租约、文件异常及模型调用量。日志只含必要 ID 和脱敏错误。
- 提供实际安装、启动、单次运行、暂停、恢复、检查和回退命令，注明 Windows 开发与服务器部署差异。验证进程重启、配置缺失及钉钉回归。发布前演练只读归档、备份恢复、旧采集器停写、新库初始化、增量补采、核对和分阶段开启。发生异常先停新写入，保全新数据、游标和文件，再按来源版本回退读取。禁止直接清空新表或让两套采集器同时写入。
- 生产切换、真实外发、历史清理和远端提交均不在本任务书的默认授权内。每阶段汇报改动范围、实际测试命令与结果、未验证事项、剩余风险、下一阶段入口。遇到影响业务含义、数据安全或不可逆迁移的歧义，解释后集中询问，继续完成不依赖该决定的工作。

## 7. 可直接复制给 Codex 的首条指令

> 请完整阅读本文件，将它作为招聘娜简历采集与多岗位简历库改造的项目交接方案。当前只执行 P0 现有适配审计。先读本地仓库和未提交改动，独立复核文档中的静态线索，从采集入口追到筛选及原件交付，按第 2 节交付审计报告和可安全运行的离线基线测试结果。每项结论给文件、函数和行号。已确定的业务规则不要重复提问，缺证据或有冲突时用业务例子、选项、推荐和影响说明。只新增审计报告，不修改业务代码、数据库或真实运行配置，不连接真实邮箱、不送模、不提交推送。完成后停在 P0，等我确认。
