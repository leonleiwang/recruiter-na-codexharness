# 招聘娜简历采集上线、监控与回退手册

适用已验收的 P1–P4 版本。以下命令供上线授权后在对应环境执行，当前阶段仅在本机隔离 MySQL 与合成数据验证。生产 MySQL 与应用可以分别部署在不同服务器。不得把本机便携数据库配置复制到服务器。

## 1. 发布前锚点与资源

- 记录旧应用提交 SHA、部署包摘要、依赖锁定版本、部署配置版本与当前运行目录。保留可直接启动的旧部署包。
- 在 MySQL 服务器核验版本至少 8.0.17，且实际支持 CHECK、窗口函数、唯一生成列、SKIP LOCKED、READ COMMITTED 与目标排序规则。核验独立账号权限及连接加密。
- 记录旧库来源命名空间、表行数与最早/最近入库时间。旧库只读保留，禁止原位替换；旧采集器的 SQLite、邮箱目录、UIDVALIDITY、游标、历史截止时间全部留档。
- 新库及文件放在部署 rsync 删除范围之外。建议 Linux 使用 /var/lib/recruiter-na/intake，Windows 使用受控绝对路径，禁止指向旧采集目录。该根含原始 EML、附件、检查点和不可变快照/事实 JSON。与数据库联合备份；工单 SQLite 单独一致性备份并验证 owner 及旧排名。
- 服务账号目录访问最小化，Linux 目录 0700、文件 0600，Windows 对应 ACL 仅授权运行账户及备份维护人员。禁止静态 Web 发布。配置文件及密码由受控秘密配置注入，启用传输与磁盘加密。

## 2. 安装与最小权限

使用仓库原依赖版本，在版本化应用目录安装 requirements.txt 中依赖。创建三个独立 MySQL 账户（具体账号和密码由 DBA 配置）：

| 用途 | 权限范围 |
| --- | --- |
| 迁移 | 专用 hr_recruiting（预发 hr_recruiting_staging），CREATE、ALTER、INDEX、REFERENCES、DROP、LOCK TABLES 及迁移所需读取；迁移完成回收权限 |
| 采集 | mailbox_sync_state、mailbox_uid_scan、mail_receive_log、mail_attachments 的 SELECT、INSERT、UPDATE |
| 解析 | 上述采集表必要 SELECT/UPDATE，positions、candidates、candidate_resume、applications 的 SELECT/INSERT/UPDATE |
| 招聘筛选与交付 | 新八表 SELECT，必要的锁定读权限按目标 MySQL 版本独立验证；旧库独立只读账户。禁止生产应用账号 DROP、DELETE 和旧库写入 |

实际代码会短事务及命名锁，DBA 需在和服务器相同的版本上演练上述授权。系统依赖、网关认证、真正解析服务与模型配置通过阶段联调验收后再开启，当前插件只允许本地模拟结构服务。

- 专用数据库名称 hr_recruiting（预发/测试使用 hr_recruiting_<后缀>）。环境变量 RN_MIGRATION_HOST/PORT/USER/PASSWORD 只用于迁移。
- Linux 示例（先填写安全配置）：`PYTHONPATH=runtime python -m rn.resume_intake.db.migration up hr_recruiting_staging`。Windows PowerShell 先设 `$env:PYTHONPATH='runtime'`，再执行相同 python 命令。
- 验证八张表、迁移版本 001、约束和索引。回退脚本只允许完全空且表结构标识匹配的初始库。已有数据通过保留库和切换读版本回退。
- 运行配置 RN_INTAKE_HOST/PORT/USER/PASSWORD/DATABASE/NAMESPACE、RESUME_INTAKE_STORAGE_DIR；每个进程分别配置，命名空间固定形如 intake/v1/staging。旧 MySQL 使用原 MYSQL_* 变量。新招聘源开关 RECRUITER_INTAKE_SCREENING_ENABLED 默认为 false，显式开启后不回退旧全库。
- RECRUITER_RESUME_SOURCE_ROOTS 为授权目录列表，Linux 用冒号、Windows 用分号。包括对应新存储根及核准的旧归档根。RECRUITER_RESUME_MAX_BYTES 依交付政策设置。
- 可选 RECRUITER_LEGACY_DELIVERY_MANIFEST 指向外部受控 JSON 数组。每条由已核验历史记录生成，包含 owner_staff_id、request_id、candidate_id、source_resume_ref（旧数字主键字符串）、source_namespace="legacy/mysql" 与 source_file_sha256（原件 64 位 SHA-256）。禁止仅从当前同名文件生成历史证明。缺证、冲突或损坏拒发，旧请求保留。

## 3. 启停、灰度与运维

