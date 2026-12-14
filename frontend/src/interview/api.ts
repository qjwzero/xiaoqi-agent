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

export async function api<T>(path: string, options?: RequestInit): Promise<T> {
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
  return response.json() as Promise<T>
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
