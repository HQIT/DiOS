# DiOS Service 与 DeepAgents 的单轮转换

## 协议选择与职责边界

DiOS 使用 A2A 处理智能体间协作，使用 MCP 连接工具与资源。
在应用后端与 Service 之间，[AG-UI](https://docs.ag-ui.com/concepts/events) 用统一事件描述一轮交互中的消息、工具调用和运行状态。
[Microsoft Agent Framework](https://learn.microsoft.com/en-us/agent-framework/integrations/by-component/ui/ag-ui/)
和 [Pydantic AI](https://pydantic.dev/docs/ai/integrations/ui/ag-ui/) 均提供官方集成。

DeepAgents 镜像在 Chat Completions 之外用自定义事件报告工具执行结果。
例如，AG-UI 的 `TOOL_CALL_END` 表示参数已发送完毕，镜像的 `tool_call_end` 则携带执行结果，
应映射为 `TOOL_CALL_RESULT`。将这类差异留在 DiOS 适配器中，应用就能复用同一套事件处理逻辑。

本模块只做单轮转换，沿用原 DiAgent 镜像的 `POST /v1/chat/completions`。
调用方负责网络请求和持久化。现有应用路由、A2A 和 Task 均不变。

## 回放一轮

在 backend 目录安装 requirements.txt 后运行
`python -m unittest tests.test_service_protocol tests.test_service_deepagents`。

应用输入示例

```json
{"threadId":"conversation","runId":"run","messages":[{"id":"m1","role":"user","content":"查询 SP-193"}],"tools":[],"state":{},"context":[],"forwardedProps":{}}
```

平台传入已绑定模型 qwen 和获权工具 lookup。适配器只取一次文本历史，不传镜像 session_id。
镜像收到的请求如下。

```json
{"model":"qwen","messages":[{"role":"user","content":"查询 SP-193"}],"stream":true,"tool_selection":{"tool_ids":["lookup"]}}
```

调用方每轮创建一个 DeepAgentsTurn，调用 start，逐个传入完整 SSE 的 event 和 data，
最后调用 finish。连接断开时也要收尾，不自动重发。

| 原生帧 | 输出 |
|---|---|
| tool_call_start | TOOL_CALL_START、ARGS、END，参数发送完毕 |
| tool_call_end | TOOL_CALL_RESULT，按工具调用 ID 关联 |
| delta.content | TEXT_MESSAGE_START、CONTENT、END |
| stop 和 [DONE] | 有非空回答且没有未完成工具才发 RUN_FINISHED |
| 错误、空答或断流 | RUN_ERROR 一次。断开不代表后台已取消 |

仅支持普通文本会话。客户端不能增加模型、工具或凭据。原镜像 5e22fb3 最多返回工具输出的前 500 字符，
展示结果不能代替业务回执。待审批输出以 APPROVAL_REQUIRED 结束，不能据此认定工具执行成功。
