# No.N1 组织与数字员工管理

No.N1 管理部门、真人成员、岗位模板、数字员工和业务历史；DiOS 提供独立执行身份、E2AG 工作授权、Worker、会话与成果。首版提供单组织的受信任管理入口，管理员可以写入，只读角色可以查看该组织数据。

## 标准与成熟实践

| 依据 | 本次采用 | 适用范围 |
| --- | --- | --- |
| [SCIM RFC 7643 §3.1、§4.1、§4.3](https://www.rfc-editor.org/rfc/rfc7643.html) | 稳定 ID、真人成员与服务身份分离、部门和负责人引用 | 本地业务模型；现有 directory-bridge 负责 SCIM 用户/组同步。此 API 不声明为 SCIM 服务端 |
| [飞书部门资源模型](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/contact-v3/department) | 父部门、负责人、独立部门标识 | 部门形成无环层级，负责人指向现有真人成员 |
| [Copilot Studio 发布生命周期](https://learn.microsoft.com/en-us/microsoft-copilot-studio/publication-fundamentals-publish-channels) | 配置、试运行、发布与使用分开；固定发布修订 | 员工草稿试运行成功且成果核验后启用 |
| 既有 DiOS 版本、幂等与 E2AG 契约 | 预期版本校验、原请求重试、独占主体、执行与结果边界撤权 | 复用 SDK、员工注册表和公开管理 CLI |

部门层级表示管理归属。运行权限由显式策略决定；部门关系不自动授予运行或成果读取权。真人成员档案与登录账号分开：本期凭据对应受信任管理员/只读操作者，成员记录用于部门负责人和数字员工责任归属。真实 SSO、外部部门目录和细粒度业务角色沿 #36 后续联验。

## 用户路径

```mermaid
flowchart LR
  O[创建部门与真人负责人] --> E[岗位模板创建员工草稿]
  E --> T[独立身份提交试运行]
  T --> D[DiOS E2AG 与真实 Worker]
  D --> V[校验结果状态与成果摘要]
  V --> P[启用固定员工修订]
  P --> W[发起工作与查看成果]
  W --> S[停用并撤销执行授权]
  S --> H[保留组织引用与历史观测]
```

组织管理支持部门新增、名称/层级/负责人修改及停用；成员支持新增、部门调动及停用。部门循环、过期版本和仍有有效引用的停用请求被拒绝。数字员工创建使用稳定请求键，重复提交返回原员工；注册后关联中断可用原请求恢复。已绑定执行身份不会再分配给另一员工。

每个岗位模板固定已有执行配置及其指纹。浏览器提交业务字段与登记输入，不能传入命令、Token 文件或任意执行端点。管理员在服务配置中预置员工专属身份及模板；凭据始终保留在服务端。无可用身份时页面明确提示管理员补充。

试运行单独记账，绑定员工草稿修订和稳定请求键。发布要求最近一次当前修订试运行成功，全部成果通过 SDK 的长度及 SHA-256 验证，并再次检查身份、配置指纹、E2AG 和版本兼容。正式任务沿用 Registry.submit 的持久提交账本。查询失败不重新派发。

停用由已有 Registry.disable → Admin → DiOS identity-update 实施。回执不确定时保留 disabling，可重试对账；历史观测保留时间，停用后查看的是已保存的观测，不能冒充实时状态。

## 接口与独立部署

| No.N1 接口 | 行为 |
| --- | --- |
| GET /api/non1/state | 当前组织、部门、成员、员工、模板与未分配执行身份 |
| POST /departments、PUT /departments/{id} | 新增/更新部门；更新携带 expected_version |
| POST /members、PUT /members/{id} | 新增/更新真人成员 |
| POST /employees | 以 key、模板、部门、负责人和独立执行身份建档 |
| GET /employees/{id}、GET /employees/{id}/inputs | 历史与可用登记输入 |
| POST /employees/{id}/trial、/publish、/submit、/disable | 试运行、启用、工作提交、停用 |
| GET /employees/{id}/runs/{run_id} | 验证员工与 Run 关联后查询与校验成果 |

表中简写路径均以 /api/non1 为前缀。所有请求须鉴权；写入须管理员角色、JSON 内容及允许的浏览器来源。请求体限制 64 KiB，响应 no-store。操作记录操作者和资源；账号凭据不进入浏览器或日志。当前服务单进程串行管理写入，持有注册表独占锁；与 CLI 同时写入时明确返回不可用，调用方稍后重试。

管理服务位于独立 `dios-workforce-registry[web]` 包，仅依赖公开 SDK 和管理 CLI。新增业务表使用 `non1_` 前缀，复用上层平台状态目录，保留已有员工、WorkItem 与 Runtime 数据。前端工程共用组件，`#workforce/organization`、`#workforce/employees` 为真实管理入口，`#workbench/...` 为合成场景演示。

## 本期边界与验收

首批覆盖本地组织、单一主部门归属、真人负责人、固定岗位模板、预置执行身份、试运行/发布/正式工作/停用。组织目录同步仍采用已有桥接包；自动开通账号、SSO、跨部门细粒度业务权限、岗位模板编辑器及更多 Harness 不在此切片扩项。

验收包括 API 鉴权与只读角色、来源/体积限制、部门循环与版本冲突、有效引用保护、幂等创建及任务、重启连续性、跨员工 Run 拒绝、成果损坏不发布、进行中撤权、真实容器 PID/会话/成果和浏览器全路径。确定性进程用于执行治理验证，不作为模型任务质量证据。
