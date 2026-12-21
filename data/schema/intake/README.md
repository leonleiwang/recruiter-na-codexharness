# 招聘娜简历入库 001 · 数据字典与关系

2026-12-18，适用 P1 最终评审。以 [001_up.sql](001_up.sql) 为物理定义，[states.py](../../../runtime/rn/resume_intake/db/states.py) 为枚举。[验收与迁移说明](../../../docs/superpowers/plans/resume-intake-p1.md)。

8 表、210 列（含 1 个生成列）、8 主键、9 唯一索引、21 普通索引、7 条物理外键、43 个 CHECK。使用 InnoDB、utf8mb4_0900_bin，摘要为 ASCII 二进制排序。时间列按 UTC DATETIME(6)，业务日、月界按 Asia/Shanghai。数据库 ID 为 BIGINT UNSIGNED，跨 JSON 边界的引用 ID 用十进制字符串。缺失标量、未知数组使用 SQL NULL，确认无项使用 []。

## ER 关系

实线表示 RESTRICT 物理外键，虚线表示由业务事务维护的逻辑关联。两个邮箱表通过账号与目录定位同步行，旧代不依赖同步行的当前 UIDVALIDITY。

```mermaid
erDiagram
    candidates ||--o{ candidate_resume : candidate_id
    positions o|--o{ applications : position_id
    candidate_resume o|--o{ applications : resume_id
    mail_receive_log ||--o{ applications : source_mail_id
    mail_receive_log ||--o{ mail_attachments : mail_id
    applications o|--o{ mail_attachments : application_id
    candidate_resume o|--o{ mail_attachments : resume_id
    mailbox_sync_state ||..o{ mailbox_uid_scan : "mailbox_id + folder"
    mailbox_uid_scan ||..o| mail_receive_log : "mail_id after T1"
    mail_receive_log o|..o{ mail_receive_log : duplicate_of
```

数据库防同信同路径重复、同事件重复以及同投递多主件。恰有一件、同信、同简历、持有效租约属于跨行条件，由应用事务校验。扫描 handoff 和 duplicate_of 不引入额外物理外键，保留换代、旧源和技术状态的独立生命周期。正式写入仅经仓库方法，禁止绕过事务直接写业务表。

## 状态转换

下列是持久化契约。扫描、下载、领取和外部解析状态机留给 P2/P3；P1 只消费经核验的投递、附件和事实输入。

|对象|迁移与边界|
|---|---|
|岗位|ACTIVE ↔ INACTIVE。停用照常收件，建岗命中别名不改状态。新筛选拒绝停用岗，历史快照不重查岗位状态|
|身份|证据唯一且姓名及联系方式相符时 NORMAL；不足建 UNVERIFIED；矛盾新建 CONFLICT，只有相同证据可唯一复现才复用。禁止自动消解冲突、跨身份移动旧版本|
|目录|IDLE → RUNNING → IDLE；依赖故障 PAUSED，恢复探测通过再领；同代异常 QUARANTINED，解除须受控记录|
|扫描|PENDING → PROBING → HANDED_OFF、NO_ATTACHMENT、SOURCE_MISSING、OVERSIZE、QUARANTINED 或 FAILED。确认带件的超限信可交失败邮件行。仅 HANDED_OFF 有 mail_id。无件不建业务行|
|邮件|PENDING → FETCHING → FETCHED 或 FAILED。成功要求 EML 与附件计数，已入库来源不删除重建|
|投递|真实事件 → PENDING，主件歧义 → REVIEW_REQUIRED；T3 成功 → RECORDED，解析失败不生效。受控纠错可 VOID，历史引用不得改绑|
|附件分类|UNCLASSIFIED → RESUME、SUPPORTING、NON_RESUME 或 UNKNOWN。只有确认主简历可进 T3|
|附件状态|COLLECTED → PENDING → PROCESSING → COMPLETED、FAILED、EXCLUDED 或 REVIEW_REQUIRED。处理阶段另存 CLASSIFICATION → TEXT_EXTRACTION → STRUCTURED_EXTRACTION → VALIDATION → PERSISTENCE → DONE，失败保留原阶段|
|重领|PROCESSING、FETCHING、PROBING 必须有执行者、租约、起始时间。仅到期可重试 FAILED 或失租任务可换 Token 重新领取。TRANSIENT 有限退避，DEPENDENCY 暂停，PERMANENT 停止，AMBIGUOUS 待查，REMOTE_UNKNOWN 先对账。累计及阶段重试分离|
|解析|VALID 才正式写入。TEXT_ONLY、INVALID 作为不合格结果留在附件校验和检查点，不建空文本版本，不覆盖旧有效版。重解析身份变化、哈希冲突、质量退化或旧 revision 均拒绝更新|
|文件|未存放为 NULL，落位后 AVAILABLE；丢失 MISSING → 核验后 AVAILABLE。DELETE_PENDING → DELETED 仅预留，不启用自动删除|

