import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { api, errorText, json, streamTurn, type Answer, type AnswerStatus, type Source } from './api'
import './chat.css'

const labels: Record<AnswerStatus, string> = {
  answered: '完整回答',
  partial: '部分回答',
  insufficient_evidence: '资料不足',
  clarify: '请补充问题',
}
export const examples = ['HashMap 的默认负载因子是多少？', 'volatile 能保证 count++ 的原子性吗？', '你在订单事件去重项目里负责什么？']

type Session = { id: string; title: string }
type Message = {
  id: string
  turn_id: string
  seq: number
  role: 'user' | 'assistant'
  content: string
  status: 'complete' | 'processing' | 'failed'
  result_status: AnswerStatus | null
  sources: Source[]
}
type Draft = {
  id: string
  question: string
  reply?: Answer
  error?: string
}
type MessagesPage = { items: Message[]; next_before: number | null }
type SessionPage = { items: Session[]; next_offset: number | null }
type ChatProps = {
  account: string
  canManage: boolean
  accountError: string
  onLogout: () => void
}

export function makeTurnId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = 0x40 | (bytes[6] & 0x0f)
  bytes[8] = 0x80 | (bytes[8] & 0x3f)
  const hex = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('')
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-')
}

function CitationImage({ imageId, description }: { imageId: string; description: string }) {
  const [unavailable, setUnavailable] = useState(false)
  const url = `/api/evidence-images/${encodeURIComponent(imageId)}`
  if (unavailable) return <p className="chat-image-unavailable">图片当前不可用。</p>
  return <a className="chat-source-image" href={url} target="_blank" rel="noopener noreferrer">
    <img src={url} alt={description} loading="lazy" onError={() => setUnavailable(true)}/>
    <span>查看原图</span>
  </a>
}

export function AnswerBlock({ response }: { response: Answer }) {
  return <>
    {response.status !== 'answered' && <span className={`chat-answer-status ${response.status}`}>
      {labels[response.status]}
    </span>}
    <div className="chat-markdown">
      <Markdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={['img']}
        components={{
          table: ({ node: _node, ...props }) => <div className="chat-table-scroll"><table {...props}/></div>,
          a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noopener noreferrer"/>,
        }}>{response.answer}</Markdown>
    </div>
    {response.sources.length > 0 && (
      <details className="chat-sources">
        <summary>资料出处 <span>{response.sources.length}</span></summary>
        <div className="chat-source-list">
          {response.sources.map((source, index) => <details key={source.id ?? index}>
            <summary>{source.title}{source.section && ` · ${source.section}`}</summary>
            <blockquote>{source.excerpt}</blockquote>
            {source.image_id && <CitationImage key={source.image_id} imageId={source.image_id}
              description={source.section || source.title}/>}
          </details>)}
        </div>
      </details>
    )}
  </>
}

function Reply({ message, draft, steps, retry }: {
  message: Message
  draft: Draft | null
  steps?: string[]
  retry?: () => void
}) {
  if (message.role === 'user') {
    return <article className="chat-message chat-message-user" aria-label="你的问题">
      <p className="chat-user-bubble">{message.content}</p>
      <span className="chat-avatar chat-avatar-user" aria-hidden="true">你</span>
    </article>
  }

  const progress = steps?.length ? <ol className="chat-progress-steps" aria-label="执行步骤">
    {steps.map((step, index) => <li key={index}>{step}</li>)}
  </ol> : null

  return <article className="chat-message chat-message-assistant" aria-label="助手回答">
    <span className="chat-avatar chat-avatar-assistant" aria-hidden="true">答</span>
    <div className="chat-reply">
      {progress && (message.status === 'processing' ? progress : <details className="chat-progress">
        <summary>执行过程</summary>
        {progress}
      </details>)}
      {message.status === 'complete' && message.result_status ? <AnswerBlock response={{
        status: message.result_status, answer: message.content, sources: message.sources,
      }}/> : message.status === 'failed' ? (
        <div className="chat-processing chat-processing-failed">
          <span role="alert">{draft?.error || '本轮处理失败。'}</span>
          {retry && <button className="chat-text-button" onClick={retry}>重试</button>}
        </div>
      ) : !progress && (
        <div className="chat-processing" role="status">
          <span className="chat-processing-dots" aria-hidden="true"><i/><i/><i/></span>
          正在处理本轮问题…
        </div>
      )}
    </div>
  </article>
}

