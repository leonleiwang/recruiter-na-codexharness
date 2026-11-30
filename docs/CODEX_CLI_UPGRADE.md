# 招聘娜 Codex CLI 升级

业务发布版本与 CLI 版本分别维护。以当前发布分支为源代码基线。安装包版本由 `config/CODEX_VERSION` 固定。

## 并行安装

在 Linux 上以 root 身份把对应版本安装到独立、由 root 管理的目录。新安装脚本使用同一路径规范。

```bash
pin=$(cat config/CODEX_VERSION)
prefix=/opt/recruiter-na-codex-cli/$pin
sudo install -d -m 0755 "$prefix"
sudo npm install --prefix "$prefix" --no-audit --no-fund --ignore-scripts --save-exact "@openai/codex@$pin"
codex_bin=$prefix/node_modules/.bin/codex
"$codex_bin" --version
```

在启用 Ubuntu/AppArmor 非特权用户命名空间限制的主机上，如果新二进制的沙箱预检失败，可使用精确路径规则。按版本命名保留旧规则，以支持回滚。

```bash
sudo env CODEX_BIN="$codex_bin" CODEX_APPARMOR_PROFILE="recruiter-na-codex-cli-$pin" bash deploy/install-codex-apparmor-profile.sh
```

用招聘服务账号及隔离的测试目录依次验证沙箱命令、现用模型配置的无工具回复、沙箱内无副作用的工具运行。核对 `codex exec --json` 的最终消息和完结事件。

## 切换与回滚

使用最终生效的 `EnvironmentFile` 覆盖项，仅设置招聘娜服务的 `CODEX_BIN`。保留原服务配置和旧程序。重载 systemd 后重启招聘娜，核对新进程的实际二进制、启动日志、钉钉 Stream 连接和同机服务状态。聊天链路验收使用已授权的测试会话。

回滚时撤销本次指定的 `EnvironmentFile` 覆盖并重启招聘娜。旧版路径由原服务配置恢复。保留招聘需求库、原始简历、服务数据目录及下载网关。
