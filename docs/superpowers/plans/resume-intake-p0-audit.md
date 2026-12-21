# 招聘娜邮件简历接入 · P0 现有适配审计

2026-12-18 · 供评审 · 仅静态审计与隔离离线测试

**结论：保留七张业务表的主体设计，暂缓冻结 DDL。** 现有采集器能发现并恢复 UID、保存部分附件，现有招聘娜能从旧库筛选并交付原件。两者之间没有可直接接通的投递写入链。最先要解决的是无附件 UID 留痕、同代 UID 复用、事件和主附件的唯一归属，以及任务重试读哪一版。若先切同名表，旧导入、非数字回查和旧工单都可能读写错误的数据源。详见 A3–A9、B3–B6、C3–C9。

## 1. 范围及证据边界

- 已逐行阅读 [基线 v1.0](../../Recruiter-Na-Resume-Intake-Plan.md) 第 1–241 行。第 2 节的七项建议按待评处理。第 3–6 节为后续目标。本报告中的新增字段、阈值与选择均为建议，未生效。历史 P1、P1.5 不作为验收依据。
- 本地 `feat/resume-intake`，HEAD `3432f92a827557d51e41ea251cce31bb1bd23abc` 与指定快照完全一致，直接父提交 `e9da4b792686befc66c7857da84f862c5f906f3b` 可用。初始 `git status -sb` 仅方案未跟踪，跟踪文件无差异。相对父提交 36 个文件、6206 行新增，集中在采集包、11 个测试文件、两份历史计划、两套示例配置和依赖，旧筛选与交付未随该提交改造。未刷新远端。
- 核对根 AGENTS.md（用人部门能力、owner、数据合规）、README.md:81–100,114–127、scripts/verify.sh:11–30。仓库约定仅开放本人招聘需求和进度。AGENTS.md 的 v5.0.2 检验技术员限制与当前源码的可配置 Policy 路由并存（C1）。技术上可配置不代表扩大授权，本期保持既有授权和冻结 Policy 边界，缺路由拒筛。
- 方法为跟踪文件搜索表名、SQL、仓库对象、ID、状态、回查与文件路径，沿调用点反查入口和测试，再对照基线。路径以仓库为根，下表用 **I** = `runtime/rn/resume_intake`，**R** = `runtime/rn/resume_intake/recognition`，**N** = `runtime/rn`，**P** = `runtime/rn/resume_screening/parsing`，**D** = `runtime/rn/resume_screening/decision`，**G** = `runtime/rn/resume_screening/ingest`。行号含首尾。测试简称 **i/xxx** 指 `tests/test_resume_intake_xxx.py`，其他简称指 `tests/test_<简称>.py`。末列为受影响套件和建议增补的断言，并不表示现有测试已经覆盖。
- 旧库证据只有 data/schema/README.md:1–12、data/schema/resume_repository_contract.md:3–18、scripts/export-resume-schema.sh:14 和 backup-resume-db.sh:16（均在 scripts 下，脚本主体列出三表）及 B 组 SQL。data/schema 仅两份说明，未找到跟踪的生产 SQL，约定的开发 fixture 不在该路径。未获指定的授权脱敏副本。不能推断生产列宽、索引、触发器、真实缺值比例、跨库消费者或线上服务配置。未打开真实数据库、邮件、原件或私有配置，未回放 69/26。最小补证为只含结构的三表 DDL、视图/触发器及外部读写方清单、版本/引擎/排序/权限能力摘要、每类 JSON 的脱敏形状与可信来源头的脱敏示例。无需密码或全库数据。

## 2. 现有链路与差异

### A. 独立采集与实验

