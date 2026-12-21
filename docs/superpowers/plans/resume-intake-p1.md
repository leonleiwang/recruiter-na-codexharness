# 简历入库 P1 实施与验收

分支 `feat/resume-intake`，起点 `3432f92`。按 [原方案](../../Recruiter-Na-Resume-Intake-Plan.md)、[P0](resume-intake-p0-audit.md) 和 P0 最终评审实施。交付到数据访问层。未启动邮箱轮询、真实模型或钉钉接入，未在服务器执行 DDL、DML、迁移、切换或发布。

## 1. 交付和变更

- [正式字典、ER 图、状态机、JSON 及恢复契约](../../../data/schema/intake/README.md)；[001 建表](../../../data/schema/intake/001_up.sql)、[001 空库逆向 SQL](../../../data/schema/intake/001_down.sql)、[受保护的迁移入口](../../../runtime/rn/resume_intake/db/migration.py)。不要直接执行逆向 SQL。
- 从七表 161 列改为八表 210 列（含主件生成列）。增加 mailbox_uid_scan，分别保存发现、邮件、附件的状态和租约。无件只留技术记录。同步行保存指纹、冻结上界和隔离信息。同代冲突暂停目录、保全旧资料，恢复路径见字典。扫描、告警、续租和重试执行器属于 P2。
- 采用原评审的 7 条 RESTRICT 外键。8 个主键，9 个唯一索引，21 个普通索引，43 个 CHECK。新增唯一性覆盖物理邮箱目录、扫描来源和每投递最多一个主简历。附件使用字符串 MIME 路径。投递先挂同信主件，正式写入同时绑定版本、完成主件和投递。直接 SQL 仍可能违反“恰有一件”等跨行约束，生产必须限制写入口。
- 教育、工作、项目任一实质经历均可通过最低门槛。明确全职区间以月为单位合并，年限无法确定保留 NULL、自报和依据。事实与清单使用内容寻址的不可变文件，重解析不破坏历史快照。时间窗口和岗位仅影响池查询。检索降级、原件发送和钉钉 owner 绑定仍由 P4 实现。

## 2. 旧库核对和隔离

通过已有 SSH 受限命令 `ssh recruiter-na db-schema` 读取服务器元数据，重连后复核。共 113 列，返回 TABLE_NAME、COLUMN_NAME、COLUMN_TYPE、IS_NULLABLE、COLUMN_KEY。未读候选记录。现有权限入口未提供完整 SHOW CREATE TABLE，不能据此确定全部索引顺序、默认值、触发器、引擎、排序规则或服务器版本。仓库没有旧生产 DDL 副本。本阶段在全新独立 schema 建表，不执行依赖这些未知细节的原位 ALTER。切换前由授权环境提供只含结构的导出，并核实外部写入方与服务器能力。

|旧对象|实核结果|处理|
|---|---|---|
|candidate_info（32 列）|id 为主键，phone 标记 UNI，含工作年限、人工修正、状态和评分字段|只留旧读，不把共享电话视为唯一身份，不把人工评价混入新事实|
|candidate_resume（62 列）|id 为主键，work_year 为 VARCHAR(16)，raw_text 为 TEXT，raw_json 和经历为 JSON，含 source_file_path、resume_name、推断字段|新库同名表使用候选人外键、DECIMAL 年限和 LONGTEXT，文件归附件，旧 numeric ID 不能解释为新版本|
|mail_receive_log（19 列）|mail_uid 为 VARCHAR(64) 且标记 UNI，unique_key 也标记 UNI，file_paths 是 TEXT|不沿用单 UID 或字符串路径集合，改账号、目录、代次、UID 联合唯一，附件独立记录|

沿用 [P0 的 B1–B9、C1–C9 调用清单](resume-intake-p0-audit.md)，本轮重新搜索 SQL、仓库入口和批量读写。旧依赖仍包括以下路径（行号以当前分支为基准）。

