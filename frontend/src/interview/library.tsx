import { useCallback, useEffect, useMemo, useState, type DragEvent } from 'react'
import { ActionMenu } from './admin-controls'
import { api, documentKindLabels, errorText, json } from './api'
import { canMoveFolder, folderPath, folderPublic, scopeText,
  type Folder, type LibraryAction, type LibraryDocument } from './library-data'
import { LibraryDialog } from './library-dialog'
import { MarkdownEditor } from './markdown-editor'
import { DocumentReport, processingLabel } from './document-report'

const parseState = { pending: '解析排队中', processing: '解析中', ready: '就绪', failed: '解析失败' }
const vectorState = { pending: '向量化排队中', processing: '向量化处理中', failed: '向量化失败' }

function documentState(doc: LibraryDocument) {
  if (doc.status !== 'ready') return parseState[doc.status]
  if (doc.editable && !doc.uploaded) return doc.published ? '已发布' : '草稿'
  return '就绪'
}

function FolderTree({ folders, parent, expanded, onToggle, active, onChoose, onDrag, draggable, dropTarget }: {
  folders: Map<string | null, Folder[]>
  parent: string | null
  expanded: Set<string>
  onToggle: (id: string) => void
  active: string | null
  onChoose: (id: string) => void
  onDrag: (id: string) => DragHandlers
  draggable: boolean
  dropTarget: string | null | undefined
}) {
  const children = folders.get(parent)
  if (!children?.length) return null
  return <ul>{children.map(folder => {
    const hasChildren = folders.has(folder.id)
    return <li key={folder.id}>
      <div className="admin-tree-row">
        {hasChildren && <button className="admin-tree-toggle" type="button" aria-expanded={expanded.has(folder.id)}
          aria-label={`${expanded.has(folder.id) ? '折叠' : '展开'}${folder.name}`}
          onClick={() => onToggle(folder.id)}>{expanded.has(folder.id) ? '▾' : '▸'}</button>}
        <button type="button" className={`admin-tree-item${dropTarget === folder.id ? ' drop-target' : ''}`}
          aria-current={active === folder.id ? 'true' : undefined} onClick={() => onChoose(folder.id)}
          draggable={draggable} {...onDrag(folder.id)}><span className="folder-icon" aria-hidden="true"/>{folder.name}</button>
      </div>
      {hasChildren && expanded.has(folder.id) && <FolderTree folders={folders} parent={folder.id} expanded={expanded}
        onToggle={onToggle} active={active} onChoose={onChoose} onDrag={onDrag} draggable={draggable} dropTarget={dropTarget}/>}
    </li>
  })}</ul>
}

type DragHandlers = {
  onDragStart?: (event: DragEvent<HTMLButtonElement>) => void
  onDragOver?: (event: DragEvent<HTMLButtonElement>) => void
  onDragLeave?: () => void
  onDrop?: (event: DragEvent<HTMLButtonElement>) => void
  onDragEnd?: () => void
}

const stateFilters = ['就绪', '已发布', '草稿', '解析排队中', '解析中', '解析失败',
  '待向量化', '向量化排队中', '向量化处理中', '向量化失败']