### UID 隔离与恢复契约

1. 目录租约内核对物理账号指纹与目录。T1 用旧游标、代次和未过期 Token 作条件，同事务写扫描 UID 和窗口新上界。交接时同事务校验四列来源、创建唯一邮件行并写回 mail_id。失败先由扫描行负责，交接后邮件行负责，不能双重领取。
2. 缺 UIDNEXT 用最高可见 UID，不能因最高号消失倒退。普通换代在 recovery_history 留下旧代、上界、精确截止、批次和结果，重建当前扫描范围；旧未交接项标失效，保留历史邮件、文件和投递。
3. 同代 UID 回退、日期变化或游标下异常新增时停该目录、失效 Token、记录原因、时间和批次，告警且不推进游标。管理员先核账号、目录、UID、INTERNALDATE 和已留原件摘要。误报可在锁内记录证据并从上次已交接位置恢复；真实同号换信须服务器给出新 UIDVALIDITY，或受控启用新来源命名空间并重扫、核重。禁止原代覆盖、虚构代号或跳过冲突。若无法取得新边界，维持隔离。该路径是 P2 实施契约。

### JSON 与哈希契约

- 地址按 current_residence、household_registration、other 分开，规范地址可含省市区。当前城市仅取明确现居。教育 school/major/degree/start/end/graduation，工作 company/position/department/industry/nature/start/end/ongoing/description，项目 name/role/start/end/description。技能、证书、语言采用 name 及适用的 level/issuer/date。培训、社会经历 organization/title/start/end/description，意向 position/city/salary。事实可关联 source_id、quote 和定位。P3 负责引文核验、归一化与摘要生成，P1 检查输入完整性标志、数组形状、实质字段及计算年限。
- 日期保留 raw/precision/value，月或日精度才参与年限计算。全职含首尾月、重叠去重，仅 ongoing=true 且未给结束日期才延至来源月；实习、兼职排除。未知性质、缺结束、年份精度、倒置或越界令总值 NULL。明确空数组为零。basis 保留确定月份和不确定经历序号。
- lines/1 在受控原文做 NFC、行内空白折叠、空行移除，保留数字、标点和非空行边界。候选人范围内同时查询初始和当前摘要，避免同文跨格式重复建版。事实文件为排序紧凑 UTF-8 JSON，摘要即文件键前缀。重解析以旧精确引用做条件更新，初始摘要和原始产物不变。
- event/1 以渠道、稳定账号、已验证平台事件号为首选。无可靠号用不可变邮件行及信内事件槽，默认单事件槽 1，多事件须调用方显式传不同槽。不凭主题、相近时间、姓名、Message-ID 或文件摘要跨来源合并。重复来源只指规范邮件，不跨信挂投递。
- Snapshot 保存 namespace、task_id、position_id、start_utc、as_of_utc、policy_sha256、按时间及投递 ID 降序的 members。Reference 含 namespace、position_id、candidate_id、application_id、resume_id、attachment_id、file_sha256、parse_revision、fact_sha256。调用者必须将清单摘要绑定到有访问权限的原任务。相同任务续跑用 restore，不得再次 freeze；新轮使用新任务号。清单和未脱敏事实只存受控目录，不向用户或模型直接输出。

## 逐列定义及索引

### positions（7 列）

|字段|类型与默认值|含义|
|---|---|---|
|id|`BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY`|自增主键，仅在所属来源和表内有意义|
|position_name|`VARCHAR(255) NOT NULL`|确认的展示名，保留职级|
|normalized_name|`VARCHAR(255) NOT NULL`|规范名称，命名锁内检查与别名冲突|
|aliases|`JSON NOT NULL`|规范别名字符串数组，改名保留历史名|
|status|`VARCHAR(32) NOT NULL DEFAULT 'ACTIVE'`|岗位启用状态或投递业务状态，见状态图|
|created_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)`|创建时刻|
|updated_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)`|最后修改时刻|

