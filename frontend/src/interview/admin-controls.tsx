import { useEffect, useId, useRef, type FormEvent, type ReactNode } from 'react'
import { documentKindLabels, type DocumentKind } from './api'

export function ActionMenu({ label, trigger = '···', children, disabled = false }: {
  label: string
  trigger?: ReactNode
  children: ReactNode
  disabled?: boolean
}) {
  const menu = useRef<HTMLDetailsElement>(null)
  const summary = useRef<HTMLElement>(null)
  const panel = useRef<HTMLDivElement>(null)

  useEffect(() => {
    function closeOutside(event: PointerEvent) {
      if (!menu.current?.contains(event.target as Node)) menu.current?.removeAttribute('open')
    }
    function closeOnEscape(event: KeyboardEvent) {
      if (event.key === 'Escape' && menu.current?.open && menu.current.contains(document.activeElement)) {
        event.stopPropagation()
        menu.current.open = false
        summary.current?.focus()
      }
    }
    function positionMenu() {
      if (!menu.current?.open || !panel.current || !summary.current) return
      const anchor = summary.current.getBoundingClientRect()
      const { offsetWidth, offsetHeight } = panel.current
      panel.current.style.left = Math.max(8, Math.min(anchor.right - offsetWidth, window.innerWidth - offsetWidth - 8)) + 'px'
      panel.current.style.top = Math.max(8, anchor.bottom + offsetHeight + 12 <= window.innerHeight
        ? anchor.bottom + 5 : anchor.top - offsetHeight - 5) + 'px'
    }
    function removeListeners() {
      document.removeEventListener('pointerdown', closeOutside)
      document.removeEventListener('keydown', closeOnEscape)
      window.removeEventListener('resize', positionMenu)
      window.removeEventListener('scroll', positionMenu, true)
    }
    const details = menu.current
    function onToggle() {
      if (!details?.open) { removeListeners(); return }
      positionMenu()
      document.addEventListener('pointerdown', closeOutside)
      document.addEventListener('keydown', closeOnEscape)
      window.addEventListener('resize', positionMenu)
      window.addEventListener('scroll', positionMenu, true)
    }
    details?.addEventListener('toggle', onToggle)
    return () => {
      details?.removeEventListener('toggle', onToggle)
      removeListeners()
    }
  }, [])

  return <details className="admin-menu" ref={menu}>
    <summary className="admin-icon-button" aria-label={label} title={label} aria-disabled={disabled || undefined}
      ref={summary} onClick={event => { if (disabled) event.preventDefault() }}>{trigger}</summary>
    <div className="admin-menu-panel" ref={panel} onClick={event => {
      if ((event.target as Element).closest('button, a') && menu.current) {
        menu.current.open = false
        summary.current?.focus()
      }
    }}>{children}</div>
  </details>
}

export function AdminDialog({ title, onClose, onSubmit, busy = false, error, submit, disabled = false,
  destructive = false, wide = false, upload = false, cancelLabel = '取消', busyLabel = '处理中…', extra, children }: {
  title: string
  onClose: () => void
  onSubmit?: (event: FormEvent<HTMLFormElement>) => void
  busy?: boolean
  error?: string
  submit?: string
  disabled?: boolean
  destructive?: boolean
  wide?: boolean
  upload?: boolean
  cancelLabel?: string
  busyLabel?: string
  extra?: ReactNode
  children: ReactNode
}) {
  const id = useId()
  const dialog = useRef<HTMLDialogElement>(null)
  const lastTitle = useRef(title)
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    const element = dialog.current
    const trigger = document.activeElement
    element?.showModal()
    return () => {
      element?.close()
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus()
    }
  }, [])

  useEffect(() => {
    if (lastTitle.current !== title) heading.current?.focus()
    lastTitle.current = title
  }, [title])

  return <dialog className={`admin-ui admin-dialog${wide ? ' admin-dialog-wide' : ''}${upload ? ' admin-dialog-upload' : ''}`}
    ref={dialog} aria-labelledby={id} onCancel={event => { event.preventDefault(); if (!busy) onClose() }}>
    <form onSubmit={event => { event.preventDefault(); if (!busy && !disabled) onSubmit?.(event) }} aria-busy={busy}>
      <div className="admin-dialog-header">
        <h2 id={id} ref={heading} tabIndex={-1}>{title}</h2>
        <button className="admin-icon-button" type="button" aria-label="关闭" onClick={onClose} disabled={busy}>×</button>
      </div>
      <div className="admin-dialog-body">
        {children}
        {error && <p className="error" role="alert">{error}</p>}
      </div>
      <div className="admin-dialog-actions">
        <button type="button" className="secondary" onClick={onClose} disabled={busy}>{cancelLabel}</button>
        {extra}
        {submit && <button className={destructive ? 'admin-danger' : 'primary'} disabled={busy || disabled}>
          {busy ? busyLabel : submit}</button>}
      </div>
    </form>
  </dialog>
}

export function CategoryFields({ kind, project, onKind, onProject, disabled }: {
  kind: DocumentKind
  project: string
  onKind: (kind: DocumentKind) => void
  onProject: (project: string) => void
  disabled?: boolean
}) {
  return <>
    <label>资料分类<select value={kind} onChange={event => onKind(event.target.value as DocumentKind)} disabled={disabled}>
      {Object.entries(documentKindLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
    </select></label>
    {kind === 'project' && <label>项目名称<input value={project} onChange={event => onProject(event.target.value)}
      disabled={disabled} maxLength={120} required/></label>}
  </>
}
