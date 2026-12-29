# Runtime 独立主体与对象访问

2026-11-24 · #33 / #35 / #38 · AUTHZ-1.0.0 的首个多主体实现

DiOS 使用可信认证上下文确定 subject、actor、issuer、audience、scope 与主体修订。企业、部门、项目和岗位由上层管理；提交载荷中的同名字段不产生权限。

## 接入与数据边界

FilePrincipals 实现 PrincipalProvider 的 authenticate/current 契约。管理员在工作策略中登记 identity_catalog 的绝对路径；目录含可信 issuer、固定 audience=dios-runtime 和独立主体。令牌采用 256 位随机值，目录只存 SHA256、启停、not_before 与 expires_at。每次请求重新校验，轮换令牌保持主体及任务身份。OIDC/企业 SSO Provider、自动签发与密钥托管仍由 #33 接续。

现有 DIOS_ACCESS_TOKEN 用于旧管理接口；独立应用使用自己的令牌。生产部署仍须配置管理令牌以保护旧控制面。普通操作员在任务 API 中只看历史操作员任务，新主体任务无默认管理员内容读取权。Worker 继续使用既有执行/机器身份，应用令牌不会送入 Worker 或模型。

主体目录中的 profiles 声明可提交的配置、允许的 API 动作和调用者权限完整元组。提交同时要求 run.submit 和 run.read，以便调用方观察已接收任务。E2AG 将调用者权限与配置中的 caller 层取交集，再执行既有 service/workload/resource 交集。工作主体、期限与权限在准入时冻结；续期、工具预检、原生工具通道、远程凭据和结果接收重新校验当前主体。主体失效一经工作验证器观察，原工作与 Grant 持久撤销，重新启用主体不能复活旧授权。

逻辑任务幂等键按 issuer、主体 ID 和原始键分区。不同主体使用同一键得到不同任务；重试和令牌轮换保留原任务。目录修订及授权变化继续遵循原有内容冲突与重新准入规则。

### 在主体授权内轮换短令牌

适用于 Linux 上使用本地文件令牌的服务主体。授权管理员管理主体、有效期和权限，使用方只读取自己的私有令牌文件。用户登录、Worker 身份、上游 OAuth 凭据和主体管理账户各自沿用原流程。

在后端工作目录以目录所有者运行。文件使用绝对路径，令牌文件权限为 0600，所在目录仅信任所有者写入。以下示例每枚令牌最长一小时，提前十分钟登记新令牌。新旧令牌交接时，旧令牌仍按原期限失效。新令牌受主体期限限制。

~~~bash
python -m app.runtime.cli --scope "$SCOPE" identity-rotate-token \
  --catalog "$CATALOG" --issuer "$ISSUER" --principal "$PRINCIPAL" \
  --revision "$REVISION" --token-file "$TOKEN_FILE" --ttl 3600 --renew-before 600
~~~

命令与授权变更共用目录写锁。核对身份、授权修订及当前文件摘要后，先登记新摘要，再原子替换令牌文件。授权修订、已受理工作、委派及对象访问范围保持不变。只返回轮换结果、主体标识、修订和两类到期时间。窗口外重复调用无写入。轮换窗口须小于令牌寿命的一半，调度间隔应给失败重试留出时间。

**定时运行**  将 [service](../../deploy/linux/dios-principal-rotate@.service) 的 `@BACKEND@` 和 `@PYTHON@` 分别替换为可信后端目录和解释器绝对路径，与 [timer](../../deploy/linux/dios-principal-rotate@.timer) 一起安装至目录所有者的用户单元目录。按主体建立权限 0600 的 `~/.config/dios/rotation/实例名.env`，逐行配置 SCOPE、CATALOG、ISSUER、PRINCIPAL、REVISION、TOKEN_FILE、TTL 和 RENEW_BEFORE，令牌值只保存在 TOKEN_FILE 所指的文件。执行 `systemctl --user daemon-reload` 和 `systemctl --user enable --now dios-principal-rotate@实例名.timer`。需要无人值守时确保用户服务管理器持续运行。

定时器每五分钟检查一次，恢复运行后补查。模板显式允许受信运维进程用 `--replace-expired` 替换错过窗口的旧令牌，旧值仍然失效。主体或令牌停用、摘要不匹配、授权修订变化、主体过期均拒绝签发。授权变更须独立走 `identity-update`，确认新修订后再更新实例配置。发现令牌泄露立即按原撤权流程处置。资料授权单独审核。到期排查可比较服务日志中的 expires_at 与 `principal_expires_at`。

