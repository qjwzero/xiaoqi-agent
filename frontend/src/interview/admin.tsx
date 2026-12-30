import { useState } from 'react'
import { ActionMenu } from './admin-controls'
import { Library } from './library'
import { UserPermissions } from './user-permissions'
import type { Access } from './api'
import './admin.css'

export function Admin({ access, accountError, onLogout }: {
  access: Access
  accountError: string
  onLogout: () => void
}) {
  const hasLibrary = access.resources.includes('library:read')
  const hasUsers = access.resources.includes('rbac:manage')
  const canChat = access.resources.includes('chat:use')
  const [libraryAction, setLibraryAction] = useState<'create' | 'upload' | null>(null)
  const [tab, setTab] = useState<'library' | 'users'>(hasLibrary ? 'library' : 'users')
  const [backLink] = useState(() => {
    const session = new URLSearchParams(location.search).get('session')
    return session ? `/?session=${encodeURIComponent(session)}` : '/'
  })

  return <div className="admin-ui admin-shell">
    <header className="admin-header">
      <div className="admin-header-inner">
        <div className="admin-brand">
          <span className="admin-mark" aria-hidden="true">七</span>
          {canChat ? <a href={backLink}>{document.title}</a> : <span>{document.title}</span>}
          <span className="muted" aria-hidden="true">/</span>
          <h1>资料管理</h1>
        </div>
        <nav className="row" aria-label="账号与导航">
          {canChat && <a className="admin-return" href={backLink}>← 返回问答</a>}
          <ActionMenu label="账号菜单" trigger={<span className="admin-avatar">{access.username[0]?.toUpperCase()}</span>}>
            <div className="admin-account-info"><strong>{access.username}</strong>
              <div className="muted">{access.roles.map(role => role === 'admin' ? '管理员'
                : role === 'interviewer' ? '面试官' : role).join('、') || '无角色'}</div></div>
            {canChat && <a href={backLink}>返回问答</a>}
            <button type="button" onClick={onLogout}>退出登录</button>
          </ActionMenu>
        </nav>
      </div>
    </header>
    <main className="admin-main">
      {accountError && <p className="error" role="alert">{accountError}</p>}
      {!hasLibrary && !hasUsers ? <div className="admin-card">当前账号没有资料管理权限。</div> : <>
        <div className="admin-toolbar">
          <nav className="admin-tabs" aria-label="管理功能">
            {hasLibrary && <button className={tab === 'library' ? 'selected' : ''} type="button"
              aria-pressed={tab === 'library'} onClick={() => setTab('library')}>文档资料</button>}
            {hasUsers && <button className={tab === 'users' ? 'selected' : ''} type="button"
              aria-pressed={tab === 'users'} onClick={() => setTab('users')}>用户与权限</button>}
          </nav>
          {tab === 'library' && <div className="row">
            {access.resources.includes('document:edit') && <button type="button" onClick={() => setLibraryAction('create')} className="secondary">＋ 新建 Markdown</button>}
            {access.resources.includes('document:upload') && <button type="button" onClick={() => setLibraryAction('upload')} className="primary">↑ 上传文档</button>}
          </div>}
        </div>
        {tab === 'library' && <Library permissions={access.resources} requestedAction={libraryAction} onActionConsumed={() => setLibraryAction(null)}/>}
        {tab === 'users' && <UserPermissions/>}
      </>}
    </main>
  </div>
}