|位置|依赖与边界|
|---|---|
|runtime/rn/resume_screening/parsing/resume_mysql.py `_connect`、`_resume_row_to_dict`、`_get_info_by_phone`、`search/get/get_many`、`upsert/ingest_original/stats/all_resumes`，50–649|旧连接、电话补查、模糊/批量读取、缓存、旧 INSERT 和统计。新增两行保护，在建立连接前拒绝 rn_intake_ 前缀，旧表读写逻辑保留|
|同目录 resume_repository.py `health/count/search/get/get_candidate/search_candidates/get_candidates_by_mysql_ids`，46–166；resume_jsonl.py `_load/extract_profile_fallbacks`，69–120、729 起|旧健康硬编码表名，JSONL 和开发缓存不能作为新库回退|
|runtime/rn/cli.py `main` 155–210、mail_watch.py `ingest_file` 53–88、host_tool.py `main` 97–130、data_doctor.py `check_all` 22–38|导入、全库工具和诊断继续隔离，旧账号不授新库权限|
|runtime/rn/resume_screening/decision/screening_v5.py `_pool/screen_request` 379–714、vector_recall.py `vector_recall` 160–178；runtime/rn/hiring_workflow_v5.py `_store_evaluations/_retry_pending/_list_progress/handle` 565–846、hiring_requests.py `set_recommendations_for_owner/next_batch` 328–409、resume_delivery.py `prepare` 22–49|尚未切换的检索、全库计数、旧工单、重试、交付。P4 才注入新任务契约；不自动把旧工单指向新池|
|scripts/export-resume-schema.sh:14、backup-resume-db.sh:16，scripts/screen-local.py `main` 41–71、local_v5_workflow.py `main` 31–65、build-vector-recall-index.py `main` 16–32、trace-first-v4.py:9–23|前两者只覆盖旧三表。其余为独立筛选、建索引和历史脚本。上线前补新库和文件联合备份，不套用旧导出|

**命名与归档。** 旧 piclaw 逻辑业务库保留历史来源，约定 `legacy/v0/<归档批次>`。同一服务器可独立建立 `rn_intake_<批次>` schema，不建同名覆盖、视图重定向或自动导入。新仓库要求 `intake/v1/<唯一批次>`，按环境和批次与 schema、受控目录一对一登记，不得跨实例复用。历史裸 ID 不在新仓库解析。旧工单只有通过原来源核验后才能走历史只读服务，不能确认则拒发。该路由留待 P4。

切换前停止旧写入，冻结旧结构和只读账号，保全旧三表、采集 SQLite、附件、既有任务与文件清单。快照记录批次、结构版本和摘要，先在隔离环境恢复并核对再切换。保留钉钉 SQLite 原有职责。新旧运行账号互不授权，迁移账号与新运行账号分开，运行账号不需要 DROP、ALTER 或访问旧库。首期不清理历史数据。

## 3. 迁移和回退操作

操作前确认是获批准的新隔离实例，独立指定 RN_MIGRATION_HOST、RN_MIGRATION_PORT、RN_MIGRATION_USER、RN_MIGRATION_PASSWORD，采用受控注入，命令行不写密码。运行环境需要项目要求的 PyMySQL，连接目标的认证和 TLS 由部署环境另验。示例在仓库根的 PowerShell 运行，仅用于单独的空库演练。

```powershell
$env:PYTHONPATH = "runtime"
python -B -m rn.resume_intake.db.migration up rn_intake_rehearsal
# 确认所有写入者已停止，且目标是该次演练的空库
python -B -m rn.resume_intake.db.migration down rn_intake_rehearsal
```

- up 先校验名称，创建全新 schema，按依赖顺序执行 001。已存在即拒绝，不使用 IF NOT EXISTS 接管旧表。DDL 会隐式提交，整份脚本不是单事务。中途中断保留失败现场，核对已创建对象，在新批次 schema 重建，不能直接覆盖。
- down 要求具备完整对象可见性和锁表权限，核对精确八表、版本标记、额外例程/事件/触发器，持写锁检查八表全空才执行逆向 SQL 并移除空 schema。禁止绕过 Python 检查。运行期间停止所有迁移、DDL 和业务写入。
- 有数据时拒绝 down。停新任务和写入，保全新库、游标、附件、解析产物、清单及版本锚点，按来源切旧读；新引用继续单独只读或停发，禁止当成旧 ID。确认一致性后受控恢复，禁止双写。已在隔离实例验证空库回退、重建及非空拒绝；未执行生产归档恢复。

