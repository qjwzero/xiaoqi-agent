import { useEffect, useRef, useState, type FormEvent } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { api, errorText, json } from './api'

type EditableDocument = { id: string; filename: string; body: string; revision: number }

export function MarkdownEditor({ documentId, folderId, canPublish, onChange, onClose }: {
  documentId: string | null
  folderId: string | null
  canPublish: boolean
  onChange: () => void
  onClose: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [doc, setDoc] = useState<EditableDocument | null>(null)
  const [filename, setFilename] = useState('')
  const [kind, setKind] = useState('general')
  const [projectName, setProjectName] = useState('')
  const [body, setBody] = useState('')
  const [pending, setPending] = useState(false)
  const [loading, setLoading] = useState(!!documentId)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const dirty = !!doc && body !== doc.body
  const canSave = new TextEncoder().encode(body).length <= 1024 * 1024

  useEffect(() => { dialog.current?.showModal() }, [])

  useEffect(() => {
    if (!documentId) return
    let active = true
    api<EditableDocument>(`/documents/${documentId}/markdown`).then(item => {
      if (active) { setDoc(item); setBody(item.body) }
    }).catch(error => { if (active) setError(errorText(error)) })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [documentId])

  useEffect(() => {
    if (!dirty) return
    function warn(event: BeforeUnloadEvent) { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])

  function dismiss() {
    if (!pending && (!dirty || window.confirm('放弃本次尚未保存的修改？'))) onClose()
  }

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (pending || !filename.trim()) return
    setPending(true)
    setError('')
    try {
      const item = await api<EditableDocument>('/documents/markdown', json('POST', {
        filename, folder_id: folderId, kind, project_name: kind === 'project' ? projectName : null,
      }))
      setDoc(item)
      onChange()
    } catch (error) { setError(errorText(error)) } finally { setPending(false) }
  }

  async function save(publish: boolean) {
    if (!doc || pending || !canSave) return
    setPending(true)
    setError('')
    setNotice('')
    try {
      const item = await api<EditableDocument>(`/documents/${doc.id}/markdown`, json('PUT', {
        body, revision: doc.revision, publish,
      }))
      setDoc(item)
      setBody(item.body)
      setNotice(publish ? '已发布，可在问答中检索。' : '草稿已保存。')
      onChange()
    } catch (error) { setError(errorText(error)) } finally { setPending(false) }
  }

  return <dialog ref={dialog} className={`account-dialog markdown-editor${doc ? ' markdown-editor-wide' : ''}`}
    aria-labelledby="markdown-editor-title" onCancel={event => { event.preventDefault(); dismiss() }}>
    <div className="stack">
      <div className="section-heading">
        <h2 id="markdown-editor-title">{doc?.filename ?? (documentId ? '编辑 Markdown' : '新建 Markdown')}</h2>
        <button type="button" className="quiet" disabled={pending} onClick={dismiss}>关闭</button>
      </div>
      {loading && <p role="status" className="muted">正在读取文档…</p>}
      {error && <p role="alert" className="error">{error}</p>}
      {notice && <p role="status" className="notice">{notice}</p>}
      {!documentId && !doc && <form className="stack" onSubmit={create}>
        <label>文件名<input value={filename} onChange={event => setFilename(event.target.value)} maxLength={120} required/></label>
        <label>资料分类<select value={kind} onChange={event => setKind(event.target.value)}>
          <option value="general">一般资料</option><option value="technical">通用技术</option><option value="project">项目经历</option>
        </select></label>
        {kind === 'project' && <label>项目名称<input value={projectName} maxLength={120}
          onChange={event => setProjectName(event.target.value)} required/></label>}
        <button className="primary align-start" disabled={pending || !filename.trim()}>创建空文档</button>
      </form>}
      {doc && <>
        <div className="markdown-editor-layout">
          <label>Markdown 正文<textarea value={body} disabled={pending} spellCheck={false}
            onChange={event => { setBody(event.target.value); setNotice('') }}/></label>
          <section aria-label="预览">
            <h3>预览</h3>
            <div className="chat-markdown markdown-editor-preview">
              <Markdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={['img']}
                components={{ a: props => <a href={props.href} target="_blank" rel="noopener noreferrer">{props.children}</a> }}>
                {body}
              </Markdown>
            </div>
          </section>
        </div>
        {!canSave && <p className="error" role="alert">Markdown 正文最多 1 MB。</p>}
        {canPublish && <p className="muted">发布后，已登录用户可在问答中检索此版本。</p>}
        <div className="row">
          <button type="button" className="secondary" disabled={pending || !canSave} onClick={() => void save(false)}>保存草稿</button>
          {canPublish && <button type="button" className="primary" disabled={pending || !canSave || !body.trim()}
            onClick={() => void save(true)}>保存并发布</button>}
        </div>
      </>}
    </div>
  </dialog>
}
