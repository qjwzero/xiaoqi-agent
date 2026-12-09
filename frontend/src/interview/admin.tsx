import { useCallback, useEffect, useMemo, useState, type DragEvent, type FormEvent } from 'react'
import { api, documentKindLabels, errorText, json, type Access, type DocumentKind } from './api'
import { MarkdownEditor } from './markdown-editor'

type Visibility = 'inherit' | 'public' | 'private'
type Folder = { id: string; parent_id: string | null; name: string; visibility: Visibility; is_public: boolean }
type DocumentRow = {
  id: string
  filename: string
  kind: DocumentKind
  project_name: string | null
  status: 'pending' | 'processing' | 'ready' | 'failed'
  vector_status: 'pending' | 'processing' | 'failed' | null
  vector_error: string | null
  can_vectorize: boolean
  published: boolean
  visibility: Visibility
  is_public: boolean
  editable: boolean
  uploaded: boolean
  has_draft: boolean
  error?: string
}
type UserRow = { id: string; username: string; active: boolean; roles: string[] }
type Role = { id: string; code: string; name: string; resources: string[] }
type Resource = { code: string; name: string }

const documentStatuses: Record<DocumentRow['status'], string> = {
  pending: '解析中 · 排队', processing: '解析中', ready: '就绪', failed: '解析失败',
}
const vectorStatuses = { pending: '向量化排队中', processing: '向量化处理中', failed: '向量化失败' }

function VisibilitySelect({ label, value, disabled, onChange }: {
  label: string; value: Visibility; disabled: boolean; onChange: (value: Visibility) => void
}) {
  return <select aria-label={label} value={value} disabled={disabled}
    onChange={event => onChange(event.target.value as Visibility)}>
    <option value="inherit">继承文件夹</option>
    <option value="public">公开</option>
    <option value="private">私有</option>
  </select>
}

type FolderTreeControls = {
  current: string | null
  choose: (id: string | null) => void
  dragAllowed: boolean
  pending: boolean
  dropTarget: string | null | undefined
  start: (event: DragEvent<HTMLButtonElement>, id: string) => void
  over: (event: DragEvent<HTMLButtonElement>, id: string | null) => void
  leave: (id: string | null) => void
  drop: (event: DragEvent<HTMLButtonElement>, id: string | null) => void
  end: () => void
}

function FolderButton({ id, name, controls }: { id: string | null; name: string; controls: FolderTreeControls }) {
  return <button type="button" aria-current={controls.current === id ? 'true' : undefined}
    className={controls.dropTarget === id ? 'folder-drop-target' : undefined}
    disabled={controls.pending} draggable={id !== null && controls.dragAllowed}
    onClick={() => controls.choose(id)}
    onDragStart={event => { if (id !== null) controls.start(event, id) }}
    onDragOver={event => controls.over(event, id)}
    onDragLeave={() => controls.leave(id)}
    onDrop={event => controls.drop(event, id)} onDragEnd={controls.end}>
    <span className="folder-icon" aria-hidden="true"/><span>{name}</span>
  </button>
}

function FolderTree({ childrenByParent, controls, parent = null }: {
  childrenByParent: Map<string | null, Folder[]>; controls: FolderTreeControls; parent?: string | null
}) {
  const children = childrenByParent.get(parent) ?? []
  if (children.length === 0) return null
  return <ul>{children.map(folder => <li key={folder.id}>
    <FolderButton id={folder.id} name={folder.name} controls={controls}/>
    <FolderTree childrenByParent={childrenByParent} controls={controls} parent={folder.id}/>
  </li>)}</ul>
}

function canMoveFolder(folders: Map<string, Folder>, source: string, target: string | null) {
  const original = folders.get(source)
  if (!original || original.parent_id === target) return false
  let ancestor = target
  while (ancestor !== null) {
    if (ancestor === source) return false
    const parent = folders.get(ancestor)
    if (!parent) return false
    ancestor = parent.parent_id
  }
  return true
}

function folderPath(folders: Map<string, Folder>, id: string) {
  const names: string[] = []
  let folder = folders.get(id)
  while (folder) {
    names.push(folder.name)
    folder = folder.parent_id ? folders.get(folder.parent_id) : undefined
  }
  return names.reverse().join(' / ')
}

