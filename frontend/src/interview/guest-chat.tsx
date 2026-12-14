import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError, api, errorText, json, type Answer } from './api'
import { AnswerBlock, examples, makeTurnId } from './chat'

type Quota = { remaining: number; exhausted: boolean }
type TrialAnswer = Quota & { answer: Answer }
type Trial = { id: string; question: string; answer?: Answer; error?: string; retryable?: boolean }

export function GuestChat({ onLogin, onRegister, accountError }: {
  onLogin: () => void
  onRegister: () => void
  accountError: string
}) {
  const [quota, setQuota] = useState<Quota | null>(null)
  const [quotaError, setQuotaError] = useState('')
  const [question, setQuestion] = useState('')
  const [turns, setTurns] = useState<Trial[]>([])
  const [active, setActive] = useState<Trial | null>(null)
  const speaking = useRef(false)
  const quotaRequest = useRef(0)
  const input = useRef<HTMLTextAreaElement>(null)
  const scroll = useRef<HTMLDivElement>(null)
  const pending = !!active && !active.error
  const canAsk = !!quota?.remaining && !pending

  const refreshQuota = useCallback(async () => {
    const request = ++quotaRequest.current
    try {
      const next = await api<Quota>('/guest/quota')
      if (request === quotaRequest.current) {
        setQuota(next)
        setQuotaError('')
      }
    } catch (error) {
      if (request === quotaRequest.current) setQuotaError(errorText(error))
    }
  }, [])

  useEffect(() => {
    function refreshOnFocus() {
      if (!speaking.current) void refreshQuota()
    }
    void refreshQuota()
    window.addEventListener('focus', refreshOnFocus)
    return () => {
      quotaRequest.current++
      window.removeEventListener('focus', refreshOnFocus)
    }
  }, [refreshQuota])

  const reserved = !!quota && !quota.exhausted && quota.remaining === 0
  useEffect(() => {
    if (!reserved || pending) return
    const interval = window.setInterval(() => void refreshQuota(), 3000)
    return () => window.clearInterval(interval)
  }, [pending, refreshQuota, reserved])

  useLayoutEffect(() => {
    if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [active, turns])

  async function send(trial: Trial) {
    if (speaking.current) return
    speaking.current = true
    quotaRequest.current++
    setActive({ id: trial.id, question: trial.question })
    setQuestion('')
    try {
      const result = await api<TrialAnswer>('/guest/ask', json('POST', {
        request_id: trial.id, question: trial.question,
      }))
      setQuota({ remaining: result.remaining, exhausted: result.exhausted })
      setQuotaError('')
      setTurns(previous => [...previous, { ...trial, answer: result.answer }])
      setActive(null)
    } catch (error) {
      const retryable = !(error instanceof ApiError) || error.status === 409 || error.status >= 500
      setActive({ ...trial, error: errorText(error), retryable })
      await refreshQuota()
    } finally {
      speaking.current = false
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const text = question.trim()
    if (!text || !canAsk) return
    const id = text === active?.question ? active.id : makeTurnId()
    void send({ id, question: text })
  }

  const timeline = active ? [...turns, active] : turns
  return <div className="chat-shell guest-chat-shell">
    <main className="chat-stage">
      <header className="chat-bar guest-chat-bar">
        <h1>{document.title}</h1>
        <nav className="row" aria-label="账号">
          <button type="button" className="quiet" onClick={onLogin}>登录</button>
          {!quota?.exhausted && <button type="button" className="secondary" onClick={onRegister}>注册</button>}
        </nav>
      </header>
      <div className="chat-scroll" ref={scroll}>
        <section className={`chat-timeline${timeline.length === 0 ? ' chat-timeline-empty' : ''}`}
          aria-label="试问" aria-live="polite">
          {timeline.length === 0 && !quota?.exhausted && <div className="chat-empty">
            <h2>你想了解什么？</h2>
            <div className="chat-examples">{examples.map(example => <button type="button" key={example} disabled={!canAsk}
              onClick={() => { setQuestion(example); input.current?.focus() }}>{example}</button>)}</div>
          </div>}
          {timeline.map(trial => <div className="guest-trial" key={trial.id}>
            <article className="chat-message chat-message-user" aria-label="你的问题">
              <p className="chat-user-bubble">{trial.question}</p>
              <span className="chat-avatar chat-avatar-user" aria-hidden="true">你</span>
            </article>
            <article className="chat-message chat-message-assistant" aria-label="助手回答">
              <span className="chat-avatar chat-avatar-assistant" aria-hidden="true">答</span>
              <div className="chat-reply">{trial.answer ? <AnswerBlock response={trial.answer}/>
                : trial.error ? <div className="chat-processing chat-processing-failed">
                  <span role="alert">{trial.error}</span>
                  {trial.retryable && <button type="button" className="chat-text-button" onClick={() => void send(trial)}>重试</button>}
                </div> : <div className="chat-processing" role="status">
                  <span className="chat-processing-dots" aria-hidden="true"><i/><i/><i/></span>正在查找和核对资料…
                </div>}</div>
            </article>
          </div>)}
        </section>
      </div>
      <footer className="chat-footer">
        {(quotaError || accountError) && <p className="chat-inline-error" role="alert">{quotaError || accountError}</p>}
        {quota?.exhausted ? <div className="guest-register-prompt">
          <p role="status">3 次免费试问已用完，请注册账号继续提问。</p>
          <button type="button" className="primary" onClick={onRegister}>注册账号</button>
        </div> : <form className="chat-composer" onSubmit={submit} aria-busy={pending}>
          <label className="chat-sr-only" htmlFor="guest-question">你的问题</label>
          <textarea id="guest-question" ref={input} rows={2} value={question} maxLength={400} required
            onChange={event => setQuestion(event.target.value)} placeholder="输入问题，免费试问"
            disabled={!canAsk}
            onKeyDown={event => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
                event.preventDefault()
                if (canAsk && question.trim()) event.currentTarget.form?.requestSubmit()
              }
            }}/>
          <div className="chat-composer-actions">
            {quota ? <span role="status">{reserved ? '有试问正在处理中…' : `剩余 ${quota.remaining} 次免费试问`}</span>
              : quotaError ? <button type="button" className="chat-text-button" onClick={() => void refreshQuota()}>重新读取次数</button>
                : <span role="status">正在读取试问次数…</span>}
            <button className="chat-send" disabled={!question.trim() || !canAsk}>发送</button>
          </div>
        </form>}
      </footer>
    </main>
  </div>
}