参考 [RFC 6750 §5.2](https://www.rfc-editor.org/rfc/rfc6750#section-5.2) 的短期令牌建议及 [systemd.timer](https://man7.org/linux/man-pages/man5/systemd.timer.5.html) 的日历补执行语义。

## API、CLI、SDK 和 Console

GET /api/os/runtime/identity 返回安全的主体引用与 API 动作，不返回令牌摘要、凭据、命令或权限文件。API 使用 Bearer 或 X-DiOS-Access-Token；CLI 使用既有凭据配置，dios task identity 查询当前身份；SDK 0.1.1 提供 TaskClient.identity()。

任务列表在数据库查询中执行归属和显式分享过滤，再分页；详情、会话投影、取消、撤销、工具记录、预览与实际下载执行相同对象关联检查。未授权对象与未知对象均返回 404。相同内容摘要的产物仍按 Run/Artifact 关联授权，存储去重不合并访问权限。大文件每个输出块重新验证当前读取权限。

Console 通过主体身份登录任务页，按返回的 access 动作显示取消、撤销、工具审批和下载操作；主体入口不请求全局 Worker 状态。自动工具派发由受控 Worker 完成。独立审批须同时有对象审批权限及匹配已认证 subject 的独立审批凭据，并继续执行 E2AG 自审批拒绝。

## 目录格式

主体：id 为 principals 的键；记录 subject、actor、scope、enabled、revision、expires_at、tokens、profiles、objects。profiles 的每项包含 actions 与 permissions；permissions 使用 AUTHZ 完整元组。

```json
{
  "version": 1,
  "issuer": "trusted:development",
  "audience": "dios-runtime",
  "principals": {
    "application-a": {
      "subject": "principal:a", "actor": "service:a", "scope": "deployment-scope",
      "enabled": true, "revision": 1, "expires_at": 1900000000,
      "tokens": [{"sha256": "<SHA256 of a generated token>", "enabled": true,
                  "not_before": 1800000000, "expires_at": 1800003600}],
      "profiles": {"registered-profile": {"actions": ["run.submit", "run.read", "artifact.read"],
                                          "permissions": []}},
      "objects": {}
    }
  }
}
```

示例占位摘要和空权限须替换为实际配置。目录最多 256 KiB、256 个主体、每主体 8 个轮换令牌。管理员以原子文件替换更新，文件限制为管理进程可读写。启停和作用域变化立即作用于后续 API/执行预检；revision 增长使旧执行绑定失效。

objects 当前按 Run ID 显式配置 run.read、artifact.read、tool.read、tool.approve；撤回后后续请求与下载块被拒绝。单产物独立分享、持久 ACL 管理 API、三层受控委派及上游撤销事件传播属于后续 #35/#38，当前不宣称其完整验收。源系统的资料授权仍由 Provider 约束；应用获得某配置的使用权不等于已完成企业源 ACL 映射。

## 授权一致性补强状态

事务化授权原型已移出运行源码，保存在本地 workspace/authority-prototype-20261124，待按 [成熟方案优先评审](e2ag-mature-solutions-20261124.md) 确定实现。当前开发环境仍使用文件 Provider；文件重检不提供检查与签发之间的原子性保证。

## 验证

[工程证据](evidence/runtime-principals-20261124.json) 包括中间件下的跨主体任务隔离、同摘要跨关联读取拒绝、只读分享无法取消、轮换、期限/受众/作用域拒绝、在途撤销及结果拒收、下载中撤销、真实独立 Worker/E2AG 与浏览器入口。真实企业 SSO 和物理双主机资格继续按 #33/#58 验收。

## OAuth 来源接入

目录可增加可信 OAuth Provider 和版本化来源引用，令牌状态通过 Authlib/RFC 7662 验证并关联 E2AG 工作授权。源令牌、客户端密钥及文件路径不进入任务载荷，来源配置和版本变化使旧执行绑定失效。详见[来源授权配置及证据](runtime-oauth-source-33.md)。

### 同目录用途隔离与升级

首次登记前停写，逐一核实所有 API、CLI、同步任务和轮换定时器已升级，再允许发布扩展行。旧版遇到未知字段会拒读整个目录。
无用途标记保留原行为。专用行持久记录 `purpose`（`operator` 或 `application`）、唯一首登键摘要 `registration_key`、请求摘要 `registration_request` 和不可复用的历史摘要列表 `retired`。
专用人员目前仅支持空权，应用最多一项单目标连接授权。两者均不通过通用认证、旧应用接入、启停、投影、更新或轮换。
仅保留一个令牌槽，空权、过期或禁用时仍隔离摘要。换代必须保留旧摘要并增加修订号，空间不足停发。
禁止覆盖式同步、脱标、删历史或还原旧资格。回退先冻结专用写入及在途请求，保留兼容读端和撤权事实，隔离专用数据后方可恢复普通业务。
