import { t as translateUI, languageTag } from "../../../lib/i18n";
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { runtimeApi, RuntimeApiError, scheduleApi } from "../../../api/runtime";
import type { Profile, Sample, RunSummary, RunDetail, Preview } from "../../../api/runtime";
import "./task-runs.css";
import WorkerStatusPanel from "./WorkerStatusPanel";
import SchedulerHealthPanel from "./SchedulerHealthPanel";
import CapacityPanel from "./CapacityPanel";
import DeploymentsPanel from "./DeploymentsPanel";
import RunRevision from "./RunRevision";
import RunDiagnostics from "./RunDiagnostics";
import RunEvidencePanel from "./RunEvidencePanel";
import RuntimeOverviewPanel from "./RuntimeOverviewPanel";
import ToolActions from "./ToolActions";
import DelegationEvidence from "./DelegationEvidence";
import SourceRevocation from "./SourceRevocation";
import RunSchedulesPanel from "./RunSchedulesPanel";

const LABELS: Record<string, string> = {
  queued: "排队中", executing: "执行中", claimed: "已领取", preparing: "准备中", creating_session: "创建会话",
  waiting_model: "等待模型", streaming: "输出中", validating: "校验成果", succeeded: "执行完成", completed: "执行完成",
  failed: "执行失败", cancelled: "已取消", reconciliation_required: "等待恢复对账", result_unknown: "结果待确认",
  retry_wait: "等待重试", abandoned: "尝试已结束",
};
const AUTH_STATES: Record<string, string> = { active: "有效", expired: "已过期", revoked: "已撤销", closed: "已结束" };
const ERRORS: Record<string, string> = {
  AUTH_PROVIDER_UNAVAILABLE: "身份服务暂不可用，请稍后重试。",
  AUTH_PRINCIPAL_REVOKED: "来源授权已失效，请重新获取授权。",
  AUTH_PRINCIPAL_EXPIRED: "来源授权已失效，请重新获取授权。",
  INVALID_WORK_INPUT: "任务输入不符合登记的输入要求，请检查字段、大小和内容摘要。",
  DYNAMIC_INPUT_NOT_ALLOWED: "此执行配置只接受已登记的输入。",
  RUNTIME_CONSOLE_DISABLED: "任务入口尚未启用。管理员完成运行环境配置后即可使用。",
  RUNTIME_OPERATOR_TOKEN_REQUIRED: "任务入口需要配置操作员访问令牌。",
  RUNTIME_CONFIGURATION_REQUIRED: "运行数据库、执行配置或成果目录尚未配置。",
  RUNTIME_UNAVAILABLE: "运行服务暂不可用，请稍后刷新。",
  PROFILE_NOT_AVAILABLE: "所选 Agent 配置已停用，请刷新配置列表。",
  VERSION_CONFLICT: "任务状态已更新，请确认最新状态后再次操作。",
  PREVIEW_TOO_LARGE: "文件超过预览大小，请下载查看。",
  PREVIEW_NOT_TEXT: "该文件不支持文本预览，请下载查看。",
  ARTIFACT_PROVIDER_UNAVAILABLE: "成果存储当前不可用。",
  ARTIFACT_DIGEST_MISMATCH: "成果校验未通过，请联系管理员。",
  IDEMPOTENCY_CONFLICT: "提交内容与原请求不一致，请刷新后核对任务。",
  WORK_POLICY_REQUIRED: "该 Agent 尚未配置工作授权策略。",
  WORK_PROFILE_CHANGED: "执行配置与获准版本不一致，请更新策略后重试。",
  WORK_PERMISSION_DENIED: "当前授权范围不包含这项工作。",
  WORK_POLICY_CHANGED: "授权策略已变化，需要重新确认任务授权。",
  DELEGATION_REVOKED: "委派授权已撤销，请重新获取授权。",
  DELEGATION_EXPIRED: "委派授权已过期，请重新获取授权。",
  DELEGATION_DENIED: "当前委派范围不包含这项操作。",
  DELEGATION_ANCESTOR_REQUIRED: "所选委派必须保留执行配置要求的上级授权。",
  AUTH_DELEGATION_BINDING_MISMATCH: "委派的主体或执行者与当前登录身份不一致。",
  AUTH_DELEGATION_REQUIRED: "关联父任务需要有效的接收方委派。",
  CHILD_RECIPIENT_NOT_GRANTED: "父任务配置尚未允许此接收方提交子任务。",
  CHILD_RECIPIENT_BINDING_MISMATCH: "接收方委派与父任务的签发身份不一致。",
  CHILD_PARENT_NOT_RUNNING: "父任务尚无可关联的执行会话。",
  CHILD_RESULT_NOT_GRANTED: "父任务尚未获准读取接收方成果。",
  CHILD_HANDOFF_REQUIRED: "此委派尚未绑定签发时的父任务执行。",
  CHILD_PARENT_REQUIRED: "此委派仅能在其绑定的父任务执行树中使用。",
  CHILD_HANDOFF_MIGRATION_REQUIRED: "父任务委派绑定数据结构尚未初始化，请联系管理员。",
  DELEGATION_NOT_FOUND: "委派授权不存在或不在当前作用域内。",
  WORK_AUTH_MIGRATION_REQUIRED: "工作授权数据结构尚未初始化，请联系管理员。",
  RUNTIME_DRAINING: "运行环境正在排空，恢复服务后可发起新任务。",
};
function errorText(error: unknown) {
  if (error instanceof RuntimeApiError) return ERRORS[error.code] || (error.status === 401 ? "访问令牌失效，请重新登录。" : translateUI("操作未完成：{0}", [error.code]));
  return "连接中断，已保留页面信息。请重试。";
}
function canonicalInput(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalInput);
  if (value !== null && typeof value === "object") return Object.fromEntries(Object.entries(value).sort(([a], [b]) => a.localeCompare(b)).map(([k, v]) => [k, canonicalInput(v)]));
  return value;
}
const terminal = (state: string) => ["succeeded", "failed", "cancelled"].includes(state);
const time = (stamp?: number | null) => stamp ? new Date(stamp * 1000).toLocaleString(languageTag(), { hour12: false }) : "暂无";
function Badge({ state }: { state: string }) { return <span className={`tr-badge tr-${state}`}>{translateUI(LABELS[state] || state)}</span>; }

