import { useCallback, useEffect, useState } from "react";
import PreferencesControls from "../../components/PreferencesControls";
import { usePreferences } from "../../lib/preferences";
import "../workbench/workbench.css";
import "./workforce.css";
import { sections } from "./routes";

type Department = {id:string; name:string; parent_id:string|null; leader_id:string|null; active:number; version:number};
type Member = {id:string; name:string; department_id:string; active:number; version:number};
type Employee = {id:string; state:string; version:number; draft:number; active:number|null; assignment:{department_id:string;owner_id:string}; definition:{name:string;role:string;responsibilities:string;bindings:Record<string,{profile_id:string}>}};
type Work = {key:string;employee:string;revision:number;kind:string;run_id:string|null;goal:string;state:string;observed_at:number|null};
type State = {work:Work[];work_total:number;organization:string; actor:string; role:string; departments:Department[]; members:Member[]; employees:Employee[]; templates:{id:string;name:string;role:string}[]; accounts:string[]};
type RunView = {verified_result?:{summary?:string;evidence?:unknown[]};id:string;state:string;artifacts:{id:string;kind:string;digest:string}[];attempts:{id:string;process_id:number;session_id:string;state:string}[];[key:string]:unknown};
type History = {requests:{key:string;kind:string;run_id:string|null;observation:string|null;observed_at:number|null}[]};
const status:Record<string,[string,string]> = {draft:["草稿","Draft"],active:["已启用","Active"],disabling:["停用对账中","Disabling"],disabled:["已停用","Disabled"],queued:["排队中","Queued"],running:["执行中","Running"],succeeded:["已完成","Succeeded"],failed:["失败","Failed"],cancelled:["已取消","Cancelled"],unconfirmed:["待查询","Not observed"]};
const errors:Record<string,string> = {SUCCESSFUL_TRIAL_REQUIRED:"请先完成当前版本的试运行",DEPARTMENT_CYCLE:"部门不能移到自身或其下级",DEPARTMENT_IN_USE:"请先转移子部门、成员和数字员工",OWNER_IN_USE:"请先停用该负责人管理的数字员工",LEADER_IN_USE:"请先更换部门负责人",ORGANIZATION_VERSION_CONFLICT:"数据已变化，请刷新后重试",AUTHENTICATION_REQUIRED:"请使用有效的 No.N1 管理凭据",ACCOUNT_ALREADY_ASSIGNED:"执行身份已被使用，请刷新",EMPLOYEE_NOT_ACTIVE:"员工尚未启用或已停用",RUN_NOT_LINKED:"该任务不属于此员工",ORIGIN_DENIED:"当前页面来源未获准连接管理服务"};

