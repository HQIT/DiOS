# No.N+1 与 DiOS 联合验证归档

[DiOS #65](https://github.com/HQIT/DiOS/pull/65) 按断言归属拆分。DiOS 的开发、测试和运行均不要求安装 No.N+1。仅跨系统验证需要隔离环境以及固定版本的应用包。

| 范围 | 维护与复查入口 |
| --- | --- |
| 18 项应用规则 | [No.N1 #38](https://github.com/HQIT/No.N1/pull/38) 的组织生命周期、兼任、员工准备、岗位与模板、批量创建。使用应用已有独立测试入口。 |
| 47 项联合场景 | 本归档保留目录 6 项、员工及工作 40 项、原生容器 1 项。测试夹具访问内部状态，产品代码只通过公开契约互联。 |
| Worker 拒绝 | [DiOS #70](https://github.com/HQIT/DiOS/pull/70) 独立验证拒绝后工具未执行且无成功证据。 |

[逐项索引](evidence/ownership-65.tsv) 中的编号、套件、测试选择器和行号用于按变更选跑。No.N1 行号对应 [bf038138](https://github.com/HQIT/No.N1/tree/bf03813852bb4fb99fcbcb767236f3f43a6145e2/applications/workforce-registry/tests)。[历史映射](coverage-map.json) 中的 75/65 和摘要对应[原始测试](https://github.com/HQIT/DiOS/tree/faf0c7fb5fe6741f12dc4fa85a29c3614d18af0f/integrations/non1)，只用于追溯。联验应用包固定在已包含审批接口的 No.N1 657d01f，独立应用用例随后进入 #38。

## 按场景复查

在已检出 DiOS 的 Linux 环境，使用独立临时目录与 Python 3.12。以下命令只提取指定的历史夹具和验证入口。运行基线为 DiOS 集成提交 52271eb6，SDK 0.1.23。

```bash
set -eo pipefail
git fetch origin refs/pull/65/head
archive=$(git rev-parse FETCH_HEAD)
runtime=52271eb6df9ac279958068665b958a2659589f7e
git fetch origin "$runtime"
sandbox=$(mktemp -d)
git archive "$runtime" backend examples scripts applications/static-review sdk/python | tar -x -C "$sandbox"
git archive "$archive" integrations/non1 scripts/qualify_non1_joint.py | tar -x -C "$sandbox"
cd "$sandbox"
python3.12 -m venv v
v/bin/python -m pip install -r backend/requirements.txt ./sdk/python
v/bin/python -m pip install -r integrations/non1/requirements.txt
# 例：第 40 项，第二次试运行已受理但回执丢失
v/bin/python scripts/qualify_non1_joint.py --suite workforce-registry --output results/receipt \
  --test test_management.ManagementTests.test_latest_unconfirmed_trial_blocks_publish
```

第 19、49 项用同一身份先取得 HTTP 200，再验证重新启用失败或停用后的 HTTP 401。第 40 项在 DiOS 返回 Run 后模拟丢失响应，未确认时发布返回 409，以原键重试必须取回同一 Run。第 61 项使用 workforce-registry 套件，需额外指定 `--native-image` 和本机已备镜像的 ID。未启用原生用例的普通命令不覆盖该项。

## 人工审批

`v/bin/python integrations/non1/qualify_human_approval.py --output results/approval.json` 使用临时身份、TCP、Worker Unix 通道及 MCP HTTP。拒绝须取得 `denied`，撤权须取得 `APPROVER_FORBIDDEN` 并观察到 `invalidated`。通信异常中断验证，结果为 FAIL。客户流程、真实企业 IdP 和外部模型不在此验证范围内。

## 验证结果

[No.N1 独立检查](https://github.com/HQIT/No.N1/actions/runs/50303391716) 通过。单独选跑 18 项应用断言，目录 6 项、员工与工作 40 项、容器 1 项，共 65 项通过，0 跳过。第 19、40、49 项增强后的断言单独通过，计数各一次。容器用例在本机通过 JSONL 和 ACP 进程验证，镜像 ID 为 `sha256:e4fddf4348a9926cdd2882119a3975d9e23176c7d4cddad303483d57595e03f9`。

五项审批联验通过，MCP 工具实际执行一次。拒绝返回 `denied`，撤权返回 `APPROVER_FORBIDDEN`。另在拒绝后的 Worker 通道注入连接中断，报告为 FAIL，中断未计为成功。
