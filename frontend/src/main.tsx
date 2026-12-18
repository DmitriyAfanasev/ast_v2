import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';
import './workspace.css';
import Icon from './WorkspaceIcon';
import { loadSessionUser, logout, mailHistoryPermission, profileSetupHash, type SessionUser } from './auth';
import LandingPage from './LandingPage';
import LoginSection from './LoginSection';
import MailWorkspace from './MailWorkspace';
import ProfilePage, { ProfileEditor } from './ProfilePage';
import QuoteWorkspace from './QuoteWorkspace';
import ReadyOffers, { readyPermission } from './ReadyOffers';
import SellerExclusions from './SellerExclusions';
import UsersPage from './UsersPage';

type HeaderProps = {
  user: SessionUser | null;
  isAuth: boolean;
  onLogout: () => void;
};

function Header({ user, isAuth, onLogout }: HeaderProps) {
  const path = window.location.pathname;
  const active = (href: string) => path === href ? 'page' : undefined;
  if (user && !isAuth) {
    return (
      <header className="work-header">
        <div className="container header">
          <a className="logo" href="/">Автоподбор<span>.ИИ</span></a>
          <nav aria-label="Разделы кабинета">
            <a href="/quote" aria-current={active('/quote')}><Icon name="document"/>Мои КП</a>
            {user.permissions.includes(readyPermission) &&
              <a href="/ready-offers" aria-current={active('/ready-offers')}><Icon name="list"/>Готовые КП</a>}
            {user.permissions.includes(mailHistoryPermission) &&
              <a href="/mail" aria-current={active('/mail')}><Icon name="mail"/>Почта</a>}
            {user.roles.includes('admin') &&
              <a href="/seller-exclusions" aria-current={active('/seller-exclusions')} aria-label="Исключённые продавцы">
                <Icon name="exclude"/><span><span className="nav-prefix">Исключённые </span>продавцы</span>
              </a>}
            <a href="/users" aria-current={active('/users')}><Icon name="user"/>Пользователи</a>
          </nav>
          <div className="account-nav">
            <a href="/profile" aria-current={active('/profile')}><Icon name="user"/>Профиль</a>
            <button type="button" onClick={onLogout} aria-label="Выйти" title="Выйти"><Icon name="logout"/></button>
          </div>
        </div>
      </header>
    );
  }
  return (
    <header>
      <div className="container header">
        <a className="logo" href="/">Автоподбор<span>.ИИ</span></a>
        <nav aria-label="Навигация">
          {isAuth ? <a className="button light" href="/">На главную</a>
            : <a className="button light" href="/auth">Войти　→</a>}
        </nav>
      </div>
    </header>
  );
}

type WorkspaceProps = {
  path: '/mail' | '/profile' | '/quote' | '/ready-offers' | '/seller-exclusions' | '/users';
  checking: boolean;
  user: SessionUser | null;
};

function Workspace({ path, checking, user }: WorkspaceProps) {
  const [showSetup, setShowSetup] = useState(() => window.location.hash === profileSetupHash);
  if (checking) {
    return <div className="container quote-page access-message">Проверяем сессию…</div>;
  }
  if (!user) {
    return (
      <div className="container quote-page access-message">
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
  if (path === '/ready-offers') {
    return user.permissions.includes(readyPermission)
      ? <ReadyOffers admin={user.roles.includes('admin')}/>
      : <div className="container quote-page access-message"><h1>Доступ ограничен</h1><p>Для просмотра готовых КП обратитесь к администратору.</p></div>;
  }
  if (path === '/profile') {
    return <ProfilePage email={user.email}/>;
  }
  if (path === '/users') {
    return user.roles.includes('admin')
      ? <UsersPage currentUserId={user.id}/>
      : <div className="container quote-page access-message"><h1>Доступ ограничен</h1><p>Пользователи доступны администраторам.</p></div>;
  }
  if (path === '/seller-exclusions') {
    return user.roles.includes('admin')
      ? <main className="workspace"><div className="container workspace-inner"><SellerExclusions/></div></main>
      : <div className="container quote-page access-message"><h1>Доступ ограничен</h1><p>Список продавцов доступен администраторам.</p></div>;
  }
  if (user.permissions.includes(mailHistoryPermission)) {
    return <MailWorkspace/>;
  }
  return (
    <div className="container quote-page access-message">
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
    if (path === '/quote') {
      document.title = 'Мои КП — Автоподбор';
    } else if (path === '/ready-offers') {
      document.title = 'Готовые КП — Автоподбор';
    } else if (path === '/mail') {
      document.title = 'Почтовые заявки — Автоподбор';
    } else if (path === '/profile') {
      document.title = 'Профиль — Автоподбор';
    } else if (path === '/users') {
      document.title = 'Пользователи — Автоподбор';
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
      {path === '/mail' || path === '/profile' || path === '/quote' || path === '/ready-offers' || path === '/seller-exclusions' || path === '/users'
        ? <Workspace path={path} user={user} checking={checking}/>
        : isAuth ? <LoginSection/> : <LandingPage/>}
      <footer>Автоподбор ИИ · Поиск, расчёт, предложение</footer>
    </>
  );
}

createRoot(document.getElementById('root')!).render(<App/>);