export default function WorkforcePage({sub,navigate=(path:string)=>{window.location.href=path;}}:{sub:string;navigate?:(path:string)=>void}) {
  const {locale}=usePreferences();
  const en=locale==="en";
  const t=(cn:string,english:string)=>en?english:cn;
  const [token,setToken]=useState(""); const [login,setLogin]=useState("");
  const [data,setData]=useState<State|null>(null);const [error,setError]=useState("");const [busy,setBusy]=useState(false);
  const [form,setForm]=useState<"department"|"member"|"employee"|null>(null);
  const [edit,setEdit]=useState<Department|Member|null>(null);
  const [creationKey,setCreationKey]=useState(()=>crypto.randomUUID());
  const [selected,setSelected]=useState<Employee|null>(null);const [action,setAction]=useState<"trial"|"submit">("trial");
  const [inputs,setInputs]=useState<{id:string;name?:string;title?:string}[]>([]);
  const [history,setHistory]=useState<History|null>(null);const [run,setRun]=useState<RunView|null>(null);
  const [runKey,setRunKey]=useState(()=>crypto.randomUUID());
  const section=sub;
  const page=sections.find(x=>x.id===section);
  const api=useCallback(async <T,>(path:string,body?:unknown,method="POST"):Promise<T>=>{
    const response=await fetch(`/api/v1${path}`,{method:body===undefined?"GET":method,headers:{Authorization:`Bearer ${token}`,"Content-Type":"application/json"},...(body===undefined?{}:{body:JSON.stringify(body)})});
    const payload=await response.json().catch(()=>({error:"SERVICE_UNAVAILABLE"}));
    if(!response.ok)throw new Error(typeof payload.error==="string"?payload.error:typeof payload.detail==="string"?payload.detail:`HTTP ${response.status}`);
    return payload;
  },[token]);
  const refresh=useCallback(async()=>setData(await api<State>("/state")),[api]);
  useEffect(()=>{if(!token)return;let live=true;api<State>("/state").then(x=>{if(live){setData(x);setError("");}}).catch(e=>{if(live)setError(e.message);});return()=>{live=false;};},[token,api]);
  async function perform(operation:()=>Promise<void>){setBusy(true);setError("");try{await operation();await refresh();}catch(e){setError(e instanceof Error?e.message:"SERVICE_UNAVAILABLE");}finally{setBusy(false);}}
  async function openEmployee(e:Employee,kind:"trial"|"submit"){await perform(async()=>{setSelected(e);setAction(kind);setRun(null);setRunKey(crypto.randomUUID());setInputs(await api(`/employees/${e.id}/inputs`));setHistory(await api(`/employees/${e.id}`));});}
  const label=(value:string)=>status[value]?.[en?1:0]||value;
  const departmentName=(id:string|null)=>data?.departments.find(x=>x.id===id)?.name||t("顶层","Root");
  const memberName=(id:string|null)=>data?.members.find(x=>x.id===id)?.name||"—";
  const admin=data?.role==="admin";
  async function save(event:React.FormEvent<HTMLFormElement>){event.preventDefault();const values=Object.fromEntries(new FormData(event.currentTarget));await perform(async()=>{
    if(form==="employee")await api("/employees",{...values,key:creationKey});
    else {const collection=form==="department"?"departments":"members";const body={...values,...(form==="department"?{parent_id:values.parent_id||null,leader_id:values.leader_id||null}:{}),active:values.active!=="false",expected_version:edit?.version||0};await api(`/${collection}${edit?`/${edit.id}`:""}`,body,edit?"PUT":"POST");}
    setForm(null);setEdit(null);
  });}
  function departmentTree(parent:string|null=null):React.ReactNode {
    return <ul className="non1-tree">{data?.departments.filter(d=>d.parent_id===parent).map(d=><li key={d.id}><article className="wb-card"><h3>{d.name}</h3><p>{t("负责人","Lead")}: {memberName(d.leader_id)} · {d.active?t("启用","Active"):t("停用","Inactive")}</p>{admin&&<button onClick={()=>{setEdit(d);setForm("department");}}>{t("编辑部门","Edit department")}</button>}</article>{departmentTree(d.id)}</li>)}</ul>;
  }
  const departments=data?.departments.filter(d=>d.active)||[];
  function go(path:string) {setForm(null);setEdit(null);setSelected(null);setHistory(null);setInputs([]);setRun(null);navigate(path);}
  function follow(event:React.MouseEvent<HTMLAnchorElement>,path:string) {
    if(event.button!==0||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
    event.preventDefault();go(path);
  }
  function workList() {return <>
    <p className="wb-muted">{t("最近 100 条执行记录，共","Latest 100 execution records; total")} {data?.work_total||0} · {t("状态以标注的最近观测为准","States reflect their dated last observations")}</p>
    {!data?.work.length?<p>{t("暂无执行记录。从数字员工发起试运行或工作后，会在这里显示。","No execution records yet. Start a trial or work from a digital employee.")}</p>:data.work.map(w=><article className="wb-card non1-work" key={w.key}>
      <div><h3>{w.goal}</h3><p>{data.employees.find(e=>e.id===w.employee)?.definition.name||w.employee} · {w.kind==="trial"?t("试运行","Trial"):t("正式工作","Work")} · {label(w.state)}</p><small>{w.observed_at?`${t("最近观测","Last observation")}: ${new Date(w.observed_at*1000).toLocaleString()}`:t("尚无状态观测","No status observation")} · {w.run_id||t("提交待对账","Submission unconfirmed")}</small></div>
      <button disabled={busy} onClick={()=>void perform(async()=>{const employee=data.employees.find(e=>e.id===w.employee);if(!employee)return;go("/employees");setSelected(employee);setHistory(await api(`/employees/${employee.id}`));})}>{t("查看执行与成果","Inspect execution & results")}</button>
    </article>)}
  </>;}

  return <div className="workbench non1-management">
    <aside className="wb-sidebar">
      <a className="wb-brand" href="/" onClick={e=>follow(e,"/")}><span className="wb-brand-mark">N+</span><span>No.N1<small>{t("数字员工服务平台","Digital workforce service platform")}</small></span></a>
      <div className="wb-org"><span className="wb-org-icon">N</span><span>{data?.organization||"No.N1"}<small>{t("组织管理范围","Organization scope")}</small></span></div>
      <nav aria-label={t("主导航","Main navigation")}>{data&&sections.map(item=><a key={item.id} className={section===item.id?"active":""} aria-current={section===item.id?"page":undefined} href={item.path} onClick={e=>follow(e,item.path)}>{en?item.en:item.zh}{!item.live&&<small>{t("未开放","Not available")}</small>}</a>)}</nav>
      <div className="wb-sidebar-bottom"><small>{t("由 DiOS 提供执行与治理能力","Execution and governance powered by DiOS")}</small></div>
    </aside>
    <div className="non1-body"><header className="non1-toolbar"><PreferencesControls />{data&&<span>{data.actor} · {data.role} <button onClick={()=>{setToken("");setLogin("");setData(null);setSelected(null);setHistory(null);setRun(null);setForm(null);setEdit(null);setInputs([]);}}>{t("退出","Sign out")}</button></span>}</header>
    <main className="non1-content">
      <h1>{page?(en?page.en:page.zh):t("页面不存在","Page not found")}</h1>
      <p className="wb-muted">{!page?.live?t("此功能尚未接入服务。","This function is not connected yet."):section!=="organization"&&section!=="employees"?t("当前组织的员工与执行记录。","Employees and execution records in the current organization."):section==="organization"?t("维护部门层级、真人成员与负责人。","Manage departments, people and responsible owners."):t("从岗位模板建档，试运行后启用，保留工作与成果历史。","Create from a role template, validate a trial, then activate with retained work history.")}</p>
      {error&&<div role="alert" className="non1-error">{en?error:errors[error]||error}</div>}
      {!data?<form className="non1-form wb-card" onSubmit={e=>{e.preventDefault();if(login===token)void perform(refresh);else setToken(login);}}><label>{t("No.N1 管理凭据","No.N1 management credential")}<input type="password" autoComplete="off" required value={login} onChange={e=>setLogin(e.target.value)}/></label><p>{t("使用平台管理员配置的凭据；仅在本页内存中保留。","Use the credential configured by your platform administrator. Kept in page memory only.")}</p><button className="wb-primary">{t("连接管理服务","Connect")}</button></form>:<>
      <div className="non1-actions"><button disabled={busy} onClick={()=>void perform(refresh)}>{t("刷新","Refresh")}</button>{admin&&(section==="organization"||section==="employees")&&(section==="organization"?<><button onClick={()=>{setForm("department");setEdit(null);}}>{t("新建部门","New department")}</button><button disabled={!departments.length} onClick={()=>{setForm("member");setEdit(null);}}>{t("添加真人成员","Add person")}</button></>:<button className="wb-primary" onClick={()=>{setForm("employee");setEdit(null);setCreationKey(crypto.randomUUID());}}>{t("新建数字员工","New digital employee")}</button>)}</div>
      {admin&&form&&((section==="organization"&&form!=="employee")||(section==="employees"&&form==="employee"))&&<form className="non1-form wb-card" onSubmit={save} key={`${form}-${edit?.id||"new"}`}><h2>{t("基本信息","Details")}</h2><label>{t("名称","Name")}<input name="name" required maxLength={120} defaultValue={edit?.name}/></label>
      {form==="department"?<><label>{t("上级部门","Parent department")}<select name="parent_id" defaultValue={(edit as Department)?.parent_id||""}><option value="">{t("顶层","Root")}</option>{departments.filter(x=>x.id!==edit?.id).map(d=><option key={d.id} value={d.id}>{d.name}</option>)}</select></label><label>{t("部门负责人","Department lead")}<select name="leader_id" defaultValue={(edit as Department)?.leader_id||""}><option value="">{t("暂不指定","Unassigned")}</option>{data.members.filter(x=>x.active).map(m=><option key={m.id} value={m.id}>{m.name}</option>)}</select></label></>:<label>{t("所属部门","Department")}<select name="department_id" required defaultValue={(edit as Member)?.department_id||""}><option value="">{t("选择部门","Choose department")}</option>{departments.map(d=><option key={d.id} value={d.id}>{d.name}</option>)}</select></label>}
      {form==="employee"&&<><label>{t("真人负责人","Human owner")}<select name="owner_id" required><option value="">{t("选择负责人","Choose owner")}</option>{data.members.filter(x=>x.active).map(m=><option key={m.id} value={m.id}>{m.name}</option>)}</select></label><label>{t("岗位模板","Role template")}<select name="template" required>{data.templates.map(x=><option value={x.id} key={x.id}>{x.name} · {x.role}</option>)}</select></label><label>{t("独立执行身份","Dedicated execution identity")}<select name="account" required><option value="">{t("选择可用身份","Choose available identity")}</option>{data.accounts.map(x=><option key={x}>{x}</option>)}</select></label>{!data.accounts.length&&<p>{t("暂无可用执行身份，请管理员补充预置身份。","No available execution identities. Ask an administrator to provision one.")}</p>}</>}
      {edit&&<label>{t("状态","Status")}<select name="active" defaultValue={edit.active?"true":"false"}><option value="true">{t("启用","Active")}</option><option value="false">{t("停用","Inactive")}</option></select></label>}
      <div className="non1-actions"><button disabled={busy} className="wb-primary">{t("保存","Save")}</button><button type="button" onClick={()=>{setForm(null);setEdit(null);}}>{t("取消","Cancel")}</button></div></form>}
      {section==="overview"&&<><div className="non1-grid non1-metrics"><article className="wb-card"><span>{t("数字员工","Digital employees")}</span><strong>{data.employees.length}</strong></article><article className="wb-card"><span>{t("已启用","Active")}</span><strong>{data.employees.filter(e=>e.state==="active").length}</strong></article><article className="wb-card"><span>{t("执行记录","Execution records")}</span><strong>{data.work_total}</strong></article></div><h2>{t("近期执行","Recent executions")}</h2>{workList()}</>}
      {section==="work"&&workList()}
      {!page?.live&&<section className="wb-card"><h2>{page?t("尚未开放","Not available yet"):t("找不到这个地址","This address was not found")}</h2><p>{page?t("入口已预留，接入真实服务后开放。","This entry is reserved until its service is connected."):t("请选择左侧菜单继续。","Choose a page from the navigation.")}</p></section>}
      {section==="organization"&&<><h2>{t("部门层级","Departments")}</h2>{departmentTree()}{!data.departments.length&&<p>{t("先创建一个部门，再添加真人负责人和数字员工。","Create a department, then add its human owner and digital employees.")}</p>}<h2>{t("真人成员","People")}</h2><div className="non1-grid">{data.members.map(m=><article className="wb-card" key={m.id}><h3>{m.name}</h3><p>{departmentName(m.department_id)} · {m.active?t("启用","Active"):t("停用","Inactive")}</p>{admin&&<button onClick={()=>{setEdit(m);setForm("member");}}>{t("编辑成员","Edit person")}</button>}</article>)}</div></>}
      {section==="employees"&&<>
      {!data.employees.length&&<p>{t("尚无数字员工。请先在组织与成员中建立部门和负责人，再从岗位模板创建。","No digital employees yet. Set up a department and owner, then create from a role template.")}</p>}
      <div className="non1-grid">{data.employees.map(e=><article className="wb-card" key={e.id}><h2>{e.definition.name}</h2><span className="wb-badge">{label(e.state)}</span><p>{e.definition.role} · {departmentName(e.assignment.department_id)}</p><p>{t("负责人","Owner")}: {memberName(e.assignment.owner_id)}</p><p>{e.definition.responsibilities}</p><small>{t("草稿版本","Draft revision")} {e.draft} · {t("发布版本","Published revision")} {e.active||"—"}</small><div className="non1-actions">{admin&&e.state!=="disabled"&&<><button disabled={busy||e.state==="disabling"} onClick={()=>void openEmployee(e,"trial")}>{t("试运行","Trial")}</button><button disabled={busy||e.state==="disabling"||e.active===e.draft} onClick={()=>void perform(async()=>{await api(`/employees/${e.id}/publish`,{expected_version:e.version});})}>{t("启用","Activate")}</button>{e.state==="active"&&<button disabled={busy} onClick={()=>void openEmployee(e,"submit")}>{t("发起工作","Start work")}</button>}<button disabled={busy} onClick={()=>{if(window.confirm(t("停用将撤销此员工执行授权，历史保留。继续？","Disable this employee and revoke execution authority? History is retained.")))void perform(async()=>{await api(`/employees/${e.id}/disable`,{expected_version:e.version});setInputs([]);setSelected(null);setRun(null);});}}>{t("停用","Disable")}</button></>}<button onClick={()=>void perform(async()=>{setSelected(e);setHistory(await api(`/employees/${e.id}`));setInputs([]);setRun(null);})}>{t("历史","History")}</button></div></article>)}</div>
      {selected&&<section className="wb-card"><h2>{selected.definition.name}</h2>{inputs.length>0&&admin&&<form className="non1-form" onSubmit={e=>{e.preventDefault();const body=Object.fromEntries(new FormData(e.currentTarget));void perform(async()=>{const receipt=await api<{run_id:string}>(`/employees/${selected.id}/${action}`,{...body,key:runKey});setHistory(await api(`/employees/${selected.id}`));setRun(await api(`/employees/${selected.id}/runs/${receipt.run_id}`));});}}><label>{t("工作类型","Work type")}<select name="work_type">{Object.keys(selected.definition.bindings).map(x=><option key={x}>{x}</option>)}</select></label><label>{t("登记输入","Registered input")}<select name="sample">{inputs.map(x=><option key={x.id} value={x.id}>{x.name||x.title||x.id}</option>)}</select></label><label>{t("工作目标","Goal")}<textarea name="goal" required maxLength={4000}/></label><button disabled={busy} className="wb-primary">{action==="trial"?t("提交试运行","Submit trial"):t("提交工作","Submit work")}</button></form>}
      <h3>{t("执行历史","Execution history")}</h3>{history?.requests.map(x=><div className="non1-history" key={x.key}><span>{x.kind==="trial"?t("试运行","Trial"):t("工作","Work")} · {x.run_id||t("提交待对账","Submission unconfirmed")}</span><button disabled={busy||!x.run_id||(selected.state==="disabled"&&!x.observation)} onClick={()=>selected.state==="disabled"?setRun(JSON.parse(x.observation||"{}")):void perform(async()=>{setRun(await api(`/employees/${selected.id}/runs/${x.run_id}`));setHistory(await api(`/employees/${selected.id}`));})}>{selected.state==="disabled"?t("查看历史观测","View saved observation"):t("查询状态与成果","Inspect run & results")}</button>{x.observed_at&&<small>{t("最近观测","Last observation")}: {new Date(x.observed_at*1000).toLocaleString()} · {label(JSON.parse(x.observation||"{}").state||"unknown")}</small>}</div>)}
      {run&&<div><h3>{label(run.state)}{selected.state==="disabled"?t(" · 历史观测"," · Saved observation"):""}</h3><p>{run.verified_result?.summary}</p><p>{t("成果数量","Artifacts")}: {run.artifacts?.length||0}</p><p>{selected.state==="disabled"?t("员工已停用，此处保留最后一次观测及成果。","Employee disabled; showing the last saved observation and results."):t("再次查询可更新当前状态；查询失败不会重派任务。","Inspect again to refresh. Failed observations never redispatch work.")}</p><details><summary>{t("执行与成果详情","Execution and artifact details")}</summary><pre>{JSON.stringify(run,null,2)}</pre></details></div>}</section>}
      </>}
      </>}
    </main></div>
  </div>;
}
