import { useEffect, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { AdminDialog } from './admin-controls'
import { api, errorText, json, type DocumentKind } from './api'

type EditableDocument = {
  id: string
  filename: string
  kind: DocumentKind
  body: string
  revision: number
  uploaded: boolean
  max_body_bytes: number
  queued?: boolean
}

export function MarkdownEditor({ documentId, path, isPublic, canPublish, onChange, onClose }: {
  documentId: string
  path: string
  isPublic: boolean
  canPublish: boolean
  onChange: () => void
  onClose: () => void
}) {
  const [doc, setDoc] = useState<EditableDocument | null>(null)
  const [body, setBody] = useState('')
  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [confirmation, setConfirmation] = useState<'publish' | 'discard' | null>(null)
  const [pane, setPane] = useState<'body' | 'preview'>('body')
  const dirty = !!doc && body !== doc.body
  const size = new TextEncoder().encode(body).length
  const canSave = !!doc && size <= doc.max_body_bytes
  const canSubmit = canPublish && canSave && !!body.trim()
  const forcesPublic = !!doc && !doc.uploaded && doc.kind !== 'resume'
  const widensScope = forcesPublic && !isPublic

  useEffect(() => {
    const controller = new AbortController()
    api<EditableDocument>(`/documents/${documentId}/markdown`, { signal: controller.signal })
      .then(item => {
        if (!controller.signal.aborted) { setDoc(item); setBody(item.body) }
      }).catch(exception => {
        if (!controller.signal.aborted) setError(errorText(exception))
      }).finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [documentId])

  useEffect(() => {
    if (!dirty) return
    function warn(event: BeforeUnloadEvent) { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])

  function dismiss() {
    if (busy) return
    if (confirmation) setConfirmation(null)
    else if (dirty) setConfirmation('discard')
    else onClose()
  }

  async function save(publish: boolean) {
    if (!doc || busy || !canSave || (publish && !canSubmit)) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const item = await api<EditableDocument>(`/documents/${doc.id}/markdown`, json('PUT', {
        body, revision: doc.revision, publish,
      }))
      setDoc(item)
      setBody(item.body)
      setConfirmation(null)
      setNotice(item.queued ? '已提交发布，正在后台解析。' : publish ? '已发布。' : '草稿已保存。')
      onChange()
    } catch (exception) {
      setError(errorText(exception))
    } finally {
      setBusy(false)
    }
  }

  const title = confirmation === 'publish' ? '确认发布' : confirmation === 'discard' ? '放弃修改' : 'Markdown 编辑器'
  const submit = confirmation === 'discard' ? '放弃修改' : confirmation === 'publish' ?
    (widensScope ? '确认公开并发布' : '确认发布') : canPublish && doc ? '保存并发布' : undefined
  return <AdminDialog title={title} onClose={dismiss} error={error} busy={busy}
    wide={!confirmation && !!doc} submit={submit} destructive={confirmation === 'discard'}
    cancelLabel={confirmation ? '继续编辑' : '关闭'} disabled={confirmation !== 'discard' && !canSubmit}
    onSubmit={() => {
      if (confirmation === 'discard') onClose()
      else if (confirmation === 'publish') void save(true)
      else if (canSubmit) { setConfirmation('publish'); setError('') }
    }}
    extra={!confirmation && !!doc && <button type="button" className="secondary" disabled={busy || !canSave}
      onClick={() => void save(false)}>保存草稿</button>}>
    {loading && <p className="muted" role="status">正在读取文档…</p>}
    {confirmation === 'publish' && <>
      <p>{doc?.filename}</p>
      <p className={widensScope ? 'admin-warning' : 'admin-info'}>{forcesPublic
        ? widensScope ? '发布后范围由私有变为公开。就绪后可参与公开问答。'
          : '发布后保持公开。如果文件范围刚被改为私有，发布会重新将其设为公开。'
        : '发布会更新检索内容，沿用现有的公开范围。'}</p>
    </>}
    {confirmation === 'discard' && <p>放弃本次未保存的修改？已保存的草稿和发布版本会保留。</p>}
    {!confirmation && doc && <>
      <div className="admin-heading admin-editor-heading">
        <strong>{doc.filename}</strong>
        <small className="muted">{size.toLocaleString()} B / {doc.max_body_bytes / 1024 ** 2} MB</small>
      </div>
      <p className="muted admin-path">{path}</p>
      <div className="admin-editor-tabs" aria-label="编辑器显示">
        <button type="button" className="secondary" aria-pressed={pane === 'body'} onClick={() => setPane('body')}>编辑</button>
        <button type="button" className="secondary" aria-pressed={pane === 'preview'} onClick={() => setPane('preview')}>预览</button>
      </div>
      <div className="admin-editor-layout" data-pane={pane}>
        <label className="admin-editor-body">Markdown 正文<textarea value={body} disabled={busy} spellCheck={false}
          onChange={event => { setBody(event.target.value); setNotice('') }}/></label>
        <section className="admin-editor-preview" aria-label="预览">
          <h3>效果预览</h3>
          <div className="chat-markdown markdown-editor-preview">
            {canSave ? <Markdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={['img']}
              components={{
                a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noopener noreferrer"/>,
                table: ({ node: _node, ...props }) => <div className="chat-table-scroll"><table {...props}/></div>,
              }}>{body}</Markdown> : <p className="muted">缩短正文后可预览。</p>}
          </div>
        </section>
      </div>
      {!canSave && <p className="error" role="alert">正文超出 {doc.max_body_bytes / 1024 ** 2} MB（UTF-8）。</p>}
      {notice && <p className="notice" role="status">{notice}</p>}
      {canPublish && <p className="muted">保存草稿会保留当前可检索的版本。{forcesPublic && '在线创建的非简历 Markdown 发布后为公开。'}</p>}
    </>}
  </AdminDialog>
}