export function Library({ permissions, requestedAction, onActionConsumed }: {
  permissions: string[]
  requestedAction: 'create' | 'upload' | null
  onActionConsumed: () => void
}) {
  const [folders, setFolders] = useState<Folder[]>([])
  const [folder, setFolder] = useState<string | null>(null)
  const [expanded, setExpanded] = useState(new Set<string>())
  const [result, setResult] = useState<{ folder: string | null; docs: LibraryDocument[] }>()
  const [rowsVersion, setRowsVersion] = useState(0)
  const [filter, setFilter] = useState('')
  const [kind, setKind] = useState('')
  const [state, setState] = useState('')
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [folderError, setFolderError] = useState('')
  const [listError, setListError] = useState('')
  const [reportDoc, setReportDoc] = useState<LibraryDocument | null>(null)
  const [dialog, setDialog] = useState<LibraryAction | null>(null)
  const [editor, setEditor] = useState<{ id: string; isPublic: boolean } | null>(null)
  const [dragging, setDragging] = useState<string | null>(null)
  const [dropTarget, setDropTarget] = useState<string | null | undefined>()
  const [working, setWorking] = useState<string | null>(null)
  const can = (permission: string) => permissions.includes(permission)
  const canPublish = can('document:publish')
  const byId = useMemo(() => new Map(folders.map(item => [item.id, item])), [folders])
  const byParent = useMemo(() => {
    const result = new Map<string | null, Folder[]>()
    for (const item of folders) {
      const siblings = result.get(item.parent_id)
      if (siblings) siblings.push(item)
      else result.set(item.parent_id, [item])
    }
    return result
  }, [folders])
  const selected = folder ? byId.get(folder) : undefined

  const refreshFolders = useCallback(async (signal?: AbortSignal) => {
    try {
      const items = await api<Folder[]>('/folders', { signal })
      if (signal?.aborted) return
      setFolders(items)
      setFolderError('')
    } catch (exception) {
      if (!signal?.aborted) setFolderError(errorText(exception))
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    void refreshFolders(controller.signal)
    return () => controller.abort()
  }, [refreshFolders])

  useEffect(() => {
    if (requestedAction) {
      setDialog({ type: requestedAction, parent: folder })
      onActionConsumed()
    }
  }, [requestedAction, folder, onActionConsumed])

  useEffect(() => {
    const controller = new AbortController()
    let timeout: number | undefined
    setListError('')
    async function load() {
      try {
        const docs = await api<LibraryDocument[]>(folder ? `/documents?folder_id=${encodeURIComponent(folder)}` : '/documents',
          { signal: controller.signal })
        if (!controller.signal.aborted) {
          setResult({ folder, docs })
          setListError('')
        }
      } catch (exception) {
        if (!controller.signal.aborted) setListError(errorText(exception))
      } finally {
        if (!controller.signal.aborted) timeout = window.setTimeout(load, 2200)
      }
    }
    void load()
    return () => { controller.abort(); window.clearTimeout(timeout) }
  }, [folder, rowsVersion])

  useEffect(() => {
    if (!folder) return
    setExpanded(previous => {
      const next = new Set(previous)
      let id: string | null = folder
      while (id) {
        next.add(id)
        id = byId.get(id)?.parent_id ?? null
      }
      return next
    })
  }, [folder, byId])

  function toggle(id: string) {
    setExpanded(previous => {
      const next = new Set(previous)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const refreshRows = () => setRowsVersion(previous => previous + 1)
  function resetFilters() { setFilter(''); setKind(''); setState('') }
  function select(id: string | null) {
    if (folder !== id) { setFolder(id); resetFilters(); setError(''); setListError('') }
  }

  async function runRowAction(id: string, work: () => Promise<unknown>, message: string, refreshTree = false) {
    if (working) return
    setWorking(id)
    setError('')
    setNotice('')
    try {
      await work()
      if (refreshTree) void refreshFolders()
      setNotice(message)
      refreshRows()
    } catch (exception) {
      setError(errorText(exception))
    } finally {
      setWorking(null)
    }
  }

  function dragHandlers(target: string | null): DragHandlers {
    const source = dragging ? byId.get(dragging) : undefined
    const allowed = source && canMoveFolder(byId, source, target)
    return {
      onDragStart(event) {
        if (!target || !can('folder:edit') || working) { event.preventDefault(); return }
        setDragging(target)
        event.dataTransfer.setData('text/plain', target)
        event.dataTransfer.effectAllowed = 'move'
      },
      onDragOver(event) {
        if (!allowed) return
        event.preventDefault()
        event.dataTransfer.dropEffect = 'move'
        setDropTarget(target)
      },
      onDragLeave() { setDropTarget(previous => previous === target ? undefined : previous) },
      onDrop(event) {
        if (!source || !allowed || !can('folder:edit') || working) return
        event.preventDefault()
        setDragging(null)
        setDropTarget(undefined)
        if (source.visibility === 'inherit' && source.is_public !== folderPublic(byId, target)) {
          setDialog({ type: 'move', folder: source, destination: target })
        } else {
          if (target) setExpanded(previous => new Set([...previous, target]))
          void runRowAction(source.id, () => api(`/folders/${source.id}`, json('PATCH', { parent_id: target })),
            '文件夹已移动。', true)
        }
      },
      onDragEnd() { setDragging(null); setDropTarget(undefined) },
    }
  }

  const docs = result?.folder === folder ? result.docs : undefined
  const rows = (docs ?? []).filter(doc => {
    const statuses = [documentState(doc), doc.vector_status && vectorState[doc.vector_status],
      doc.can_vectorize && !doc.vector_status && '待向量化', doc.has_draft && '草稿']
    return doc.filename.toLowerCase().includes(filter.trim().toLowerCase())
      && (!kind || doc.kind === kind) && (!state || statuses.includes(state))
  })
  const filtered = !!(filter || kind || state)

  function renderDocument(doc: LibraryDocument) {
    const busy = working === doc.id
    const canEdit = doc.editable && can('document:edit')
    const canCategorize = can('document:edit')
    const canRetry = doc.status === 'failed' && can('document:upload')
    const canVectorize = doc.can_vectorize && can('document:edit')
    const canDelete = can('document:delete')
    const canChangeCategory = doc.status === 'ready' || doc.status === 'failed'
    const edit = () => setEditor({ id: doc.id, isPublic: doc.is_public })
    const open = (type: 'category' | 'visibility' | 'remove') => setDialog({ type, doc, parent: folder })
    const markdown = doc.file_type === 'md' || /\.md$/i.test(doc.filename)
    const category = documentKindLabels[doc.kind]
    const visibility = (doc.visibility === 'inherit' ? '继承' : '') + scopeText(doc.is_public)
    const primaryEdit = canEdit && !canRetry && !canVectorize
    return <li className="admin-file-row" key={doc.id}>
      <div className="admin-file-name">
        <span className={`admin-file-type${markdown ? '' : ' word'}`} aria-hidden="true">{markdown ? 'MD' : 'W'}</span>
        <div><strong>{doc.filename}</strong>
          {doc.project_name && doc.kind === 'project' && <small className="muted">{doc.project_name}</small>}
          {doc.error && <small className={doc.status === 'failed' ? 'admin-red' : 'admin-process-warning'}>{doc.error}</small>}
          {doc.vector_error && <small className="admin-red">{doc.vector_error}</small>}
        </div>
      </div>
      <div className="admin-file-kind">{category}</div>
      <div>{canPublish ? <button type="button" className="admin-text-button admin-scope"
        aria-label={`${doc.filename}的公开范围，${visibility}`} onClick={() => open('visibility')}>
        {visibility} <span aria-hidden="true">⌄</span></button> : <span>{visibility}</span>}</div>
      <div className="admin-file-status">
        <span className={`admin-status ${doc.status === 'ready' && doc.process?.status === 'warning' ? 'warning'
          : doc.status === 'ready' && documentState(doc) === '草稿' ? 'draft' : doc.status}`}>{processingLabel(doc) ?? documentState(doc)}</span>
        {doc.vector_status && <span className={`admin-status ${doc.vector_status}`}>{vectorState[doc.vector_status]}</span>}
        {!doc.vector_status && doc.can_vectorize && <span className="admin-status warning">待向量化</span>}
        {doc.has_draft && (doc.published || doc.uploaded) && <small className="muted">另有草稿</small>}
      </div>
      <div className="admin-file-actions">
        {(canRetry || canVectorize) && <button className="admin-text-button" type="button" disabled={!!working}
          onClick={() => void runRowAction(doc.id, () => api(`/documents/${doc.id}/${canRetry ? 'retry' : 'vectorize'}`, json('POST')),
            canRetry ? '已提交解析重试。' : '已提交向量化任务。')}>
          {busy ? '提交中…' : canRetry ? '重试' : '重新向量化'}</button>}
        {primaryEdit && <button className="admin-icon-button" type="button" onClick={edit} title="编辑 Markdown"
          aria-label={`编辑 ${doc.filename}`}>✎</button>}
        {(can('library:read') || (canEdit && !primaryEdit) || canCategorize || canPublish || canDelete) &&
          <ActionMenu disabled={busy} label={`${doc.filename} 更多操作`}>
            {canEdit && !primaryEdit && <button type="button" onClick={edit}>编辑 Markdown</button>}
            {can('library:read') && <button type="button" onClick={() => setReportDoc(doc)}>查看处理报告</button>}
            {canCategorize && <button type="button" disabled={!canChangeCategory}
              title={canChangeCategory ? undefined : '请等文档解析结束'} onClick={() => open('category')}>
              {canChangeCategory ? '修改分类' : '修改分类（解析中）'}</button>}
            {canPublish && <button type="button" onClick={() => open('visibility')}>公开范围</button>}
            {canDelete && <button type="button" className="admin-menu-danger" onClick={() => open('remove')}>删除文档</button>}
          </ActionMenu>}
      </div>
    </li>
  }

  return <>
    {notice && <p className="notice admin-feedback" role="status">{notice}</p>}
    {error && <p className="error admin-feedback" role="alert">{error}</p>}
    <div className="admin-library-grid">
      <aside className="admin-card admin-folders" aria-label="文件夹">
        <div className="admin-heading"><h2>文件夹</h2>
          {can('folder:create') && <button type="button" className="admin-icon-button" title="新建文件夹" aria-label="新建文件夹"
            onClick={() => setDialog({ type: 'folder', parent: folder })}>＋</button>}</div>
        <div className="folder-tree">
          <button className={`admin-tree-item${dropTarget === null ? ' drop-target' : ''}`}
            aria-current={folder === null ? 'true' : undefined} type="button" onClick={() => select(null)} {...dragHandlers(null)}>
            <span className="folder-icon" aria-hidden="true"/>根目录</button>
          <FolderTree folders={byParent} parent={null} expanded={expanded} onToggle={toggle} active={folder}
            onChoose={select} onDrag={dragHandlers} draggable={can('folder:edit') && !working} dropTarget={dropTarget}/>
        </div>
      </aside>
      <section className="admin-card admin-files" aria-label="文档列表">
        {folderError && <p className="error" role="alert">{folderError}
          <button type="button" className="admin-text-button" onClick={() => void refreshFolders()}>重新加载目录</button></p>}
        <div className="admin-heading">
          <div className="row">
            <button type="button" className="secondary admin-directory-button"
              onClick={() => setDialog({ type: 'choose', parent: folder })}>目录</button>
            <h2>{selected?.name ?? '根目录'}</h2>
            {(can('folder:create') || (selected && (can('folder:edit') || canPublish || can('folder:delete')))) &&
              <ActionMenu label="当前目录操作">
                {can('folder:create') && <button type="button" onClick={() => setDialog({ type: 'folder', parent: folder })}>
                  {selected ? '新建子文件夹' : '新建文件夹'}</button>}
                {selected && <>
                  {can('folder:edit') && <>
                    <button type="button" onClick={() => setDialog({ type: 'rename', folder: selected })}>重命名</button>
                    <button type="button" onClick={() => setDialog({ type: 'move', folder: selected })}>移动到…</button>
                  </>}
                  {canPublish && <button type="button" onClick={() => setDialog({ type: 'folderScope', folder: selected })}>公开范围</button>}
                  {can('folder:delete') && <button type="button" className="admin-menu-danger"
                    onClick={() => setDialog({ type: 'removeFolder', folder: selected })}>删除文件夹</button>}
                </>}
              </ActionMenu>}
          </div>
          {docs && <span className="muted admin-count">{rows.length} 份资料</span>}
        </div>
        <p className="admin-path muted">{folderPath(byId, folder)} · {selected
          ? (selected.visibility === 'inherit' ? '继承' : '') + scopeText(selected.is_public) : '默认私有'}</p>
        <div className="admin-filters">
          <input type="search" aria-label="搜索当前目录文件名" placeholder="搜索当前目录文件名"
            value={filter} onChange={event => setFilter(event.target.value)}/>
          <select aria-label="资料分类筛选" value={kind} onChange={event => setKind(event.target.value)}>
            <option value="">全部分类</option>{Object.entries(documentKindLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
          <select aria-label="处理状态筛选" value={state} onChange={event => setState(event.target.value)}>
            <option value="">全部状态</option>{stateFilters.map(item => <option key={item}>{item}</option>)}
          </select>
          <button className="admin-text-button" type="button" disabled={!filtered} onClick={resetFilters}>重置</button>
        </div>
        <div className="admin-file-row admin-file-table-heading" aria-hidden="true">
          <span>文件名</span><span>资料分类</span><span>公开范围</span><span>处理状态</span><span>操作</span>
        </div>
        {listError && <p className="error" role="alert">{listError}
          <button type="button" className="admin-text-button" onClick={refreshRows}>重新加载文档</button></p>}
        {rows.length > 0 ? <ul className="admin-file-list">{rows.map(renderDocument)}</ul> : !listError &&
          <div className="admin-empty">
            <p>{!docs ? '正在读取文档…' : filtered ? '当前目录没有符合条件的文件。' : '当前目录暂无文档。'}</p>
            {docs && (filtered ? <button type="button" className="admin-text-button" onClick={resetFilters}>清除筛选</button> :
              <div className="row">
                {can('document:upload') && <button type="button" className="admin-text-button"
                  onClick={() => setDialog({ type: 'upload', parent: folder })}>上传文档</button>}
                {can('document:edit') && <button type="button" className="admin-text-button"
                  onClick={() => setDialog({ type: 'create', parent: folder })}>新建 Markdown</button>}
              </div>)}
          </div>}
      </section>
    </div>
    {dialog && <LibraryDialog action={dialog} folders={byId} canPublish={canPublish} onClose={() => setDialog(null)}
      onChoose={id => { select(id); setDialog(null) }} onResult={result => {
        setDialog(null)
        setNotice(result.message)
        setError('')
        if (result.folder !== undefined) { select(result.folder); resetFilters() }
        if (result.updateFolders) void refreshFolders()
        if (result.editorId) setEditor({ id: result.editorId, isPublic: folderPublic(byId, result.folder ?? null) })
        refreshRows()
      }}/>}
    {reportDoc && <DocumentReport key={reportDoc.id} doc={docs?.find(doc => doc.id === reportDoc.id) ?? reportDoc}
      onClose={() => setReportDoc(null)}/>}
    {editor && <MarkdownEditor documentId={editor.id} path={folderPath(byId, folder)} isPublic={editor.isPublic}
      canPublish={canPublish} onClose={() => setEditor(null)} onChange={refreshRows}/>}
  </>
}