|现状证据（调用、输入和输出）|目标|影响|复用或修改|阶段|验证用例|
|---|---|---|---|---|---|
|A1 I/__main__.py main:19–51 分发 check、once、watch、初始化、单 UID。I/config.py load_config:75–123、常量:14–15，.env.example:64–78、deploy/recruiter-na.env.example:74–88 提供账号目录、默认关闭、1 月、3600 秒及本地路径|保留只读入口和默认值|仅换环境变量仍依赖本地库|保留时区、容量、存储根和 IMAP 参数，正式入口移除 STATE_DB、LOCK_DIR 依赖，另配 MySQL 和角色开关|P2|i/config、i/check，缺凭据不泄密，关闭不轮询|
|A2 I/scheduler.py run_worker:103–137 → mailbox_lock:25–42 以 I/config.py mailbox_identity:46–48 的 host、端口、用户名摘要开本地 SQLite 写锁，跨目录共锁。_run_round:61–87 重连后调 scan_once；I/pipeline.py scan_once:80–96 与 I/collector.py collect_pending:71–89 各开状态连接|多机按真实邮箱和目录互斥|不同锁目录可重复扫描，别名可绕过仅用 mailbox_id 的锁|两处连接改共享事务接口，目录租约覆盖整轮与重连，保留信号退出、间隔和传输错误分类|P1–2|i/worker:306–338，跨进程、跨主机同账号别名互斥，不同目录独立|
|A3 I/mail_client.py select_folder:111–139 只读选目录，search_uids/highest_visible_uid:146–197 支持无 UIDNEXT。I/pipeline.py history_cutoff:32–44、scan_once:98–160 冻结上界，按窗口搜索再核 INTERNALDATE；I/state.py record_window:245–267 同事务推进并建 pending|T1 原子交接|只存最后 UID 会丢冻结上界和未下载邮件|复用月份、宽一天粗筛、精确边界及窗口比较更新；消失与元数据暂缺分开记录|P1–2|i/scan:138–305,355–403，空箱、最高 UID 删除、窗口失败、新到邮件|
|A4 I/pipeline.py uid_anomaly:48–68、scan_once:106–134 用已知 UIDNEXT 回退、同号日期变化、游标下新增触发恢复。I/state.py scanned_dates/recovery_cutoff:148–167、start_recovery:179–213 归档后删旧附件和消息并清零；rotate_epoch:268–291 切代仅失效旧 pending/retry|跨代自动，同代不破坏历史|四列唯一和 RESTRICT 不容原地重建；同号同时间但内容换掉也无法靠日期发现|见 Q1–Q2，保留日期比较和恢复下界，禁止照搬删除|P1–2|i/scan:307–354,404 起，i/acceptance:349–377 改验隔离、旧投递不变|
|A5 I/pipeline.py scan_once:161–181 同传 raw 和 parsed。I/collector.py _collect_message:106–157 优先 parsed。I/screened_fetch.py fetch_screened_message:77–104 在 SIZE 和 BODYSTRUCTURE 前按头排除或复用；I/state.py reusable_message_attachments:309–355 以时间、Message-ID、主题和发件人找历史|先辨附件，再分流，保留 EML|非白名单漏存，复用旧件不能证明新字节相同|头仅作提示，先结构探测，疑似带件取全信校验，再按字节复用。历史元数据不能代替原件或事件键|P2|i/acceptance:311–348 改验非 BOSS 留存、同头不同件|
|A6 I/mail_client.py fetch_section/fetch_bodystructure/fetch_size:293–353、fetch_raw:354–383 有 PEEK、长度、UID 和代次校验。I/screened_fetch.py parts:110–145 递归编号，按后缀过滤；I/mail_parser.py _attachment_parts/_is_supported_structure/_parse_part:52–114 对嵌入信、无名、非法、超限件不给有效载荷|全信、正文、原件分存|嵌套编号非整数，带名内联图可能误收，DOC 结构有效不保证能抽文|复用协议限额、PDF 头/OLE/ZIP 检查和 MIME 路径，分离存储与解析资格，见 Q3|P2–3|i/attachments、i/worker，2.1、无名、伪扩展、坏编码、HTML、内联图|
|A7 I/collector.py collect_pending/_collect_message:90–157 → I/state.py pending_uids:292–301、_record_attempt/record_result:357–401，按 UID 翻页，有任意 blob 即 complete，存储失败 retry，超限 skipped，源消失 source_missing|按邮件下载与附件解析独立恢复|complete 不代表可筛选，现有 retry 未按阶段计时|拆下载、分类、解析终态，明确领取和错误类别，见 §4|P2–3|i/persistence、i/worker，故障后仅重领到期项|
|A8 I/storage.py _verify_blob/store_attachment:23–56 由载荷生成相对 key，校验已存文件，临时文件 fsync 后 replace。I/collector.py reuse_local_attachments:34–59、_collect_message:138–157 先文件后写状态|统一受控存储|回滚可能留孤件，检查路径后仍有并发替换窗口|复用哈希、同盘落位，增加无链接打开、落位后校验、按尝试隔离及对账|P2|i/attachments:242–279，共享、损坏、崩溃、目录重定向|
|A9 I/sample.py collect_sample:18–70 新目录、共用锁、独立 SQLite、强制启用隔离配置、取 raw 并比 Seen；I/__main__.py main:39–51 独立分发|保留抽样但不改进度|样本与正式路径行为不同，关闭轮询仍可主动抽样|改显式受控抽样，复用相同 MIME 解析，仅出临时结果，不入生产队列，保留目录隔离|P2|i/acceptance:243–310，拒重叠、Seen 不变|
|A10 R/features.py _mail_features:82–122 按发件域和主题特征输出，正文固定 missing；_source_rows/build_features:145–215 只读 SQLite 并关联核对文件，仅选同信有 stored 的组|来源可信且正文可核对|旧清单无法衡量被提前跳过的邮件|复用规范化和特征，生产输入改邮件及附件事实，记录认证证据、分类版本与原因|P2–3|i/recognition_features:55–110，伪造 From、正文缺失|
|A11 R/screening.py DEFAULT_ALLOWED_CHANNELS:13–14、mail_exclusion_reason/attachment_metadata_exclusion_reason/screen_attachments:39–92 默认 boss 和 campus_jysd；I/screened_fetch.py screened_reused_message/fetch_screened_message:57–131 用默认规则；R/__main__.py main:177–197 可重复覆盖渠道，approved_rows（R/screening.py:95–125）旧 v1 仅 boss，v2 回用默认|只允许可信 BOSS 主简历自动解析|仅改 CLI 默认值不能封住其他入口，BOSS 同封 PDF 证书可能通过|生产在任务生成与出站前共用硬门，实验按版本保留，显式覆盖不得扩大正式权限|P3|i/recognition_features:144–216、i/parse_batch:55，校园、Moka、未知、证书外发为零|
|A12 R/local_parse.py main:209–230 → approved_rows(26) → parse_local_batch:177–208 → _extract:33–94，校验摘要并调 G/document.py load_bytes:170–224，输出文本、告警和核对表。G/ocr.py build_default_engines/resolve_engines:430–448 含 Windows、Rapid、Tesseract，实验只取 Windows/Tesseract（local_parse:30,217）|持续解析不限批量|G/document.py _resolve_media_type:256–264 拒 OLE，_load_pdf:518–531 限 50 页，_load_image:810–815 限 20 帧|复用单件提取与不完整标志；单列 DOC 能力验收，截断不可作完整正文|P3|i/local_parse:26,69,90；resume_screening_ingest，跨格式等文|
|A13 R/parse_batch.py main:290–319 要公司确认、独立 ledger 和 26 条，prepare:55–64 校验字节；Ledger.reserve:67–103、run_batch:124–162 先记 started，再调用 R/parser_api.py send:109–137。from_env:32–50 固定端点，cache_key/request_body:65–79 用合成名和原件 Base64|专用服务独立授权|确认参数不证明每件获准；v2 清单可含校招；parser_api 常量:15–18 请求 8,000,000、响应 16,000,000 字节，小于部分合法附件编码后的体积|实验保留保护，正式另建单件接口，序列化后验大小，出站前再核授权，未知回包不盲重发|P3|i/parse_batch:55–177，超请求限、超时、鉴权失败、重启|
|A14 R/extract.py SCALARS/GROUPS/FACT_LISTS:12–25、prepare_text:70–88、validate_extraction/extract_mock:124–151，脱敏后只接 uses_network=False，逐项核引文|有版本的完整事实和授权分隔|缺身份、两类地址、语言培训社会经历、完整意向集合、年限计算和追溯信息，列表未知与空未分|复用脱敏和逐字校验，保留模拟拒联网；本地独立提身份，另建生产契约|P3|i/extract:78–118，伪引文、占位符、空集合|

### B. 旧数据读写及旁路