function ResultPreview({ preview, sample }: { preview: Preview; sample: Sample }) {
  const original = <pre className="tr-output">{preview.text}</pre>;
  if (preview.kind !== "result") return original;
  let result: { summary?: unknown; evidence?: unknown } | null;
  try { result = JSON.parse(preview.text); } catch { return original; }
  if (typeof result?.summary !== "string" || !result.summary.trim()) return original;

  const evidence = result.evidence;
  const entries: unknown[] = evidence == null ? [] : Array.isArray(evidence) ? evidence : [evidence];
  const source = entries.length === 3 && entries.every((item): item is string => typeof item === "string") &&
    entries[1] === sample.document_digest && /^[a-f0-9]{64}$/i.test(entries[1]);
  return <article className="tr-result">
    <p>{result.summary}</p>
    {source ? <>
      <strong>{translateUI("引用片段")} · {entries[0]}</strong>
      <pre className="tr-source"><code>{entries[2]}</code></pre>
    </> : entries.length > 0 && <ul>{entries.map((item, i) =>
      <li key={i}>{typeof item === "string" ? item : <pre className="tr-source">{JSON.stringify(item, null, 2)}</pre>}</li>
    )}</ul>}
    <details><summary>{translateUI("查看原始 JSON")}</summary>{original}</details>
  </article>;
}

