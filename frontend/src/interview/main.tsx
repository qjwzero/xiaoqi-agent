import { useEffect, useRef, useState, type FormEvent } from 'react'
import { createRoot } from 'react-dom/client'
import { Admin } from './admin'
import { ApiError, api, errorText, json, type Access } from './api'
import { Chat } from './chat'
import { GuestChat } from './guest-chat'
import './styles.css'

function AccountDialog({ changing, initialRegistration = false, library = false, connectionError, onAccess, onLogout, onDismiss }: {
  changing: boolean
  initialRegistration?: boolean
  library?: boolean
  connectionError: string
  onAccess: (access: Access) => void
  onLogout: () => Promise<void>
  onDismiss?: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [registering, setRegistering] = useState(initialRegistration)
  const [loginName, setLoginName] = useState('')
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const mode = changing ? 'password' : registering ? 'register' : 'login'
  const title = changing ? '修改初始密码' : registering ? '注册账号' : '登录账号'

  useEffect(() => {
    const element = dialog.current
    if (element && !element.open) element.showModal()
  }, [])

  useEffect(() => {
    dialog.current?.querySelector('input')?.focus()
  }, [mode])

  function switchForm(next: boolean) {
    setRegistering(next)
    setError('')
    setNotice('')
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (pending) return
    const fields = new FormData(event.currentTarget)
    setError('')
    setPending(true)
    try {
      if (changing) {
        const password = fields.get('new_password')
        if (password !== fields.get('confirm_password')) {
          setError('两次输入的新密码不同。')
          return
        }
        await api('/auth/password', json('POST', { current_password: fields.get('password'), new_password: password }))
      } else if (registering) {
        const email = String(fields.get('email')).trim()
        await api('/auth/register', json('POST', { email, username: fields.get('username'), password: fields.get('password') }))
        setLoginName(email)
        switchForm(false)
        setNotice('注册成功，请登录。')
        return
      } else {
        await api('/auth/login', json('POST', { username: loginName, password: fields.get('password') }))
      }
      onAccess(await api<Access>('/auth/me'))
    } catch (error) {
      setError(errorText(error))
    } finally {
      setPending(false)
    }
  }

  return <dialog ref={dialog} className={`account-dialog${library ? ' admin-ui admin-account-dialog' : ''}`} aria-labelledby="account-title"
    onCancel={event => { event.preventDefault(); if (!pending) onDismiss?.() }}>
    <form key={mode} className="stack" onSubmit={submit} aria-busy={pending}>
      <div className="section-heading">
        <h2 id="account-title">{title}</h2>
        {onDismiss && <button type="button" className="quiet" onClick={onDismiss} disabled={pending}>关闭</button>}
      </div>
      {mode === 'login' && <label>邮箱或用户名<input name="username" autoComplete="username"
        value={loginName} onChange={event => setLoginName(event.target.value)} maxLength={254} required/></label>}
      {mode === 'register' && <>
        <label>邮箱<input name="email" type="email" autoComplete="email" maxLength={254} required/></label>
        <label>用户名<input name="username" autoComplete="username" maxLength={64}
          pattern="[a-zA-Z0-9_.\-]+" title="可使用英文字母、数字、点、下划线和连字符" required/></label>
      </>}
      <label>{changing ? '当前密码' : '密码'}<input name="password" type="password"
        autoComplete={registering ? 'new-password' : 'current-password'}
        minLength={registering ? 12 : undefined} maxLength={128} required/></label>
      {registering && <p className="muted account-hint">密码长度为 12–128 个字符。</p>}
      {changing && <>
        <label>新密码<input name="new_password" type="password" autoComplete="new-password" minLength={12} maxLength={128} required/></label>
        <label>确认新密码<input name="confirm_password" type="password" autoComplete="new-password" minLength={12} maxLength={128} required/></label>
      </>}
      {(error || connectionError) && <p className="error" role="alert">{error || connectionError}</p>}
      {notice && <p className="notice" role="status">{notice}</p>}
      <button className="primary" disabled={pending}>
        {pending ? '正在处理…' : changing ? '保存新密码' : registering ? '注册' : '登录'}
      </button>
      <button className="quiet account-switch" type="button" disabled={pending}
        onClick={changing ? () => void onLogout() : () => switchForm(!registering)}>
        {changing ? '退出登录' : registering ? '返回登录' : '注册账号'}
      </button>
    </form>
  </dialog>
}

function App() {
  const [access, setAccess] = useState<Access | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [accountMode, setAccountMode] = useState<'login' | 'register' | null>(() =>
    location.pathname === '/login' || new URLSearchParams(location.search).get('account') === 'login' ? 'login' : null)
  const isLibrary = location.pathname === '/library'
  const canManage = !!access?.resources.some(resource => resource === 'library:read' || resource === 'rbac:manage')

  useEffect(() => {
    const url = new URL(location.href)
    if (url.pathname === '/login' || url.searchParams.has('account')) {
      if (url.pathname === '/login') url.pathname = '/'
      url.searchParams.delete('account')
      history.replaceState(null, '', url)
    }
    api<Access>('/auth/me').then(setAccess).catch(error => {
      if (!(error instanceof ApiError && error.status === 401)) setError(errorText(error))
    }).finally(() => setLoading(false))
  }, [])

  useEffect(() => {
    function requireLogin() {
      setAccess(null)
      setError('登录已失效，请重新登录。')
      setAccountMode('login')
    }
    window.addEventListener('interview:auth-expired', requireLogin)
    return () => window.removeEventListener('interview:auth-expired', requireLogin)
  }, [])

  async function logout() {
    try {
      await api('/auth/logout', json('POST'))
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) {
        setError(errorText(error))
        return
      }
    }
    location.replace(isLibrary ? '/library' : '/')
  }

  function acceptAccess(next: Access) {
    setError('')
    setAccountMode(null)
    setAccess(next)
  }

  if (loading || (!access?.username && isLibrary) || access?.must_change_password) {
    return <>
      {isLibrary ? <div className="admin-ui admin-account-background" aria-hidden="true">
        <header className="admin-header">
          <div className="admin-header-inner">
            <div className="admin-brand"><span className="admin-mark">七</span>
              {document.title}<span className="muted">/</span><span>资料管理</span></div>
            <span className="admin-avatar">•••</span>
          </div>
        </header>
        <div className="admin-main admin-library-grid">
          <aside className="admin-card admin-folders"><div/><div/><div/></aside>
          <section className="admin-card"><div/><div/><div/><div/></section>
        </div>
      </div> : <div className="account-background" aria-hidden="true">
        <aside><div/><div/><div/></aside>
        <section><header>{document.title}</header><div/><div/></section>
      </div>}
      {loading ? <p className="account-loading" role="status">正在读取登录状态…</p>
        : <AccountDialog changing={!!access?.must_change_password} library={isLibrary} connectionError={error}
          onAccess={acceptAccess} onLogout={logout}/>}
    </>
  }

  if (!access?.username) {
    return <>
      <GuestChat accountError={error} onLogin={() => setAccountMode('login')} onRegister={() => setAccountMode('register')}/>
      {accountMode && <AccountDialog changing={false} initialRegistration={accountMode === 'register'}
        connectionError={error} onAccess={acceptAccess} onLogout={logout} onDismiss={() => setAccountMode(null)}/>}
    </>
  }

  if (!isLibrary && access.resources.includes('chat:use')) {
    return <Chat account={access.username} canManage={canManage} accountError={error} onLogout={() => void logout()}/>
  }

  if (isLibrary) return <Admin access={access} accountError={error} onLogout={() => void logout()}/>

  return <>
    <header className="site-header">
      <div className="header-inner">
        <a className="brand" href="/">{document.title}</a>
        <nav className="row" aria-label="主要导航">
          {canManage && <a href="/library">资料管理</a>}
          <span className="account">{access.username}</span>
          <button className="quiet" onClick={() => void logout()}>退出</button>
        </nav>
      </div>
    </header>
    <main>
      <h1>{document.title}</h1>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="panel">当前账号没有问答权限。</div>
    </main>
  </>
}

createRoot(document.getElementById('root')!).render(<App />)
