# No.N1 独立仓库

No.N1 的组织、员工、目录桥接、WorkItem 和管理界面位于 [HQIT/No.N1](https://github.com/HQIT/No.N1)。DiOS 保留业务无关的 API、SDK、E2AG 与运行能力，不再构建或承载 No.N1 产品入口。

任务 #19/#36/#37/#40/#43 通过 GitHub transfer 迁至 No.N1 #1/#2/#3/#4/#5，项目状态保持。原始完整提交历史保留，路径历史和提交映射位于 No.N1。共享项目计划使用 repository + issue_url 标识归属。

No.N1 使用锁定修订的公开 SDK/API，管理桥接使用显式配置的公共 CLI。跨仓库 CI 由 No.N1 运行。DiOS 的参考业务夹具保留用于能力契约测试；其中涉及上层工作项的 G05 联合测试通过 NON1_SOURCE 显式选择独立检出；仅运行 DiOS 安装、升级及其他底座场景时，不要求 No.N1 源码。缺少联合测试依赖应报告配置错误，不跳过验收。

[完整边界、契约与历史映射](https://github.com/HQIT/No.N1/blob/main/docs/migration/repository-split.md)

[跨仓库验证结果](https://github.com/HQIT/No.N1/blob/main/docs/migration/verification.md)