|现状证据（调用、输入和输出）|目标|影响|复用或修改|阶段|验证用例|
|---|---|---|---|---|---|
|B1 P/resume_repository.py __init__/_get_mysql/health/count:29–82 → P/resume_mysql.py __init__/_connect:37–70 缓存连接并 ping；health 硬编码 COUNT(*) FROM candidate_resume。N/data_doctor.py check_all:22–38、N/host_tool.py main:97–104,122–130 读健康、计数及单人|分开健康和岗位统计|仅切换 table_resume 仍查旧名；旧连接未设置新事务规范|显式绑定来源和库，运行、迁移、历史只读分权，健康不参与业务判断，内部 get 不接公开消息|P1、4|production_resume_guard_v34，切库、缺配置、空池|
|B2 P/resume_repository.py search/search_candidates:83–102,142–158 → P/resume_mysql.py search:463–524，SQL 仅学历 LIKE、年限整数下界，按 id 倒序取 limit 或 max(20×limit,500)，转对象后按地区、标签、证书、全字典文本过滤再切片|先岗位选版再检索|其他岗挤满窗口，旧版本命中会错误替代新版本，字典含私有字段|新入口强制快照，授权字段白名单，分块遍历有效集合，不能先截全库|P1、4|screening_v5，前 500 均外岗、同岗尾部唯一命中|
|B3 P/resume_repository.py get:104–115 在 MySQL 用 search(limit=1)，get_candidate:117–140 数字走主键，其他走搜索首条，get_candidates_by_mysql_ids:160–166 走 get_many。P/resume_mysql.py get/get_many:526–545 直接按 id、姓名或 IN 查|按来源和快照精确读取|非数字新引用若沿旧分支会模糊查人；批量无岗位限制|保留历史只读主键，移除正式流程猜测和裸 IN，按快照核对每个返回值|P1、4|resume_delivery:64 起、policy_evidence_integration:176,394，错人、同号、重排|
|B4 P/resume_mysql.py _resume_row_to_dict:112–193,215–267 读教育、经历、技能、证书、期望、项目，work_year 转整数，缺结束补至今，正文从五段 cont_*、raw_text、名称间择取；:194–212,368 行业有预测和默认值|事实保真|小数丢失，未知被填充，全文及指纹可能变化|旧映射只用于历史，新投影见 §3，不复用默认值|P1、4|resume_db、screening_v5，0、NULL、1.75、缺结束、长文|
|B5 同文件 _resume_row_to_dict:270–354,357–438 姓名+手机+公司+职位派生 resume_id，_mysql_uid 才是表 id。_get_info_by_phone:440–461 按电话 LIMIT 1，缺表 1146 忽略；教育、城市等可被覆盖，raw_json.normalized_resume 再覆盖 ID、事实和正文。table_log 仅构造参数和赋值:37–47，未见邮件表查询|全局候选人、独立版本|共享号码误覆盖，ID 随履历变，逐行补查。旧注释不能证明三表联查|隔离旧 mapper，禁止新库补查 candidate_info；新事实不读取旧导入载荷|P1、4|resume_delivery、screening_v5，冲突号码、旧 ID 覆盖|
|B6 N/cli.py main:155–210 → P/resume_mysql.py stats/all_resumes:632–647 为总数与全量倒序；upsert:546–556 只写 workspace/mysql_cache.json；ingest_original:558–630 经 N/mail_watch.py _extract_docx_or_pdf:126–141 和 P/resume_db.py parse_text_resume:233–351，按 raw_json 内导入 SHA 查重，截正文 16000，再 INSERT 并 commit/rollback|新库只经 T3|同名表误写、按文件吞掉真实投递；通用 upsert 也不能代表已入库|切换前隔离旧 CLI 和账号。旧 INSERT 列为 name、degree、major、work_year、work_company、work_position、resume_name、raw_text、source_file_path、fetched_by、raw_json；不直连新表|P1、3、4|resume_db、production_resume_guard_v34，新库拒旧导入，长文完整|
|B7 N/mail_watch.py watch_local/ingest_file:39–88 走 all_resumes、按文件去重、路由、质量分、upsert。P/resume_db.py JsonResumeStore:58–146、HTTP 方法:165–206 另有实现；scripts/load-resume-jsonl.py main:15–47 写开发 JSON，scripts/import-test-resumes.py main:73–125 管样本清单|区分历史工具与正式入口|没有投递上下文；B6 文件缓存未见正式读取方|开发与历史工具独立，不能作为 MySQL 故障替代|P1、4|resume_db、production_resume_guard_v34，故障不读本地|
|B8 P/resume_repository.py health/search/get_candidate:46–63,83–94,117–132 先分支 JSONL，普通 JSON 才有开发保护。P/resume_jsonl.py _load/_row_to_dict:69–184 实例缓存、缺 ID 用姓名与文件名派生；extract_profile_fallbacks:729–760 按文本摘要缓存补值，B4–5 调用|正式来源唯一|JSONL 分支不能靠普通 JSON 测试证明封闭，旧提取可能限技能、证书、经历（_extract_certs/_extract_skills/_extract_work_experiences:441–486,554–643）|新筛选入口校验后端与版本；显式离线工具保留|P1、4|production_resume_guard_v34:12,20，增加生产 JSONL 和未知后端|
|B9 scripts/screen-local.py main:41–71、scripts/local_v5_workflow.py main:31–65 直调 v5。scripts/trace-first-v4.py 模块:9–23 使用 v4，N/resume_screening/scoring/screening_v4.py _pool/rank_request:231–271 关键词及空词全库，N/hiring_workflow_v4.py _list_progress:244–256 全库计数|封住旁路|只改钉钉仍可绕过岗位|v5 驱动传相同上下文，v4 限旧环境，禁止作为回退|P4|screening_v4、hiring_workflow_v4、screening_v5，缺岗位拒查|

### C. 钉钉请求、筛选、恢复和原件

