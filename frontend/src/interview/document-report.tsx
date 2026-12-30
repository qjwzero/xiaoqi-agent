import { useEffect, useState } from 'react'
import { AdminDialog } from './admin-controls'
import { api, errorText } from './api'
import { processStages, type LibraryDocument, type ProcessSummary } from './library-data'

type Report = ProcessSummary & {
  duration_ms?: number
  text_characters?: number
  text_chunks?: number
  image_references?: number
  image_errors?: {number: number; section: string; stage: string; reason: string}[]
  image_errors_omitted?: number
  started_at?: string
  finished_at?: string
  stages_ms?: Record<string, number>
  storage?: {mysql: boolean; qdrant: boolean | null}
  message?: string | null
}
type Response = { filename: string; size_bytes: number; report: Report | null }

export function processingLabel(doc: LibraryDocument) {
  const process = doc.process
  if (!process) return undefined
  if (doc.status === 'ready' && process.status === 'warning') return '完成，有警告'
  if (doc.status === 'ready' && process.status === 'ready') return '处理完成'
  if (doc.status !== 'processing') return undefined
  if (process.stage === 'images' && process.images && process.image_total) {
    return `图片识别中 ${process.image_total - process.images.pending}/${process.image_total}`
  }
  if (process.stage === 'vectors' && process.vectors?.target) {
    return `向量化中 ${process.vectors.text + process.vectors.image}/${process.vectors.target}`
  }
  return processStages[process.stage ?? ''] ?? '解析中'
}

function duration(ms: number) {
  return ms < 1000 ? `${ms} 毫秒` : `${(ms / 1000).toLocaleString('zh-CN', {maximumFractionDigits: 1})} 秒`
}

function date(value?: string) {
  return value ? new Date(value).toLocaleString('zh-CN') : '—'
}

export function DocumentReport({doc, onClose}: {doc: LibraryDocument; onClose: () => void}) {
  const [data, setData] = useState<Response>()
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    let timer: number | undefined
    async function load() {
      try {
        const response = await api<Response>(`/documents/${doc.id}/report`, {signal: controller.signal})
        if (controller.signal.aborted) return
        setData(response)
        setError('')
        if (response.report?.status === 'processing' || (!response.report && (doc.status === 'pending' || doc.status === 'processing'))) {
          timer = window.setTimeout(load, 2200)
        }
      } catch (exception) {
        if (!controller.signal.aborted) setError(errorText(exception))
      }
    }
    void load()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [doc.id, doc.status])
  const report = data?.report
  const counts = report?.images
  return <AdminDialog title="文档处理报告" cancelLabel="关闭" wide onClose={onClose} error={error}>
    <p className="admin-report-name"><strong>{data?.filename ?? doc.filename}</strong>
      {data && <span> · {(data.size_bytes / 1024).toLocaleString('zh-CN', {maximumFractionDigits: 1})} KB</span>}</p>
    {!data && !error && <p role="status">正在加载处理报告…</p>}
    {data && !report && <p>{doc.status === 'pending' ? '文档排队中，开始解析后将生成报告。' : '暂无处理报告。'}</p>}
    {report && <>
      <dl className="admin-report-metrics">
        <div><dt>当前状态</dt><dd>{report.status === 'processing'
          ? processStages[report.stage ?? ''] ?? '处理中'
          : {ready: '处理完成', warning: '完成，有警告', failed: '解析失败'}[report.status]}</dd></div>
        <div><dt>开始时间</dt><dd>{date(report.started_at)}</dd></div>
        <div><dt>结束时间</dt><dd>{date(report.finished_at)}</dd></div>
        <div><dt>总耗时</dt><dd>{report.duration_ms === undefined ? '—' : duration(report.duration_ms)}</dd></div>
        <div><dt>正文字符 / 片段</dt><dd>{report.text_characters ?? 0} / {report.text_chunks ?? 0}</dd></div>
        <div><dt>图片引用 / 去重</dt><dd>{report.image_references ?? 0} / {report.image_total ?? 0}</dd></div>
        <div><dt>正文向量 / 图片向量</dt><dd>{report.vectors?.text ?? 0} / {report.vectors?.image ?? 0}</dd></div>
        <div><dt>MySQL / Qdrant 写入</dt><dd>{report.storage?.mysql ? '成功' : '未完成'} / {
          report.storage?.qdrant === true ? '成功' : report.storage?.qdrant === false ? '未完成' : '—'}</dd></div>
      </dl>
      {counts && <dl className="admin-report-metrics">
        <div><dt>{report.status === 'processing' ? '图片已识别' : '图片成功'}</dt><dd>{counts.success}</dd></div>
        <div><dt>图片失败</dt><dd>{counts.failed}</dd></div>
        <div><dt>图片跳过</dt><dd>{counts.skipped}</dd></div>
        <div><dt>图片待处理</dt><dd>{counts.pending}</dd></div>
      </dl>}
      {report.message && <p className={report.status === 'failed' ? 'admin-red' : 'admin-warning'}>{report.message}</p>}
      {report.stages_ms && Object.keys(report.stages_ms).length > 0 && <section>
        <h3>阶段耗时</h3>
        <ul>{Object.entries(report.stages_ms).map(([stage, ms]) => <li key={stage}>
          {processStages[stage] ?? stage} · {duration(ms)}
        </li>)}</ul>
      </section>}
      {report.image_errors?.length ? <section>
        <h3>图片异常</h3>
        <ul>{report.image_errors.map(issue => <li key={issue.number}>
          第 {issue.number} 张 · {issue.section} · {issue.stage === 'vector' ? '向量化' : '识别'} · {issue.reason}
        </li>)}</ul>
        {!!report.image_errors_omitted && <p>另有 {report.image_errors_omitted} 项异常，已计入统计。</p>}
      </section> : null}
    </>}
  </AdminDialog>
}