```sql
UNIQUE KEY uq_position (normalized_name)
```

### candidates（14 列）

|字段|类型与默认值|含义|
|---|---|---|
|id|`BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY`|自增主键，仅在所属来源和表内有意义|
|name|`VARCHAR(255) NULL`|候选人姓名，简历上保留当版事实|
|name_norm|`VARCHAR(255) NULL`|规范姓名，不单独用于合并|
|phone|`VARCHAR(32) NULL`|规范手机号，不唯一|
|email|`VARCHAR(320) NULL`|规范邮箱，不唯一|
|phone_observed_at|`DATETIME(6) NULL`|手机号有效来源时间|
|email_observed_at|`DATETIME(6) NULL`|邮箱有效来源时间|
|identity_status|`VARCHAR(32) NOT NULL`|身份证据状态，不作筛选门槛|
|identity_conflict_detail|`JSON NULL`|冲突类型与命中的非冲突身份 ID|
|conflict_fingerprint|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL`|规范姓名、联系方式及冲突证据摘要，唯一复现才复用|
|first_seen_at|`DATETIME(6) NOT NULL`|最早来源时间，允许补采提前|
|last_seen_at|`DATETIME(6) NOT NULL`|最晚来源时间，不随补采回退|
|created_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)`|创建时刻|
|updated_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)`|最后修改时刻|

```sql
KEY ix_phone (phone),
KEY ix_email (email),
KEY ix_conflict (conflict_fingerprint)
```

### candidate_resume（49 列）

|字段|类型与默认值|含义|
|---|---|---|
|id|`BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY`|自增主键，仅在所属来源和表内有意义|
|candidate_id|`BIGINT UNSIGNED NOT NULL`|所属全局候选人|
|content_sha256|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL`|首次规范文本摘要，永不覆盖|
|current_text_sha256|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL`|当前规范文本摘要|
|hash_version|`VARCHAR(32) NOT NULL`|初始文本算法版本|
|current_hash_version|`VARCHAR(32) NOT NULL`|当前文本算法版本|
|name|`VARCHAR(255) NULL`|候选人姓名，简历上保留当版事实|
|gender|`VARCHAR(16) NULL`|原文明确的性别，禁止用于筛选和排序|
|phone|`VARCHAR(32) NULL`|规范手机号，不唯一|
|email|`VARCHAR(320) NULL`|规范邮箱，不唯一|
|address_raw|`JSON NULL`|原始地址对象，区分语义|
|address_norm|`JSON NULL`|规范化地址对象，区分语义|
|current_city|`VARCHAR(512) NULL`|明确现居城市摘要|
|degree|`VARCHAR(512) NULL`|学历摘要|
|college|`VARCHAR(512) NULL`|学校摘要|
|major|`VARCHAR(512) NULL`|专业摘要|
|work_company|`VARCHAR(512) NULL`|工作单位摘要|
|work_position|`VARCHAR(512) NULL`|工作职位摘要，不参与投递归属|
|expected_city|`VARCHAR(512) NULL`|期望城市|
|expected_salary|`VARCHAR(512) NULL`|自述期望薪酬|
|grad_time|`VARCHAR(64) NULL`|毕业日期，保留原精度|
|work_start_time|`VARCHAR(64) NULL`|开始工作时间，保留原精度|
|work_year|`DECIMAL(5,2) NULL`|全职去重月数除以 12，四舍五入两位，未知为 NULL|
|work_year_reported|`VARCHAR(128) NULL`|原文自报年限，独立保留|
|work_year_basis|`JSON NULL`|方法、确定月份数、不确定行号、经历是否已知|
|work_year_as_of|`DATE NULL`|本次履历的上海来源日期|
|education_objs|`JSON NULL`|教育数组|
|job_exp_objs|`JSON NULL`|工作经历数组|
|proj_exp_objs|`JSON NULL`|项目经历数组|
|skills_objs|`JSON NULL`|技能数组|
|cert_objs|`JSON NULL`|证书数组|
|lang_objs|`JSON NULL`|语言数组|
|training_objs|`JSON NULL`|培训数组|
|social_exp_objs|`JSON NULL`|社会经历数组|
|expect_job_objs|`JSON NULL`|求职意向数组，不能用于归岗|
|raw_text|`LONGTEXT NOT NULL`|未截断的受控全文|
|raw_json|`JSON NOT NULL`|受控提取证据和原始联系方式，不接受旧库覆盖载荷|
|quality_status|`VARCHAR(32) NOT NULL`|质量分级，正式写入只接收 VALID|
|parser_engine|`VARCHAR(128) NOT NULL`|解析引擎标识|
|parser_version|`VARCHAR(128) NOT NULL`|解析引擎版本|
|schema_version|`VARCHAR(128) NOT NULL`|结构化事实契约版本|
|parser_model|`VARCHAR(128) NULL`|实际模型标识，无模型可空|
|resume_parse_time|`DATETIME(6) NOT NULL`|当前成功解析的入库时刻|
|parse_revision|`INT UNSIGNED NOT NULL DEFAULT 1`|成功重解析且事实摘要变化才递增|
|fact_sha256|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL`|完整规范 JSON 的字节摘要，含解析器和输入事实|
|initial_artifact_key|`VARCHAR(512) NOT NULL`|首次不可变事实文件相对键|
|artifact_key|`VARCHAR(512) NOT NULL`|当前不可变事实文件相对键|
|created_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)`|创建时刻|
|updated_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)`|最后修改时刻|

