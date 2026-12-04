# No.N1 地址与导航契约

No.N1 以独立站点提供数字员工服务。DiOS 是通过 API/SDK 连接的执行与治理服务，两者分别部署。路由标识用户访问的资源或功能，不编码前端组件、登录角色或底座产品名称。

## 依据与约定

| 依据 | 应用 |
| --- | --- |
| [RFC 3986 §3、§6](https://www.rfc-editor.org/rfc/rfc3986.html) | 分清 authority、path、query、fragment；采用固定规范路径和明确别名，资源标识不随展示名称变化 |
| [RFC 9110 §9、§15](https://www.rfc-editor.org/rfc/rfc9110.html) | GET 只查询，写入采用现有 POST/PUT；鉴权、禁止操作、未知资源及版本冲突保留 HTTP 语义；迁移不改变写入方法 |
| [Microsoft REST API Guidelines](https://github.com/microsoft/api-guidelines/blob/vNext/azure/Guidelines.md) | 集合采用复数名词、标识稳定、兼容变化可追踪；借鉴命名惯例，不引入 Azure 专属协议 |
| [MDN History API](https://developer.mozilla.org/en-US/docs/Web/API/History_API/Working_with_the_History_API) | 同源 pushState/replaceState 与 popstate 配合；前进、后退、直达和刷新均使用同一页面路径 |

RFC 定义 URI/HTTP 语义；具体集合名称、版本前缀与页面组织是项目契约。页面和 API 分别登记，不把界面路径当作 REST 资源模型。

## 页面地址

| 规范路径 | 页面 | 数据来源 |
| --- | --- | --- |
| `/` | 工作总览 | No.N1 员工注册表和已持久化执行记录 |
| `/work` | 工作与成果 | 当前组织最近 100 条执行记录，含试运行、正式工作和观测时间 |
| `/employees` | 数字员工 | 真实档案、试运行、发布、正式工作、停用及历史 |
| `/organization` | 组织与成员 | 真实部门层级、成员、负责人 |
| `/approvals` | 审批与复核 | 保留入口，尚未接通业务 UI |
| `/workspaces` | 工作空间 | 保留入口，尚未开放切换 |
| `/knowledge` | 知识与记忆 | 保留入口，尚未接入服务 |
| `/studio` | Studio | 保留入口，尚未接入服务 |
| `/governance` | 运行与治理 | 保留入口，尚未接入服务 |

所有页面共用登录状态、组织上下文和导航。当前管理员与只读角色均可查看本组织；管理员可写入，服务端每次请求校验。角色不写入 URL，不提供角色预览切换。未开放页面只有明确占位提示，没有合成任务、人数、审批或完成量。

路径使用小写，非根路径尾斜杠规范化；未知页面显示不存在。筛选参数后续按页面契约定义，凭据始终在 Authorization 中传递。稳定员工 ID 与 Run ID 保持原值，展示名称和部门调整不重写历史标识。

## API 地址与兼容性

No.N1 的规范 API 根为 `/api/v1`，集合使用 `/departments`、`/members`、`/employees`，单项以原稳定 ID 定位。`GET /state` 是管理视图投影，汇集真实组织、员工及最近执行摘要；`work_total` 为全部执行记录数，列表最多 100 条。列表中的状态来自明确时间的最近观测，未观测记为 unconfirmed；刷新列表不自动调用模型或重新派发。

已有员工生命周期操作 `/employees/{id}/trial`、`/publish`、`/submit`、`/disable` 沿用 POST 命令接口；写入继续使用幂等键/预期版本和 E2AG。查询 Run 与成果仍验证员工关联及底座访问权。执行成功与业务人工验收是不同状态，本页不产生业务验收结论。

原 `/api/non1/*` 作为同一处理器的兼容别名保留。本次仅新增 `/api/v1/*`，不改变已有请求体、权限、幂等或错误语义。代理将 API 原样转发给独立 No.N1 服务，API 错误不会回退成 SPA HTML。DiOS API 地址由 No.N1 服务配置，浏览器不持有员工执行凭据。

## 旧地址与部署

旧 `/dios/#workforce/organization`、`/dios/#workforce/employees` 和 `/dios/#workbench/{employee|supervisor|admin}/{section}` 通过固定别名表进入规范页面。角色片段仅用于识别旧书签，不参与授权；演示角色或演示对象不迁移为真实权限或对象。fragment 不发送给服务器，因此由页面启动时使用 replaceState 规范化；不使用会丢失片段映射的服务器提前跳转。

No.N1 用 `npm run build:non1` 生成独立 `dist-non1`，入口不导入 DiOS Console、Chat 或旧合成工作台。`npm run dev:non1 -- --port 13592` 提供本地根路径入口。DiOS 原构建继续输出 `dist`、使用原 `/dios/` 配置。生产服务部署参考 [Nginx 配置](../../deploy/non1/nginx.conf)：页面深链接返回入口 HTML，未知路径 404，API 反向代理到独立服务。HTTPS、域名和凭据由具体部署配置。

后续增加或废弃地址时，同步修改路由表、兼容映射、部署配置、测试与本契约；涉及外部调用者的破坏性变更另行版本化。当前兼容别名未设移除日期。