|现状证据（调用、输入和输出）|目标|影响|复用或修改|阶段|验证用例|
|---|---|---|---|---|---|
|C1 im/recruiter-na.mjs workflowArgs/hostWorkflow:41–94 传 senderId、会话和文本 → N/host_tool.py _workflow_handle:63–85 注入同一 ResumeRepository → N/hiring_workflow_v5.py _start/_complete_intake:383–425、handle:654 起、_screen:594–612。D/screening_v5.py _screening_engine:210–226、screen_request:501–521 默认 policy_evidence，显式或特定注入可 legacy；D/policy_registry.py find_route/resolve:71–97 以画像或标题路由|实际投递岗 ID 和窗口独立传递|Policy、JD、画像均不能证明投递归属|在确认筛选前解析唯一岗位并绑定请求，歧义提示，缺 Policy 仍保留 JD 并拒筛|P1、4|hiring_workflow_v5、screening_v5:182、policy_evidence_integration:97,580|
|C2 D/screening_v5.py __init__:351–366、_pool:379–459,483–499，默认池 12、补位 2，标题/画像/路由词逐词查询、城市扩大探测、轮询去重，纯关键词异常变空再空词兜底。runtime/match/policy_evidence/recall_queries.py recall_cache_path/load_recall_queries:44–82 供词|所有分支限定有效集|异常可能被误作零命中；空词会扩大到全库|保留词源、城市和轮询，异常显式失败，空词仅查快照，空集合立即返回|P4|screening_v5:148–181，空词、断库和同名|
|C3 scripts/build-vector-recall-index.py main:16–32 读授权 JSONL、冻结 Policy；D/vector_recall.py _route_key/_resume_text/_resume_chunks:29–41、build_vector_index:109–149 按 _mysql_uid、去首尾空白正文指纹、整 JD 和分段最大相似度排榜。vector_recall:160–178 先 ranked[:limit] 再查行验指纹|先相交、验版再 Top K|缺索引配置走关键词，配置了坏文件或路由不符会报错；变更行被跳过，新行不在榜|索引带来源、版本、算法及覆盖清单，缺失策略见 Q9，不能用内容去重哈希代替匹配输入指纹|P4|policy_evidence_integration:394–530，旧索引、未索引、跨岗占满|
|C4 D/screening_v5.py _pool:414–481，混合按 _mysql_uid 去重，补位为 0 停词查，再按 ID 批量回查并比 raw_text，直接返回|补量、二次查和重试共享集合|回查失配缩池，混合空结果不进空词分支|集合内补足，校验失败记录原因；不可用当前文本静默顶替|P4|policy_evidence_integration:394，零补位、两次读取间重解析|
|C5 D/job_contract_v3.py normalize_resume_facts:182–214 以 candidate_id 或 resume_id 标识；D/policy_decision_adapter.py build_document_input_from_resume:63–87 优先正文、可合成并脱敏。D/screening_v5.py evaluate_candidate_v5/evaluate_candidate_policy_evidence:101–177,238–310 将 _mysql_uid 优先转 source_resume_ref；screen_request:578–614,641–708 写失败、推荐和快照|四类 ID 独立且依据可验|旧顺序会覆盖结构化来源，失败还回退 resume_id 或 cid|统一生成版本化引用，贯穿两引擎和失败分支，事实只给决策白名单，不改证据或评分|P4|policy_evidence_integration:176,258,333，screening_v5:106–147|
|C6 N/hiring_workflow_v5.py _store_evaluations/_retry_pending:565–592 保存 cid、ref、次数，追加重试；D/screening_v5.py screen_request:509–536,540–568,693–708 重解 Policy、全库 count、数字 get_candidate 否则 get，校验 cid；落请求、策略和已尝试 ID 等|冻结有效全集、输入版本和顺序|现有输出不足以复现截断前集合，结构化 ref 也不支持 isdigit|筛前固化快照，重试按引用精确取，保持失败项与次数，禁重选|P1、4|policy_evidence_integration:176，换策略版本、重解析、重启|
|C7 N/hiring_requests.py _connect/_init_schema:64–127、_is_v5_recommendation_snapshot/_migrate_v5_legacy_recommendation_snapshots:128–176、_row:177–191、set_recommendations_for_owner:328–358、set_ranking_for_owner:360–375、next_batch/select_candidate/delete_for_owner:376–438，SQLite 保存 ranking、游标、已展示、选中和事件。旧快照判别要求 pass 和整数顺序|保留 owner 隔离和三人换批|换 JSON 外形可能被当旧快照重置|保留外层和判别，新增来源字段与受控清单引用，读旧不自动转新，删除只撤入口|P4|hiring_requests_v4、hiring_workflow_v5:265,423，越权与历史重启|
|C8 N/hiring_workflow_v5.py _list_progress:632–651 比全库数量；handle:808–846 普通换批走游标，SCREENING 中断和 WAITING_HR_SOURCING 继续会重新筛后才排已见|区分任务续跑与新轮寻源|其他岗增量误报，同一人新投总量不变也会漏报；已见占满 Top K|比较岗位有效引用差集，续跑固定清单，明确新轮才刷新并在截断前排已见|P4|hiring_workflow_v5:265,510，新岗增量、等量换版、中断|
|C9 N/hiring_workflow_v5.py _redeliver_selected_resume/_correct_selected_candidate/handle:435–450,484–505,775–806 → N/resume_delivery.py __init__/prepare:15–49 查选中、已展示、排名、来源及根目录，默认 20 MiB，现算摘要。im/recruiter-na.mjs channel.start 回调:131–166 传路径和名称给 sendFile|交付本次主件|未与预期哈希比对，路径可能在发送前变化；按冒号拆根目录不适合 Windows 盘符|先核 owner、快照、关联与摘要，使用受控不可变发送副本或同一已校验句柄，根目录用平台分隔符|P4|resume_delivery:26–64、hiring_workflow_v5:319,336,460，错件、调包、重发|

## 3. 数据模型审计和修订草案

基线 §3 各表字段按逗号复数为 7、12、45、16、28、35、18，合计 161。索引按显式定义为 7 主、6 唯一、14 普通。建议保留七条 RESTRICT 外键：简历→候选人，投递→岗位/简历/来源邮件，附件→邮件/投递/简历。基线联合索引左前缀已覆盖七个外键的子表列（包括简历的候选人前缀、投递的岗位前缀、附件的邮件前缀）。实际隐式索引待隔离环境核实。不把逻辑字段清单当成生产 DDL。

|表和对应证据|保留与修订建议（均待评）|键、查询和约束|
|---|---|---|
|positions，C1–2|保留 7 字段。名称与别名统一规范化，保留职级、改名留旧名。全局岗位命名锁内查主名及所有别名，更新后显式释放。别名碰撞不自动合并|保留 normalized_name 唯一。JSON 别名不受该唯一键覆盖，所有写入口共锁。状态 ACTIVE/INACTIVE，停用不自动启用|
|candidates，B4–5|保留 12 字段，建议补 name_norm 和 conflict_fingerprint。电话、邮箱保存规范值，各自按 observed_at 更新，原始值在受控解析证据内。冲突详情只放原因、来源和受限证据引用|保留 phone、email 非唯一索引，冲突复现查询按量评估 fingerprint 普通索引。共享联系方式不能唯一约束；证据碰撞再比原事实|
|candidate_resume，B4–6、A14|保留 45 字段，区分首版与当前文本哈希，另建议 parse_revision、fact_sha256、不可变解析产物 key，保留最初文本及规则版本。仅存事实，gender 可存不可决策，排除 race、surname、age_inf 和推断标签|保留候选人+初始版本+初始哈希唯一、历史电话/邮箱和候选人+当前版本+当前哈希索引。持候选人锁同时查两套哈希，命中不同记录转复核。重解析同文但结构变化也换 revision|
|applications，A5、C5–9|保留 16 字段，建议补 event_key_version、event_evidence。source_mail_id 固定首个可验证来源，时间使用 PLATFORM > MAIL_DATE > MAIL_RECEIVED > COLLECTED，留原时区及异常原因。RECORDED 要求有效简历、时间、唯一主件，岗位可空|保留 event_key 非空唯一，岗位+状态+时间倒序+id 倒序、resume_id、source_mail_id。窗口排序另需按人分组，不能从现有索引推断免排序|
|mail_receive_log，A3–7|保留 28 字段。补 duplicate_of、source_evidence、rule_version、body_status，下载领取补 worker_id、lease_token、lease_expires_at、processing_started_at、失败类别。未取件时 EML 引用可空|四列来源唯一，保留到期索引，新增 fetch_status+lease_expires_at+id；按恢复需求评估 eml_sha256。FETCHED 要求符合存储策略且有附件明细|
|mail_attachments，A6–8、C9|35 字段中的 attachment_index 改 mime_part_number，补 is_primary、分类证据、失败类别。存原名只作展示，无可用载荷时不伪造 key、哈希或 AVAILABLE|邮件+MIME 路径唯一，保留哈希、投递、简历及两组领取索引。建议用仅主件返回 application_id 的可空生成列加唯一索引，普通件返回 NULL；仍需事务保证恰有一件且同信同版|
|mailbox_sync_state，A2–4|18 字段补 identity_sha256、initial_sync_started_at、history_upper_uid、next_poll_at、隔离原因和时间，保留精确截止和当前代。增加独立扫描记录见 Q2|保留 mailbox_id+folder 唯一，另按物理账号指纹+规范目录防别名重复。INBOX 归一，其他目录不随意折叠。续租按数据库时间和 Token 比较|

