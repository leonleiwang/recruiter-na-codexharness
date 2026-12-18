# 招聘娜简历自动采集 · P0 审计与 P1 实施计划

**目标**　基于 `v0.3` 新建独立的 HR 邮箱采集进程，每小时归档候选简历附件和来源记录，支持断点恢复及安全重跑。

**架构**　采集进程通过只读 IMAP 获取邮件，在本地文件系统保存 PDF、DOC、DOCX，在独立 SQLite 保存采集状态和附件来源。阿里云解析、MySQL 写入、钉钉同步及生产部署各有独立的后续阶段。

**技术栈**　Python 标准库 `imaplib`、`ssl`、`email`、`sqlite3`、`hashlib`，测试沿用 pytest。

**审计基线**　`v0.3` 和本地 `origin/v0.3` 均指向 `e9da4b792686befc66c7857da84f862c5f906f3b`。开始时工作区干净。本文是 P0 审核稿，代码实施从批准后的 P1 开始。业务需求依据随请求提供的《招聘娜 · 简历自动采集模块开发计划》。

## 1. 招聘娜现状与接入边界

| 项目 | 源码结论 | 对采集模块的影响 |
|---|---|---|
| 本地邮件原型 | [mail_watch.py](../../../runtime/rn/mail_watch.py#L25) 扫本地目录或解析 EML，将本地内容写入 `JsonResumeStore`，还做岗位路由和简历质量评分。`IMapIntake` 只有构造、邮件头读法和岗位编号提取，没有真实 IMAP、轮询或持久化断点。 | 新建模块。原文件里的 PDF/DOCX 提取函数仍由 CLI 和 MySQL 原件导入调用，保留现有入口。 |
| 在线筛选 | [host_tool.py](../../../runtime/rn/host_tool.py#L63) 进入招聘工单工作流，[screening_v5.py](../../../runtime/rn/resume_screening/decision/screening_v5.py#L414) 通过 `ResumeRepository` 检索，再执行配置的 Policy Evidence／候选判定流程。 | 采集进程独立启动。附件落盘不会触发筛选、推荐或改变既有 Policy、B3 和工单权限。 |
| MySQL 读取契约 | [resume_repository.py](../../../runtime/rn/resume_screening/parsing/resume_repository.py#L117) 生产依赖 MySQL，失败返回 `RESUME_BACKEND_UNAVAILABLE`。主记录来自 `candidate_resume`，`id` 映射为 `_mysql_uid`。读取器组合结构化字段、`raw_text` 或旧 `cont_*` 文本，按手机号取可选的 `candidate_info` 人工修正；当前读取实现没有查询 `mail_receive_log`，虽有相关注释和表名配置。[resume_mysql.py](../../../runtime/rn/resume_screening/parsing/resume_mysql.py#L253) | P2 以实际 DDL 和读取器共同验收。P2 需要确认三张表的字段、唯一键、人工修正保护和投递来源关联。仓库仅保存 [契约和 DDL 导出说明](../../../data/schema/README.md)，本轮未核实生产表结构。 |
| 原件交付 | MySQL 映射 `source_file_path`，交付服务从配置的受控目录读该路径。[resume_delivery.py](../../../runtime/rn/resume_delivery.py#L17) | P1 保存以采集根目录为基准的相对路径。P2 如需交付原件，再确认受控挂载位置、访问权限和用于 MySQL 的路径。 |
| 向量索引 | [构建脚本](../../../scripts/build-vector-recall-index.py#L16) 从批准的 JSONL 读取 MySQL ID、名字与文本，配合冻结 Policy 生成私有排名快照。在线按快照 ID 回查 MySQL，并可补充关键词结果，取决于筛选配置。[vector_recall.py](../../../runtime/rn/resume_screening/decision/vector_recall.py#L160) | 当前没有随新记录自动构建索引的入口。P2 需核验同一份新简历在 MySQL 检索及向量召回中的可见性，并定义快照发布和刷新频率。 |
| 配置与部署 | [.env.example](../../../.env.example#L64) 和 [部署模板](../../../deploy/recruiter-na.env.example#L74) 已有 `MAILBOX_*` 占位。云端以 [systemd 主服务](../../../deploy/recruiter-na.service) 启动 Node，读取 `/etc/recruiter-na/recruiter-na.env`，安装脚本创建 Python 虚拟环境。 | P1 补齐环境变量模板、独立 CLI 和启动说明。P4 再接 systemd 独立单元，使用独立凭证环境文件和持久化目录，避免主服务拿到邮箱密码。 |

现有仓库已具备本地导入、MySQL 读库、受控原件交付、筛选和离线向量索引工具。生产采集仍缺少可核验的 IMAP 会话、历史边界、增量及可靠恢复，也缺少独立的解析写入和钉钉同步任务。本轮基线验证在仓库内缩短 pytest 临时路径后运行，`test_resume_db.py`、`test_production_resume_guard_v34.py`、`test_screening_v5.py` 共 15 项通过。首次使用 Windows 默认沙箱临时目录时，4 项筛选 trace 文件写入报 `FileNotFoundError`，调整临时目录后复测通过。

## 2. 旧压缩包源码审计

以下行号指压缩包内文件。旧脚本仅静态审查，未导入或运行。凭据文件未读取，源码中硬编码的值未展开。

| 能力 | 源码证据 | 处理决定 |
|---|---|---|
| IMAP 连接、认证 | `service.py:317–323` 用 `IMAP4_SSL` 加超时，随后登录和普通 `SELECT INBOX`，没有明确注入证书校验上下文或检查认证后的文件夹状态。 | **重写。** Python 标准库继续使用，显式校验证书和主机名，检查只读选择结果。 |
| 查询和下载 | `service.py:326–358,366–478` 查询全部 UID，下载用 `BODY[]`，保存正文，按主题和文件名写盘。定制大附件分支会提取并请求邮件链接（`481–598`）。 | **重写。** 用只读选择与 `BODY.PEEK[]`，限制邮件体积，只保留符合规则的附件。邮件中的网络链接留在邮件里。 |
| 历史 | `pipeline.py:484–523` 全量列邮件，再与 `mail_receive_log` 的 UID 集合比较。 | **重写。** 缺少固定自然月边界和分段检查点。 |
| 轮询 | `service.py:607–681` 默认 5 秒；每次连接用当前 UID 集合作基线，下载出错后仍用当前集合覆盖上一轮。 | **重写。** 断线期间到达的邮件可能在重连时被视为已见，单封失败也可能在本次运行中失去重试机会。 |
| UID 去重及恢复 | `service.py:73–108,145–167` 分别用单独的 UID 和“岗位＋姓名＋手机号”做唯一键，再执行更新；`pipeline.py:552–593` 按文件路径判断是否解析过。 | **重写。** UID 跨邮箱、文件夹或 UIDVALIDITY 可重用，候选信息唯一键会合并不同投递，文件路径无法代表内容。 |
| MIME 与文件名 | `service.py:723–753` 已考虑编码邮件头、带文件名的 inline 和路径分隔符。 | **修改后复用思路。** 使用标准 MIME 策略解析 MIME 参数，来源保留原名，落盘使用内容摘要。 |
| 阿里云解析 | `resume_parser.py:20–49,135–175` 将附件编码后请求解析服务、映射字段并写库。 | **修改后复用字段映射草案，限 P2。** 用授权样例校验接口和映射，解析调用与写库分开处理。 |
| MySQL 写入 | `pipeline.py:125–136,600–704` 含运行时 DDL 和两张表各自提交；`sync_resume_to_info.py:55–145` 批量读表并逐条提交，给部分缺失字段添加业务默认值。 | **重写，限 P2。** 以真实 DDL、事务语义和人工字段保护规则为准。 |
| 异常、凭证、部署 | `service.py:36,472–478,909`，`resume_parser.py:8,15` 和 `sync_resume_to_info.py:13` 存在硬编码凭证、捕获写入异常后继续和输出候选联系方式的代码；`pipeline.py:55–68,752–760` 依赖原工程目录与包外评分模块。 | **重写。** 无可直接复用的生产组件。源码中存在非空凭证字面量，是否有效未核验，应由凭证负责人确认暴露范围和轮换。 |

## 3. P1 模块和数据契约

| 文件 | 职责和接口 |
|---|---|
| `runtime/rn/resume_intake/__init__.py`、`__main__.py` | 包和独立入口。 `python -m rn.resume_intake --check` 校验连接权限；`--sample-uid N` 只取明确指定的 UID，使用单独存储和状态；`--once` 执行一轮；默认启动后运行一轮，再按间隔轮询。首次正式采集须通过 `--once --initialize-history` 明确启动，后续轮询可恢复已初始化的状态。 |
| `config.py` | `load_config(env: Mapping[str, str]) -> IntakeConfig`，返回单个邮箱及进程参数。沿用模板中 `MAILBOX_IMAP_HOST`、`MAILBOX_IMAP_PORT`、`MAILBOX_USERNAME`、`MAILBOX_PASSWORD`、`MAILBOX_FOLDER`。增加非个人信息的 `MAILBOX_ID`、`RESUME_INTAKE_ENABLED=false`、`RESUME_INTAKE_INITIAL_LOOKBACK_MONTHS=1`、`RESUME_INTAKE_POLL_INTERVAL_SECONDS=3600`、`RESUME_INTAKE_STORAGE_DIR`、`RESUME_INTAKE_STATE_DB`、`RESUME_INTAKE_TIMEZONE`。必填项、端口、间隔和路径校验在连接前完成。 |
| `mail_client.py` | `ImapClient` 为上下文管理器。 `select_folder() -> FolderSnapshot` 返回 UIDVALIDITY 和 UIDNEXT；`search_uids(start, end, *, since=None) -> list[int]` 返回有限区间中的匹配 UID；`fetch_metadata(uid) -> MailMetadata` 提取 UID、INTERNALDATE、RFC822.SIZE 和需要的邮件头；`fetch_raw(uid, max_bytes) -> bytes` 使用 PEEK 和有界读取。协议响应按请求 UID 校验。 |
| `mail_parser.py` | `parse_attachments(raw: bytes, *, max_bytes: int) -> Iterator[Attachment]`。使用 `BytesParser(policy=policy.default)` 处理多层 multipart、RFC 2047/2231 名称和传输编码。保留原始解码名和 MIME 部件序号，处理带文件名的 inline，并将无名的显式附件记录为无法识别。转发 EML 作为单独的暂不支持附件。 |
| `storage.py` | `store_attachment(root: Path, payload: bytes) -> StoredBlob` 返回 SHA-256、字节数和相对路径。落盘路径为 `blobs/<hash[0:2]>/<sha256>`，扩展名保存在来源元数据，便于同内容跨名称复用。 |
| `state.py` | `IntakeState` 和 SQLite 表，负责游标、待办、结果事务和进程锁。禁止从中查找或更新招聘工单。 |
| `pipeline.py` | `sync_once(config, *, clock, client_factory, stop_event) -> SyncSummary`，可替换时钟和 IMAP 客户端。组织有限区间扫描、处理待办和汇总结果。CLI 用可中断等待做轮询，一次只运行一轮。 |

采集记录保留邮箱标识、文件夹、UIDVALIDITY、UID、Message-ID、主题、发件人、服务器接收时间、原附件名称、MIME 部件序号、大小、摘要、相对路径、结果和采集时间。Message-ID 可缺失或重复，仅供追溯。哈希和路径只在保存成功时必填。处理范围是 IMAP 授权文件夹里的候选附件，正文、发件人、主题和文件名不用于判断是否为简历或归岗。日志只写汇总计数、非个人邮箱标识、受控错误码和可重试状态，保留邮件头和附件的 SQLite／文件目录均按个人信息存储保护。

建议首版解码附件上限 10 MiB、整封 MIME 上限 32 MiB，先查 RFC822.SIZE，再对 PEEK 响应保留读取上限。超整封上限以邮件级 `too_large` 记录，可人工复查。附件按扩展名与结构共同校验：PDF 查文件头，DOC 查 OLE 容器及 Word 文档流目录项，DOCX 查 ZIP 目录和 Word 文档部件，使用有界预检且不解压到磁盘。只做基础格式检查，附件内容留在隔离目录供后续阶段处理。文件名路径穿越、重复名和系统保留名不会影响实际存储路径。

## 4. 初次采集、断点及并发

| 表 | 唯一键与关键字段 |
|---|---|
| `mailbox_folder` | `(mailbox_id, folder)`；绑定连接身份、初始化时间、UTC 历史下界、当前 UIDVALIDITY。连接身份改变时要求重新配置标识或人工迁移状态。 |
| `mailbox_epoch` | `(mailbox_id, folder, uidvalidity)`；历史上界 UID、已扫描的 UID 位置、历史阶段、最近完成时间。 |
| `mail_message` | `(mailbox_id, folder, uidvalidity, uid)`；邮件头、INTERNALDATE、`pending / retry / complete / skipped / source_missing`、尝试次数、下次重试时间、错误码。 |
| `attachment` | 邮件主键 + MIME 部件序号；来源名称、字节数、`stored / unsupported / invalid / too_large`、原因、摘要外键和采集时间。 |
| `blob` | `sha256`；字节数、相对路径和写入时间。同内容的不同投递分别保留在 `attachment`。 |

1. 显式初始化时，将服务初始化时间转换到确认后的业务时区，以同一当地时刻向前减一个日历月，月底按目标月末截断，再存 UTC，下界包含。首次成功只读选择文件夹后，冻结 `UIDNEXT - 1` 为该 UIDVALIDITY 的历史上界。IMAP `SINCE` 仅做粗筛，从 UTC 下界所在日再提前一天取候选，最后按服务器 `INTERNALDATE` 原始偏移量转 UTC，精确比较。日期命令使用固定英文月份缩写，不依赖宿主区域。 [RFC 9051 · SEARCH 与 FETCH](https://www.rfc-editor.org/rfc/rfc9051.html#section-6.4.4)
2. 历史按有限 UID 区间从低到高查询，每个窗口上限建议 500 个 UID。每个窗口把搜索结果写成 `pending`，在同一 SQLite 事务推进扫描位置。窗口失败则回滚；已登记的文件失败由待办表重试。历史区间扫描完成后进入增量，独立跟踪历史待办积压。增量每轮重新取固定上界，使用有限区间，跳过空区间且不发送 `n:*`。首次扫描中收到的邮件会落在冻结上界之后，下次增量扫描接续；同一轮允许在完成历史扫描后接一次增量。
3. 文件先落盘。临时文件与目标同盘，使用来源邮箱锁键及随机名称区分，写完并同步后原子发布。SQLite 附件行、blob 记录和邮件终态同一事务提交。崩溃留下的同名完整文件由重试校验大小及摘要并复用；取得对应邮箱锁后可清理该邮箱的残留临时文件。错误文件不生成成功状态；只在成功查询确认待处理 UID 已消失时记录 `source_missing`，单独汇报。
4. UIDVALIDITY 变化时保留旧记录并建立新 epoch，从原始时间下界扫描新 UID，摘要继续复用；旧 epoch 的待办标记来源失效并汇报，绝不会用旧 UID 请求新 epoch。可恢复范围以当前仍可访问且符合初始时间范围的邮件为准。若业务要求覆盖 UIDVALIDITY 变化时迁入的更早邮件，需单独批准扩大扫描范围。
5. 进程用独立于状态库的本地锁库持有 `BEGIN IMMEDIATE`，进程退出或崩溃由操作系统释放。锁键使用规范化邮箱身份，共享同一主机约定的锁目录，覆盖不同文件夹、定时与手工入口。日志报告锁冲突并退出。P1 以单主机本地持久盘运行，跨机器调度及网络文件系统协调超出本期。
6. 网络／超时每轮最多 3 次连接尝试，退避建议 5 秒、15 秒；下一轮重新连接。认证或证书失败仅记录受控错误码，等下一轮或运维修正。目录不可用等全局错误结束本轮，待办保留。SIGINT/SIGTERM 触发停止标志，结束当前有界操作或事务后退出。定时循环使用单调时钟和可中断等待，上一轮过长时跳过重叠的调度周期。

## 5. 实施任务与验收

各任务用 pytest、假 IMAP、合成 MIME、临时目录验证。完成一个任务后提供 Git diff、针对性测试结果及未验证项。实施起点为经审核的 `v0.3`，功能分支按开发计划拟用 `feat/resume-intake`，P0 审核稿只改文档。

P1-01 确认默认使用 `INBOX`、`Asia/Shanghai`、单附件 10 MiB 和整封邮件 32 MiB。模块从进程环境读取配置，可用 `PYTHONPATH=runtime python -m rn.resume_intake --check` 手动检查；不传参数只显示帮助。`--check` 独立于自动采集开关和本地状态目录，校验成功输出 `IMAP_CHECK_OK`，配置错误退出码为 2，IMAP 错误退出码为 1。首版使用 IMAP LOGIN，凭证需为 ASCII，邮箱服务器的实际兼容性留给授权联调。

P1-02 的单轮入口是 `--once`，需要显式启用、配置 SQLite 路径，并在首次运行加 `--initialize-history`。历史下界按配置时区倒推到同一个当地时刻并截到秒，包含该秒。历史窗口只请求 UID 和 `INTERNALDATE`；每个窗口的待办和游标同一事务提交。历史扫描期间新增的 UID 留到下一轮 `--once` 接续，这轮按 UID 增量登记，避免导入旧接收时间的新增邮件被日期筛掉。UIDVALIDITY 变化时停止并保留原状态，自动建立新基线是 P1-04 的工作。P1-02 的验证全部使用 Mock。

P1-03 提供 `parse_attachments` 和 `store_attachment` 两个本地入口。整封邮件超限时在 MIME 解析前报 `MESSAGE_TOO_LARGE`；附件按解码后字节计量，分别返回接受、暂不支持、无效或超限。只将接受结果的内容交给存储模块。DOC 的 OLE 目录预检使用 `olefile`，DOCX 检查 ZIP 目录里的 Word 部件，两者均不提取正文或执行嵌入内容。原始名称只保留在附件元数据，文件按 SHA-256 存放，已有同名内容会复核。存储根目录须由服务账号控制。该阶段不改变 IMAP 下载、历史扫描和待办状态流程。

P1-04 的 `collect_pending` 按 UID 顺序消费 SQLite 待办，通过接收 `(UIDVALIDITY, UID)` 的来源回调读取模拟 EML 和核实 UID 是否存在。文件原子发布后，blob 元数据、每个附件的来源与结果、邮件状态同事务提交。落盘后中断时原待办可重试；后续会验证已有内容与摘要并复用。P1-02 状态库打开时事务升级到 SQLite `user_version=1`。本阶段扫描遇到 UIDVALIDITY 变化时保留已完成记录，将旧待办标为来源失效，并沿用原始时间下界扫描新 UID。SQLite 记录已尝试次数，每轮每个失败 UID 只尝试一次；邮件下载适配、自动调度和退避另行接入。

P1-05 的 `--once` 和 `--watch` 在同一只读会话中扫描 UID 并处理附件。前者执行一轮，首次运行仍需显式加 `--initialize-history`；后者要求历史状态已初始化，立即执行一轮，再按默认 3600 秒轮询。无参数时只显示帮助。下载先核对 `RFC822.SIZE`，再使用有限长度的 `BODY.PEEK[]` 并限制收到的字节数。遇连接中断最多尝试三次，间隔 5 秒和 15 秒。认证或证书失败在本轮停止重试。SIGINT／SIGTERM 中断等待，在已开始的邮件处理或扫描操作结束后停止。两个采集入口共用本地 SQLite 进程锁，按主机、端口、登录账号区分邮箱。`RESUME_INTAKE_LOCK_DIR` 留空时使用运行账号主目录下的 `.recruiter-na/intake-locks`。同主机上的同邮箱实例必须共享该本地目录。P1-05 只验证模拟 IMAP 与本地多进程行为。

| 任务 | 实现和验证 |
|---|---|
| P1-01 配置和连通性 | 新建 `config.py`、`mail_client.py` 和 `--check`。测试缺配置和默认关闭不会访问网络，授权检查仅执行 TLS、认证、只读文件夹选择、读取 UIDVALIDITY/UIDNEXT、有限 UID 搜索及退出。覆盖登录或证书失败、拒绝只读选择、缺关键响应及日志脱敏。更新两个环境变量模板，不写真实值。 |
| P1-02 扫描 | 在 `state.py`、`pipeline.py` 落地初始化和扫描记录。测试闰年、非闰年、跨年、当地时刻与 UTC 边界、边界秒包含、稀疏和空 UID 区间、启动中进新邮件、重启仍用原边界，以及搜索失败不前移。 |
| P1-03 MIME 和文件 | 在 `mail_parser.py`、`storage.py` 实现解码、校验、归档。测试中文 RFC 2047/2231、多个附件、无附件、inline、附件重名、路径穿越和保留名、三种最小有效文件、错误后缀或签名、超限、嵌套压缩或转发、有正文链接但无附件。断言正文、文件名和联系方式未进入日志。 |
| P1-04 幂等与恢复 | 完成状态事务、摘要复用和 UIDVALIDITY 切换。测试同一 UID 重放、跨邮件同摘要、同一邮件多个相同内容附件、文件写入失败、文件发布后 DB 提交前崩溃、重启恢复、旧 UID 重用、失败 UID 跟随正常邮件之后仍可重试、确认移除与网络失败的区别。 |
| P1-05 轮询和互斥 | 完成 `--once`、正式初始化门槛、串行调度、重连和退出。测试立即执行、默认 3600 秒、长任务无重叠、断线恢复、持续认证失败无密集重试、等待和处理中收到停止信号、不同进程争抢同一邮箱、崩溃后可接锁。 |
| P1-06 联调验收 | 跑新模块定向测试与三组现有回归。真实邮箱依授权分三级：先只读检查，再指定少量邮件验证附件和已读标志，最后单独人工批准一个月历史采集。指定邮件测试用隔离目录及状态，避免改正式游标。交付证据记录脱敏计数、游标恢复、附件去重和邮件标志检查结果。 |

## 6. 审核决策

- 确认企业邮箱授权的文件夹和时区。建议默认 INBOX、`Asia/Shanghai`。首次正式采集由 HR 明确批准并指定窗口，确认是否有文件夹与示例 UID 可用于小样联调。
- 确认 10 MiB 附件、32 MiB 整封上限和超限人工处理方式。若企业使用厂商大附件链接，P1 记录范围仅覆盖 IMAP 直接可读附件；链接接入需独立确认。
- 确认采集存储位置、单主机运行假设、保存期限、备份及访问人员，避免把邮件头和候选原件混入招聘娜普通日志或发布包。多机器运行需要单独确定互斥机制。
- P2 启动前提供经批准的三张表 DDL 或脱敏结构，确认同一份简历多次投递的关联、`candidate_info` 人工修正优先级、原件目录和向量快照更新时间。

## 7. P1-06 验收记录

P0 的交付是源码静态审计、实施设计和基线测试。P1 的离线验收覆盖 P1-01 至 P1-06 的当前实现，使用合成邮件和本地 SQLite、附件目录。端到端测试运行真实 `imaplib` 命令编码和响应解析，用内存传输代替网络。

| 场景 | 验收证据 |
|---|---|
| 只读连通性检查 | `--check` 选择只读文件夹并验证 UID 查询权限。模拟记录证实该步骤没有发送 FETCH，也没有创建正式状态库或附件目录。 |
| 历史、重启和轮询 | 初次采集模拟 UID 1 和 2，重启后的第一轮无重复处理，下一轮采集新增 UID 3。历史上界仍为 2，游标推进到 3，三条附件来源共用一个 blob，主流程保留初始已读标志。 |
| 指定邮件隔离验证 | `--sample-uid N --sample-dir <新目录>` 仅请求指定 UID 的接收时间、大小、原文和两次 FLAGS。模拟已读和未读两种状态保持不变；外部状态改变、UID 不存在及目录冲突均返回失败。正式状态库逐字节比对相同。 |
| 异常与并发 | 回归覆盖自然月边界、UIDVALIDITY 切换、断网重连、落盘后崩溃、SQLite 回滚及本地多进程排他。目录链接重定向测试在本次 Windows 环境因无权创建链接而跳过。文件名路径穿越测试通过。 |
| 凭证和隐私 | 凭证扫描通过。模拟日志断言不打印凭证、发件人、主题、邮件正文和附件名。 |

离线验收为 **121 项通过、1 项跳过**，范围包括全部 `test_resume_intake_*.py`，以及 `test_resume_db.py`、`test_production_resume_guard_v34.py`、`test_screening_v5.py`、`test_secrets_and_privacy.py` 和 `test_codex_packaging.py`。使用仓库内的短临时目录运行 pytest，避免 Windows 默认沙箱临时路径影响筛选 trace 测试。

真实 HR 邮箱的验收仍需使用获授权的 HR 账号。本轮采集验收使用模拟邮件。后续 263 兼容性检查已用用户自己的邮箱完成只读连通性验证。联调按下列顺序执行，每阶段使用对应的授权范围：

1. 在环境中注入受授权的邮箱配置，执行 `python -m rn.resume_intake --check`，只核对连通性和权限。
2. 在已有的受控父目录下为 `--sample-dir` 指定全新的子目录，再执行 `python -m rn.resume_intake --sample-uid N --sample-dir <新目录>`。样本独立于正式状态库和附件目录。该诊断要求显式指定 UID，自动采集开关可保持关闭。记录附件数量、错误码和已读标志是否一致。
3. 一个月历史采集取得单独批准后，启用采集并配置正式存储、SQLite 和共享锁目录，再执行 `python -m rn.resume_intake --once --initialize-history`。确认历史边界与增量后，再验收 `--watch`。

运行命令前需将 `runtime` 加入 `PYTHONPATH`，并按仓库 `requirements.txt` 安装依赖。真实邮件已读状态和历史采集范围的验收结论仍待授权联调。

### 263 未返回 UIDNEXT 时的兼容规则

263 的 `EXAMINE` 和 `STATUS` 在实测中均未返回 UIDNEXT。模块在缺少该字段时，使用 `EXAMINE` 返回的邮件数确定最后一封的序号，再以 `FETCH <序号> (UID)` 只读取该封的 UID，作为本轮可见的扫描上界。空文件夹使用上界 0。第一次扫描冻结历史上界，重启沿用原值，增量仍从持久化游标之后开始。最高邮件被删除时，当前可见上界可以变小，已提交的游标保持原位。

用户自己的 263 邮箱已实测通过更新后的 `--check`。允许发出的邮件相关命令为 UID 元数据查询及单 UID 搜索。真实测试未下载邮件、附件，也未运行历史采集。断点与增量验证使用 Mock。