export default function TaskRunsPage({ runId }: { runId: string }) {
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [samples, setSamples] = useState<Sample[]>([]);
  const [profile, setProfile] = useState(""); const [sample, setSample] = useState("");
  const [customMode, setCustomMode] = useState(false);
  const [customDrafts, setCustomDrafts] = useState<Record<string, string>>({});
  const [goal, setGoal] = useState(() => translateUI("根据所选输入完成任务，返回可核验的结果与依据。"));
  const [catalogError, setCatalogError] = useState(""); const [listError, setListError] = useState("");
  const [actionError, setActionError] = useState(""); const [detailError, setDetailError] = useState("");
  const [items, setItems] = useState<RunSummary[]>([]); const [cursor, setCursor] = useState<string>();
  const [filterProfile,setFilterProfile]=useState("");
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [detail, setDetail] = useState<RunDetail>(); const [busy, setBusy] = useState(false);
  const [operatorMode, setOperatorMode] = useState(false);
  const [scheduled, setScheduled] = useState(false);
  const [cron, setCron] = useState("0 1 * * *");
  const [principalName, setPrincipalName] = useState("");
  const [delegationRef, setDelegationRef] = useState("");
  const [refresh, setRefresh] = useState(0); const [artifact, setArtifact] = useState("");
  const [preview, setPreview] = useState<Preview>(); const [previewError, setPreviewError] = useState("");
  const [downloading, setDownloading] = useState(false);
  const [exporting,setExporting]=useState(false);
  const keyRef = useRef<{ content: string; key: string } | null>(null);
  const pageRef = useRef<HTMLElement>(null);
  const selectedId = runId || "";
  const selectedArtifact = detail?.artifacts.find(item => item.id === artifact);

  useEffect(() => {
    const controller = new AbortController();
    Promise.all([runtimeApi.profiles(controller.signal), runtimeApi.samples(controller.signal), runtimeApi.identity(controller.signal)]).then(([p, s, identity]) => {
      setOperatorMode(identity.mode === "operator"); setPrincipalName(identity.principal?.subject || "");
      setProfiles(p.items); setSamples(s.items); setCatalogError("");
      setProfile(current => p.items.some(x => x.id === current) ? current : p.items[0]?.id || "");
      setSample(current => s.items.some(x => x.id === current) ? current : s.items[0]?.id || "");
    }).catch(error => { if (!controller.signal.aborted) setCatalogError(errorText(error)); });
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    const controller = new AbortController(); let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const value = await runtimeApi.list(cursor, controller.signal,filterProfile);
        if (controller.signal.aborted) return;
        setItems(current => value.items.map(item => {
          const prior = current.find(x => x.id === item.id);
          return prior && prior.version > item.version ? prior : item;
        })); setNextCursor(value.next_cursor); setListError("");
      } catch (error) { if (!controller.signal.aborted) setListError(errorText(error)); }
      if (!controller.signal.aborted) timer = setTimeout(poll, 4000);
    }
    void poll(); return () => { controller.abort(); clearTimeout(timer); };
  }, [cursor, refresh,filterProfile]);

  useEffect(() => {
    const controller = new AbortController(); let timer: ReturnType<typeof setTimeout>;
    pageRef.current?.scrollTo(0, 0);
    setDetail(undefined); setDetailError(""); setArtifact(""); setPreview(undefined); setActionError("");
    if (!selectedId) return () => controller.abort();
    async function poll() {
      try {
        const value = await runtimeApi.detail(selectedId, controller.signal);
        if (controller.signal.aborted) return;
        setDetail(current => current?.id === value.id && current.version > value.version ? current : value); setDetailError("");
        setItems(current => current.map(item => item.id === value.id && value.version >= item.version
          ? { ...item, state: value.state, version: value.version, updated_at: value.updated_at,
              attempt_id: value.attempt_id, cancel_requested: value.cancel_requested } : item));
        setArtifact(current => value.access && !value.access.includes("artifact.read") ? "" : current || value.artifacts.find(a => a.kind === "result")?.id || "");
        if (terminal(value.state) && !value.family?.children.some(child => !terminal(child.state))) return;
      } catch (error) { if (!controller.signal.aborted) setDetailError(errorText(error)); }
      if (!controller.signal.aborted) timer = setTimeout(poll, 2000);
    }
    void poll(); return () => { controller.abort(); clearTimeout(timer); };
  }, [selectedId, refresh]);

  useEffect(() => {
    const controller = new AbortController(); setPreview(undefined); setPreviewError("");
    if (selectedId && detail?.id === selectedId && artifact) runtimeApi.preview(selectedId, artifact, controller.signal).then(value => {
      if (!controller.signal.aborted) setPreview(value);
    }).catch(error => { if (!controller.signal.aborted) setPreviewError(errorText(error)); });
    return () => controller.abort();
  }, [selectedId, detail?.id, artifact]);

  async function submit(event: FormEvent) {
    event.preventDefault(); if (busy) return;
    setBusy(true); setActionError("");
    let supplied: Record<string, unknown> | undefined;
    if (customInput) {
      try {
        const value = JSON.parse(customDrafts[profile] || "{}");
        if (value === null || Array.isArray(value) || typeof value !== "object") throw new Error();
        supplied = canonicalInput(value) as Record<string, unknown>;
      } catch { setActionError("任务输入必须是有效的 JSON 对象。"); setBusy(false); return; }
    }
    const input = { profile_id: profile, ...(customInput ? {input_payload: supplied} : {sample_id: sample}), goal: goal.trim(), ...(!operatorMode && delegationRef.trim() ? {delegation_ref: delegationRef.trim()} : {}), ...(scheduled && operatorMode ? {cron_expression: cron.trim()} : {}) };
    const content = JSON.stringify(input);
    if (!keyRef.current) {
      try { keyRef.current = JSON.parse(sessionStorage.getItem("dios_pending_task") || "null"); } catch { /* storage unavailable */ }
    }
    if (keyRef.current?.content !== content) keyRef.current = { content, key: crypto.randomUUID() };
    try { sessionStorage.setItem("dios_pending_task", JSON.stringify(keyRef.current)); } catch { /* in-memory retry still works */ }
    try {
      const isSchedule = scheduled && operatorMode;
      const value = isSchedule ? await scheduleApi.create({ ...input, cron_expression: cron.trim(), idempotency_key: keyRef.current.key }) : await runtimeApi.submit({ ...input, idempotency_key: keyRef.current.key });
      keyRef.current = null;
      try { sessionStorage.removeItem("dios_pending_task"); } catch { /* storage unavailable */ }
      setCursor(undefined); setRefresh(x => x + 1);
      window.location.hash = isSchedule ? "console/tasks" : `console/tasks/${value.id}`;
    } catch (error) { setActionError(errorText(error)); }
    finally { setBusy(false); }
  }
  async function cancel() {
    if (!detail || busy) return;
    setBusy(true); setActionError("");
    try { const updated = await runtimeApi.cancel(detail.id, detail.version); setDetail(current => current?.id === updated.id && current.version > updated.version ? current : updated); }
    catch (error) { setActionError(errorText(error)); if (error instanceof RuntimeApiError && error.code === "VERSION_CONFLICT") setRefresh(x => x + 1); }
    finally { setBusy(false); }
  }
  async function revoke() {
    if (!detail || busy) return;
    setBusy(true); setActionError("");
    try {
      const updated = await runtimeApi.revoke(detail.id, detail.version);
      setDetail(current => current?.id === updated.id && current.version > updated.version ? current : updated);
    } catch (error) { setActionError(errorText(error)); }
    finally { setBusy(false); }
  }
  async function download(markdown: boolean) {
    if (!selectedId || !artifact || downloading) return;
    setDownloading(true); setPreviewError("");
    try { await runtimeApi.download(selectedId, artifact, markdown); }
    catch (error) { setPreviewError(errorText(error)); }
    finally { setDownloading(false); }
  }
  const chosenProfile = profiles.find(p => p.id === profile);
  const availableSamples = useMemo(() => samples.filter(s =>
    !chosenProfile?.input_ids || chosenProfile.input_ids.includes(s.id)), [samples, chosenProfile]);
  useEffect(() => {
    if (!availableSamples.some(s => s.id === sample)) setSample(availableSamples[0]?.id || "");
  }, [availableSamples, sample]);
  const can = (action: string) => !detail?.access || detail.access.includes(action);
  const shownPreview = can("artifact.read") && preview?.id === selectedArtifact?.id ? preview : undefined;
  const customInput = !!chosenProfile?.dynamic_inputs && (customMode || availableSamples.length === 0);
  const policyMissing = chosenProfile?.governance === "e2ag" && !chosenProfile.policy_configured;
  const source = samples.find(s => s.id === sample);
  const active = detail?.attempts.find(a => a.id === detail.attempt_id);
  const preflightWaiting = detail?.state === "retry_wait" && detail?.recovery?.reason === "RETRY_UNLAUNCHED";

  const toolPanel = detail && can("tool.read") && <ToolActions runId={detail.id}
    canApprove={can("tool.approve")} operator={operatorMode}
    active={!terminal(detail.state) && detail.authorization.state === "active" && !detail.cancel_requested} />;

  return <section className="task-runs" ref={pageRef}>
    <header className="tr-heading">
      <h2>{translateUI("任务与成果")}</h2>
      {principalName && <span className="tr-muted">{translateUI("当前主体：{0}", [principalName])}</span>}
      {selectedId && <a href="#console/tasks">{translateUI("返回概览")}</a>}
      <button onClick={() => setRefresh(x => x + 1)}>{translateUI("刷新")}</button>
    </header>
    {catalogError && <p className="tr-notice" role="status">{translateUI(catalogError)}</p>}
    {actionError && <p className="tr-error" role="alert">{translateUI(actionError)}</p>}
    {!selectedId && <RuntimeOverviewPanel profiles={profiles} profileId={filterProfile} onProfileChange={value=>{setFilterProfile(value);setCursor(undefined);setItems([]);}} />}
    <div className={selectedId ? "tr-layout tr-selected" : operatorMode ? "tr-layout" : "tr-layout tr-index"}><aside className="tr-sidebar">
      {(operatorMode || profiles.length > 0) && <form className="tr-card" onSubmit={submit}><h3>{translateUI("发起任务")}</h3>
        <label>{translateUI("执行 Agent")}<select value={profile} onChange={e => setProfile(e.target.value)} disabled={busy || !profiles.length} required>
          {!profiles.length && <option value="">{translateUI("暂无已启用的执行配置")}</option>}
          {profiles.map(p => <option key={p.id} value={p.id} disabled={p.governance === "e2ag" && !p.policy_configured}>{p.name}{translateUI(p.synthetic ? " · 合成端点" : "")}{translateUI(p.governance === "e2ag" && !p.policy_configured ? " · 待配置授权" : "")}</option>)}
        </select></label>
        {profiles.find(p => p.id === profile)?.description && <p className="tr-muted">{profiles.find(p => p.id === profile)?.description}</p>}
        {chosenProfile?.isolation && <p className="tr-notice">{translateUI("执行要求：原生网络关闭、工作区只读；外部工具经授权通道调用。")}</p>}
        {chosenProfile?.dynamic_inputs && availableSamples.length > 0 && <label><input type="checkbox" checked={customMode} onChange={e => setCustomMode(e.target.checked)} disabled={busy}/>{translateUI("使用自定义输入")}</label>}
        {customInput ? <>
          <label>{translateUI("自定义任务输入（JSON）")}<textarea aria-label={translateUI("自定义任务输入（JSON）")} rows={8} maxLength={12288} value={customDrafts[profile] || ""} onChange={e => setCustomDrafts(current => ({...current, [profile]: e.target.value}))} disabled={busy} required /></label>
          <details><summary>{translateUI("输入要求")}</summary><pre className="tr-source">{JSON.stringify(chosenProfile?.input_schema, null, 2)}</pre></details>
        </> : <>
          <label>{translateUI("任务输入")}<select value={sample} onChange={e => setSample(e.target.value)} disabled={busy} required>
            {availableSamples.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
          </select></label>
          {source && <pre className="tr-source"><code>{typeof source.source === "string" ? source.source : JSON.stringify(source, null, 2)}</code></pre>}
        </>}
        <label>{translateUI("工作目标")}<textarea aria-label={translateUI("工作目标")} value={goal} onChange={e => setGoal(e.target.value)} maxLength={2000} rows={4} required disabled={busy} /></label>
        {!operatorMode && <label>{translateUI("委派授权引用（可选）")}<input aria-label={translateUI("委派授权引用（可选）")} value={delegationRef} onChange={e => setDelegationRef(e.target.value)} maxLength={160} disabled={busy} /><span className="tr-muted">{translateUI("使用签发给当前身份的委派；留空沿用执行配置的授权。")}</span></label>}
        {operatorMode && <label><input type="checkbox" checked={scheduled} onChange={e => setScheduled(e.target.checked)} disabled={busy}/>{translateUI("定时执行")}</label>}
        {operatorMode && scheduled && <>
          <label>{translateUI("执行时间（Cron · UTC）")}<input value={cron} onChange={e => setCron(e.target.value)} maxLength={64} required disabled={busy}/></label>
          <p className="tr-muted">{translateUI("五字段 UTC 时间。例如 0 1 * * * 表示北京时间每天 09:00。每次执行独立核验 E2AG 服务授权。")}</p>
          {chosenProfile?.governance !== "e2ag" && <p className="tr-notice">{translateUI("定时执行需要已配置服务策略的 E2AG Agent。")}</p>}
        </>}
        <button className="tr-primary" type="submit" disabled={busy || !profile || (!customInput && !sample) || (customInput && !customDrafts[profile]?.trim()) || !goal.trim() || !!catalogError || policyMissing || (operatorMode && scheduled && (chosenProfile?.governance !== "e2ag" || !cron.trim()))}>
          {translateUI(busy ? "提交中…" : operatorMode && scheduled ? "创建定时任务" : "发起任务")}</button>
      </form>}
      <div className="tr-card"><div className="tr-section-title"><h3>{translateUI("任务记录")}</h3><span className="tr-muted">{translateUI(items.length)}{translateUI("项")}</span></div>
        {filterProfile && selectedId && <button className="tr-filter" onClick={()=>{setFilterProfile("");setCursor(undefined);setItems([]);}}>
          {profiles.find(p => p.id === filterProfile)?.name || filterProfile} · {translateUI("清除筛选")}
        </button>}
        {listError && <p className="tr-error" role="alert">{translateUI(listError)}</p>}
        {!items.length && !listError && <p className="tr-empty-small">{translateUI("暂无任务记录")}</p>}
        <div className="tr-run-list">{items.map(item => <button key={item.id} className={`tr-run ${selectedId === item.id ? "selected" : ""}`}
          onClick={() => { window.location.hash = `console/tasks/${item.id}`; }}>
          <span className="tr-run-title" title={item.goal}>{item.goal || translateUI("工作任务")}</span><Badge state={item.state} />
          <small>{item.display.name || item.profile_id} · {translateUI(time(item.created_at))}</small>
        </button>)}</div>
        {(cursor || nextCursor) && <div className="tr-actions">{cursor && <button onClick={() => setCursor(undefined)}>{translateUI("返回最新")}</button>}
          {nextCursor && <button onClick={() => setCursor(nextCursor)}>{translateUI("更早的任务")}</button>}</div>}
      </div>
    </aside>
    <main className="tr-detail">
      {operatorMode && <WorkerStatusPanel />}
      {operatorMode && <SchedulerHealthPanel />}
      {operatorMode && <CapacityPanel />}
      {operatorMode && !selectedId && <DeploymentsPanel />}
      {operatorMode && !selectedId && <RunSchedulesPanel refresh={refresh} />}
      {detailError && <p className="tr-error" role="alert">{translateUI(detailError)}{translateUI("当前保留的是上次取得的信息。")}</p>}
      {selectedId && !detail && !detailError && <p className="tr-empty-small" role="status">{translateUI("正在读取任务…")}</p>}
      {detail && detail.id === selectedId && <Fragment key={detail.id}>
        {detail.family && <section className="tr-card" data-testid="task-family"><h3>{translateUI("任务协作")}</h3>
          {detail.family.parent && <p>{translateUI("父任务")}{" · "}<a href={`#console/tasks/${encodeURIComponent(detail.family.parent.parent_run_id)}`}>{detail.family.parent.parent_run_id}</a>
            <span className="tr-muted">{translateUI(" · 当前层级 {0} / {1}", [detail.family.parent.depth, detail.family.parent.depth_limit])}</span></p>}
          {detail.family.children.length > 0 && <><p>{translateUI("子任务")}{" · "}{detail.family.children.length}</p>
            <ul className="tr-family-list">{detail.family.children.map(child => <li key={child.run_id}>
              <a href={`#console/tasks/${encodeURIComponent(child.run_id)}`}>{child.run_id}</a>
              {child.cancel_requested && !terminal(child.state) ? <span className="tr-badge">{translateUI("取消待确认")}</span> : <Badge state={child.state} />}
            </li>)}</ul></>}
          <p className="tr-muted">{translateUI("父任务结束或失去授权后，未完成的子任务将收到取消请求；进程退出后确认结束。")}</p>
        </section>}
        <section className="tr-card"><div className="tr-section-title"><h3>{detail.goal}</h3><Badge state={detail.state} /></div>
          <p className="tr-muted">{detail.display.name || detail.profile_id} · {translateUI(detail.display.synthetic ? "合成端点" : detail.display.implementation)}
            {detail.authorization.subject && <> · {translateUI("授权主体")} {detail.authorization.subject}</>}
            {" · "}{detail.sample.name}
          </p>
          {detail.application && <p className="tr-muted">{translateUI("应用版本")}: {detail.application.id} · {detail.application.version} · <code>{detail.application.digest}</code></p>}
          <RunRevision revision={detail.revision_ref} deployment={detail.deployment_id} operator={operatorMode} />
          {!terminal(detail.state) && <div className="tr-metrics"><div><span>{translateUI("当前阶段")}</span><strong>{translateUI(detail.cancel_requested && !terminal(detail.state) ? "取消待确认" : detail.state === "retry_wait" ? "冷却待重试" : active?.runtime_state === "paused" && !terminal(detail.state) ? "执行已暂停" : LABELS[active?.state || detail.state] || active?.state)}</strong></div>
            <div><span>{translateUI(active?.remote_agent || preflightWaiting ? "远端任务观测" : "进程观测")}</span><strong>{translateUI(detailError ? "更新中断" : preflightWaiting ? "尚未派发" : active?.remote_agent ? active.remote_agent.freshness === "stale" ? "观测过期" : ({ submitted: "远端已受理", working: "远端报告运行中", completed: "远端报告完成", canceled: "远端确认取消", failed: "远端报告失败", rejected: "远端拒绝", "input-required": "远端等待输入", "auth-required": "远端等待认证" } as Record<string,string>)[active.remote_agent.observed_state || ""] || "远端状态待确认" : !active ? (detail.consumption_budget?.blocked_reasons.length ? "尚未派发" : "等待 Worker") : active.freshness === "final" ? "已结束" : active.freshness === "stale" ? "观测过期" : active.runtime_state === "paused" ? "执行已暂停" : active.confirmed_running ? "确认运行中" : "尚未确认运行")}</strong></div>
            <div><span>{translateUI("最近有效输出")}</span><strong>{translateUI(time(active?.last_output_at))}</strong></div>
          </div>}
          {active?.remote_agent && <div className="tr-notice" data-testid="remote-agent-observation">
            <p>{translateUI("控制范围：远端任务边界")}</p>
            <p>{translateUI("远端任务：{0}", [active.remote_agent.task_id || translateUI("待确认")])}</p>
            <p>{translateUI("远端上下文：{0}", [active.remote_agent.context_id || translateUI("待确认")])}</p>
            {active.remote_agent.cancel_requested_at && !terminal(detail.state) && <p>{translateUI("取消请求已保存，等待远端确认。")}</p>}
          </div>}
          {detail.consumption_budget && (detail.consumption_budget.items.length > 0 || detail.consumption_budget.blocked_reasons.length > 0) && <section className="tr-notice tr-usage" aria-label={translateUI("用量预算与结算")}>
            <strong>{translateUI("用量预算与结算")}</strong>
            <p>{translateUI("预留控制平台派发额度；供应商费用硬上限尚未验证。")}</p>
            {detail.consumption_budget.blocked_reasons.map(reason => <p key={reason}>{translateUI(reason === "PROVIDER_COST_CAP_UNSUPPORTED" ? "当前通道不支持费用硬上限，任务暂不派发。" : "预留预算不足，等待结算或调整额度。")}</p>)}
            {detail.consumption_budget.items.map(row => <div key={`${row.account_id}-${row.attempt_id}`}>
              <small>{row.account_id} · {row.attempt_id.slice(0,8)} · {row.unit}</small>
              <p>{translateUI("预留")}: {row.reserved} · {translateUI("结算")}: {row.actual ?? translateUI("待对账")}</p>
            </div>)}
            {detail.consumption_budget.at_limit && <p>{translateUI("仅显示最近 100 项预算记录。")}</p>}
          </section>}
          {detail.tool_budget && <p className={detail.tool_budget.exhausted ? "tr-notice" : "tr-muted"}>{translateUI("工具派发用量")}{detail.tool_budget.accounting_scope === 'run_tree' && `（${translateUI("含子任务")}）`}: {detail.tool_budget.committed}/{detail.tool_budget.maximum ?? translateUI("不限")} · {translateUI("成功")}: {detail.tool_budget.succeeded} · {translateUI("失败")}: {detail.tool_budget.failed} · {translateUI("待确认")}: {detail.tool_budget.unresolved}{detail.tool_budget.inherited && ` · ${translateUI("受父级预算约束，可用次数")}: ${detail.tool_budget.remaining ?? translateUI("不限")}`}{detail.tool_budget.exhausted && ` · ${translateUI("工具预算已耗尽")}`}</p>}
          {detail.execution_budget && <p className="tr-notice">{translateUI("执行预算截止时间")}: {time(detail.execution_budget.deadline_at)}{!terminal(detail.state) && detail.execution_budget.exhausted && ` · ${translateUI("执行预算已到期，等待停止或恢复对账。")}`}</p>}
          {detail.state === "queued" && <p className="tr-notice" role="status">{translateUI(detail.consumption_budget?.blocked_reasons.length ? "预算准入未通过，任务尚未派发。" : detail.capacity?.reason === "DISPATCH_RATE_LIMITED" ? "任务领取频率已达上限，等待时间窗口释放。" : detail.capacity?.blocked ? "共享执行额度暂满，等待已有任务结束或管理员调整。" : "任务已入队，等待对应 Agent 的 Worker 领取。")}
            {detail.capacity?.available_at && <> · {translateUI("最早可再次领取")}: {time(detail.capacity.available_at)}</>}
            {detail.capacity?.limits.map((row, index) => <span className="tr-capacity-block" key={`${row.id}-${index}`}>{row.id} · {row.reason === "DISPATCH_RATE_LIMITED" ? translateUI("任务领取频率已达上限，等待时间窗口释放。") : `${translateUI("占位")}: ${row.reserved_attempts}/${row.max_concurrent} · ${translateUI("子任务预留")}: ${row.tree_reserved_slots ?? 0}`}{row.unresolved_attempts > 0 && ` · ${translateUI("待确认")}: ${row.unresolved_attempts}`}</span>)}
          </p>}
          {detail.state === "reconciliation_required" && (active?.error?.code !== "TOOL_RECONCILIATION_REQUIRED" || !can("tool.read")) && <p className="tr-notice">{translateUI("请先核对原执行结果，勿重复派发。")}</p>}
          {active?.error && !(detail.state === "reconciliation_required" && active.error.code === "TOOL_RECONCILIATION_REQUIRED") &&
            <p className="tr-error">{translateUI("失败原因：")}{translateUI(active.error.code === "AUTH_REVOKED" ? "工作授权已撤销。" : active.error.code)}</p>}
          {detail.recovery && <p className="tr-notice" role="status">{translateUI("故障分类：")}{translateUI(({ network: "网络故障", secret_service: "凭据服务不可用", rate_limit: "服务限流", quota: "额度不足", session: "会话创建失败", process: "进程退出", format: "结果格式", evidence: "证据不足", authorization: "授权限制" } as Record<string,string>)[detail.recovery.category] || detail.recovery.category)}
            {detail.state === "retry_wait" && detail.recovery.retry_at && <>{translateUI("· 下次重试")}{translateUI(time(Math.max(detail.recovery.retry_at, detail.recovery.circuit?.retry_at || 0)))}{translateUI("，继续原任务")}</>}
            {detail.recovery.state === "observing" && detail.recovery.retry_at && <>{translateUI("· 下次查询原任务：")}{translateUI(time(Math.max(detail.recovery.retry_at, detail.recovery.circuit?.retry_at || 0)))}</>}
            {detail.recovery.state === "observed" && <>{translateUI("· 远端查询已恢复")}</>}
            {detail.recovery.reason === "RETRY_UNLAUNCHED" && <>{translateUI("· 尚未派发远端请求，等待连接恢复")}</>}
            {detail.recovery.reason && !["QUERY_ORIGINAL_TASK", "RETRY_UNLAUNCHED"].includes(detail.recovery.reason) && <>{translateUI("· 自动重试受限：")}{translateUI(detail.recovery.reason)}</>}
          </p>}
          <div className="tr-actions"><span className="tr-muted">{translateUI("最近更新：")}{translateUI(time(detail.updated_at))}</span>
            {can("run.cancel") && !terminal(detail.state) && <button disabled={busy || detail.cancel_requested || !!detailError} onClick={() => void cancel()}>{translateUI(detail.cancel_requested ? "取消待确认" : "取消任务")}</button>}</div>
        </section>
        {detail.state !== "succeeded" && toolPanel}
        {detail.artifacts.length > 0 && <section className="tr-card">
          <div className="tr-section-title tr-files-title">
            <h3>{translateUI("成果与附件")}</h3>
            {detail.state === "succeeded" && <span className="tr-badge">{translateUI("待人工复核")}</span>}
            {selectedArtifact && can("artifact.read") && <>
              <button disabled={downloading} onClick={() => void download(false)}>{translateUI("下载原文件")}</button>
              {shownPreview?.markdown && <button disabled={downloading} onClick={() => void download(true)}>{translateUI("下载 Markdown 报告")}</button>}
            </>}
          </div>
          <div className="tr-artifacts">{detail.artifacts.map(a => <button key={a.id} aria-pressed={artifact === a.id} className={artifact === a.id ? "selected" : ""} disabled={!can("artifact.read")} onClick={() => setArtifact(a.id)}>
            {translateUI(a.kind === "result" ? "任务成果" : a.kind === "stdout" ? "原始输出" : a.kind === "stderr" ? "诊断记录" : "附件")}
            {detail.attempts.length > 1 && <> · {translateUI("尝试")} {detail.attempts.find(row => row.id === a.attempt_id)?.epoch ?? a.attempt_id.slice(0,8)}</>}
            <small>{translateUI((a.size / 1024).toFixed(1))} KB{a.object_ref ? ` · v${a.object_ref.version}` : ""}</small></button>)}</div>
          {previewError && <p className="tr-error" role="alert">{translateUI(previewError)}</p>}
          {shownPreview?.markdown ? <article className="tr-report"><ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml
            components={{ img: ({ alt }) => <span>{alt || "图片"}</span>, a: ({ children, href }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> }}>{shownPreview.markdown}</ReactMarkdown></article>
            : shownPreview && <ResultPreview key={artifact} preview={shownPreview} sample={detail.sample} />}
        </section>}
        {detail.state === "succeeded" && toolPanel}
        <section className="tr-card"><div className="tr-section-title"><h3>{translateUI("执行授权")}</h3>
          <span className="tr-badge">{translateUI(detail.authorization.mode === "e2ag" ? "E2AG" : "受信本地配置")}</span></div>
          {detail.authorization.mode === "e2ag" ? <>
            {active?.runtime_state === "paused" && !terminal(detail.state) && <p className="tr-notice" data-testid="execution-paused">{translateUI("执行已暂停，身份恢复并通过授权复核后继续。")}</p>}
            <div className="tr-metrics"><div><span>{translateUI("工作授权")}</span><strong>{translateUI(AUTH_STATES[detail.authorization.state || ""] || "待确认")}</strong></div>
              <div><span>{translateUI("策略")}</span><strong>{translateUI(detail.authorization.policy_id)}</strong></div><div><span>{translateUI("工作期限")}</span><strong>{translateUI(time(detail.authorization.expires_at))}</strong></div></div>
            {detail.authorization.grant && <p className="tr-muted">{translateUI("执行授权版本")}{translateUI(detail.authorization.grant.version)}{translateUI("· 到期")}{translateUI(time(detail.authorization.grant.expires_at))} · {translateUI(detail.authorization.grant.session_id ? "已绑定会话" : "等待会话绑定")}</p>}
            {detail.authorization.state === "revoked" && !terminal(detail.state) && <p className="tr-notice">{translateUI("工作授权已撤销，等待执行端退出确认。")}</p>}
            <SourceRevocation event={detail.authorization.source_event} />
            {detail.authorization.source_check && !detail.authorization.source_event && <p className="tr-notice" data-testid="source-check">
              {translateUI("身份对账：")}{translateUI(({pending:"等待检查",valid:"来源有效",unavailable:"身份服务暂不可用",revoked:"来源已失效"})[detail.authorization.source_check.outcome])}
              {detail.authorization.source_check.checking && <> · {translateUI("检查中")}</>}
              {detail.authorization.source_check.stale && !terminal(detail.state) && detail.authorization.state === "active" && <> · {translateUI("观测过期")}</>}
              <> · {translateUI("最近检查：")}{translateUI(time(detail.authorization.source_check.checked_at))}</>
              {!terminal(detail.state) && detail.authorization.state === "active" && <> · {translateUI("下次检查：")}{translateUI(time(detail.authorization.source_check.next_check_at))}</>}
              {detail.authorization.source_check.outcome === "unavailable" && !terminal(detail.state) && detail.authorization.state === "active" && <> · {translateUI("保留原任务与审批，等待自动复查。")}</>}
            </p>}
            {!!detail.authorization.secret_refs?.length && <p className="tr-muted">{translateUI("凭据引用：")}{translateUI(detail.authorization.secret_refs.map(s => `${s.ref} / ${s.version}`).join("、"))}</p>}
            <DelegationEvidence value={detail.authorization.delegation} observedAt={detail.observed_at} />
            <details className="tr-auth-decisions"><summary>{translateUI("授权记录")}</summary><ol className="tr-timeline">
              {detail.authorization.decisions?.map(d => <li key={d.id}><time>{translateUI(time(d.created_at))}</time><span>{translateUI(d.outcome === "allow" ? "允许" : "拒绝")}</span><code>{d.reason_codes.join("、")}</code></li>)}
            </ol></details>
            {can("run.revoke") && !terminal(detail.state) && detail.authorization.state === "active" && <div className="tr-actions"><button disabled={busy || !!detailError} onClick={() => void revoke()}>{translateUI("撤销工作授权")}</button></div>}
          </> : <p className="tr-muted">{translateUI("此任务沿用受信操作员配置。企业工作授权需使用已配置 E2AG 的执行入口。")}</p>}
        </section>
        {!terminal(detail.state) && detail.state !== "reconciliation_required" && active?.output_excerpt &&
          <section className="tr-card"><h3>{translateUI("最近输出")}</h3><pre className="tr-output">{active.output_excerpt}</pre></section>}

        <details className="tr-card"><summary>{translateUI("执行记录与来源")}</summary>
          <p className="tr-muted">{translateUI("任务")} {detail.id}</p>
          <p className="tr-muted">{translateUI("输入记录摘要")} · SHA256 {detail.sample.sha256}</p>
          {typeof detail.sample.document_digest === "string" && <p className="tr-muted">{translateUI("文件摘要")} · SHA256 {detail.sample.document_digest}</p>}
          {detail.attempts.map(a => <div className="tr-attempt" key={a.id}><Badge state={a.state} /><span>{translateUI("尝试")}{translateUI(a.epoch)}</span><code>{a.id}</code><small>{translateUI("会话")}{translateUI(a.session_id || "尚未创建")}{translateUI("· 进程")}{translateUI(a.process_id || "未知")}</small></div>)}
          {detail.attempts_has_more && <p className="tr-muted">{translateUI("此处显示最近 20 次尝试。")}</p>}
          {(terminal(detail.state) || detail.state === "reconciliation_required") && active?.output_excerpt &&
            <><p className="tr-muted">{translateUI("最近输出")} · {time(active.last_output_at)}</p><pre className="tr-output">{active.output_excerpt}</pre></>}
          <ol className="tr-timeline">{detail.events.map(e => <li key={e.id}><time>{translateUI(time(e.created_at))}</time><span>{translateUI(LABELS[e.state] || e.state)}</span><code>{e.type}</code></li>)}</ol>
        </details>
        <RunEvidencePanel runId={detail.id} />
        <section className="tr-card">
          <RunDiagnostics value={detail.diagnostics} />
          {detail.model_usage && (detail.model_usage.items.length > 0 || detail.model_usage.at_limit) && <section className="tr-notice tr-usage" aria-label={translateUI("模型用量")}>
            <strong>{translateUI("模型用量")}</strong><p>{translateUI("Agent 报告值，尚未与服务商账单核销。上下文占用不计作输入消耗；不同会话与单位不合计。")}</p>
            {detail.model_usage.items.map(row => <div key={`${row.attempt_id}-${row.kind}`}><small>{row.session_id} · {row.attempt_id.slice(0,8)} · {time(row.recorded_at)}</small>
              {row.quality === "invalid" ? <p>{translateUI("用量报告无效，等待来源修正。")}</p> : row.kind === "acp_session" ? <p>{translateUI("上下文占用")}: {String(row.values.used)}/{String(row.values.size)}{typeof row.values.cost === "object" && <> · {translateUI("会话累计费用")}: {row.values.cost.amount} {row.values.cost.unit}</>}</p> : <p>{translateUI("报告 Token（累计范围未确认）")}: {translateUI("输入")}: {String(row.values.inputTokens)} · {translateUI("输出")}: {String(row.values.outputTokens)} · {translateUI("报告总量")}: {String(row.values.totalTokens)}</p>}
            </div>)}
            {detail.model_usage.at_limit && <p>{translateUI("仅显示最近 100 项用量快照。")}</p>}
          </section>}
          <div className="tr-actions"><button disabled={exporting} onClick={async()=>{
            setExporting(true);setActionError("");
            try{await runtimeApi.diagnosticExport(detail.id);}catch(error){setActionError(errorText(error));}finally{setExporting(false);}
          }}>{translateUI(exporting?"正在导出诊断包…":"导出脱敏诊断包")}</button></div>
          <p className="tr-muted">{translateUI("诊断包保留状态与关联，排除业务正文、凭据和原始输出；截断及权限范围见包内清单。")}</p>
        </section>
      </Fragment>}
    </main></div>
  </section>;
}
