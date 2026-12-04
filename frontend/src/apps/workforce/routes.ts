export const sections = [
  {id:"overview",path:"/",zh:"工作总览",en:"Overview",live:true},
  {id:"work",path:"/work",zh:"工作与成果",en:"Work & results",live:true},
  {id:"approvals",path:"/approvals",zh:"审批与复核",en:"Approvals",live:false},
  {id:"employees",path:"/employees",zh:"数字员工",en:"Digital employees",live:true},
  {id:"organization",path:"/organization",zh:"组织与成员",en:"Organization & people",live:true},
  {id:"workspaces",path:"/workspaces",zh:"工作空间",en:"Workspaces",live:false},
  {id:"knowledge",path:"/knowledge",zh:"知识与记忆",en:"Knowledge & memory",live:false},
  {id:"studio",path:"/studio",zh:"Studio",en:"Studio",live:false},
  {id:"governance",path:"/governance",zh:"运行与治理",en:"Operations & governance",live:false},
] as const;
// Exact aliases only. Fragments are interpreted by the client, never by the server.
const legacy:Record<string,string> = {overview:"/",employees:"/employees",organization:"/organization",work:"/work",works:"/work",approvals:"/approvals",spaces:"/workspaces",workspaces:"/workspaces",knowledge:"/knowledge",studio:"/studio",operations:"/governance",governance:"/governance"};
export function resolveRoute(path:string,hash="") {
  const match=hash.match(/^#\/?(?:workforce\/|workbench\/(?:employee|supervisor|admin)\/)([a-z]+)$/);
  if ((path==="/"||path==="/dios"||path==="/dios/") && match && legacy[match[1]]) return {path:legacy[match[1]],replace:true};
  if(path==="/dios/"||path==="/dios") return {path:"/",replace:true};
  const canonical=path.length>1?path.replace(/\/$/,""):path;
  return {path:canonical,replace:canonical!==path};
}
export function sectionFor(path:string) {return sections.find(x=>x.path===path);}
