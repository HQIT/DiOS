"""No.N1 organization references; no organization semantics enter DiOS."""
import json
from uuid import uuid4
from .registry import check, encoded

class Organization:
    def __init__(self, registry):
        self.r = registry
        self.db = registry.db
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS non1_departments (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, parent_id TEXT, leader_id TEXT,
          active INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS non1_members (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, department_id TEXT NOT NULL,
          active INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS non1_assignments (
          employee TEXT PRIMARY KEY, department_id TEXT NOT NULL, owner_id TEXT NOT NULL, account TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS non1_requests (
          key TEXT PRIMARY KEY, employee TEXT NOT NULL, revision INTEGER NOT NULL,
          kind TEXT NOT NULL, request TEXT NOT NULL, run_id TEXT, observation TEXT, observed_at REAL);
        CREATE TABLE IF NOT EXISTS non1_audit (
          id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL, action TEXT NOT NULL,
          resource TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        """)

    def audit(self, actor, action, resource, detail):
        self.db.execute('INSERT INTO non1_audit(actor,action,resource,detail) VALUES (?,?,?,?)',
                        (actor, action, resource, encoded(detail)))

    def rows(self, table):
        check(table in ('departments','members','assignments'), 'INVALID_COLLECTION')
        return [dict(r) for r in self.db.execute('SELECT * FROM non1_'+table+' ORDER BY rowid')]

    def get(self, table, id):
        check(table in ('departments','members'), 'INVALID_COLLECTION')
        row=self.db.execute('SELECT * FROM non1_'+table+' WHERE id=?',(id,)).fetchone()
        check(row is not None, 'ORGANIZATION_OBJECT_NOT_FOUND')
        return dict(row)

    def active(self, table, id):
        row=self.get(table,id);check(row['active'], 'ORGANIZATION_OBJECT_INACTIVE');return row

    def assignment(self, employee):
        row=self.db.execute('SELECT * FROM non1_assignments WHERE employee=?',(employee,)).fetchone()
        check(row is not None, 'EMPLOYEE_NOT_MANAGED');return dict(row)

    def eligible(self, employee):
        row=self.assignment(employee)
        self.active('departments', row['department_id']);self.active('members',row['owner_id'])
        return row

    def save_department(self, value, actor, id=None):
        parent=value.get('parent_id');leader=value.get('leader_id')
        if parent:
            self.active('departments',parent)
            current=parent
            while current:
                check(current != id, 'DEPARTMENT_CYCLE')
                current=self.get('departments',current)['parent_id']
        if leader:self.active('members',leader)
        with self.db:
            if id:
                old=self.get('departments',id)
                check(old['version']==value['expected_version'],'ORGANIZATION_VERSION_CONFLICT')
                if not value['active']:
                    for table,field in [('departments','parent_id'),('members','department_id')]:
                        check(not self.db.execute('SELECT 1 FROM non1_'+table+' WHERE '+field+'=? AND active=1',(id,)).fetchone(),'DEPARTMENT_IN_USE')
                    check(not self.db.execute("SELECT 1 FROM non1_assignments a JOIN employees e ON e.id=a.employee WHERE a.department_id=? AND e.state!='disabled'",(id,)).fetchone(),'DEPARTMENT_IN_USE')
                self.db.execute('UPDATE non1_departments SET name=?,parent_id=?,leader_id=?,active=?,version=version+1 WHERE id=?',
                    (value['name'],parent,leader,value['active'],id))
            else:
                check(value['expected_version']==0,'ORGANIZATION_VERSION_CONFLICT')
                id='dept-'+uuid4().hex
                self.db.execute('INSERT INTO non1_departments(id,name,parent_id,leader_id,active) VALUES (?,?,?,?,?)',(id,value['name'],parent,leader,value['active']))
            self.audit(actor,'department.saved',id,value)
        return self.get('departments',id)

    def save_member(self,value,actor,id=None):
        self.active('departments',value['department_id'])
        with self.db:
            if id:
                old=self.get('members',id)
                check(old['version']==value['expected_version'],'ORGANIZATION_VERSION_CONFLICT')
                if not value['active']:
                    check(not self.db.execute("SELECT 1 FROM non1_assignments a JOIN employees e ON e.id=a.employee WHERE a.owner_id=? AND e.state!='disabled'",(id,)).fetchone(),'OWNER_IN_USE')
                    check(not self.db.execute('SELECT 1 FROM non1_departments WHERE leader_id=? AND active=1',(id,)).fetchone(),'LEADER_IN_USE')
                self.db.execute('UPDATE non1_members SET name=?,department_id=?,active=?,version=version+1 WHERE id=?',(value['name'],value['department_id'],value['active'],id))
            else:
                check(value['expected_version']==0,'ORGANIZATION_VERSION_CONFLICT')
                id='member-'+uuid4().hex
                self.db.execute('INSERT INTO non1_members(id,name,department_id,active) VALUES (?,?,?,?)',(id,value['name'],value['department_id'],value['active']))
            self.audit(actor,'member.saved',id,value)
        return self.get('members',id)

    def employees(self):
        result=[]
        for a in self.rows('assignments'):
            e=self.r.get(a['employee'])
            result.append(dict(e, assignment=a, definition=self.r.revision(e['id'],e['draft'])))
        return result

    def work(self):
        rows=self.db.execute('SELECT * FROM non1_requests ORDER BY rowid DESC LIMIT 100').fetchall()
        result=[]
        for row in rows:
            observation=json.loads(row['observation']) if row['observation'] else {}
            request=json.loads(row['request'])
            result.append(dict(key=row['key'],employee=row['employee'],revision=row['revision'],
                kind=row['kind'],run_id=row['run_id'],goal=request.get('goal',''),
                state=observation.get('state','unconfirmed'),observed_at=row['observed_at']))
        return result
