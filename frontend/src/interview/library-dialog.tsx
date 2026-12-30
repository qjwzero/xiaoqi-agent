import { useState, type DragEvent, type FormEvent, type ReactNode } from 'react'
import { AdminDialog, CategoryFields } from './admin-controls'
import { api, errorText, json, type DocumentKind } from './api'
import { canMoveFolder, effectiveScope, folderPath, folderPublic, scopeText, validName,
  type Folder, type LibraryAction, type Visibility } from './library-data'

const maxFileBytes = 10 * 1024 * 1024
type Result = { message: string; folder?: string | null; updateFolders?: boolean; editorId?: string }

function Destination({ folders, value, onChange, disabled, label = '目标文件夹', includeRoot = true, placeholder = false }: {
  folders: Map<string, Folder>
  value: string | null
  onChange: (id: string | null) => void
  label?: string
  disabled: boolean
  includeRoot?: boolean
  placeholder?: boolean
}) {
  const options = [...folders.values()].map(folder => ({ id: folder.id, label: folderPath(folders, folder.id) }))
    .sort((left, right) => left.label.localeCompare(right.label, 'zh-CN'))
  return <label>{label}<select value={placeholder ? 'unset' : value ?? ''} disabled={disabled}
    onChange={event => onChange(event.target.value || null)}>
    {placeholder && <option value="unset" disabled>请选择目标文件夹</option>}
    {includeRoot && <option value="">根目录</option>}
    {options.map(item => <option value={item.id} key={item.id}>{item.label}</option>)}
  </select></label>
}

function FilePicker({ file, onFile, disabled }: { file: File | null; onFile: (file: File | null) => void; disabled: boolean }) {
  const [dragOver, setDragOver] = useState(false)
  function drop(event: DragEvent<HTMLLabelElement>) {
    event.preventDefault()
    setDragOver(false)
    if (!disabled) onFile(event.dataTransfer.files.length === 1 ? event.dataTransfer.files[0] : null)
  }
  return <label className={`admin-drop-zone${dragOver ? ' dragging' : ''}`} onDrop={drop}
    onDragOver={event => { event.preventDefault(); if (!disabled) setDragOver(true) }} onDragLeave={() => setDragOver(false)}>
    <span className="admin-upload-icon" aria-hidden="true">↑</span>
    <strong>{file ? file.name : '选择文件或拖动到这里'}</strong>
    <small>{file ? `${Math.ceil(file.size / 1024)} KB · 点击可更换` : '单个 .md 或 .docx，最大 10 MB'}</small>
    <input type="file" accept=".md,.docx" aria-label="选择文档" disabled={disabled}
      onChange={event => { onFile(event.target.files?.[0] ?? null); event.target.value = '' }}/>
  </label>
}

const titles = {
  folder: '新建文件夹', rename: '重命名文件夹', move: '移动文件夹',
  folderScope: '文件夹公开范围', removeFolder: '删除文件夹',
  upload: '上传文档', create: '新建 Markdown', category: '修改资料分类',
  visibility: '文档公开范围', remove: '删除文档', choose: '选择文件夹',
}

