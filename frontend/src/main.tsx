import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';
import { loadSessionUser, logout, mailHistoryPermission, profileSetupHash, type SessionUser } from './auth';
import LandingPage from './LandingPage';
import LoginSection from './LoginSection';
import MailWorkspace from './MailWorkspace';
import ProfilePage, { ProfileEditor } from './ProfilePage';
import QuoteWorkspace from './QuoteWorkspace';
import SellerExclusions from './SellerExclusions';

type HeaderProps = {
  user: SessionUser | null;
  isAuth: boolean;
  onLogout: () => void;
};

function Header({ user, isAuth, onLogout }: HeaderProps) {
  return (
    <header>
      <div className="container header">
        <a className="logo" href="/">Автоподбор<span>.ИИ</span></a>
        {isAuth ? (
          <nav aria-label="Навигация">
            <a className="button light" href="/">На главную</a>
          </nav>
        ) : <nav>
          {user && <a className="work-link" href="/quote">Мои КП</a>}
          {user?.permissions.includes(mailHistoryPermission) && <a className="work-link" href="/mail">Почта</a>}
          {user?.roles.includes('admin') && <a className="work-link" href="/seller-exclusions">Исключённые продавцы</a>}
          {user ? (
            <>
              <a className="profile-link" href="/profile">Профиль</a>
              <button className="button light" onClick={onLogout}>Выйти</button>
            </>
          ) : <a className="button light" href="/auth">Войти　→</a>}
        </nav>}
      </div>
    </header>
  );
}

type WorkspaceProps = {
  path: '/mail' | '/profile' | '/quote' | '/seller-exclusions';
  checking: boolean;
  user: SessionUser | null;
};

function Workspace({ path, checking, user }: WorkspaceProps) {
  const [showSetup, setShowSetup] = useState(() => window.location.hash === profileSetupHash);
  if (checking) {
    return <div className="container quote-page">Проверяем сессию…</div>;
  }
  if (!user) {
    return (
      <div className="container quote-page">
        <h1>Требуется вход</h1>
        {path === '/quote' && <p>Войдите, чтобы создать коммерческое предложение.</p>}
        <a className="button orange" href="/auth">Войти</a>
      </div>
    );
  }
  if (path === '/quote') {
    return (
      <>
        <QuoteWorkspace/>
        {showSetup && <ProfileEditor onFinish={() => setShowSetup(false)}/>}
      </>
    );
  }
  if (path === '/profile') {
    return <ProfilePage email={user.email}/>;
  }
  if (path === '/seller-exclusions') {
    return user.roles.includes('admin')
      ? <main className="workspace"><div className="container workspace-inner"><SellerExclusions/></div></main>
      : <div className="container quote-page"><h1>Доступ ограничен</h1><p>Список продавцов доступен администраторам.</p></div>;
  }
  if (user.permissions.includes(mailHistoryPermission)) {
    return <MailWorkspace/>;
  }
  return (
    <div className="container quote-page">
      <h1>Доступ ограничен</h1>
      <p>Почтовая история доступна администраторам.</p>
    </div>
  );
}

function App() {
  const path = window.location.pathname;
  const isAuth = path === '/auth';
  const [user, setUser] = useState<SessionUser | null>(null);
  const [checking, setChecking] = useState(true);
  const [logoutError, setLogoutError] = useState('');

  useEffect(() => {
    if (path === '/profile') {
      document.title = 'Профиль — Автоподбор';
    } else if (path === '/seller-exclusions') {
      document.title = 'Исключённые продавцы — Автоподбор';
    } else {
      document.title = isAuth ? 'Вход — Автоподбор' : 'Автоподбор ИИ — поиск и КП для лизинга и закупщиков';
    }
  }, [isAuth, path]);

  useEffect(() => {
    loadSessionUser()
      .then(setUser)
      .catch(() => setUser(null))
      .finally(() => setChecking(false));
  }, []);

  async function endSession() {
    try {
      await logout();
      setUser(null);
      window.location.assign('/auth');
    } catch {
      setLogoutError('Не удалось выйти. Попробуйте ещё раз.');
    }
  }

  return (
    <>
      <Header user={user} isAuth={isAuth} onLogout={endSession}/>
      {logoutError && <p role="alert" className="container error">{logoutError}</p>}
      {path === '/mail' || path === '/profile' || path === '/quote' || path === '/seller-exclusions'
        ? <Workspace path={path} user={user} checking={checking}/>
        : isAuth ? <LoginSection/> : <LandingPage/>}
      <footer>Автоподбор ИИ · Поиск, расчёт, предложение</footer>
    </>
  );
}

createRoot(document.getElementById('root')!).render(<App/>);
