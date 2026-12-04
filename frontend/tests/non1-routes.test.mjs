import test from "node:test";
import assert from "node:assert/strict";
import {resolveRoute,sectionFor,sections} from "../src/apps/workforce/routes.ts";
test("canonical paths do not encode roles or the supporting runtime",()=>{
  for(const page of sections){assert.equal(sectionFor(page.path),page);assert.deepEqual(resolveRoute(page.path),{path:page.path,replace:false});}
  assert.equal(new Set(sections.map(x=>x.path)).size,sections.length);
});
test("legacy fragments map only through the explicit alias table",()=>{
  for(const role of ['employee','supervisor','admin'])assert.deepEqual(resolveRoute('/dios/',`#workbench/${role}/employees`),{path:'/employees',replace:true});
  assert.equal(resolveRoute('/dios/','#workforce/organization').path,'/organization');
  assert.equal(resolveRoute('/','#workbench/admin/overview').path,'/');
  assert.equal(resolveRoute('/dios/','#workbench/employee/spaces').path,'/workspaces');
  assert.equal(resolveRoute('/dios/','#workbench/employee/operations').path,'/governance');
  assert.equal(resolveRoute('/employees','#workbench/admin/organization').path,'/employees');
  assert.notEqual(resolveRoute('/dios/','#workforce/https://evil.invalid').path,'https://evil.invalid');
});
test("trailing slash normalizes; unknown resources are not employees",()=>{
  assert.deepEqual(resolveRoute('/organization/'),{path:'/organization',replace:true});
  assert.equal(sectionFor('/does-not-exist'),undefined);
  assert.equal(sectionFor('/employees/arbitrary-id'),undefined);
});
