import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { AdminDialog } from './admin-controls'
import { api, errorText, json } from './api'

type User = { id: string; username: string; active: boolean; roles: string[] }
type Resource = { code: string; name: string }
type Role = Resource & { id: string; resources: string[] }
type Action = { type: 'newUser' | 'newRole' } | { type: 'status' | 'assign'; user: User } | { type: 'resources'; role: Role }
const resourceGroups = [
  { label: '问答与资料', prefix: ['chat:', 'library:'] },
  { label: '文件夹', prefix: ['folder:'] },
  { label: '文档', prefix: ['document:'] },
  { label: '用户与权限', prefix: ['rbac:'] },
]

function Choices({ options, selected, onChange, disabled, locked }: {
  options: Resource[]
  selected: string[]
  onChange: (next: string[]) => void
  disabled?: boolean
  locked?: string
}) {
  return <div className="admin-choices">{options.map(item => <label key={item.code}>
    <input type="checkbox" checked={selected.includes(item.code)} disabled={disabled || locked === item.code}
      onChange={event => onChange(event.target.checked ? [...selected, item.code] : selected.filter(code => code !== item.code))}/>
    {item.name}</label>)}</div>
}

function AccessDialog({ action, roles, resources, lastAdmin, onClose, onSaved }: {
  action: Action
  roles: Role[]
  resources: Resource[]
  lastAdmin: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const [choices, setChoices] = useState('user' in action ? action.user.roles : 'role' in action ? action.role.resources : [])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const disableUser = action.type === 'status' && action.user.active
  const losesAdmin = lastAdmin && (disableUser || (action.type === 'assign' && !choices.includes('admin')))
  let title: string
  let submit: string
  let content
  switch (action.type) {
    case 'newUser':
      title = '新建用户'
      submit = '创建用户'
      content = <>
        <label>用户名<input name="username" autoFocus required pattern="[A-Za-z0-9_.\-]+" maxLength={64}/></label>
        <label>初始密码<input name="password" type="password" autoComplete="new-password" minLength={12} maxLength={128}
          required placeholder="12–128 个字符"/></label>
        <label>初始角色<select name="role" defaultValue="interviewer" required>
          {roles.map(role => <option key={role.id} value={role.code}>{role.name}</option>)}
        </select></label>
      </>
      break
    case 'newRole':
      title = '新建角色'
      submit = '创建角色'
      content = <>
        <label>角色名称<input name="name" autoFocus maxLength={120} required/></label>
        <label>角色编码<input name="code" maxLength={48} pattern="[a-z][a-z0-9_\-]*" required/></label>
        <p className="muted">以小写字母开头，可包含小写字母、数字、下划线和短横线。</p>
      </>
      break
    case 'assign':
      title = '分配角色'
      submit = '保存角色'
      content = <>
        <p className="admin-info">用户 · {action.user.username}</p>
        <Choices options={roles} selected={choices} onChange={setChoices} disabled={busy}
          locked={lastAdmin ? 'admin' : undefined}/>
        {lastAdmin && <p className="muted">至少保留一个启用的管理员。</p>}
      </>
      break
    case 'status':
      title = disableUser ? '停用用户' : '启用用户'
      submit = disableUser ? '确认停用' : '确认启用'
      content = <>
        <p>确认{disableUser ? '停用' : '启用'}「{action.user.username}」？</p>
        <p className={disableUser ? 'admin-warning' : 'admin-info'}>{disableUser
          ? '停用将撤销该用户的登录会话，保留账号和历史数据。'
          : '该用户可以重新登录，已撤销的会话不会恢复。'}</p>
        {losesAdmin && <p className="error" role="alert">最后一个启用的管理员不可停用。</p>}
      </>
      break
    case 'resources': {
      title = '配置权限'
      submit = '保存权限'
      const other = resources.filter(item => !resourceGroups.some(group => group.prefix.some(prefix => item.code.startsWith(prefix))))
      const groups = [...resourceGroups.map(group => ({
        label: group.label, items: resources.filter(item => group.prefix.some(prefix => item.code.startsWith(prefix))),
      })), { label: '其他', items: other }]
      content = <>
        <p className="admin-info">角色 · {action.role.name}</p>
        {groups.filter(group => group.items.length).map(group => <fieldset key={group.label} className="admin-choice-group">
          <legend>{group.label}</legend>
          <Choices options={group.items} selected={choices} onChange={setChoices} disabled={busy}
            locked={action.role.code === 'admin' ? 'rbac:manage' : undefined}/>
        </fieldset>)}
        <p className="muted">调整会影响拥有该角色的全部用户。</p>
      </>
      break
    }
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    const fields = new FormData(event.currentTarget)
    setBusy(true)
    setError('')
    try {
      switch (action.type) {
        case 'newUser':
          await api('/admin/users', json('POST', {
            username: fields.get('username'), password: fields.get('password'), roles: [fields.get('role')],
          }))
          break
        case 'newRole':
          await api('/admin/roles', json('POST', { code: fields.get('code'), name: fields.get('name') }))
          break
        case 'status':
          await api(`/admin/users/${action.user.id}`, json('PATCH', { active: !action.user.active }))
          break
        case 'assign':
          await api(`/admin/users/${action.user.id}/roles`, json('PUT', { roles: choices }))
          break
        case 'resources':
          await api(`/admin/roles/${action.role.id}/resources`, json('PUT', { resources: choices }))
          break
      }
      onSaved()
    } catch (exception) {
      setError(errorText(exception))
    } finally {
      setBusy(false)
    }
  }

  return <AdminDialog title={title} onClose={onClose} onSubmit={save} busy={busy} error={error} submit={submit}
    disabled={losesAdmin || (action.type === 'newUser' && !roles.length)} destructive={disableUser}>
    <fieldset disabled={busy} className="admin-form-fields">{content}</fieldset>
  </AdminDialog>
}

export function UserPermissions() {
  const [users, setUsers] = useState<User[]>([])
  const [roles, setRoles] = useState<Role[]>([])
  const [resources, setResources] = useState<Resource[]>([])
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [loading, setLoading] = useState(true)
  const [action, setAction] = useState<Action | null>(null)
  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true)
    try {
      const [accounts, roleList, resourceList] = await Promise.all([
        api<User[]>('/admin/users', { signal }), api<Role[]>('/admin/roles', { signal }),
        api<Resource[]>('/admin/resources', { signal }),
      ])
      if (signal?.aborted) return
      setUsers(accounts); setRoles(roleList); setResources(resourceList)
      setError('')
    } catch (exception) {
      if (!signal?.aborted) setError(errorText(exception))
    } finally {
      if (!signal?.aborted) setLoading(false)
    }
  }, [])
  useEffect(() => {
    const controller = new AbortController()
    void load(controller.signal)
    return () => controller.abort()
  }, [load])

  const roleNames = new Map(roles.map(role => [role.code, role.name]))
  const admins = users.filter(user => user.active && user.roles.includes('admin'))
  return <>
    {error && <p className="error admin-feedback" role="alert">{error}
      <button type="button" className="admin-text-button" onClick={() => void load()}>重新加载</button></p>}
    {notice && <p className="notice admin-feedback" role="status">{notice}</p>}
    {loading && <p className="muted" role="status">正在读取用户与权限…</p>}
    <div className="admin-access-grid" aria-busy={loading}>
      <section className="admin-card">
        <div className="admin-heading"><h2>用户</h2><button type="button" className="secondary"
          disabled={loading || !roles.length} onClick={() => setAction({ type: 'newUser' })}>＋ 新建用户</button></div>
        {users.map(user => <div className="admin-access-row" key={user.id}>
          <div><strong>{user.username}</strong><p className="muted">{user.roles.map(code => roleNames.get(code) ?? code).join('、') || '无角色'}
            {' · '}{user.active ? '启用' : '停用'}</p></div>
          <div className="row">
            <button type="button" className="admin-text-button" disabled={loading} onClick={() => setAction({ type: 'assign', user })}>分配角色</button>
            <button type="button" className={`admin-text-button${user.active ? ' admin-red' : ''}`} disabled={loading}
              onClick={() => setAction({ type: 'status', user })}>{user.active ? '停用' : '启用'}</button>
          </div>
        </div>)}
      </section>
      <section className="admin-card">
        <div className="admin-heading"><h2>角色与资源</h2><button type="button" className="secondary"
          disabled={loading} onClick={() => setAction({ type: 'newRole' })}>＋ 新建角色</button></div>
        {roles.map(role => <div className="admin-access-row" key={role.id}>
          <div><strong>{role.name}</strong><p className="muted">{role.code} · {role.resources.length} 项权限</p></div>
          <button type="button" className="admin-text-button" disabled={loading}
            onClick={() => setAction({ type: 'resources', role })}>配置权限</button>
        </div>)}
      </section>
    </div>
    {action && <AccessDialog action={action} roles={roles} resources={resources}
      lastAdmin={'user' in action && admins.length === 1 && admins[0].id === action.user.id}
      onClose={() => setAction(null)} onSaved={() => { setAction(null); setNotice('已保存。'); void load() }}/>}
  </>
}
