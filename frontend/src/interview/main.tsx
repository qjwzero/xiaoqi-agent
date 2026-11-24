import { useRef, useState, type FormEvent } from 'react'
import { createRoot } from 'react-dom/client'
import './styles.css'

const statusLabels = {
  answered: '完整回答',
  partial: '部分回答',
  insufficient_evidence: '资料不足',
}

type Answer = {
  status: keyof typeof statusLabels
  answer: string
  sources: { title: string; section: string; excerpt: string }[]
}

const examples = [
  'HashMap 为什么要扩容？',
  'volatile 能保证 count++ 的原子性吗？',
  'JVM 堆和虚拟机栈有什么区别？',
  '订单去重项目里你负责什么？上线后重复消费率降低了多少？',
]

function InterviewPreview() {
  const input = useRef<HTMLTextAreaElement>(null)
  const [question, setQuestion] = useState('')
  const [result, setResult] = useState<Answer | null>(null)
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)

  async function ask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const text = question.trim()
    if (!text || pending) return

    setPending(true)
    setResult(null)
    setError('')
    try {
      const response = await fetch('/api/ask', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question: text }),
      })
      if (!response.ok) {
        const payload = await response.json().catch(() => null)
        setError(typeof payload?.detail === 'string' ? payload.detail : '问答服务暂时不可用，请重试。')
        return
      }
      setResult(await response.json() as Answer)
    } catch {
      setError('无法连接问答服务，请稍后重试。')
    } finally {
      setPending(false)
    }
  }

  return (
    <main>
      <header>
        <h1>面试资料问答</h1>
        <p>根据 Java 面试笔记和示例项目回答，回答附有资料出处。</p>
      </header>

      <form onSubmit={ask} aria-busy={pending}>
        <label htmlFor="question">你的问题</label>
        <textarea id="question" ref={input} value={question} maxLength={400} disabled={pending}
          onChange={event => setQuestion(event.target.value)} placeholder="例如，HashMap 的默认负载因子是多少？" required />
        <div className="form-actions">
          <button className="ask-button" type="submit" disabled={!question.trim() || pending}>提问</button>
          <span role="status">{pending && '正在查找资料并整理回答…'}</span>
        </div>
      </form>

      <section className="examples" aria-label="示例问题">
        <h2>试试这些问题</h2>
        <div>
          {examples.map(example => (
            <button type="button" key={example} disabled={pending} onClick={() => {
              setQuestion(example)
              input.current?.focus()
            }}>{example}</button>
          ))}
        </div>
      </section>

      {error && <p className="error" role="alert">{error}</p>}
      {result && (
        <section className="result" aria-label="问答结果" aria-live="polite">
          <div className="result-heading">
            <h2>回答</h2>
            <span className={`status ${result.status}`}>{statusLabels[result.status]}</span>
          </div>
          <p className="answer">{result.answer}</p>
          {result.sources.length > 0 && (
            <div className="sources">
              <h3>资料出处</h3>
              {result.sources.map(source => (
                <details key={JSON.stringify(source)}>
                  <summary>{source.title} / {source.section}</summary>
                  <blockquote>{source.excerpt}</blockquote>
                </details>
              ))}
            </div>
          )}
        </section>
      )}
    </main>
  )
}

createRoot(document.getElementById('root')!).render(<InterviewPreview />)