## 4. 业务接口与并发

入口 [IntakeStore](../../../runtime/rn/resume_intake/db/store.py)，注入创建独立 PyMySQL 连接的工厂、专用 schema、来源命名空间和私有产物目录。无连接旧库的自动兜底。下列方法仅供内部服务使用。

|接口|行为|
|---|---|
|position / change_position|规范化标题，按确认的投递岗位创建或查找。主名和别名冲突拒绝，改名保留旧名，停用不自动激活。提交岗位及别名共用命名锁|
|application|T2 锁定已下载邮件。调用者只传已验证事件号和实际岗位依据。可靠事件跨邮件标重复，首次来源不变。主件歧义保留 REVIEW_REQUIRED，未知岗位允许解析。时间选择 PLATFORM、MAIL_DATE、MAIL_RECEIVED、COLLECTED|
|complete / recorded|T3 校验当前主件、同信、存储和租约。按规范联系方式的摘要排序取锁，查当前和历版联系方式，候选人行锁下独立更新两个观察时间。按人和文本复用版本。投递、附件和身份版本同事务完成，末尾再验租约。提交结果未知先按已知投递查 recorded，T2 可按相同作用域和事件重新核对，不重发外部服务|
|reparse|用当前精确引用比较并交换。拒绝身份变化、版本歧义或退化。当前防退化包括最低门槛、经历等数组条目减少和关键摘要丢失；引文真实性及语义质量由 P3 校验器负责|
|freeze / restore / facts|先锁定 ACTIVE 岗位，单个窗口查询先过滤有效投递，再按人取最近一条，时间同值以投递 id 降序。默认上海 6 个日历月，月末夹取、两端包含；months=None 去掉下界。清单摘要绑定原任务，旧任务读取原始事实，重新寻源重新冻结。P1 没有把此摘要写入钉钉 SQLite|
|resolve / restore_original|只按精确引用回查主件元数据。历史版本需提供原任务清单。只有已标 MISSING，且重复来源、文件哈希、大小、受控路径均相符才允许恢复，记录操作人，不改主附件、投递和版本。实际文件重新落位及发送前校验分别属于 P2/P4|

每次事务使用 READ COMMITTED、UTC、独占连接，在 finally 释放命名锁。仅死锁、锁等待超时进行最多 3 次事务尝试，不自动重试提交结果未知的事务。解析产物先按 SHA-256 在私有目录原子落位，已存在则核验；事务失败可能留下无引用文件，P2 对账，禁止自动清理。

## 5. 验收证据

Windows，Python 3.13.3，PyMySQL 1.2.4，MySQL Community 8.4.11，InnoDB。MySQL 使用官方 Windows 便携包，核对发布方提供的包校验值，未注册系统服务。测试夹具用新数据目录、随机本机回环端口、随机临时密码、禁用 MySQL X 和文件导入导出，不使用服务器账号。每轮结束关闭实例。测试全部使用合成输入，PDF/DOC 案例是在已提取文本边界验证，未调用真实 DOC 转换或 OCR。

|验证|结果|
|---|---|
|[集成测试](../../../tests/test_intake_mysql.py) 19 项|通过。含建库、重复建库拒绝、空库回退与重建、非空保护、CHECK、唯一、外键、SKIP LOCKED 语法、岗位池窗口函数。加强约束数量断言后单独复测迁移 1 项通过，不重复计数|
|[契约测试](../../../tests/test_intake_contract.py) 7 项|通过。含 SQL 与 Python 枚举、上海月界、纯项目经历、缺失值、全职重叠与不确定年份|
|P0 同范围回归|206 通过、1 跳过、2 未选择。Windows 无目录符号链接权限跳过 tests/test_resume_intake_attachments.py:275，排除 online_policy_draft 两个参数组合，fitz 弃用告警 1 条。不是仓库全量测试|

验收案例索引：