function addDraft(messages: Message[], draft: Draft | null): Message[] {
  if (!draft) return messages
  const result = [...messages]
  let sequence = result.at(-1)?.seq ?? 0
  if (!result.some(message => message.turn_id === draft.id && message.role === 'user')) {
    result.push({
      id: draft.id, turn_id: draft.id, seq: ++sequence, role: 'user', content: draft.question,
      status: 'complete', result_status: null, sources: [],
    })
  }
  const replyIndex = result.findIndex(message => message.turn_id === draft.id && message.role === 'assistant')
  const persisted = result[replyIndex]
  if (persisted?.status === 'complete' || (persisted?.status === 'processing' && draft.error)) return result
  const reply: Message = {
    id: draft.id, turn_id: draft.id, seq: persisted?.seq ?? sequence + 1, role: 'assistant',
    content: draft.reply?.answer ?? '',
    status: draft.reply ? 'complete' : draft.error ? 'failed' : 'processing',
    result_status: draft.reply?.status ?? null, sources: draft.reply?.sources ?? [],
  }
  if (replyIndex >= 0) result[replyIndex] = reply
  else result.push(reply)
  return result
}

export function Chat({ account, canManage, accountError, onLogout }: ChatProps) {
  const selected = useRef<string | null>(new URLSearchParams(location.search).get('session'))
  const input = useRef<HTMLTextAreaElement>(null)
  const scroll = useRef<HTMLDivElement>(null)
  const stickToEnd = useRef(true)
  const hasOlderPage = useRef(false)
  const scrollAnchor = useRef<{ height: number; top: number } | null>(null)
  const speaking = useRef(false)
  const [sessionId, setSessionId] = useState(selected.current)
  const [sessions, setSessions] = useState<Session[]>([])
  const [offset, setOffset] = useState<number | null>(null)
  const [messages, setMessages] = useState<Message[]>([])
  const [before, setBefore] = useState<number | null>(null)
  const [question, setQuestion] = useState('')
  const [pending, setPending] = useState(false)
  const [loading, setLoading] = useState(false)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [draft, setDraft] = useState<Draft | null>(null)
  const [progressByTurn, setProgressByTurn] = useState<Record<string, string[]>>({})
  const [filter, setFilter] = useState('')
  const [showSidebar, setShowSidebar] = useState(false)
  const timeline = useMemo(() => addDraft(messages, draft), [messages, draft])
  const lastReply = timeline.at(-1)
  const retryQuestion = lastReply?.status === 'failed'
    ? timeline.find(item => item.turn_id === lastReply.turn_id && item.role === 'user')?.content : null
  const current = sessions.find(item => item.id === sessionId)
  const filteredSessions = sessions.filter(item => item.title.toLowerCase().includes(filter.trim().toLowerCase()))

  const loadSessions = useCallback(async (start = 0) => {
    const page = await api<SessionPage>(`/sessions?offset=${start}`)
    setSessions(existing => {
      if (start) return [...existing, ...page.items.filter(item => !existing.some(s => s.id === item.id))]
      return [...page.items, ...existing.slice(page.items.length).filter(item => !page.items.some(s => s.id === item.id))]
    })
    setOffset(existing => !start && existing !== null && page.next_offset !== null
      ? Math.max(existing, page.next_offset) : page.next_offset)
  }, [])

  const loadMessages = useCallback(async (id: string, cursor?: number) => {
    const page = await api<MessagesPage>(`/sessions/${id}/messages${cursor ? `?before=${cursor}` : ''}`)
    if (selected.current !== id) return
    if (cursor && scroll.current) {
      scrollAnchor.current = { height: scroll.current.scrollHeight, top: scroll.current.scrollTop }
      hasOlderPage.current = true
    }
    setMessages(existing => {
      const byId = new Map([...existing, ...page.items].map(message => [message.id, message]))
      return [...byId.values()].sort((a, b) => a.seq - b.seq)
    })
    if (cursor || !hasOlderPage.current) setBefore(page.next_before)
    if (!cursor) {
      setBusy(page.items.some(item => item.status === 'processing'))
      setDraft(currentDraft => page.items.some(item =>
        item.turn_id === currentDraft?.id && item.role === 'assistant' && item.status === 'complete') ? null : currentDraft)
    }
  }, [])

  useEffect(() => {
    void loadSessions().catch(err => setError(errorText(err)))
    if (selected.current) {
      setLoading(true)
      void loadMessages(selected.current).catch(err => setError(errorText(err))).finally(() => setLoading(false))
    }
  }, [loadMessages, loadSessions])

  useEffect(() => {
    if (!sessionId || !busy || pending) return
    const interval = window.setInterval(() => {
      void loadMessages(sessionId).catch(err => setError(errorText(err)))
    }, 1800)
    return () => window.clearInterval(interval)
  }, [busy, loadMessages, pending, sessionId])

  useEffect(() => {
    if (!showSidebar) return
    function dismiss(event: KeyboardEvent) {
      if (event.key === 'Escape') setShowSidebar(false)
    }
    document.addEventListener('keydown', dismiss)
    return () => document.removeEventListener('keydown', dismiss)
  }, [showSidebar])

  useLayoutEffect(() => {
    const viewport = scroll.current
    if (!viewport) return
    if (scrollAnchor.current) {
      const anchor = scrollAnchor.current
      viewport.scrollTop = anchor.top + viewport.scrollHeight - anchor.height
      scrollAnchor.current = null
    } else if (stickToEnd.current) {
      viewport.scrollTop = viewport.scrollHeight
    }
  }, [timeline, progressByTurn])

  function selectSession(id: string | null) {
    selected.current = id
    setSessionId(id)
    setMessages([])
    setBefore(null)
    setDraft(null)
    setBusy(false)
    setError('')
    hasOlderPage.current = false
    stickToEnd.current = true
    scrollAnchor.current = null
    history.replaceState(null, '', id ? `/?session=${encodeURIComponent(id)}` : '/')
  }

  async function switchSession(id: string | null) {
    setShowSidebar(false)
    if (id !== null && id === selected.current) return
    selectSession(id)
    setQuestion('')
    if (!id) {
      setLoading(false)
      input.current?.focus()
      return
    }
    setLoading(true)
    try { await loadMessages(id) }
    catch (err) { if (selected.current === id) setError(errorText(err)) }
    finally { if (selected.current === id) setLoading(false) }
  }

  async function older() {
    if (!sessionId || before === null || historyLoading) return
    setHistoryLoading(true)
    try { await loadMessages(sessionId, before) }
    catch (err) { if (selected.current === sessionId) setError(errorText(err)) }
    finally { setHistoryLoading(false) }
  }

  async function send(text: string, turnId = makeTurnId()) {
    if (speaking.current || busy || !text.trim()) return
    speaking.current = true
    stickToEnd.current = true
    setPending(true)
    setError('')
    setQuestion('')
    setDraft({ id: turnId, question: text })
    setProgressByTurn(previous => ({ ...previous, [turnId]: [] }))
    let active = selected.current
    try {
      if (!active) {
        active = (await api<Session>('/sessions', json('POST'))).id
        selected.current = active
        setSessionId(active)
        history.replaceState(null, '', `/?session=${encodeURIComponent(active)}`)
      }
      const message = await streamTurn<Message>(`/sessions/${active}/messages`, { question: text, turn_id: turnId }, step => {
        setProgressByTurn(previous => ({ ...previous, [turnId]: [...(previous[turnId] ?? []), step] }))
      })
      if (message.result_status) {
        const reply = { status: message.result_status, answer: message.content, sources: message.sources }
        setDraft({ id: turnId, question: text, reply })
      }
    } catch (err) {
      setDraft({ id: turnId, question: text, error: errorText(err) })
    } finally {
      if (active) {
        const refreshed = await Promise.allSettled([loadMessages(active), loadSessions()])
        const rejection = refreshed.find(outcome => outcome.status === 'rejected')
        if (rejection?.status === 'rejected') setError(previous => previous || errorText(rejection.reason))
      }
      setPending(false)
      speaking.current = false
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    const text = question.trim()
    if (text) void send(text, draft?.error && draft.question === text ? draft.id : undefined)
  }

  return <div className="chat-shell">
    {showSidebar && <button type="button" className="chat-sidebar-backdrop" aria-label="关闭会话列表" onClick={() => setShowSidebar(false)}/>}
    <aside id="interview-sessions" className={`chat-sidebar${showSidebar ? ' is-open' : ''}`} aria-label="会话列表">
      <a className="chat-brand" href="/">面试资料问答</a>
      <button type="button" className="chat-new" onClick={() => void switchSession(null)} disabled={pending}>
        <span aria-hidden="true">＋</span> 新建对话
      </button>
      <label className="chat-search">
        <span className="chat-sr-only">搜索当前已加载的会话</span>
        <span className="chat-search-icon" aria-hidden="true"/>
        <input type="search" value={filter} onChange={event => setFilter(event.target.value)} placeholder="搜索会话"/>
      </label>
      <div className="chat-session-list">
        <h2>最近会话</h2>
        {filteredSessions.map(item => <button type="button" key={item.id} disabled={pending}
          aria-current={sessionId === item.id ? 'true' : undefined} title={item.title}
          onClick={() => void switchSession(item.id)}>{item.title}</button>)}
        {!filteredSessions.length && <p>{filter.trim() ? '已加载会话中没有匹配结果' : '暂无会话'}</p>}
        {offset !== null && <button type="button" className="chat-text-button"
          onClick={() => void loadSessions(offset).catch(err => setError(errorText(err)))}>加载更多会话</button>}
      </div>
      <nav className="chat-account" aria-label="账号与资料">
        {canManage && <a href="/library">资料管理</a>}
        <div className="chat-account-line"><span>{account}</span>
          <button type="button" className="chat-text-button" onClick={onLogout}>退出</button></div>
      </nav>
    </aside>

    <main className="chat-stage">
      <header className="chat-bar">
        <button type="button" className="chat-menu" aria-controls="interview-sessions" aria-expanded={showSidebar}
          onClick={() => setShowSidebar(open => !open)}>会话</button>
        <h1 title={current?.title}>{current?.title || '面试问答'}</h1>
      </header>
      <div className="chat-scroll" ref={scroll} onScroll={() => {
        const viewport = scroll.current
        if (viewport) stickToEnd.current = viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight < 72
      }}>
        <section className={`chat-timeline${!timeline.length && !loading ? ' chat-timeline-empty' : ''}`} aria-label="对话" aria-live="polite">
          {before !== null && sessionId && <button type="button" className="chat-history" disabled={historyLoading}
            onClick={() => void older()}>{historyLoading ? '正在读取…' : '加载更早消息'}</button>}
          {loading && <p className="chat-loading" role="status">正在读取会话…</p>}
          {!loading && !timeline.length && <div className="chat-empty">
            <h2>你想了解什么？</h2>
            <div className="chat-examples">{examples.map(example => <button type="button" key={example}
              onClick={() => { setQuestion(example); input.current?.focus() }}>{example}</button>)}</div>
          </div>}
          {timeline.map(message => <Reply key={`${message.turn_id}:${message.role}`} message={message}
            draft={draft?.id === message.turn_id ? draft : null}
            steps={progressByTurn[message.turn_id]}
            retry={retryQuestion && !pending && !busy && message === lastReply
              ? () => void send(retryQuestion, message.turn_id) : undefined}/>)}
        </section>
      </div>
      <footer className="chat-footer">
        {(error || accountError) && <p className="chat-inline-error" role="alert">{error || accountError}</p>}
        <form className="chat-composer" onSubmit={submit} aria-busy={pending || busy}>
          <label className="chat-sr-only" htmlFor="interview-question">你的问题</label>
          <textarea id="interview-question" ref={input} rows={2} value={question} maxLength={400} required
            onChange={event => setQuestion(event.target.value)} placeholder="输入问题，或接着上一轮追问"
            onKeyDown={event => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
                event.preventDefault()
                if (!pending && !busy && !loading && question.trim()) event.currentTarget.form?.requestSubmit()
              }
            }}/>
          <div className="chat-composer-actions">
            <span>Enter 发送 · Shift + Enter 换行</span>
            <button className="chat-send" disabled={!question.trim() || pending || busy || loading}>发送</button>
          </div>
        </form>
      </footer>
    </main>
  </div>
}
