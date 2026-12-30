import { t as translateUI } from "../../../lib/i18n";
import { useEffect, useState } from "react";
import type { Agent } from "../../../types";
import { api } from "../../../api/os";
import Drawer from "../../../components/Drawer";
import ModelSelect from "./ModelSelect";
import SubscriptionEditor from "./SubscriptionEditor";
import SkillsEditor from "./SkillsEditor";
import McpEditor from "./McpEditor";

const EMPTY: Partial<Agent> = {
  name: "", mode: "service", group: "", role: "agent", description: "", model: "",
  system_prompt: "", skills: [], mcp_config_path: "", mcp_server_ids: [], workspace_path: "",
  env: {},
};

type EnvPair = { key: string; value: string };

const envToPairs = (env?: Record<string, string>): EnvPair[] =>
  Object.entries(env || {}).map(([key, value]) => ({ key, value: String(value ?? "") }));

const pairsToEnv = (pairs: EnvPair[]): Record<string, string> => {
  const out: Record<string, string> = {};
  for (const p of pairs) {
    const k = p.key.trim();
    if (!k) continue;
    out[k] = p.value;
  }
  return out;
};

const isSensitiveKey = (key: string): boolean => {
  const u = key.toUpperCase();
  return ["TOKEN", "KEY", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL"].some((kw) => u.includes(kw));
};

type DrawerMode = "edit" | "subscriptions" | "skills" | "mcp";

export default function AgentList() {
  const [images, setImages] = useState<string[] | null>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [editing, setEditing] = useState<Partial<Agent> | null>(null);
  const [editId, setEditId] = useState<string | null>(null);
  const [drawerMode, setDrawerMode] = useState<DrawerMode | null>(null);
  const [targetAgentId, setTargetAgentId] = useState<string | null>(null);
  const [filterGroup, setFilterGroup] = useState("");
  const [viewMode, setViewMode] = useState<'grid' | 'grouped'>('grid');
  const [envPairs, setEnvPairs] = useState<EnvPair[]>([]);
  const [capabilitiesText, setCapabilitiesText] = useState("{}");

  const load = () => api.listAgents().then(setAgents);
  useEffect(() => { load(); }, []);

  const groups = [...new Set(agents.map((a) => a.group).filter(Boolean))];
  const filtered = filterGroup ? agents.filter((a) => a.group === filterGroup) : agents;
  
  // 按分组组织 Agent
  const grouped = agents.reduce<Record<string, Agent[]>>((acc, agent) => {
    const group = agent.group || '未分组';
    (acc[group] ||= []).push(agent);
    return acc;
  }, {});

  const closeAll = () => {
    setEditing(null);
    setEditId(null);
    setDrawerMode(null);
    setTargetAgentId(null);
  };

  const startEdit = (a?: Agent) => {
    closeAll();
    if (a) {
      setEditId(a.id);
      setEditing({ ...a });
      setEnvPairs(envToPairs(a.env));
      setCapabilitiesText(JSON.stringify(a.capabilities || {}, null, 2));
    } else {
      setEditId(null);
      setEditing({ ...EMPTY });
      setImages([]);
      api.listServiceImages().then(setImages).catch(() => setImages(null));
      setEnvPairs([]);
      setCapabilitiesText("{}");
    }
    setDrawerMode("edit");
  };

  const openDrawer = (agentId: string, mode: DrawerMode) => {
    closeAll();
    setTargetAgentId(agentId);
    setDrawerMode(mode);
  };

  const save = async () => {
    if (!editing?.name?.trim()) return;
    let capabilities: Record<string, unknown> = {};
    try {
      capabilities = JSON.parse(capabilitiesText || "{}");
      if (typeof capabilities !== "object" || capabilities === null || Array.isArray(capabilities)) {
        throw new Error("capabilities must be object");
      }
    } catch {
      alert("Capabilities 必须是合法 JSON 对象");
      return;
    }

    const data: Partial<Agent> = {
      name: editing.name,
      mode: editing.mode || "service",
      group: editing.group || "",
      role: editing.role || "agent",
      description: editing.description || "",
      model: editing.model || "",
      system_prompt: editing.system_prompt || "",
      skills: editing.skills || [],
      mcp_config_path: editing.mcp_config_path || "",
      mcp_server_ids: editing.mcp_server_ids || [],
      workspace_path: editing.workspace_path || "",
      env: pairsToEnv(envPairs),
      capabilities,
    };
    if (editId) {
      await api.updateAgent(editId, data);
    } else {
      if (data.mode === "service" && editing.service_image) {
        data.service_image = editing.service_image;
      }
      try {
        await api.createAgent(data);
      } catch (error) {
        if (!data.service_image || !(error instanceof Error) ||
            !/RUNTIME_IMAGE_MISSING|Invalid Service image/.test(error.message)) throw error;
        setImages((items) => items?.filter((item) => item !== data.service_image) ?? []);
        setEditing({ ...editing, service_image: null });
        alert(translateUI("所选镜像已不可用，请重新选择。"));
        return;
      }
    }
    closeAll();
    load();
  };

  const handleDelete = async (id: string, name: string) => {
    const ok = window.confirm(translateUI("确认删除智能体「{0}」吗？此操作不可撤销。", [name]));
    if (!ok) return;
    await api.deleteAgent(id);
    load();
  };

  const saveSkills = async (skills: string[]) => {
    if (!targetAgentId) return;
    await api.updateAgent(targetAgentId, { skills });
    load();
  };

  const saveMcp = async (ids: string[]) => {
    if (!targetAgentId) return;
    await api.updateAgent(targetAgentId, { mcp_server_ids: ids });
    load();
  };

  const targetAgent = agents.find((a) => a.id === targetAgentId);
  
  const renderAgentCard = (a: Agent) => (
    <div key={a.id} className="entity-card" onClick={() => startEdit(a)}>
      <div className="entity-card-header">
        <span className="entity-card-name">{a.name}</span>
        <span className="entity-card-tag" style={a.mode === "task" ? { background: "var(--color-warning)", color: "#000" } : {}}>{translateUI(a.mode || "service")}</span>
        {a.group && <span className="entity-card-tag">{translateUI(a.group)}</span>}
      </div>
      {a.description && <p className="entity-card-desc">{a.description}</p>}
      <div className="entity-card-meta">
        <span>{translateUI(a.model || "default model")}</span>
        {a.mode === "service" && a.service_image && <span>{a.service_image}</span>}
        {(a.skills?.length || 0) > 0 && <span>Skills: {translateUI(a.skills!.length)}</span>}
        {(a.mcp_server_ids?.length || 0) > 0 && <span>MCP: {translateUI(a.mcp_server_ids!.length)}</span>}
      </div>
      <div className="entity-card-actions">
        <button className="btn-sm btn-secondary" onClick={(e) => { e.stopPropagation(); openDrawer(a.id, "subscriptions"); }}>{translateUI("订阅")}</button>
        <button className="btn-sm btn-secondary" onClick={(e) => { e.stopPropagation(); openDrawer(a.id, "skills"); }}>Skills</button>
        <button className="btn-sm btn-secondary" onClick={(e) => { e.stopPropagation(); openDrawer(a.id, "mcp"); }}>MCP</button>
        <button className="btn-sm btn-danger" onClick={(e) => { e.stopPropagation(); handleDelete(a.id, a.name); }}>{translateUI("删除")}</button>
      </div>
    </div>
  );

  return (
    <div className="panel">
      <div className="panel-toolbar" style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
        {groups.length > 0 && (
          <select value={filterGroup} onChange={(e) => setFilterGroup(e.target.value)} style={{ fontSize: 13, maxWidth: 160 }}>
            <option value="">{translateUI("全部分组")}</option>
            {groups.map((g) => <option key={g} value={g}>{translateUI(g)}</option>)}
          </select>
        )}
        <select value={viewMode} onChange={(e) => setViewMode(e.target.value as any)} style={{ fontSize: 13, maxWidth: 120 }}>
          <option value="grid">{translateUI("网格视图")}</option>
          <option value="grouped">{translateUI("分组视图")}</option>
        </select>
      </div>

      {viewMode === 'grid' && (
        <div className="card-grid">
          <div className="entity-card add-card" onClick={() => startEdit()}>
            <span className="add-card-icon">+</span>
            <span className="add-card-label">{translateUI("添加 Agent")}</span>
          </div>
          {translateUI(filtered.map(renderAgentCard))}
        </div>
      )}

      {viewMode === 'grouped' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '24px' }}>
          {Object.entries(grouped).map(([groupName, groupAgents]) => (
            <div key={groupName}>
              <h3 style={{ 
                fontSize: '14px', 
                fontWeight: 600, 
                marginBottom: '12px',
                color: 'var(--text-secondary)',
                display: 'flex',
                alignItems: 'center',
                gap: '8px'
              }}>
                {translateUI(groupName)}
                <span style={{ fontSize: '12px', opacity: 0.7 }}>({translateUI(groupAgents.length)})</span>
              </h3>
              <div className="card-grid">
                <div className="entity-card add-card" onClick={() => startEdit()}>
                  <span className="add-card-icon">+</span>
                  <span className="add-card-label">{translateUI("添加 Agent")}</span>
                </div>
                {translateUI(groupAgents.map(renderAgentCard))}
              </div>
            </div>
          ))}
        </div>
      )}

      {/* 基础信息 Drawer */}
      <Drawer open={drawerMode === "edit"} title={translateUI(editId ? "编辑 Agent" : "添加 Agent")} onClose={closeAll}>
        {editing && (
          <div className="drawer-form">
            <label>{translateUI("名称 *")}</label>
            <input placeholder={translateUI("例如：code-reviewer")} value={editing.name || ""} onChange={(e) => setEditing({ ...editing, name: e.target.value })} />

            <label>{translateUI("模式")}</label>
            <select value={editing.mode || "service"} onChange={(e) => setEditing({ ...editing, mode: e.target.value, service_image: null })}>
              <option value="service">{translateUI("Service（常驻 / 可聊天）")}</option>
              <option value="task">{translateUI("Task（一次性任务）")}</option>
            </select>

            {!editId && editing.mode === "service" && (images === null ? (
              <small>{translateUI("无法读取本机镜像，仍可使用系统默认。")}</small>
            ) : images.length > 0 && (
              <>
                <label htmlFor="service-image">{translateUI("服务镜像")}</label>
                <select id="service-image" value={editing.service_image || ""}
                  onChange={(e) => setEditing({ ...editing, service_image: e.target.value })}>
                  <option value="">{translateUI("跟随系统默认")}</option>
                  {images.map((image) => <option key={image} value={image}>{image}</option>)}
                </select>
              </>
            ))}

            <label>{translateUI("分组")}</label>
            <input placeholder={translateUI("可选，如：代码审查、论文写作")} value={editing.group || ""} onChange={(e) => setEditing({ ...editing, group: e.target.value })} />

            <label>{translateUI("模型")}</label>
            <ModelSelect value={editing.model || ""} onChange={(v) => setEditing({ ...editing, model: v })} emptyLabel="未指定" />

            <label>{translateUI("描述")}</label>
            <input placeholder={translateUI("该 Agent 的职责说明")} value={editing.description || ""} onChange={(e) => setEditing({ ...editing, description: e.target.value })} />

            <label>{translateUI("系统提示词")}</label>
            <textarea placeholder="System prompt" value={editing.system_prompt || ""} onChange={(e) => setEditing({ ...editing, system_prompt: e.target.value })} rows={4} />

            <label>{translateUI("环境变量 / 凭据")}</label>
            <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: -6, marginBottom: 6 }}>{translateUI("注入任务容器的环境变量。Key 包含 TOKEN/KEY/SECRET/PASSWORD/CREDENTIAL 的 value 会被脱敏（显示为 ***xxxx）。保留 *** 前缀即不修改原值。")}</div>

            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              {envPairs.map((pair, i) => {
                const sensitive = isSensitiveKey(pair.key);
                return (
                  <div key={i} style={{ display: "flex", gap: 6, alignItems: "center" }}>
                    <input
                      placeholder={translateUI("KEY（如 GIT_PLATFORM_TOKEN）")}
                      value={pair.key}
                      onChange={(e) => {
                        const next = [...envPairs];
                        next[i] = { ...next[i], key: e.target.value };
                        setEnvPairs(next);
                      }}
                      style={{ flex: 1, fontFamily: "monospace", fontSize: 12 }}
                    />
                    <input
                      type={sensitive ? "password" : "text"}
                      placeholder="value"
                      value={pair.value}
                      onChange={(e) => {
                        const next = [...envPairs];
                        next[i] = { ...next[i], value: e.target.value };
                        setEnvPairs(next);
                      }}
                      style={{ flex: 1, fontFamily: "monospace", fontSize: 12 }}
                    />
                    <button
                      type="button"
                      className="btn-sm btn-danger"
                      onClick={() => setEnvPairs(envPairs.filter((_, j) => j !== i))}
                    >{translateUI("删除")}</button>
                  </div>
                );
              })}
              <button
                type="button"
                className="btn-sm btn-secondary"
                style={{ alignSelf: "flex-start" }}
                onClick={() => setEnvPairs([...envPairs, { key: "", value: "" }])}
              >{translateUI("+ 添加环境变量")}</button>
            </div>

            <label>Capabilities (JSON)</label>
            <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: -6, marginBottom: 6 }}>{translateUI("用于配置高级能力（如 dios_admin / reasoning / subagents）。")}</div>
            <textarea
              rows={8}
              value={capabilitiesText}
              onChange={(e) => setCapabilitiesText(e.target.value)}
              style={{ fontFamily: "monospace", fontSize: 12 }}
              placeholder='{"dios_admin":{"enabled":true}}'
            />

            <div className="drawer-actions">
              <button onClick={save}>{translateUI("保存")}</button>
              <button className="btn-secondary" onClick={closeAll}>{translateUI("取消")}</button>
            </div>
          </div>
        )}
      </Drawer>

      {/* 事件订阅 Drawer */}
      <Drawer
        open={drawerMode === "subscriptions" && !!targetAgentId}
        title={translateUI(translateUI("事件订阅 - {0}", [targetAgent?.name ?? ""]))}
        onClose={closeAll}
      >
        {drawerMode === "subscriptions" && targetAgentId && <SubscriptionEditor agentId={targetAgentId} />}
      </Drawer>

      {/* Skills Drawer */}
      <Drawer
        open={drawerMode === "skills" && !!targetAgentId}
        title={translateUI(`Skills - ${targetAgent?.name ?? ""}`)}
        onClose={closeAll}
      >
        {drawerMode === "skills" && targetAgent && (
          <SkillsEditor agentId={targetAgent.id} skills={targetAgent.skills || []} onSave={saveSkills} />
        )}
      </Drawer>

      {/* MCP Drawer */}
      <Drawer
        open={drawerMode === "mcp" && !!targetAgentId}
        title={translateUI(translateUI("MCP 服务 - {0}", [targetAgent?.name ?? ""]))}
        onClose={closeAll}
      >
        {drawerMode === "mcp" && targetAgent && (
          <McpEditor agentId={targetAgent.id} mcpServerIds={targetAgent.mcp_server_ids || []} onSave={saveMcp} />
        )}
      </Drawer>
    </div>
  );
}