- test_same_text_and_scopes、test_aba_failed_then_retry_and_snapshot、test_month_boundary：同文双投一版两件、跨岗位独立、A/B/A 后 C 失败与重试、窗口外不补、全量、闰日、未来记录与同时间排序。
- test_names、test_identity、test_candidate_dates_and_nullable_facts：别名冲突、改名停用、未知岗位、同名不同人、联系方式交叉冲突和晚到、年限小数及 NULL。
- test_replay_and_integrity、test_ambiguous_and_precedence、test_restore_duplicate：事件账号隔离、跨信拒绝、唯一主件、歧义、平台时间与受控补件。
- test_concurrent、test_concurrent_replay、test_lease_and_rollback、test_commit_reply_lost：四并发同人四投一版、两线程同次重放、过期拒写、写入中途异常全回滚、已提交丢回包后查回唯一结果。
- test_reparse、test_reparse_regression、test_read_only_snapshot_after_disable、test_legacy_source_isolation、test_scan_keys_and_constraints：原任务不换依据、回退保护、停用后恢复、篡改拒绝、新旧命名空间隔离、跨代同 UID 与无件留痕。

### 复现命令

本次命令使用已解压的 MySQL 8.4.11 二进制与临时依赖，安装项目依赖后可将 RN_TEST_MYSQLD 改为本地独立 mysqld 可执行文件，PYTHONPATH 仅保留 runtime。未指定二进制时，集成套件会显式跳过。不要将现有数据目录传给测试。

```powershell
$env:PYTHONPATH='runtime;.pytmp-p1-mysql\deps;.pytmp-intake-p103-deps'; $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'; $env:RN_TEST_MYSQLD=(Resolve-Path '.pytmp-p1-mysql/mysql-8.4.11-winx64/bin/mysqld.exe').Path; python -B -m pytest -p no:cacheprovider -q --tb=short --basetemp=".pytmp-p1-mysql/run-$([guid]::NewGuid().ToString('N').Substring(0,8))" tests/test_intake_mysql.py tests/test_intake_contract.py --show-capture=no
# 迁移断言加强后以相同环境单独复测
python -B -m pytest -p no:cacheprovider -q --tb=short --basetemp=".pytmp-p1-mysql/run-$([guid]::NewGuid().ToString('N').Substring(0,8))" tests/test_intake_mysql.py -k migration --show-capture=no
```

回归使用 P0 第 6 节相同的 Python 审计钩子，合并两个测试选择器并加入临时 PyMySQL 路径。等价的选择范围如下。

```powershell
$env:PYTHONPATH='runtime;.pytmp-p1-mysql/deps;.pytmp-intake-p103-deps'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
@'
import glob, os, sys, uuid, pytest
for k in list(os.environ):
    if k.startswith(('MAILBOX','RESUME','RECRUITER','MYSQL','MATCH','OPENAI','DASHSCOPE','APP_ENV','PARSER')):
        del os.environ[k]
def guard(e,a):
    if e in ('socket.connect','socket.getaddrinfo') or (e=='open' and str(a[0]).lower().endswith('.env')):
        raise RuntimeError('offline')
sys.addaudithook(guard)
names = 'screening_v5 hiring_workflow_v5 resume_delivery production_resume_guard_v34 policy_evidence_integration'
sys.exit(pytest.main(['-p','no:cacheprovider','-q','-rs','--tb=line','--basetemp=.pytmp-p0-'+uuid.uuid4().hex[:10],
    *glob.glob('tests/test_resume_intake_*.py'),'-k','not online_policy_draft',
    *['tests/test_'+n+'.py' for n in names.split()]]))
'@ | python -B -
```

### 尚未验证的边界

服务器只核验结构元数据，目标版本兼容性、完整旧 DDL、外部依赖、最小权限、实际批量吞吐和恢复演练尚待切换前确认。Windows 测试最初受 mysqld 非 ASCII 启动路径与硬链接权限影响，测试改以安装目录为工作目录，产物在 Windows 用拒绝覆盖的同盘重命名，POSIX 分支未在本轮运行。没有真实调用邮箱、外部解析器或向量服务。后续生产标识可信度、解析质量、外部授权和岗位内向量降级按原阶段执行。本阶段不把合成通过解释为线上验收。

**停在 P1 验收点。**
