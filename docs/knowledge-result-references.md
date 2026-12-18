# Knowledge 与工具结果的公开读取契约

已完成的工具调用详情增加可选 result_object_ref，值为实际持久产物的 kind/id/version。未产生结果或调用者无该产物读取权时返回 null。列表不增加此字段。客户端通过既有 TaskClient.tool 与 download_object 读取及校验结果，无需接触存储键。

GET knowledge/sources/{source_id} 支持有权读取来源对象的 principal。来源须处于有效状态；同时检查 object.read 和 object.download。来源修改仍归 operator。应用可据此对历史引用进行当前状态核验。

该契约供 No.N+1 等上层系统关联其自身工作与成果。底座不接收部门、岗位、客户业务或工作轮次模型。工具和对象访问继续沿用现有授权链路。

变更测试：test_runtime_tool_result_refs（2 项）；test_runtime_knowledge（9 项）。