```sql
UNIQUE KEY uq_content (candidate_id,hash_version,content_sha256),
KEY ix_current (candidate_id,current_hash_version,current_text_sha256),
KEY ix_phone (phone),
KEY ix_email (email),
FOREIGN KEY (candidate_id) REFERENCES candidates(id) ON DELETE RESTRICT ON UPDATE RESTRICT
```

### mailbox_sync_state（26 列）

|字段|类型与默认值|含义|
|---|---|---|
|id|`BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY`|自增主键，仅在所属来源和表内有意义|
|mailbox_id|`VARCHAR(128) NOT NULL`|稳定账号标识，不是密码或连接串|
|folder|`VARCHAR(512) NOT NULL`|规范邮箱目录，INBOX 统一大写|
|identity_sha256|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL`|账号物理指纹，防别名并发采集|
|uid_validity|`INT UNSIGNED NOT NULL`|IMAP 当前或记录所属代次|
|last_discovered_uid|`INT UNSIGNED NOT NULL DEFAULT 0`|已完成持久交接的窗口上界|
|history_upper_uid|`INT UNSIGNED NOT NULL`|初始冻结上界，空箱可为零|
|initial_sync_completed|`BOOLEAN NOT NULL DEFAULT FALSE`|首轮发现是否结束|
|initial_sync_since|`DATETIME(6) NOT NULL`|首次回溯 UTC 下界|
|initial_sync_started_at|`DATETIME(6) NOT NULL`|首轮冻结时间|
|sync_status|`VARCHAR(32) NOT NULL DEFAULT 'IDLE'`|目录状态|
|last_sync_started_at|`DATETIME(6) NULL`|最近轮询开始|
|last_sync_finished_at|`DATETIME(6) NULL`|最近轮询结束|
|last_success_at|`DATETIME(6) NULL`|最近轮询成功|
|quarantined_at|`DATETIME(6) NULL`|同代异常隔离时刻|
|next_poll_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)`|允许下一轮开始的时间|
|last_error_code|`VARCHAR(128) NULL`|稳定错误码|
|quarantine_reason|`VARCHAR(128) NULL`|隔离原因码|
|last_error|`TEXT NULL`|脱敏错误摘要|
|recovery_history|`JSON NULL`|代次切换、隔离与恢复的批次、边界、操作人及结果|
|worker_id|`VARCHAR(128) NULL`|当前执行者|
|lease_token|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL`|当前尝试令牌，失租后无权更新|
|lease_expires_at|`DATETIME(6) NULL`|数据库时钟下的到期时间|
|processing_started_at|`DATETIME(6) NULL`|本次尝试开始时间|
|created_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)`|创建时刻|
|updated_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)`|最后修改时刻|

```sql
UNIQUE KEY uq_folder (mailbox_id,folder),
UNIQUE KEY uq_physical (identity_sha256,folder),
KEY ix_poll (sync_status,next_poll_at,id)
```

### mail_receive_log（37 列）

|字段|类型与默认值|含义|
|---|---|---|
|id|`BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY`|自增主键，仅在所属来源和表内有意义|
|mailbox_id|`VARCHAR(128) NOT NULL`|稳定账号标识，不是密码或连接串|
|folder|`VARCHAR(512) NOT NULL`|规范邮箱目录，INBOX 统一大写|
|uid_validity|`INT UNSIGNED NOT NULL`|IMAP 当前或记录所属代次|
|mail_uid|`INT UNSIGNED NOT NULL`|来源代内 UID|
|message_id|`TEXT NULL`|邮件头标识，只辅助判断重复|
|subject|`TEXT NULL`|原始主题|
|sender|`TEXT NULL`|发件声明，不单独作为可信凭证|
|sender_name|`TEXT NULL`|发件人展示名|
|mail_date|`DATETIME(6) NULL`|邮件声明时间|
|server_received_at|`DATETIME(6) NULL`|IMAP INTERNALDATE|
|receive_time|`DATETIME(6) NOT NULL`|本地收件记录时间|
|source_channel|`VARCHAR(64) NULL`|渠道标记，可靠性需核验证据|
|rule_version|`VARCHAR(64) NULL`|来源识别规则版本|
|body_status|`VARCHAR(64) NULL`|正文提取状态|
|source_evidence|`JSON NULL`|可信来源、模板和认证证据|
|body_text|`LONGTEXT NULL`|纯文本正文|
|eml_storage_key|`VARCHAR(512) NULL`|原始 EML 的受控相对键|
|eml_sha256|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL`|EML 字节摘要|
|attachment_count|`INT UNSIGNED NULL`|本信附件数|
|fetch_status|`VARCHAR(32) NOT NULL DEFAULT 'PENDING'`|下载状态|
|retry_count|`INT UNSIGNED NOT NULL DEFAULT 0`|本任务累计重试数，首次不计|
|next_retry_at|`DATETIME(6) NULL DEFAULT CURRENT_TIMESTAMP(6)`|就绪时间，终态可空|
|last_error_code|`VARCHAR(64) NULL`|稳定错误码|
|failure_kind|`VARCHAR(64) NULL`|错误类别，决定可否自动恢复|
|last_error|`TEXT NULL`|脱敏错误摘要|
|worker_id|`VARCHAR(128) NULL`|当前执行者|
|lease_token|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL`|当前尝试令牌，失租后无权更新|
|lease_expires_at|`DATETIME(6) NULL`|数据库时钟下的到期时间|
|processing_started_at|`DATETIME(6) NULL`|本次尝试开始时间|
|fetched_at|`DATETIME(6) NULL`|原始邮件持久化完成时间|
|eml_storage_status|`VARCHAR(32) NULL`|EML 存储状态|
|eml_retention_until|`DATETIME(6) NULL`|EML 保留截止，首期不自动删除|
|eml_deleted_at|`DATETIME(6) NULL`|EML 实际删除时间|
|duplicate_of|`BIGINT UNSIGNED NULL`|规范来源邮件 ID，事务校验，不跨信绑附件|
|created_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)`|创建时刻|
|updated_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)`|最后修改时刻|

```sql
UNIQUE KEY uq_source (mailbox_id,folder,uid_validity,mail_uid),
KEY ix_fetch (fetch_status,next_retry_at,id),
KEY ix_fetch_lease (fetch_status,lease_expires_at,id),
KEY ix_duplicate (duplicate_of)
```

### mailbox_uid_scan（20 列）

|字段|类型与默认值|含义|
|---|---|---|
|id|`BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY`|自增主键，仅在所属来源和表内有意义|
|mailbox_id|`VARCHAR(128) NOT NULL`|稳定账号标识，不是密码或连接串|
|folder|`VARCHAR(512) NOT NULL`|规范邮箱目录，INBOX 统一大写|
|uid_validity|`INT UNSIGNED NOT NULL`|IMAP 当前或记录所属代次|
|mail_uid|`INT UNSIGNED NOT NULL`|来源代内 UID|
|internal_date|`DATETIME(6) NULL`|探测到的服务器收件时间，源消失可空|
|scan_status|`VARCHAR(32) NOT NULL DEFAULT 'PENDING'`|UID 探测与交接状态|
|mail_id|`BIGINT UNSIGNED NULL`|邮件记录 ID，扫描交接后赋值，附件必填|
|recovery_batch|`VARCHAR(128) NULL`|受控恢复批次|
|retry_count|`INT UNSIGNED NOT NULL DEFAULT 0`|本任务累计重试数，首次不计|
|next_retry_at|`DATETIME(6) NULL DEFAULT CURRENT_TIMESTAMP(6)`|就绪时间，终态可空|
|last_error_code|`VARCHAR(64) NULL`|稳定错误码|
|failure_kind|`VARCHAR(64) NULL`|错误类别，决定可否自动恢复|
|last_error|`TEXT NULL`|脱敏错误摘要|
|worker_id|`VARCHAR(128) NULL`|当前执行者|
|lease_token|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL`|当前尝试令牌，失租后无权更新|
|lease_expires_at|`DATETIME(6) NULL`|数据库时钟下的到期时间|
|processing_started_at|`DATETIME(6) NULL`|本次尝试开始时间|
|created_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)`|创建时刻|
|updated_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)`|最后修改时刻|