共用约束建议：BIGINT UNSIGNED 自增键，UTC DATETIME(6)，上海时区计算月界，工作年限 DECIMAL(5,2)。跨模块传递的数字、时间入快照前显式序列化，避免 Decimal、datetime 或大 ID 在 JSON/JS 中失真，跨进程 ID 用十进制字符串。状态 VARCHAR + CHECK 与 Python Enum 同源，哈希按二进制、标识符按明确大小写语义比较。CHECK 同时约束必填非空，跨行、跨表在持锁事务复核。P1 先用不合规写入、并发领取和执行计划验证目标环境的引擎、字符集、排序、窗口函数、CHECK、SKIP LOCKED、命名锁及连接池清理。新增键数随 Q1–Q5 决议重算。

### 旧采集状态逐表迁移语义

来源为 I/state.py RESULT_SCHEMA/RECOVERY_SCHEMA:17–72、IntakeState.__init__/_upgrade_results:92–146、checkpoint/initialize:214–244 和 A3–A8。下表说明保留什么语义，不代表导入历史记录。

|旧对象|新承接位置|不可遗漏的状态|
|---|---|---|
|mailbox_folder|mailbox_sync_state|账号指纹、目录、首次时间、精确回溯截止、当前代；同 ID 换账号拒接旧进度|
|mailbox_epoch|同步行当前代 + 扫描历史|按代保留冻结上界、已交接游标、完成标志；历史上界为 0 也有效。无 UIDNEXT 时最高可见值下降不能直接倒退|
|mail_message|扫描记录 → 确认带件才进 mail_receive_log|保留 UID、INTERNALDATE、尝试数、错误、处理时刻；pending/retry 转待探测或待下载，complete 只说明存过件，skipped 按无件、超限、非法、规则排除细分；source_missing 终止该来源，不删除已存事实|
|blob|受控哈希文件和附件引用|保留字节摘要、大小、相对 key、存放时间；物理复用不合并附件、版本或投递|
|attachment|mail_attachments|保留 part_number、名、类型、格式、大小、原因；stored 先按 COLLECTED 处理，unsupported、invalid、too_large 按原因排除或待查，不能等同解析结果|
|uid_recovery|同步隔离状态和扫描审计|留异常原因、起止、原边界、结果和操作人，未完成恢复不能被新初始化覆盖|
|recovered_mail、recovered_attachment|旧档只读，新流程保留原行和引用|历史回查保留 recovery_id 与旧复合键。异代重扫可关联重复证据，同代不执行旧删除重建|
|parser_attempt（R/parse_batch.py Ledger:67–111）|实验台账独立，生产以附件检查点和受控尝试记录接管|区分已预约、已发未知、可重试、成功，不能把未决调用当未发。旧实验结果不自动转正式版本|

### 事实、身份和岗位池

1. **字段投影草案。** 依据 A14、B4–5、C5。标量原文、规范值、来源位置分离。address_raw 与 address_norm 同语义键 current_residence、household_registration、other，规范地址含省市区；仅明确现居生成 current_city。education_objs 用 school/major/degree/start/end/graduation，job_exp_objs 用 company/position/department/industry/nature/start/end/description，proj_exp_objs 用 name/role/start/end/description。skills_objs、cert_objs、lang_objs 采用 name 和有据可查的 level、issuer、date 等适用子键，training_objs、social_exp_objs 采用 organization、title、start、end、description，expect_job_objs 用 position、city、salary。日期保留 raw、precision、value、明确在职标记，各条附 source_id、quote 和定位。未知用 NULL，确认无项才 []。摘要按有据的最高学历、最近明确经历和明确意向重建，冲突不给猜测值。对旧 job_cpy/company_name/org_name、job_position/job_title、job_content、school/college、cert_name、skill_name、project_name、expect_city 等仅在旧读适配器显式转换。保留全文，禁止把旧 fallback、模型主观结论和敏感属性投给排序。
2. **身份与版本。** 规范姓名和联系方式后，分别查 candidates 与历史 candidate_resume 的电话、邮箱再合并命中集合。姓名一致、有一项匹配、唯一且无矛盾才 NORMAL 合并；证据不足 UNVERIFIED，矛盾建 CONFLICT，三态均可筛选。同一冲突须证据集合唯一一致才复用。无联系方式用事件/任务幂等防同次重建，不靠姓名或文件跨事件合并。分别更新两种联系时间，晚到不覆盖，同时间不同值保留冲突。文本哈希在受控未脱敏原文上做版本化换行、Unicode 和空白规范，保留数字、日期、段落语义；空文或占位文本不参与。文件 SHA 只复用字节。重解析先写独立产物，校验成功且身份、质量、哈希一致才替换当前投影，失败保留旧版和旧依据。
3. **查询顺序。** 先解析实际岗位、状态、时间、质量。上海本地查询时刻减 6 个日历月，建议缺对应日取月末同一时刻，两端包含，转 UTC；全量仅移除下界。按 (position_id,candidate_id) 分组，以 submitted_at DESC,id DESC 取首，再做关键词、城市、向量和容量限制。最新失败不覆盖窗口内上一条，窗口外不补，A→B→A 取最后 A。无全局当前版。单条 SELECT 固定集合，分批读不得在 READ COMMITTED 下反复翻页重算。以稳定顺序和摘要保存完整有效引用与实际入选次序。
4. **快照边界。** 建议在钉钉现有 request_json 记录任务号、owner 关联、来源版本、窗口、岗位、Policy 指纹、清单 key 和摘要。大清单存授权目录，避免塞入排名 JSON；在模型执行前原子落位、校验并以请求当前轮次条件绑定。禁止把唯一副本留在可清理目录（D/screening_v5.py __init__:355，scripts/purge-runs.py main:88–106）。同一请求并发启动只允许一个轮次生效。清单行保存 candidate_id、application_id、resume_id、primary_attachment_id、来源命名空间、parse_revision、匹配输入指纹和文件 SHA。排名、失败、重发都引用同一行。重试复用冻结 Policy 和事实；无法验证则明确中止，不用新结果替代。工单 SQLite 与 MySQL 无分布式事务，先持久化不可变引用、再绑定，失败可核对孤件。

## 4. 事务、恢复和实施边界