export function LibraryDialog({ action, folders, canPublish, onClose, onResult, onChoose }: {
  action: LibraryAction
  folders: Map<string, Folder>
  canPublish: boolean
  onClose: () => void
  onResult: (result: Result) => void
  onChoose: (id: string | null) => void
}) {
  const current = 'folder' in action ? folders.get(action.folder.id) ?? action.folder : undefined
  const doc = 'doc' in action ? action.doc : undefined
  const parent = 'parent' in action ? action.parent : current?.parent_id ?? null
  const [name, setName] = useState(action.type === 'rename' ? current?.name ?? '' : '')
  const [kind, setKind] = useState<DocumentKind>(doc?.kind ?? 'general')
  const [project, setProject] = useState(doc?.project_name ?? '')
  const [visibility, setVisibility] = useState<Visibility>(doc?.visibility ?? current?.visibility ?? 'inherit')
  const [target, setTarget] = useState<string | null>(action.type === 'move' && 'destination' in action ? action.destination ?? null : parent)
  const [file, setFile] = useState<File | null>(null)
  const [error, setError] = useState('')
  const [fileError, setFileError] = useState('')
  const [busy, setBusy] = useState(false)
  const categoryValid = kind !== 'project' || !!project.trim()
  const moveChangesScope = current?.visibility === 'inherit' && current.is_public !== folderPublic(folders, target)
  const deleteChangesScope = !!current && current.is_public !== folderPublic(folders, parent)
  const allowedTargets = current ? new Map([...folders].filter(([, item]) => canMoveFolder(folders, current, item.id))) : folders
  const destination = <Destination folders={folders} value={target} onChange={setTarget} disabled={busy}/>
  const category = <CategoryFields kind={kind} project={project} onKind={setKind} onProject={setProject} disabled={busy}/>
  const warningClass = 'admin-warning'
  let content: ReactNode
  let submit: string = titles[action.type]
  let disabled = false

  switch (action.type) {
    case 'folder':
    case 'rename':
      disabled = !validName(name) || (action.type === 'rename' && current?.name === name.trim())
      submit = action.type === 'folder' ? '创建文件夹' : '保存'
      content = <>
        <p className="admin-info">父目录 · {folderPath(folders, parent)}</p>
        <label>文件夹名称<input autoFocus value={name} maxLength={120} required disabled={busy}
          onFocus={event => { if (action.type === 'rename') event.target.select() }}
          onChange={event => setName(event.target.value)}/></label>
        <p className="muted">{action.type === 'folder' ? '创建后继承上级目录的公开范围。' : '重命名后保留全部子项。'}</p>
      </>
      break
    case 'move': {
      const rootAllowed = !!current && canMoveFolder(folders, current, null)
      const targetAllowed = target ? allowedTargets.has(target) : rootAllowed
      disabled = !targetAllowed || (moveChangesScope && !canPublish)
      submit = '确认移动'
      content = <>
        <p className="admin-info">当前位置 · {folderPath(folders, current?.id ?? null)}</p>
        <Destination label="移动到" folders={allowedTargets} value={targetAllowed ? target : null}
          onChange={setTarget} disabled={busy} includeRoot={rootAllowed} placeholder={!targetAllowed}/>
        {targetAllowed && moveChangesScope && <p className={warningClass}>移动后，继承范围由{scopeText(!!current?.is_public)}
          变为{scopeText(folderPublic(folders, target))}。{!canPublish && '此操作需要资料发布权限。'}</p>}
      </>
      break
    }
    case 'folderScope':
    case 'visibility':
      submit = '保存范围'
      disabled = visibility === (current?.visibility ?? doc?.visibility)
      content = <>
        <p className="admin-info">{doc?.filename ?? folderPath(folders, current?.id ?? null)}</p>
        <label>公开范围<select value={visibility} disabled={busy} onChange={event => setVisibility(event.target.value as Visibility)}>
          <option value="inherit">{doc ? '继承文件夹' : '继承上级'}</option>
          <option value="public">公开</option><option value="private">私有</option>
        </select></label>
        <p className="muted">当前{scopeText(current?.is_public ?? doc?.is_public ?? false)} · 保存后预计
          {scopeText(effectiveScope(visibility, folderPublic(folders, parent)))}</p>
        <p className={warningClass}>{doc ? '公开资料在就绪并满足发布条件后可用于问答。'
          : '变更会影响沿用继承范围的子目录和文档。'}</p>
      </>
      break
    case 'removeFolder':
      submit = '确认删除文件夹'
      disabled = deleteChangesScope && !canPublish
      content = <>
        <p>确认删除「{current?.name}」？</p>
        <p className={warningClass}>文档和子文件夹将移到「{folderPath(folders, parent)}」。
          {deleteChangesScope && `继承范围由${scopeText(!!current?.is_public)}变为${scopeText(folderPublic(folders, parent))}。`}
          {disabled && '此操作需要资料发布权限。'}</p>
      </>
      break
    case 'upload': {
      disabled = !file || !categoryValid
      const isPublic = canPublish && folderPublic(folders, target)
      content = <>
        <FilePicker file={file} disabled={busy} onFile={next => {
          const valid = next && next.size > 0 && next.size <= maxFileBytes && /\.(md|docx)$/i.test(next.name) && next.name.length <= 255
          setFile(valid ? next : null)
          setFileError(valid ? '' : '请选择一个非空 .md 或 .docx 文件，最大 10 MB，文件名最多 255 个字符。')
        }}/>
        {fileError && <p className="error" role="alert">{fileError}</p>}
        {destination}{category}
        <p className={isPublic ? warningClass : 'admin-info'}>{canPublish ? '上传时继承目标目录范围。' : '无发布权限，文件将设为私有。'}
          预计范围 · {scopeText(isPublic)}</p>
        <p className="muted">支持的语雀图片会交给 DeepSeek 识别。启用向量化时，相关文字会发送给 Embedding 服务。</p>
      </>
      break
    }
    case 'create':
      submit = '创建并编辑'
      disabled = !validName(name) || /^\.md$/i.test(name.trim()) || !categoryValid
      content = <>{destination}<label>文件名<input autoFocus value={name} onChange={event => setName(event.target.value)}
        maxLength={120} placeholder="可省略 .md" disabled={busy} required/></label>{category}
        <p className="muted">先创建空白草稿，再进入编辑器。</p></>
      break
    case 'category':
      submit = '保存分类'
      disabled = !categoryValid || (kind === doc?.kind && (kind !== 'project' || project.trim() === doc?.project_name))
      content = <><p className="admin-info">{doc?.filename}</p>{category}
        {kind === 'resume' && <p className={warningClass}>简历用于个人经历类问答，并退出普通向量检索。</p>}</>
      break
    case 'remove':
      submit = '确认删除文档'
      content = <><p>确认删除「{doc?.filename}」？</p>
        <p className={warningClass}>此操作不可撤销。文档、草稿、检索片段与关联图片将被删除，后续问答不再使用这份资料。</p></>
      break
    case 'choose':
      submit = '打开目录'
      content = destination
      break
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || disabled) return
    if (action.type === 'choose') { onChoose(target); return }
    setBusy(true)
    setError('')
    try {
      let result: Result
      const categoryBody = { kind, project_name: kind === 'project' ? project.trim() : null }
      switch (action.type) {
        case 'folder': {
          const created = await api<Folder>('/folders', json('POST', { name: name.trim(), parent_id: parent }))
          result = { message: '文件夹已创建。', folder: created.id, updateFolders: true }
          break
        }
        case 'rename':
        case 'move':
        case 'folderScope': {
          const id = action.folder.id
          if (action.type === 'folderScope') {
            await api(`/folders/${id}/visibility`, json('PATCH', { visibility }))
          } else {
            const payload = action.type === 'rename' ? { name: name.trim() } : { parent_id: target }
            await api(`/folders/${id}`, json('PATCH', payload))
          }
          result = { message: action.type === 'move' ? '文件夹已移动。' : '文件夹已更新。', updateFolders: true }
          break
        }
        case 'removeFolder': {
          const removed = await api<{ parent_id: string | null }>(`/folders/${action.folder.id}`, { method: 'DELETE' })
          result = { message: '文件夹已删除，子项已移到上一级。', folder: removed.parent_id, updateFolders: true }
          break
        }
        case 'upload': {
          if (!file) return
          const payload = new FormData()
          payload.set('file', file)
          payload.set('kind', kind)
          if (target) payload.set('folder_id', target)
          if (categoryBody.project_name) payload.set('project_name', categoryBody.project_name)
          await api('/documents', { method: 'POST', body: payload })
          result = { message: '文档已上传，后台正在解析。', folder: target }
          break
        }
        case 'create': {
          const created = await api<{ id: string }>('/documents/markdown', json('POST', {
            filename: name.trim(), folder_id: target, ...categoryBody,
          }))
          result = { message: '已创建 Markdown 草稿。', folder: target, editorId: created.id }
          break
        }
        case 'category':
          await api(`/documents/${action.doc.id}/category`, json('PATCH', categoryBody))
          result = { message: '资料分类已更新。' }
          break
        case 'visibility':
          await api(`/documents/${action.doc.id}/visibility`, json('PATCH', { visibility }))
          result = { message: '文档公开范围已更新。' }
          break
        case 'remove':
          await api(`/documents/${action.doc.id}`, { method: 'DELETE' })
          result = { message: '文档和检索片段已删除。' }
          break
      }
      onResult(result)
    } catch (exception) {
      setError(errorText(exception))
    } finally {
      setBusy(false)
    }
  }

  return <AdminDialog title={titles[action.type]} busy={busy} onClose={onClose} error={error} onSubmit={save}
    submit={submit} disabled={disabled} upload={action.type === 'upload'}
    busyLabel={action.type === 'upload' ? '上传中…' : undefined}
    destructive={action.type === 'remove' || action.type === 'removeFolder'}>{content}</AdminDialog>
}
