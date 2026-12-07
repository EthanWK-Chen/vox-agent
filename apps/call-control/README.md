# 通话控制服务（call-control）

负责发起外呼会话。`POST /api/calls/start` 创建 LiveKit 房间、写入话术、保存通话记录，并返回 `roomName`、`token` 和 `livekitUrl`。

Java 根包为 `callcontrol`。模块按 DDD 四层组织。

| 包（层） | 职责 |
|---|---|
| `interfaces` | 接收外部 HTTP 请求，完成 DTO 与领域参数的转换，调用应用用例。 |
| `application` | 编排发起通话用例，定义媒体房间和通话记录端口。 |
| `domain` | 定义通话会话、房间标识和话术回退规则。 |
| `infrastructure` | 实现 LiveKit 房间与 Token 适配器、MySQL 通话记录仓储。 |

> 仓库根目录的 `infra/` 负责本地容器化运行环境编排；本模块内的 `infrastructure` 包负责业务代码对外部基础设施的技术适配。

## 本地启动

在仓库根目录按 [根 README](../../README.md#本地开发环境) 准备 `.env`。`make call-control` 会等基础容器通过健康检查，再用 Maven 和 JDK 17 前台启动服务。服务从根目录读取 `.env` 中的 `KEY=value` 配置，也接受同名进程环境变量。按 `Ctrl+C` 停止 Java 服务。

房间号 `call-<雪花 ID>` 与呼叫方身份 `caller-<雪花 ID>` 共用一个十进制标识。`CALL_CONTROL_WORKER_ID` 默认是 `0`。多个实例共用 MySQL 或 LiveKit 时，为每个实例配置固定且不同的节点编号，范围为 `0` 到 `1023`。

仓库位于 Windows 磁盘时，可以从 PowerShell 7 使用 WSL 的 GNU Make。此入口使用 Windows 上的 PowerShell 7、Maven 和 JDK 17 运行 Java 服务：

```powershell
wsl.exe -d Ubuntu-22.04 -- make call-control
```

如果 Windows JDK 17 安装在其他位置，可以给 `make` 传入 `CALL_CONTROL_JAVA_HOME`。

如果使用 Windows 本机的 GNU Make 和 Maven，先将当前会话切换到 JDK 17：

```powershell
$env:JAVA_HOME = 'C:\Program Files\Java\jdk-17'
$env:Path = "$env:JAVA_HOME\bin;$env:Path"
make call-control
```

Flyway 启动时会创建 `call_record` 表。在另一个 PowerShell 窗口可验证默认话术和自定义话术。

```powershell
$startCallUrl = 'http://127.0.0.1:8080/api/calls/start'
Invoke-RestMethod -Method Post -Uri $startCallUrl -ContentType 'application/json'

$script = @{ systemPrompt = '用简洁的中文回答'; greeting = '您好，欢迎通话。' } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri $startCallUrl -ContentType 'application/json; charset=utf-8' -Body $script
```

在仓库根目录运行 `mvn -f apps/call-control/pom.xml test` 执行模块测试。
