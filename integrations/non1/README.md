# No.N+1 与 DiOS 联合验证

本目录由 DiOS 维护真实执行与 E2AG 的白盒联合测试。被测 No.N+1 使用已安装的应用包；DiOS 生产运行不依赖这些应用包，也不加载本目录。

No.N+1 自主管理业务模型、应用服务和业务单元测试。这里验证公开调用进入 DiOS 后的准入、隔离、撤权、执行、成果接受及恢复行为；测试中的内部状态断言属于 DiOS。客户流程与工作流引擎保持外部。

## 运行

在 DiOS 仓库的独立测试环境执行：

```sh
pip install -r backend/requirements.txt ./sdk/python
pip install -r integrations/non1/requirements.txt
python scripts/qualify_non1_joint.py --suite workforce-registry --output workspace/non1-workforce
python scripts/qualify_non1_joint.py --suite directory-bridge --output workspace/non1-directory
```

`--test 模块.类.方法` 选择变更点。`--native-image 已有镜像` 启用原有容器/多进程联合用例；默认不会运行它们。手动 CI 位于 `.github/workflows/non1-joint.yml`，固定 No.N+1 应用包的 Git 修订，不需要 No.N+1 源码目录或私有数据库。

联验安装版本以 requirements.txt 为准，固定到包含工作与审批接口的 No.N+1 #24 合并提交 e211821c。coverage-map.json 的 source_revision 仅标识原测试来源。evidence 中的结果对应原运行环境。

## 用例所有权

[覆盖映射](coverage-map.json)记录原 No.N+1 提交、原位置、目标位置及测试方法 AST 摘要。140 个原应用测试方法中，75 个业务/协议测试留在 No.N+1，65 个联合测试归 DiOS；迁移校验确认测试方法内容保持一致。原生容器的两个显式 `check_*` 入口和原 DiOS `test_principal_updates` 用例继续保留。

为联合验证保留的 Client、输入样例、setUp/tearDown 等帮助代码是本地测试夹具。重复的业务 `test_*` 方法已从这些夹具中移除，业务规则的正式测试在 No.N+1 独立演进。应用包升级需针对变化的接口和相应用例验证，不要求双方领域文件逐字一致。

验证结果分别记录应用测试、DiOS 内部联合验证和独立服务的 API/SDK 联验。测试替身不提供真实 E2AG 生效证明。

本次迁移仅执行受影响的两项真实 E2AG 撤权用例：[员工撤权](evidence/workforce-20261205.json)、[目录停用/重放/再启用](evidence/directory-20261205.json)。其余迁移用例完成加载与方法内容映射检查，未重复运行全套回归。

## 客户应用人工审批接口联验

`qualify_human_approval.py --output result.json` 使用已安装的 No.N+1 包，启动隔离 TCP 服务及真实 Worker Unix 工具通道。复用 FilePrincipals、FileApprovers 与 E2AG，覆盖批准后 MCP 执行一次、重复回复、拒绝、撤权、参数/会话变化和员工身份拒绝。凭据临时生成，客户配置与身份服务保持原状。

[联验结果](evidence/human-approval-api-20261205.json)。No.N+1 PR #24；不执行模型或完整原生 Worker 回归。