- **T1 发现。** 领取规范邮箱目录，固定代次、历史截止和上界。事务外分窗取 UID 与日期，事务内以旧游标、代次、有效租约为条件，批量写扫描记录并推进游标，任何失败回滚整窗。无日期且仍可见则不越过未交接项。结构探测成功后在同一短事务中把扫描项标为无件终态或交给唯一邮件行，再独立下载。无附件仅留技术信息，无业务邮件、附件或投递。探测失败由扫描项负责，下载失败由邮件行负责，避免两边同时重试。UIDVALIDITY 改变保留旧来源，未完成旧下载标源失效，新代按原边界重扫，已存原件仍可解析。相同代异常冻结该目录，其他目录继续。MySQL 中断停止领新任务和推进，恢复后从已提交记录重连，不开 SQLite 排队。
- **文件与下载。** 邮件 PENDING → FETCHING → FETCHED 或 FAILED。下载 Worker 在件数、原始 EML、正文、附件清单和文件校验通过后同事务发布引用。保留原始 EML 字节，正文优先纯文本，HTML 仅离线转文本，不加载远程资源，记录字符集和失败原因。附件字节、文本、结构化结果及 EML 分区管理，路径仅受控相对 key，禁绝对路径、穿越、链接和 Windows 重解析点；同盘刷盘原子落位后验证最终对象。崩溃留下孤件只报告，缺损从可信副本或已验 EML 恢复，核对全部共享引用。AVAILABLE、MISSING、DELETE_PENDING、DELETED 配合保留期和删除时间，未曾成功存储用空状态加原因。首期禁止自动清理。
- **T2 投递。** 分类按整封信的附件清单判定，不能让两个 Worker 各自把自己的附件认作唯一主件。锁邮件并检查全部分类版本，可靠事件幂等建 PENDING，命名锁下匹配实际投递岗位并关联同信附件。岗位不明留空和证据，继续合规解析；主件冲突转 REVIEW_REQUIRED。确认非投递不建事件，真实投递但来源不符合自动解析条件保留待查，不出站。支持材料不挂主简历。重复邮件处理见 Q4。
- **T3 正式写入。** 先在事务外提取、校验和保存尝试产物。新连接 READ COMMITTED，在同一连接按固定次序取规范联系方式摘要命名锁，短事务内核任务和 Token、锁候选人重查当前及历史联系方式、写身份/版本、更新投递与主件、完成任务，末尾再次按数据库时钟验证 Token 有效且更新恰一行，否则全部回滚。岗位锁与身份锁分事务使用，显式释放，连接回池前确认清理。联系为空时锁事件，不把所有空值视为同一人。死锁等事务内部最多 3 次，不重发外部请求；提交未知先按事件键、主件、版本与任务结果查证。质量不足不得覆盖有效版本或转 RECORDED，失败产物留受控检查点。
- **领取和重试。** 沿用基线 2 Worker、空闲 5 秒、OCR 1、模型 2，明确多实例总并发预算。附件 COLLECTED 入分类，PENDING 及已到期可恢复 FAILED 经短事务 SKIP LOCKED → PROCESSING，阶段独立记录 CLASSIFICATION → TEXT_EXTRACTION → STRUCTURED_EXTRACTION → VALIDATION → PERSISTENCE → DONE。COMPLETED、EXCLUDED、REVIEW_REQUIRED、永久失败和耗尽不领取。就绪时 next_retry_at 取数据库当前时间。目录、FETCHING 和 PROCESSING 各按自身 Token、300 秒租约、30 秒心跳检查、单任务 30 分钟上限回收，过期旧 Token 不可续租或写检查点。轮询锁不在休眠时阻塞其他实例，需持久化下次轮询时刻，避免多实例轮流立即重扫。临时路径含尝试号，检查点核来源哈希、阶段、配置、引擎/模型、Schema 版本和产物摘要，从最早无效处恢复。
- **受控运维。** 查询、补采、重试、重解析、核对先预览范围，留操作人、时间、原因、结果。按邮件、附件、投递分别统计，列规则、渠道、异常、阶段、岗位、脱敏 ID、版本、是否入池及排除原因。只在授权本机提供原件入口，禁止公开静态链接。监控最后成功时间、滞后、积压、失败、歧义、过期、存储和调用量，错误脱敏。受控目录加密、分权，与代码部署目录隔离。

## 5. 评审问题与可选方案

以下只列会改变实现或业务结果的取舍，编号对应上文，推荐项尚未批准。

|问题与失败实例|可选做法|推荐、理由与代价|决议时间|
|---|---|---|---|
|Q1 同代 UID 换信，旧投递已引用该号（A4）|隔离目录；或增加映射代次并把代次纳入所有来源唯一键和引用|首期隔离、报警、保留旧行，核对后按受控新映射恢复。代价是该目录暂停；完全自动须改键和重放证据。普通换代仍自动。日期不变的隐性替换只能在重新验字节时识别|P1 前|
|Q2 无件 UID 没业务行，下一轮误判新增；探测时崩溃可能漏交接（A3–4）|严格七表，按窗口在同步 JSON 存例外并阻塞未决窗口；或增加技术表 mailbox_uid_scan|推荐七表外加技术表，按账号、目录、代、UID 唯一，存 INTERNALDATE、探测结果、错误、重试、租约、交接邮件 ID 和恢复批次，按状态和到期索引。无件仅技术留痕，成本是额外行和运维。若七表不可增，需接受大 JSON、热点更新与阻塞；不建议用无件业务邮件占位|P1 前|
|Q3 编号 2.1、带名签名图、嵌套 EML、超过限额（A6–8）|扁平序号加路径映射；或直接用字符串路径。超限可全拒或分层留痕|用稳定 MIME 路径。明确 CID 正文装饰不独立算件，无法确定先留待查。显式附件或可信带名文件算件，嵌入信按容器隔离不递归送模。沿用头 64 KiB（I/screened_fetch.py 常量:19）、信 32 MiB、件 10 MiB；整信超限留技术原因，确认带件则留失败邮件；单件超限留 EML 与元数据，不独立发布，其他合规件继续。可接受总信内部分件不能独立交付的代价|P1 字段、P2 规则前|
|Q4 可靠同一平台事件被两封邮件转发，唯一 event_key 与同信外键冲突；无平台号重扫也可能重复（A5、C9）|保留首信并记录重复来源；或另建事件来源关联表|推荐首信为规范来源，重复信记录 duplicate_of、证据和规则版本，附件不跨信挂投递。可靠键按渠道+稳定账号+平台事件号；否则对不可变来源+信内事件定位幂等，跨 UID 仅有充分证据才归并，无法证明保留独立记录并标疑似。Message-ID、文件、近时均不单独去重。若一信多事件无法唯一拆分，待查。新增关联表仅在需逐事件多来源追溯时采用|P1 前|
|Q5 同文 PDF 和 DOC 交付不同，多个主件竞争；旧 42 与新 42 撞号（B3、C5–9）|投递反指主附件形成环；或附件侧标主件，快照固定完整引用|推荐后一种，保留七外键，唯一主件约束加事务复核，牺牲一次关联查询。旧裸数字只从已核验旧来源精确查并验证历史身份与原件，缺证拒发。无来源标识或哈希姓名不猜人。旧任务不自动混入新轮候选|P1 前定引用格式，P4 切换|
|Q6 模板和域名均可伪造，专用解析器收原件，通用模型不能补出被脱敏身份（A10–14）|可信收件网关认证结果加模板和附件证据；或公司受控专用投递通道。DOC 可选受控本地转换或获准专用解析|优先核验网关边界及其写入的认证结果和域对齐，不能信任来信自带同名头。缺可核验来源一律不外发。身份在受控本地提取，确需原件时仅经批准的专用服务，通用模型仅收通过检查的脱敏文本。DOC 优先隔离本地转换后抽取，原件不改；未获支持前保持待查，不能承诺跨格式验收。代价是补环境与认证样例|P2 前定保存证据，P3 前定解析路径；真实外发另授权|
|Q7 仅有一段文字、应届生没有工作记录、年限仅写年份（A12–14、B4）|要求姓名电话和完整履历；或按可验证事实分级。工作年限可按已知月或估算缺月|建议 VALID 要求完整可用原文、结构与引用通过、至少一条可定位的教育（学校或专业等实质信息）或工作（单位或职位等实质信息）记录，无关键矛盾，不强制联系方式和工作经历同时存在。只有可信文本缺结构为 TEXT_ONLY，空白、错件或不可用为 INVALID，证据冲突待查。全职按上海月含首尾并集合并，明确至今截至履历来源月，月数除 12 最后四舍五入两位；缺月、结束不明、性质不明不猜，有不确定区间时总年限 NULL、已证月份入 basis，自报另存。更保守会少入池，需确认项目型简历是否允许仅项目通过、月边界及 §3 子键|P1 前定契约，P3 验收|
|Q8 停用后旧任务重发、等待寻源再继续、相同时间联系方式冲突（C6–9、B5）|停用阻断所有历史操作；或仅阻止新筛选，历史按冻结资格及当前权限核验|建议后者。历史可审计，重发再验授权、未撤销和文件；中断续原轮，等待寻源明确另开新轮且同工单不重复推荐。联系方式同时间相异不覆盖，记录冲突；平台异常未来时间待查。代价是保留快照及更细状态判断|P1 定时间/停用，P4 定新轮|
|Q9 向量榜漏新版本，关键词补位为 0 或过期（C2–4）|阻断等重建；或整轮降级到当前快照的关键词召回|推荐覆盖不全、过期、不可用时显式记录原因、缺口数量及索引版本，整轮用同岗关键词，未命中才同岗空词。未建索引者必须参与检索，记录未入选原因，不能保证每人进入有限 Top K。保留原 MaxP 和正常配额，代价是降级时排序来源变化|P4 前|
|Q10 下载/模型超时，重复发送可能重复计费（A7、A13）|所有超时重试；或区分已知未发和结果未知|建议次数指首次之外的重试，下载独立 5，分类/提文/模型/校验/持久化为 2/2/3/2/5，附件累计 10，1/2/4/8/16 分钟封顶加抖动。仅瞬时且可证明安全才自动重试；已发未知查供应方幂等结果，无法核对转待查。永久输入停止、依赖故障暂停探测、业务歧义待查。增加对账成本，避免嵌套放大。R/parser_api.py RETRYABLE:62 与 R/parse_batch.py reserve:90–103 是实验边界|P2 前|

