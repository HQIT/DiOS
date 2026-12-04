import { useEffect, useState } from "react";
import WorkforcePage from "./apps/workforce/WorkforcePage";
import { resolveRoute, sectionFor } from "./apps/workforce/routes";

function currentPath() {
  const route=resolveRoute(location.pathname,location.hash);
  if(route.replace) history.replaceState(null,"",route.path+location.search);
  return route.path;
}
export default function Non1App() {
  const [path,setPath]=useState(currentPath);
  useEffect(()=>{
    document.title="No.N1";
    const changed=()=>setPath(currentPath());
    window.addEventListener("popstate",changed);
    window.addEventListener("hashchange",changed);
    return ()=>{window.removeEventListener("popstate",changed);window.removeEventListener("hashchange",changed);};
  },[]);
  function navigate(path:string) {if(path===location.pathname)return;history.pushState(null,"",path);setPath(path);}
  return <WorkforcePage sub={sectionFor(path)?.id||"not-found"} navigate={navigate}/>;
}
