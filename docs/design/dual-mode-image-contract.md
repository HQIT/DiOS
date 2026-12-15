# DS · 同一镜像的 Task 和 Service 接口样例

2026-12-15 · 待评审 · 关联 #30、#34、#56。适用基线 `d659f17d9cb7149f0f2fae56586e3c4e4acfbb85`。执行模块负责 Worker 契约，镜像维护者负责两条启动命令与模型适配。接口和独立安全评审待认领，未作发布接受。

## 问题与验收目标

镜像开发者可以用[固定输入和输出](../../examples/runtime/dual-mode/)分别检查一次受管任务与一轮流式回复。两个入口应能以不同命令启动同一个不可变镜像。本文的单仓检查可在没有候选镜像时运行，覆盖协议边界。镜像摘要、原生进程、模型连接及实际资源授权需要另行验证。

## 范围与责任

[生命周期](worker-execution-10-30.md)仍由平台管理。Task 沿用 [JSONL 桥](../../backend/app/runtime/bridge.py)和[公开 SDK](../../sdk/python/src/dios_sdk/)。Service 沿用[健康检查](../../backend/app/services/agent_runtime.py#L70-L82)，新增样例使用 [AG-UI 输入](https://docs.ag-ui.com/concepts/agents)与[事件](https://docs.ag-ui.com/concepts/events)。`/v1/runs` 是样例 HTTP 路径，AG-UI 未规定本平台的路由。现有托管调用方未切换到该路由。

## 设计

```mermaid
sequenceDiagram
    participant W as Worker
    participant T as 镜像 Task 进程
    participant C as 客户端
    participant S as 镜像 Service 进程
    W->>T: 环境变量与只读挂载
    T-->>W: session
    opt 请求受控工具
        T->>W: SDK ready 和 MCP 调用
        W-->>T: 经授权的结果或拒绝
    end
    T-->>W: output、usage、result 或 error
    W->>W: 核验退出和成果
    C->>S: GET /health
    S-->>C: HTTP 200
    C->>S: POST /v1/runs
    S-->>C: SSE 增量和单一终态
```

### Task

1. [Console](../../backend/app/services/task_console.py#L271)把目标与登记输入组合成 `{goal, sample}`。[Worker](../../backend/app/runtime/worker.py#L197-L201)注入 `DIOS_RUN_ID`、`DIOS_ATTEMPT_ID` 和 `DIOS_WORK_INPUT`。用 `dios_sdk.work_input()` 读取 [task.json](../../examples/runtime/dual-mode/task.json) 结构的 JSON 对象，上限 16 KiB。保留完整 sample，具体字段取决于输入登记。仅传 prompt 属于镜像自己的直接调用方式。
2. 以 UTF-8 逐行写入 stdout 并刷新，单行上限 65,536 字节，最后一行也要换行。日志写 stderr。[成功流](../../examples/runtime/dual-mode/task.jsonl)先声明唯一 session，随后可有 output 和 usage，最后一个 result。usage 的 kind、quality、sequence 和 values 遵循[计量校验](../../backend/app/runtime/usage.py)。样例计数为合成值。
3. usage 和 result 的 session_id 必须一致。result 内 summary 为非空文本，evidence 至少一条非空字符串。错会话、空证据、缺终止换行、重复终态和终态后输出均不能视为成功。错误用 `{"type":"error","code":"AGENT_EXECUTION_REJECTED"}` 等[已登记代码](../../backend/app/runtime/faults.py)，进程非零退出。默认策略下非零退出即使带完整结果也失败，另见[显式恢复策略](fault-recovery-30.md)。

### Service

端口 8000 的 `GET /health` 只验证 HTTP 200。向 `POST /v1/runs` 发送 [service.json](../../examples/runtime/dual-mode/service.json)，媒体类型为 `application/json`，请求 `text/event-stream`。样例仅处理该合成轮次，不创建 Worker Run。

| 情况 | 预期行为 |
|---|---|
| 正常 | [RUN_STARTED → 文本起始、两段增量、结束 → RUN_FINISHED](../../examples/runtime/dual-mode/service.events.json)。首尾 threadId、runId 对应请求，文本使用同一 messageId，拼接为 `sample-1: OK` |
| 缺 runId，或传入不受支持的模型覆盖 | HTTP 400，返回 `{"error":"invalid_request"}`，不开流 |
| 已开流后失败 | [RUN_ERROR](../../examples/runtime/dual-mode/service_error.events.json) 终止，无 RUN_FINISHED |
| 客户端断流 | 停止发送，不从部分增量推断完成。样例仅验证 ASGI 写入失败后的行为 |

## 权限与数据

Task 工具通道要求 E2AG、Linux、本地 Docker 适配器和非零数字 UID。配置 `tool_channel.tools` 将 `tool-a` 映射到受信目录的工具 ID。镜像先输出 session，再通过 Worker 提供的 `DIOS_TOOL_SOCKET` 调用 `ToolChannelClient.ready(session_id)`。由 [WorkerMcpBridge](../../sdk/python/src/dios_sdk/mcp.py) 完成 initialize、initialized 通知、tools/list 和 tools/call。调用参数为 `{"query":"sample-1"}`。决策由独立审批人作出。若必须用工具形成证据，提交结果前调用下列 SDK 方法。

```python
await client.request("verify_required", {
    "requirements": [{"tool": "tool-a", "arguments": {"query": "sample-1"}}]
})
```

[Worker](../../backend/app/runtime/worker_tool_channel.py#L260-L277)按 Attempt、会话、工具和参数摘要核对成功记录。MCP 的 isError、拒绝或缺回执均不能作为成功证据。样例的 result 字符串只用于演示格式。模型和 Skill 的可信配置由部署注入，密钥走授权的 Secret 挂载。不得从来访消息接收执行身份、凭据和工具端点。Service 的共享实例不能借用其他任务的套接字。

## 一致性、部署与决策

执行重试和结果接受沿用 Worker 的租约及恢复策略。SDK 使用同一调用键推进等待中的工具，结果未知时先对账。Service 中断后调用方不能假设服务器已取消模型或回滚工具。本样例没有持久化、自动重试或共享会话授权。两个入口分别使用现有协议，避免给 JSONL 桥增加聊天状态。所有新增依赖均限样例环境，移除样例即可回退，无数据库迁移、生产配置或默认路由变化。

## 验收与交付

在独立 Python 3.12 环境从仓库根目录执行。Task 完整套件需 Linux 的 Unix 对端凭据，其他平台会跳过三个套接字用例。Service 的 AG-UI 依赖仅供样例使用。

```sh
python -m pip install -r backend/requirements.txt ./sdk/python
DIOS_WORK_INPUT="$(cat examples/runtime/dual-mode/task.json)" python examples/runtime/dual-mode/task_sample.py
(cd backend && PYTHONPATH=tests:../sdk/python/src python -m unittest -v \
  test_dual_mode_task test_runtime_worker.BridgeTests test_runtime_worker_tool_channel)
python -m pip install ag-ui-protocol==1.0.0
python examples/runtime/dual-mode/check_service.py -v
python examples/runtime/dual-mode/service_sample.py
```

另开终端，从仓库根目录请求合成服务。默认服务只返回成功样例。错误流由 `check_service.py` 使用 `create(failure=True)` 测试。

```sh
curl -i http://127.0.0.1:8000/health
curl -iN -H 'Content-Type: application/json' -H 'Accept: text/event-stream' \
  --data-binary @examples/runtime/dual-mode/service.json http://127.0.0.1:8000/v1/runs
```

| 工程复测 | 观察与边界 |
|---|---|
| [Task 回放](evidence/dual-mode-20261215/task.json) | [合成回放入口](../../examples/runtime/dual-mode/task_sample.py)只接受固定输入。原始样例退出 0，桥接成功。输入 `{}` 返回 RESULT_FORMAT_INVALID 并退出 1。此回放不调用模型或工具 |
| [Task 日志](evidence/dual-mode-20261215/contract.log) | Linux arm64、Python 3.12.16，17 项通过。新增 6 项。进程为 FakeAdapter，工具使用真实 SDK、Unix 套接字和 E2AG，末端为 RecordingTransport |
| [Service 日志](evidence/dual-mode-20261215/service.log) | Python 3.12.14、ag-ui-protocol 1.0.0、FastAPI 0.168.1、Starlette 1.10.0，5 项通过。单轮测试服务，断连为注入 BrokenPipeError |
| [回环 HTTP](evidence/dual-mode-20261215/http.json) | 另以 Uvicorn 和托管健康检查复核本地样例，保存请求、成功流、非法输入及故障流。未调用外部模型 |

## 风险与评审记录

镜像维护者仍需在同一摘要上验证真实命令、网络、工具与断流清理。平台安全评审需单独确认共享实例的逐轮授权和凭据隔离。工程复测没有授予生产准入，也未签署产品接受。[文件摘要](evidence/dual-mode-20261215/sha256.txt)按证据目录的相对路径记录。