```sql
UNIQUE KEY uq_source (mailbox_id,folder,uid_validity,mail_uid),
KEY ix_scan (scan_status,next_retry_at,id),
KEY ix_scan_lease (scan_status,lease_expires_at,id),
KEY ix_mail (mail_id)
```

### applications（18 列）

|字段|类型与默认值|含义|
|---|---|---|
|id|`BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY`|自增主键，仅在所属来源和表内有意义|
|resume_id|`BIGINT UNSIGNED NULL`|成功关联的简历版本|
|position_id|`BIGINT UNSIGNED NULL`|实际岗位，未知不入池|
|source_mail_id|`BIGINT UNSIGNED NOT NULL`|规范投递来源邮件|
|source_channel|`VARCHAR(64) NOT NULL`|渠道标记，可靠性需核验证据|
|source_account_id|`VARCHAR(128) NOT NULL`|事件作用域内的稳定账号|
|external_application_id|`VARCHAR(512) NULL`|已核实的平台事件标识|
|event_key|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL`|事件规范元组摘要|
|event_key_version|`VARCHAR(32) NOT NULL`|事件键算法版本|
|event_evidence|`JSON NOT NULL`|平台事件号或不可变来源加信内定位|
|applied_position_raw|`TEXT NULL`|实际投递岗位原文|
|position_evidence|`JSON NOT NULL`|岗位识别依据和出处|
|status|`VARCHAR(32) NOT NULL DEFAULT 'PENDING'`|岗位启用状态或投递业务状态，见状态图|
|status_reason|`TEXT NULL`|业务歧义或作废原因|
|submitted_at|`DATETIME(6) NOT NULL`|有效投递时间|
|submitted_at_source|`VARCHAR(32) NOT NULL`|所选投递时间来源|
|created_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)`|创建时刻|
|updated_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)`|最后修改时刻|

```sql
UNIQUE KEY uq_event (event_key),
KEY ix_pool (position_id,status,submitted_at DESC,id DESC),
KEY ix_resume (resume_id),
KEY ix_mail (source_mail_id),
FOREIGN KEY (position_id) REFERENCES positions(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
FOREIGN KEY (resume_id) REFERENCES candidate_resume(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
FOREIGN KEY (source_mail_id) REFERENCES mail_receive_log(id) ON DELETE RESTRICT ON UPDATE RESTRICT
```

### mail_attachments（39 列）

|字段|类型与默认值|含义|
|---|---|---|
|id|`BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY`|自增主键，仅在所属来源和表内有意义|
|mail_id|`BIGINT UNSIGNED NOT NULL`|邮件记录 ID，扫描交接后赋值，附件必填|
|application_id|`BIGINT UNSIGNED NULL`|同信投递 ID，确认后绑定|
|resume_id|`BIGINT UNSIGNED NULL`|成功关联的简历版本|
|mime_part_number|`VARCHAR(255) NOT NULL`|稳定 MIME 数字路径，例如 2.1|
|is_primary|`BOOLEAN NOT NULL DEFAULT FALSE`|本投递唯一主简历标志|
|original_filename|`TEXT NULL`|原始展示名，不可拼接为路径|
|storage_key|`VARCHAR(512) NULL`|受控相对文件键|
|file_sha256|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL`|原件字节摘要，不作身份依据|
|file_size|`BIGINT UNSIGNED NULL`|原件字节数|
|mime_type|`VARCHAR(255) NULL`|声明的媒体类型|
|attachment_type|`VARCHAR(32) NOT NULL DEFAULT 'UNCLASSIFIED'`|附件业务分类|
|classification_reason|`TEXT NULL`|分类原因|
|classification_version|`VARCHAR(64) NULL`|分类规则版本|
|classification_evidence|`JSON NULL`|分类命中证据|
|process_status|`VARCHAR(32) NOT NULL DEFAULT 'COLLECTED'`|附件总体状态|
|process_stage|`VARCHAR(32) NOT NULL DEFAULT 'CLASSIFICATION'`|当前或失败阶段|
|completed_at|`DATETIME(6) NULL`|附件处理完成时间|
|extracted_text_key|`VARCHAR(512) NULL`|提取文本相对键|
|structured_result_key|`VARCHAR(512) NULL`|当次附件的解析产物相对键|
|checkpoint_meta|`JSON NULL`|恢复检查点及受控补件记录|
|validation_summary|`JSON NULL`|事实和质量校验摘要|
|stage_retry_count|`INT UNSIGNED NOT NULL DEFAULT 0`|当前阶段重试数|
|retry_count|`INT UNSIGNED NOT NULL DEFAULT 0`|本任务累计重试数，首次不计|
|next_retry_at|`DATETIME(6) NULL DEFAULT CURRENT_TIMESTAMP(6)`|就绪时间，终态可空|
|last_error_code|`VARCHAR(64) NULL`|稳定错误码|
|failure_kind|`VARCHAR(64) NULL`|错误类别，决定可否自动恢复|
|last_error|`TEXT NULL`|脱敏错误摘要|
|worker_id|`VARCHAR(128) NULL`|当前执行者|
|lease_token|`CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL`|当前尝试令牌，失租后无权更新|
|lease_expires_at|`DATETIME(6) NULL`|数据库时钟下的到期时间|
|processing_started_at|`DATETIME(6) NULL`|本次尝试开始时间|
|storage_status|`VARCHAR(32) NULL`|原件存储状态|
|retention_until|`DATETIME(6) NULL`|原件保留截止|
|file_deleted_at|`DATETIME(6) NULL`|原件实际删除时间|
|detected_file_type|`VARCHAR(64) NULL`|内容检测的真实类型|
|created_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)`|创建时刻|
|updated_at|`DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)`|最后修改时刻|
|primary_application_id|`BIGINT UNSIGNED GENERATED ALWAYS AS (IF(is_primary,application_id,NULL)) STORED`|仅主件映射投递 ID 的存储生成列，用于唯一约束|

```sql
UNIQUE KEY uq_part (mail_id,mime_part_number),
UNIQUE KEY uq_primary_app (primary_application_id),
KEY ix_file (file_sha256),
KEY ix_application (application_id),
KEY ix_resume (resume_id),
KEY ix_ready (process_status,next_retry_at,id),
KEY ix_lease (process_status,lease_expires_at,id),
FOREIGN KEY (mail_id) REFERENCES mail_receive_log(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
FOREIGN KEY (application_id) REFERENCES applications(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
FOREIGN KEY (resume_id) REFERENCES candidate_resume(id) ON DELETE RESTRICT ON UPDATE RESTRICT
```

## P4 招聘娜任务引用

招聘工单仍使用现有 SQLite request_json，无新增表。intake_snapshot 记录 namespace、task_id、key（内容寻址的岗位全集快照）、position_id、policy_sha256、冻结的 PolicyRoute 与 pool_refs（初次召回顺序）；intake_snapshot_history 保留已完成轮次的引用。shown_candidate_ids 用于下一轮召回前剔除已展示候选人。Policy 和简历事实保存在受控存储根的不可变 JSON 中。

筛选结果及失败重试使用 intake-ref/1/<snapshot_key>/<application_id>。读取时经快照恢复完整 Reference，包括来源、岗位、候选人、投递、版本、主附件、解析版本、事实摘要和文件 SHA-256。该 token 仅在所属工单内可用，不能用于全库检索。旧数字引用需独立旧来源证据与预期文件 SHA-256。SQL 岗位池先用 ix_pool 限制投递，再按生成唯一键 primary_application_id 关联主附件，并按候选人及岗位排序选择最新有效投递。
