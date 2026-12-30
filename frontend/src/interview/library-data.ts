export type ProcessSummary = {
  status: 'processing' | 'ready' | 'warning' | 'failed'
  stage?: string
  image_total?: number
  images?: {success: number; failed: number; skipped: number; pending: number}
  vectors?: {target: number; text: number; image: number}
}

export const processStages: Record<string, string> = {
  reading: '正文解析', images: '图片识别', vectors: '向量化和向量入库', storage: '保存处理结果',
}

export type Visibility = 'inherit' | 'public' | 'private'
export type Folder = {
  id: string
  parent_id: string | null
  name: string
  visibility: Visibility
  is_public: boolean
}
export type LibraryDocument = {
  id: string
  filename: string
  file_type: string
  kind: import('./api').DocumentKind
  project_name: string | null
  status: 'pending' | 'processing' | 'ready' | 'failed'
  vector_status: 'pending' | 'processing' | 'failed' | null
  vector_error: string | null
  can_vectorize: boolean
  published: boolean
  visibility: Visibility
  is_public: boolean
  editable: boolean
  uploaded: boolean
  has_draft: boolean
  error?: string
  process?: ProcessSummary | null
}

export type LibraryAction =
  | { type: 'upload' | 'create' | 'folder' | 'choose'; parent: string | null }
  | { type: 'rename' | 'move' | 'folderScope' | 'removeFolder'; folder: Folder; destination?: string | null }
  | { type: 'category' | 'visibility' | 'remove'; doc: LibraryDocument; parent: string | null }

export function folderPath(folders: Map<string, Folder>, id: string | null) {
  const names: string[] = []
  let current = id ? folders.get(id) : undefined
  while (current) {
    names.push(current.name)
    current = current.parent_id ? folders.get(current.parent_id) : undefined
  }
  return ['根目录', ...names.reverse()].join(' / ')
}

export function folderPublic(folders: Map<string, Folder>, id: string | null) {
  return id !== null && folders.get(id)?.is_public === true
}

export function scopeText(visible: boolean) {
  return visible ? '公开' : '私有'
}

export function effectiveScope(visibility: Visibility, inherited: boolean) {
  return visibility === 'public' || (visibility === 'inherit' && inherited)
}

export function canMoveFolder(folders: Map<string, Folder>, source: Folder, target: string | null) {
  if (source.parent_id === target) return false
  let cursor = target
  while (cursor !== null) {
    if (cursor === source.id) return false
    const parent = folders.get(cursor)
    if (!parent) return false
    cursor = parent.parent_id
  }
  return true
}

export function validName(name: string) {
  return !!name.trim() && !['.', '..'].includes(name.trim()) && !/[\\/]/.test(name)
}