1. 停止旧采集写入并记录冻结时间，备份、校验、恢复抽样后核对账号和目录。按批准的受控重扫或导入方案初始化，旧进度不可未经核验直接迁移。新库首次只回溯一个月，六个月岗位池覆盖不足需在 HR 确认前标明。
2. 配置隔离环境使用模拟邮箱和适配器，验证 `python -m rn.resume_intake --once --initialize-history`。真实邮箱首次执行需要另行授权；确认 Seen 状态与 UID 行为后才启用 `--watch`。RESUME_INTAKE_ENABLED 默认 false。
3. Linux 提供 deploy/recruiter-na-intake-mailbox.service、deploy/recruiter-na-intake-processing.service。复制到 /etc/systemd/system，按目标部署路径修订 ExecStart 与 ReadWritePaths；分别建立 /etc/recruiter-na/intake-mailbox.env 和 intake-processing.env。处理进程提供 RN_INTAKE_ADAPTER=获准的本地模块:工厂，环境中不复制邮件凭据。执行 systemctl daemon-reload，先单次采集初始化再分别 start、status，验收后由管理员 enable。主链现有 recruiter-na.service 需允许向受控快照目录写入。
4. Windows 在项目根目录设置 PYTHONPATH 后，分别启动 `python -m rn.resume_intake --watch` 和 `python -m rn.resume_intake.processing --adapter <本地模块:工厂>`。默认每个解析进程 2 Worker，OCR 并发 1、结构化并发 2，单进程部署；多进程必须另行设置总体配额。Windows 目录权限、符号链接和 OCR 运行方式与 Linux 不同。
5. 从核对清单确认有效投递，按岗位白名单和单一受控应用实例灰度。开启 RECRUITER_INTAKE_SCREENING_ENABLED=true 前确认实际岗位名称/别名映射、六个月覆盖与任务回切方案。主链支持明确指令“筛选近3个月”或“筛选全部简历”设置下一轮范围。旧任务保持原快照或可核验旧引用。
6. `python -m rn.resume_intake --ops status`、`--ops errors`、`--ops verify` 查询进度、错误和存储完整性。操作默认预览；实际执行时附 --apply --operator <代号> --reason <工单原因>。按 P2 报告使用 pause/resume/recover/backfill/retry/reparse/restore。处理器核对 `python -m rn.resume_intake.processing --reconcile <新本地JSON>`。不自动清理孤立文件，先排除共享引用及在途事务。
7. 向量索引使用新命名空间、resume_id 和 fact_sha256。现有 MaxP builder 可由 recruitment.build_intake_index 生成新格式，需要已授权的 embedding transport。缺索引、版本覆盖或指纹不完整时记录原因，整轮仅在原快照岗位内关键词召回。不得将旧 rn-vector-recall/2 直接配置为新库索引。

## 4. 监控和报警

| 指标 | 初始报警/核查建议 |
| --- | --- |
| 最后成功采集、扫描游标、下次轮询 | 超过两次计划轮询未成功或出现 QUARANTINED，检查 MySQL、网络与 UID 映射 |
| 邮件、附件队列及最大等待时间 | 连续增长或超时，检查依赖与处理能力，不增加未经批准的云端调用 |
| UNKNOWN/REVIEW_REQUIRED、REMOTE_UNKNOWN、重试耗尽 | 进入人工核对，未知外部派发结果不盲目重试 |
| 过期租约、心跳失败、MySQL 死锁/断连 | 检查实例和资源，验证旧令牌不可写 |
| 哈希不符、文件缺失、孤立候选、磁盘剩余空间 | 暂停新写或交付并按验证结果修复；不要自动删除 |
| 冻结岗位池人数、索引覆盖缺口、降级原因、召回时间 | 对照核对清单，核查新简历是否被漏选 |
| 单键、身份、领取任务和池查询 P95 | 参考 20/50/500 ms，对实际服务器用合成负载独立测量 |
| 外部解析/模型调用量和失败分类 | 由经批准的供应商适配器及服务器告警平台接入，按授权配额控制 |

现有报警信号为安全错误码、目录状态、回查清单及任务 recall 日志。未接入真实监控系统。指标阈值是上线建议，需按真实负载核实。

## 5. 回退与恢复演练

1. 暂停主链新筛选，停止邮箱和解析进程，记录最后提交的游标、运行中租约、目录状态及任务快照。不得清空新库或删历史。
2. 联合保全新 MySQL、原件目录、事实/快照及钉钉 SQLite；对备份执行只读校验。在新隔离 schema 及独立文件目录恢复验证，核对哈希、投递数及 owner 权限。
3. 如需回切旧读，设置 RECRUITER_INTAKE_SCREENING_ENABLED=false，保全新任务清单，旧历史已核验原件仍可通过受控旧读取路径。旧程序无法理解 intake-ref/1 时不得向其转派新任务交付。回退应用版本前先检查历史请求兼容性。
4. 应用回切到已记录的提交/部署包和环境配置版本，核对服务、进展、换批与选人。旧、新采集器不得同时写入，恢复写入前审计期间缺口及重复事件。
5. 新库再次启用需核实增量、文件完整性及旧任务快照读法。非空库不要执行 migration down；仅全空的迁移试验可回退 DDL。

生产服务器 263、数据库、模型、发布、备份恢复及 systemd 运行尚需上线前独立演练和批准。
