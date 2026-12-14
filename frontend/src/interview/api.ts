export type Access = {
  username: string
  roles: string[]
  resources: string[]
  must_change_password: boolean
}

export type Source = { id?: string; document_id?: string; title: string; section: string; excerpt: string; image_id?: string }
export type AnswerStatus = 'answered' | 'partial' | 'insufficient_evidence' | 'clarify'
export type Answer = { status: AnswerStatus; answer: string; sources: Source[] }

export const documentKindLabels = {
  general: '一般资料', technical: '通用技术', project: '项目经历', resume: '简历',
} as const
export type DocumentKind = keyof typeof documentKindLabels

export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message)
  }
}

async function apiResponse(path: string, options?: RequestInit): Promise<Response> {
  const response = await fetch(`/api${path}`, options)
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith('/auth/')) {
      window.dispatchEvent(new Event('interview:auth-expired'))
    }
    const body = await response.json().catch(() => null)
    const validation = Array.isArray(body?.detail)
    const message = typeof body?.detail === 'string' ? body.detail
      : validation ? '请核对输入内容。' : '服务暂时不可用，请重试。'
    throw new ApiError(response.status, message)
  }
  return response
}

export async function api<T>(path: string, options?: RequestInit): Promise<T> {
  return (await apiResponse(path, options)).json() as Promise<T>
}

export async function streamTurn<T>(
  path: string, payload: { question: string; turn_id: string }, onProgress: (message: string) => void,
): Promise<T> {
  const response = await apiResponse(path, {
    ...json('POST', payload),
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
  })
  if (!response.headers.get('content-type')?.includes('text/event-stream')) {
    return response.json() as Promise<T>
  }

  const reader = response.body?.getReader()
  if (!reader) throw new ApiError(502, '当前无法接收回答，请重试。')
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) throw new ApiError(502, '连接已中断，请重试。')
      buffer += decoder.decode(value, { stream: true })
      let boundary = /\r?\n\r?\n/.exec(buffer)
      while (boundary) {
        const lines = buffer.slice(0, boundary.index).split(/\r?\n/)
        buffer = buffer.slice(boundary.index + boundary[0].length)
        const event = lines.find(line => line.startsWith('event: '))?.slice(7)
        const data = lines.find(line => line.startsWith('data: '))?.slice(6)
        if (data) {
          const payload = JSON.parse(data)
          if (event === 'progress' && typeof payload.message === 'string') onProgress(payload.message)
          if (event === 'result') return payload as T
          if (event === 'error') throw new ApiError(payload.status, payload.detail)
        }
        boundary = /\r?\n\r?\n/.exec(buffer)
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined)
    reader.releaseLock()
  }
}

export function json(method: 'POST' | 'PUT' | 'PATCH', body?: unknown): RequestInit {
  return body === undefined ? { method } : {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }
}

export function errorText(error: unknown) {
  return error instanceof ApiError ? error.message : '无法连接服务，请稍后重试。'
}