## 6. 离线基线与独立复现

**最终两个互不重叠的测试组共 206 通过、1 跳过、2 未选择、0 失败。** Windows、Python 3.13.3。未启动真实服务。安全检查依据包括 tests/test_resume_intake_acceptance.py verified_mailbox:159–171 替换 IMAP、test_resume_intake_worker.py test_other_process_blocks_same_mailbox_and_exit_releases_lock:307–338 仅用子进程测本地锁、test_resume_intake_parse_batch.py test_cli_requires_company_authorization_before_network_or_creating_a_ledger:150–163、test_resume_intake_extract.py test_extract_mock_refuses_live_provider_before_calling_it:114–118、test_screening_v5.py FakeResumeRepo/FakeEvaluator:24–50、test_policy_evidence_integration.py _FakeResumeRepo/_MockPolicyModel:44–77。测试文件均在 tests/。仅临时 SQLite、合成文档和模拟供应方。主测试进程另设网络及 .env 读取防护，不把该钩子当成全系统网络隔离。

|步骤|结果与解释|
|---|---|
|采集初次收集及短栈诊断|默认 Python 缺 requirements.txt:5 所列 olefile，7 个收集错误。通过 PYTHONPATH 引用已有本地 0.47 副本，没有安装依赖|
|采集默认临时路径|126 通过、31 失败、1 跳过。看到 SQLite 无法打开、INTAKE_STATE_DB_FAILED、子进程未输出 LOCKED 等；改为工作区唯一临时目录并用单行错误输出后全部失败消失。未逐项证明底层权限原因，未修改测试|
|采集最终运行|157 通过、1 跳过。tests/test_resume_intake_attachments.py test_storage_rejects_preexisting_redirect_to_outside_directory:266–275 因当前 Windows 进程无法创建目录符号链接跳过，仍需有权限环境复测。fitz 弃用告警 1 条|
|招聘娜回归|49 通过，2 未选择。主动排除 tests/test_policy_evidence_integration.py test_online_policy_draft_generates_recall_cache_without_blocking_draft:530–531 的两个参数组合，未据此声称涉及真实服务。没有运行整套 scripts/verify.sh、真实索引构建或 IM 实发|

最终命令（PowerShell，两个独立进程，随机临时目录仅用于测试）：

```powershell
$env:PYTHONPATH='runtime;.pytmp-intake-p103-deps'; $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'; @'
import uuid
import os,sys,pytest,glob
for k in list(os.environ):
 if k.startswith(('MAILBOX','RESUME','RECRUITER','MYSQL','MATCH','OPENAI','DASHSCOPE','APP_ENV','PARSER')): del os.environ[k]
def guard(e,a):
 if e in ('socket.connect','socket.getaddrinfo') or (e=='open' and str(a[0]).lower().endswith('.env')): raise RuntimeError('offline')
sys.addaudithook(guard)
sys.exit(pytest.main(['-p','no:cacheprovider','-q','-rs','--tb=line','--basetemp=.pytmp-p0-'+uuid.uuid4().hex[:10],*glob.glob('tests/test_resume_intake_*.py')]))
'@ | python -B -

$env:PYTHONPATH='runtime;.pytmp-intake-p103-deps'; $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'; @'
import uuid
import os,sys,pytest,glob
for k in list(os.environ):
 if k.startswith(('MAILBOX','RESUME','RECRUITER','MYSQL','MATCH','OPENAI','DASHSCOPE','APP_ENV','PARSER')): del os.environ[k]
def guard(e,a):
 if e in ('socket.connect','socket.getaddrinfo') or (e=='open' and str(a[0]).lower().endswith('.env')): raise RuntimeError('offline')
sys.addaudithook(guard)
sys.exit(pytest.main(['-p','no:cacheprovider','-q','-rs','--tb=line','--basetemp=.pytmp-p0-'+uuid.uuid4().hex[:10],'-k','not online_policy_draft',*['tests/test_'+n+'.py' for n in 'screening_v5 hiring_workflow_v5 resume_delivery production_resume_guard_v34 policy_evidence_integration'.split()]]))
'@ | python -B -
```