function Library({ permissions }: { permissions: string[] }) {
  const [folders, setFolders] = useState<Folder[]>([])
  const [folder, setFolder] = useState<string | null>(null)
  const [docs, setDocs] = useState<DocumentRow[]>([])
  const [name, setName] = useState('')
  const [kind, setKind] = useState('general')
  const [project, setProject] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [pending, setPending] = useState(false)
  const [operation, setOperation] = useState<'rename' | 'move' | 'delete' | null>(null)
  const [rename, setRename] = useState('')
  const [destination, setDestination] = useState('')
  const [dragging, setDragging] = useState<string | null>(null)
  const [dropTarget, setDropTarget] = useState<string | null | undefined>()
  const [editor, setEditor] = useState<{ documentId: string | null } | null>(null)
  const [category, setCategory] = useState<Pick<DocumentRow, 'id' | 'filename' | 'kind' | 'project_name'> | null>(null)
  const can = (resource: string) => permissions.includes(resource)
  const byId = useMemo(() => new Map(folders.map(item => [item.id, item])), [folders])
  const childrenByParent = useMemo(() => {
    const result = new Map<string | null, Folder[]>()
    for (const item of folders) {
      const siblings = result.get(item.parent_id)
      if (siblings) siblings.push(item)
      else result.set(item.parent_id, [item])
    }
    return result
  }, [folders])
  const selectedFolder = folder ? byId.get(folder) : undefined

  const refreshFolders = useCallback(async () => setFolders(await api<Folder[]>('/folders')), [])
  const documentsPath = `/documents${folder ? `?folder_id=${folder}` : ''}`
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null)
  const refreshDocuments = useCallback(async () => setDocs(await api<DocumentRow[]>(documentsPath)), [documentsPath])
  useEffect(() => { void refreshFolders().catch(error => setError(errorText(error))) }, [refreshFolders])
  useEffect(() => {
    let active = true
    const refresh = async () => {
      try {
        const rows = await api<DocumentRow[]>(documentsPath)
        if (active) setDocs(rows)
      } catch (error) {
        if (active) setError(errorText(error))
      }
    }
    void refresh()
    const interval = window.setInterval(() => void refresh(), 2200)
    return () => { active = false; window.clearInterval(interval) }
  }, [documentsPath])

  async function action(work: () => Promise<unknown>, message: string, updateDocuments = true) {
    setError('')
    setNotice('')
    setPending(true)
    try {
      await work()
      setNotice(message)
      if (updateDocuments) await refreshDocuments()
    } catch (error) { setError(errorText(error)) } finally { setPending(false) }
  }

  function newFolder(event: FormEvent) {
    event.preventDefault()
    void action(async () => {
      await api<Folder>('/folders', json('POST', { name, parent_id: folder }))
      setName('')
      await refreshFolders()
    }, '文件夹已创建。', false)
  }

  function chooseFolder(id: string | null) {
    if (pending || id === folder) return
    setDocs([])
    setFolder(id)
    setOperation(null)
    setDeleteTarget(null)
    setCategory(null)
  }

  function moveFolder(source: string, parentId: string | null) {
    if (pending || !can('folder:edit') || !canMoveFolder(byId, source, parentId)) return
    void action(async () => {
      await api<Folder>(`/folders/${source}`, json('PATCH', { parent_id: parentId }))
      setOperation(null)
      await refreshFolders()
    }, '文件夹已移动。')
  }

  function saveName(event: FormEvent) {
    event.preventDefault()
    if (!selectedFolder || !rename.trim() || rename.trim() === selectedFolder.name) return
    void action(async () => {
      await api<Folder>(`/folders/${selectedFolder.id}`, json('PATCH', { name: rename }))
      setOperation(null)
      await refreshFolders()
    }, '文件夹已重命名。', false)
  }

  function removeFolder() {
    if (!selectedFolder) return
    void action(async () => {
      const removed = await api<{ parent_id: string | null }>(`/folders/${selectedFolder.id}`, { method: 'DELETE' })
      setDocs([])
      setFolder(removed.parent_id)
      setOperation(null)
      setDeleteTarget(null)
      setCategory(null)
      await refreshFolders()
    }, '文件夹已删除，资料和子文件夹已移到上一级。', false)
  }

  function removeDocument(id: string) {
    void action(async () => {
      await api(`/documents/${id}`, { method: 'DELETE' })
      setDocs(rows => rows.filter(row => row.id !== id))
      setDeleteTarget(null)
      setCategory(current => current?.id === id ? null : current)
    }, '文档和检索片段已删除。')
  }

  function saveCategory(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!category) return
    void action(async () => {
      await api(`/documents/${category.id}/category`, json('PATCH', {
        kind: category.kind,
        project_name: category.kind === 'project' ? category.project_name : null,
      }))
      setCategory(null)
    }, '资料分类已更新。')
  }

  function endDrag() {
    setDragging(null)
    setDropTarget(undefined)
  }

  const treeControls: FolderTreeControls = {
    current: folder,
    choose: chooseFolder,
    dragAllowed: can('folder:edit') && !pending,
    pending,
    dropTarget,
    start(event, id) {
      if (!can('folder:edit') || pending) { event.preventDefault(); return }
      setDragging(id)
      event.dataTransfer.setData('text/plain', id)
      event.dataTransfer.effectAllowed = 'move'
    },
    over(event, id) {
      if (!dragging || pending || !canMoveFolder(byId, dragging, id)) return
      event.preventDefault()
      event.dataTransfer.dropEffect = 'move'
      setDropTarget(id)
    },
    leave(id) {
      setDropTarget(target => target === id ? undefined : target)
    },
    drop(event, id) {
      if (!dragging) return
      event.preventDefault()
      moveFolder(dragging, id)
      endDrag()
    },
    end: endDrag,
  }

  function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const payload = new FormData(form)
    if (folder) payload.set('folder_id', folder)
    void action(async () => {
      await api('/documents', { method: 'POST', body: payload })
      form.reset()
      setKind('general')
      setProject('')
    }, '文档已上传，后台正在解析。')
  }

  return <div className="workspace library-layout">
    <aside className="panel navigation">
      <h2>文件夹</h2>
      <div className="folder-tree nav-list">
        <FolderButton id={null} name="根目录" controls={treeControls}/>
        <FolderTree childrenByParent={childrenByParent} controls={treeControls}/>
      </div>
      {can('folder:edit') && folders.length > 0 && <p className="muted folder-hint">拖到目标文件夹可改变层级。</p>}
      {can('folder:create') && <form className="stack mini-form" onSubmit={newFolder}>
        <label htmlFor="folder-name">新建子文件夹</label>
        <input id="folder-name" value={name} maxLength={120} onChange={e => setName(e.target.value)} required/>
        <button className="secondary" disabled={pending || !name.trim()}>创建</button>
      </form>}
    </aside>
    <div className="stack">
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="notice" role="status">{notice}</p>}
      {can('document:upload') && <form className="panel stack" onSubmit={upload}>
        <h2>上传文档</h2>
        <label htmlFor="document-file">Markdown 或 Word（最大 10 MB）</label>
        <input id="document-file" name="file" type="file" accept=".md,.docx" required/>
        <p className="muted">Markdown 中的语雀图片会自动发送给 DeepSeek 识别。</p>
        <p className="muted">启用向量检索时，文档片段的文字会发送给 Embedding 服务。</p>
        <label htmlFor="document-kind">资料分类</label>
        <select id="document-kind" name="kind" value={kind} onChange={e => setKind(e.target.value)}>
          {Object.entries(documentKindLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
        {kind === 'project' && <>
          <label htmlFor="project-name">项目名称</label>
          <input id="project-name" name="project_name" value={project} onChange={e => setProject(e.target.value)} maxLength={120} required/>
        </>}
        <button className="primary align-start" disabled={pending}>上传到当前文件夹</button>
      </form>}
      <section className="panel stack" aria-label="文档列表">
        <div className="section-heading">
          <h2 className="folder-title">{selectedFolder?.name || '根目录'}</h2>
          {selectedFolder && <div className="row" aria-label="文件夹操作">
            {can('folder:edit') && <>
              <button className="secondary" disabled={pending} onClick={() => { setRename(selectedFolder.name); setOperation('rename') }}>重命名</button>
              <button className="secondary" disabled={pending} onClick={() => {
                setDestination(selectedFolder.parent_id ?? '')
                setOperation('move')
              }}>移动到…</button>
            </>}
            {can('folder:delete') && <button className="folder-delete" disabled={pending} onClick={() => setOperation('delete')}>删除</button>}
          </div>}
        </div>
        <div className="section-heading library-options">
          {selectedFolder ? <div className="row">
            <span className="muted">{selectedFolder.is_public ? '文件夹已公开' : '文件夹为私有'}</span>
            {can('document:publish') && <VisibilitySelect label="文件夹公开范围" value={selectedFolder.visibility}
              disabled={pending} onChange={visibility => {
                void action(async () => {
                  await api(`/folders/${selectedFolder.id}/visibility`, json('PATCH', { visibility }))
                  await refreshFolders()
                }, '文件夹公开范围已更新。')
              }}/>}
          </div> : <span className="muted">根目录下的资料默认私有</span>}
          {can('document:edit') && <button type="button" className="primary" disabled={pending}
            onClick={() => setEditor({ documentId: null })}>新建 Markdown</button>}
        </div>
        {selectedFolder && operation === 'rename' && <form className="stack mini-form" onSubmit={saveName}>
          <label htmlFor="folder-rename">新名称</label>
          <input id="folder-rename" value={rename} maxLength={120} required onChange={event => setRename(event.target.value)}/>
          <div className="row"><button className="primary" disabled={pending || !rename.trim() || rename.trim() === selectedFolder.name}>保存</button>
            <button type="button" className="quiet" disabled={pending} onClick={() => setOperation(null)}>取消</button></div>
        </form>}
        {selectedFolder && operation === 'move' && <form className="stack mini-form" onSubmit={event => {
          event.preventDefault()
          moveFolder(selectedFolder.id, destination || null)
        }}>
          <label htmlFor="folder-destination">目标文件夹</label>
          <select id="folder-destination" value={destination} onChange={event => setDestination(event.target.value)}>
            <option value="">根目录</option>
            {folders.filter(item => item.id === selectedFolder.parent_id || canMoveFolder(byId, selectedFolder.id, item.id))
              .map(item => <option value={item.id} key={item.id}>{folderPath(byId, item.id)}</option>)}
          </select>
          <div className="row"><button className="primary" disabled={pending || !canMoveFolder(byId, selectedFolder.id, destination || null)}>确认移动</button>
            <button type="button" className="quiet" disabled={pending} onClick={() => setOperation(null)}>取消</button></div>
        </form>}
        {selectedFolder && operation === 'delete' && <div className="stack mini-form">
          <p>删除「{selectedFolder.name}」？里面的资料和子文件夹会移到上一级。</p>
          <div className="row"><button type="button" className="folder-delete" disabled={pending} onClick={removeFolder}>确认删除</button>
            <button type="button" className="quiet" disabled={pending} onClick={() => setOperation(null)}>取消</button></div>
        </div>}
        {category && <form className="stack mini-form" onSubmit={saveCategory}>
          <strong>修改「{category.filename}」的分类</strong>
          <label>资料分类<select value={category.kind} disabled={pending}
            onChange={event => setCategory({ ...category, kind: event.target.value as DocumentKind })}>
            {Object.entries(documentKindLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select></label>
          {category.kind === 'project' && <label>项目名称<input value={category.project_name ?? ''} maxLength={120} required
            disabled={pending} onChange={event => setCategory({ ...category, project_name: event.target.value })}/></label>}
          <div className="row"><button className="primary" disabled={pending}>保存分类</button>
            <button type="button" className="quiet" disabled={pending} onClick={() => setCategory(null)}>取消</button></div>
        </form>}
        {docs.length === 0 && <p className="muted">当前文件夹没有文档。</p>}
        {docs.map(doc => <div className="document-row" key={doc.id}>
          <div><strong>{doc.filename}</strong><p className="muted">
            {doc.status === 'ready' && doc.editable && !doc.uploaded
              ? (doc.published ? '已发布' : '草稿') : documentStatuses[doc.status]}
            {(doc.published || doc.uploaded) && doc.has_draft && ' · 有草稿'}
            {' · '}{doc.is_public ? '公开' : '私有'}
            {' · '}{documentKindLabels[doc.kind]}
            {doc.kind === 'project' && doc.project_name && ` · ${doc.project_name}`}
            {doc.vector_status && ` · ${vectorStatuses[doc.vector_status]}`}
          </p>
            {doc.error && <p className="document-error">{doc.error}</p>}
            {doc.vector_error && <p className="document-error">{doc.vector_error}</p>}</div>
          <div className="row library-options">
            {can('document:publish') && <VisibilitySelect label={`${doc.filename}的公开范围`} value={doc.visibility}
              disabled={pending} onChange={visibility => {
                void action(() => api(`/documents/${doc.id}/visibility`, json('PATCH', { visibility })), '文档公开范围已更新。')
              }}/>}
            {doc.editable && can('document:edit') && <button type="button" className="secondary" disabled={pending}
              onClick={() => setEditor({ documentId: doc.id })}>编辑</button>}
            {can('document:edit') && <button type="button" className="secondary"
              disabled={pending || (doc.status !== 'ready' && doc.status !== 'failed')}
              onClick={() => setCategory(doc)}>修改分类</button>}
            {doc.status === 'failed' && can('document:upload') && <button className="secondary" disabled={pending}
              onClick={() => void action(() => api(`/documents/${doc.id}/retry`, json('POST')), '已提交重试。')}>重试</button>}
            {doc.can_vectorize && can('document:edit') && <button type="button" className="secondary" disabled={pending}
              onClick={() => void action(() => api(`/documents/${doc.id}/vectorize`, json('POST')), '已提交向量化任务。')}>重新向量化</button>}
            {can('document:delete') && (deleteTarget === doc.id
              ? <div className="stack mini-form" role="group" aria-label={`确认删除 ${doc.filename}`}>
                <p>删除后，文档、检索片段和关联图片将无法恢复。</p>
                <div className="row">
                  <button type="button" className="folder-delete" disabled={pending}
                    onClick={() => removeDocument(doc.id)}>确认删除</button>
                  <button type="button" className="quiet" disabled={pending} onClick={() => setDeleteTarget(null)}>取消</button>
                </div>
              </div>
              : <button type="button" className="folder-delete" aria-label={`删除 ${doc.filename}`} disabled={pending}
                onClick={() => setDeleteTarget(doc.id)}>删除</button>)}
          </div>
        </div>)}
      </section>
    </div>
    {editor && <MarkdownEditor documentId={editor.documentId} folderId={folder} canPublish={can('document:publish')}
      onClose={() => setEditor(null)} onChange={() => void refreshDocuments().catch(error => setError(errorText(error)))}/>}
  </div>
}

function Choices({ options, value, onChange }: {
  options: { code: string; name: string }[]; value: string[]; onChange: (values: string[]) => void
}) {
  return <div className="choices">{options.map(option => <label key={option.code}>
    <input type="checkbox" checked={value.includes(option.code)}
      onChange={e => onChange(e.target.checked ? [...value, option.code] : value.filter(code => code !== option.code))}/>
    {option.name}
  </label>)}</div>
}

function UserPermissions() {
  const [users, setUsers] = useState<UserRow[]>([])
  const [roles, setRoles] = useState<Role[]>([])
  const [resources, setResources] = useState<Resource[]>([])
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [targetUser, setTargetUser] = useState<UserRow | null>(null)
  const [targetRole, setTargetRole] = useState<Role | null>(null)

  const load = useCallback(async () => {
    const [accounts, roleList, resourceList] = await Promise.all([
      api<UserRow[]>('/admin/users'), api<Role[]>('/admin/roles'), api<Resource[]>('/admin/resources'),
    ])
    setUsers(accounts)
    setRoles(roleList)
    setResources(resourceList)
  }, [])
  useEffect(() => { void load().catch(error => setError(errorText(error))) }, [load])

  async function mutate(work: () => Promise<unknown>, reset?: () => void) {
    setBusy(true)
    setError('')
    setNotice('')
    try { await work(); reset?.(); await load(); setNotice('已保存。') }
    catch (error) { setError(errorText(error)) }
    finally { setBusy(false) }
  }

  function createUser(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const fields = new FormData(form)
    void mutate(() => api('/admin/users', json('POST', {
      username: fields.get('username'), password: fields.get('password'), roles: [fields.get('role')],
    })), () => form.reset())
  }

  function createRole(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const fields = new FormData(form)
    void mutate(() => api('/admin/roles', json('POST', { code: fields.get('code'), name: fields.get('name') })), () => form.reset())
  }

  return <div className="stack">
    {error && <p className="error" role="alert">{error}</p>}
    {notice && <p className="notice" role="status">{notice}</p>}
    <div className="admin-columns">
      <section className="panel stack">
        <h2>用户</h2>
        <form className="stack mini-form" onSubmit={createUser}>
          <label>用户名<input name="username" required pattern="[A-Za-z0-9_.\-]+" maxLength={64}/></label>
          <label>初始密码<input name="password" type="password" autoComplete="new-password" minLength={12} maxLength={128} required/></label>
          <label>角色<select name="role" defaultValue="interviewer" required>
            {roles.map(role => <option key={role.id} value={role.code}>{role.name}</option>)}
          </select></label>
          <button className="primary align-start" disabled={busy || roles.length === 0}>创建用户</button>
        </form>
        {users.map(user => <div className="document-row" key={user.id}>
          <div><strong>{user.username}</strong><p className="muted">{user.active ? '启用' : '停用'} · {user.roles.join('、') || '无角色'}</p></div>
          <div className="row">
            <button className="secondary" onClick={() => setTargetUser(user)} disabled={busy}>分配角色</button>
            <button className="secondary" disabled={busy} onClick={() => void mutate(() =>
              api(`/admin/users/${user.id}`, json('PATCH', { active: !user.active })))}>{user.active ? '停用' : '启用'}</button>
          </div>
        </div>)}
        {targetUser && <form className="stack mini-form" onSubmit={event => {
          event.preventDefault()
          void mutate(() => api(`/admin/users/${targetUser.id}/roles`, json('PUT', { roles: targetUser.roles })), () => setTargetUser(null))
        }}>
          <strong>{targetUser.username} 的角色</strong>
          <Choices options={roles} value={targetUser.roles}
            onChange={value => setTargetUser({ ...targetUser, roles: value })}/>
          <div className="row"><button className="primary" disabled={busy}>保存角色</button>
            <button className="quiet" type="button" onClick={() => setTargetUser(null)}>取消</button></div>
        </form>}
      </section>
      <section className="panel stack">
        <h2>角色与资源</h2>
        <form className="stack mini-form" onSubmit={createRole}>
          <label>角色名称<input name="name" maxLength={120} required/></label>
          <label>角色编码<input name="code" maxLength={48} pattern="[a-z][a-z0-9_\-]*" required/></label>
          <button className="primary align-start" disabled={busy}>创建角色</button>
        </form>
        {roles.map(role => <div className="document-row" key={role.id}>
          <div><strong>{role.name}</strong><p className="muted">{role.code} · {role.resources.length} 项权限</p></div>
          <button className="secondary" onClick={() => setTargetRole(role)} disabled={busy}>配置权限</button>
        </div>)}
        {targetRole && <form className="stack mini-form" onSubmit={event => {
          event.preventDefault()
          void mutate(() => api(`/admin/roles/${targetRole.id}/resources`, json('PUT', { resources: targetRole.resources })), () => setTargetRole(null))
        }}>
          <strong>{targetRole.name}的资源</strong>
          <Choices options={resources}
            value={targetRole.resources} onChange={value => setTargetRole({ ...targetRole, resources: value })}/>
          <div className="row"><button className="primary" disabled={busy}>保存权限</button>
            <button className="quiet" type="button" onClick={() => setTargetRole(null)}>取消</button></div>
        </form>}
      </section>
    </div>
  </div>
}

export function Admin({ access }: { access: Access }) {
  const hasLibrary = access.resources.includes('library:read')
  const hasUsers = access.resources.includes('rbac:manage')
  const [tab, setTab] = useState(hasLibrary ? 'library' : 'users')
  if (!hasLibrary && !hasUsers) return <div className="panel">当前账号没有资料管理权限。</div>
  return <div className="stack">
    <nav className="section-heading admin-tabs" aria-label="管理功能">
      {hasLibrary && <button className={tab === 'library' ? 'primary' : 'secondary'} onClick={() => setTab('library')}>文档资料</button>}
      {hasUsers && <button className={tab === 'users' ? 'primary' : 'secondary'} onClick={() => setTab('users')}>用户与权限</button>}
    </nav>
    {tab === 'library' ? <Library permissions={access.resources}/> : <UserPermissions/>}
  </div>
}