**两项额外内存探针，未计入 pytest。** 用 `python -B -` 调 B4–5 的 _resume_row_to_dict，绕过构造并将 _connect 替换为直接抛错，用两行仅 id 不同、相同合成姓名、无电话、work_year 为 1.75、经历仅含 company 与 position 的字典。实测 _mysql_uid 不同但 resume_id 相同，年限输出 1，company 丢失，空结束被补值、行业非空。另以 6,000,000 个零字节调用 A13 的 request_body，仅在内存构造，得到 8,000,086 字节，超过 8,000,000 上限。证明即使低于本地 10 MiB 也不能保证专用服务可接收。均未连接数据库或发送请求。

## 7. 修订后的实施顺序与验收

**调整点**：把快照引用、主附件约束和 UID 留痕提前到 P1，把原件格式能力检查提前到 P2/P3 交界。先解决后续无法无损补出的数据，再接入模型和钉钉。下表 V1–V12 与基线第 6 节的最少验收用例顺序一致，均尚待实施。

|阶段与范围|先后及交付|验收映射|
|---|---|---|
|P1a 数据字典与隔离迁移（A2–4、B1–9、C5–7）|先核 DDL 与能力，再定 Q1–5、Q7–8 相关字段、事件证据、主件、快照、版本和状态转换图。新结构在隔离库演练正反迁移，建立来源命名空间，旧库只读隔离，禁止原位覆盖。正式旧读取与新建表不得共用不明确的默认表名|V12 新旧同号不串，旧 CLI 不能写新库；验证 7 外键、CHECK、隐式索引、命名锁释放和回滚|
|P1b 合成写入与查询（B2–5、C1–6）|先实现岗位命名、身份历史查重、文本版本、事件、主件约束和岗位有效集，冻结引用契约。此时只用合成事实，未接邮件|V1 同文双投 1 人 1 版 2 事件 2 件；V2 A/B/A、C 失败与重试；V3 窗口外不补、闰月同秒；V4 跨岗改名停用未知；V5 同名冲突与乱序；V9 并发锁|
|P2a 模拟协议与恢复（A1–9）|替换两个正式 SQLite 连接和本地锁，模拟 IMAP 完成 T1、探测、下载、心跳和停机，保留抽样隔离。钉钉工单库不迁移|V6 嵌套路径与重放；V7 无附件无业务行；V8 UIDNEXT 缺失、换代、同代隔离、断库；V9 双 Worker 失租不可提交|
|P2b 存储与调度（A6–9、A13）|正文、EML、附件和检查点校验，运维查询/补采/预览，模拟宕机、过期、磁盘异常、重启。用合成 DOC 验证原件保存与提文能力边界|V10 落盘后回滚、共享引用、损坏；V8/9 进度与任务独立恢复。补跑 Windows 链接和 Linux 重定向|
|P3a 规则与解析（A10–14）|用可信与伪造的合成头、正文和多附件测试 T2，先做出站计数断言，再接本地及模拟解析，覆盖 0、1、26、27 和连续到件。旧实验限制保留|V6 重放不吞真实再投、多个主件待查；V7 非 BOSS、证书、伪造零外发；V1 DOC 需要真实可验证的本地提取或另获批准的解析能力|
|P3b 正式写入逻辑（B4–6）|隔离库演练 T3、重解析保旧、质量及引用核验、丢提交回包、重复回放，生成受控三维度清单。真实联调独立授权|V1–5 从合成邮件重验，V9 最终唯一且无旧 Token 写入，V10 缺损可识别；核对各状态与入池理由|
|P4a 筛选与交付（C1–9）|入口绑定实际岗位及窗口，覆盖关键词、混合、空词、详情、重试、中断、重发与新轮寻源。保留 owner 校验、三人换批、UNKNOWN 待核实和既有核验算法|V11 外岗占满、无索引新人、过期和空岗；V12 历史回放、无权拒绝；V1 返回第二份 DOC；V2 重解析不换旧依据；V3–5 对照岗位池；V10 错哈希拒发|
|P4b 性能与切换|仅用合成数据按 1 万/10 万/100 万 × 并发 1/5/10，记录冷热、倾斜、扫描行数、计划、P50/P95，分列 SQL、传输、快照写入及整轮。参考单键 20 ms、身份/领取 50 ms、岗位池 500 ms。先优化真实 SQL，再评估物化|比较同岗大池和小池，特别测无 UIDNEXT 时历史日期复查、词查尾部、全榜相交和大清单。不得用 LIMIT 缩小验收集合。演练重启、配置缺失、恢复与回切|

**发布建议（本次未执行）。** deploy/recruiter-na.service [Service]:12–17 仅见 Node IM 启动；scripts/start-local-ps1.ps1 脚本主体:90 同样启动 Node；deploy/install-cloud.sh 脚本主体:25 使用带删除语义的部署同步。deploy/recruiter-na.env.example:4–16,33,67–88 已有后端、引擎、索引、交付根及采集参数。建议同版本交付独立采集和解析服务，Windows 以显式进程验证，服务器独立启停和最小权限，默认关闭。数据库、快照、文件和密钥放在部署同步目录外。scripts/backup-resume-db.sh:16 和 scripts/export-resume-schema.sh:14 只列旧三表，scripts/build-data-foundation.py build_resume_manifest:321–351 也不能充当整库备份。P4 手册需补齐两端安装、检查、启停、补采、重试、版本锚点与回退命令，不能提前假设当前分支已有这些入口。

切换顺序建议为记录旧代码/配置和数据锚点，联合备份并抽验数据库、钉钉 SQLite、旧采集状态、快照及文件，停旧采集写入，确认账号目录与冻结边界，在隔离环境重扫核对后选受控导入或重扫。若仅重扫近一月，首日默认六个月查询的覆盖可能不足，必须说明实际最早覆盖时间，不能偷偷导入旧池。按采集、解析、岗位读、交付分别放量。回滚先停新写入，保留新库、游标、清单和原件，通过来源版本回切旧读；旧程序无法识别新引用时禁用相关交付，禁止两套并写、清空新表或删除历史。

## 8. P0 评审点

- **已验证**：本地基准、父提交和初始差异，A–C 列出的代码路径，七表字段计数，两个合成探针及隔离测试结果。现有测试绿只代表原有语义，尤其 A4、A5、A11 的部分断言将随新设计调整。
- **未验证**：实际旧 DDL、授权真实样本及 69/26 差异、网关认证、目标 MySQL 能力、真实 263、原件解析服务、模型和向量联网、真实钉钉、Windows 目录链接、正式服务器、容量和备份恢复。缺少这些证据时不能宣称业务验收或上线就绪。
- **需用户决定**：优先评审 Q1–Q5 的来源、技术表、MIME 和主件契约，Q7 的质量/日期及 §3 字段草案，Q8 的历史边界。Q6、Q9、Q10 分别在进入相关阶段前定案。确认设计不等于授权访问真实数据、外发或发布。

**停在 P0。** 未执行 P1–P4，未改业务代码、真实配置或真实数据，未采集邮箱、上传附件、调用真实模型、提交或推送。
