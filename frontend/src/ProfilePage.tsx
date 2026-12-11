import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError } from './api';
import { loadProfile, saveProfile, type AccountProfile } from './auth';
import './profile.css';

type Field = {
  name: keyof AccountProfile;
  label: string;
  maxLength: number;
  type?: 'tel';
  autoComplete?: string;
  placeholder?: string;
};

const fields: Field[] = [
  { name: 'last_name', label: 'Фамилия', maxLength: 80, autoComplete: 'family-name' },
  { name: 'first_name', label: 'Имя', maxLength: 80, autoComplete: 'given-name' },
  { name: 'middle_name', label: 'Отчество', maxLength: 80, autoComplete: 'additional-name' },
  { name: 'phone', label: 'Номер телефона', maxLength: 32, type: 'tel', autoComplete: 'tel' },
  { name: 'telegram', label: 'Telegram', maxLength: 160, placeholder: '@username или ссылка' },
  { name: 'max_contact', label: 'MAX', maxLength: 256, placeholder: 'Имя пользователя или ссылка' },
];

function profileError(error: unknown, fallback: string) {
  return error instanceof ApiError && error.status === 401
    ? 'Сессия истекла. Войдите снова.'
    : fallback;
}

export function ProfileEditor({ onFinish }: { onFinish?: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [profile, setProfile] = useState<AccountProfile | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    const modal = dialog.current;
    if (modal) {
      window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
      modal.showModal();
      modal.querySelector('h2')?.focus();
    }
    let active = true;
    loadProfile()
      .then(data => { if (active) setProfile(data); })
      .catch(error => {
        if (active) setError(profileError(error, 'Не удалось загрузить профиль. Обновите страницу.'));
      });
    return () => {
      active = false;
      modal?.close();
    };
  }, []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!profile || saving) return;
    setSaving(true);
    setError('');
    setSaved(false);
    try {
      setProfile(await saveProfile(profile));
      setSaved(true);
      onFinish?.();
    } catch (error) {
      setError(profileError(error, 'Не удалось сохранить профиль. Попробуйте ещё раз.'));
    } finally {
      setSaving(false);
    }
  }

  const editor = (
    <form className="profile-form" onSubmit={submit}>
      {profile && (
        <fieldset disabled={saving}>
          {!onFinish && <legend>Имя и контакты</legend>}
          <div className="profile-fields">
            {fields.map(({ name, label, ...input }) => (
              <label key={name}>
                {label}
                <input
                  {...input}
                  name={name}
                  value={profile[name] ?? ''}
                  onChange={event => {
                    setProfile({ ...profile, [name]: event.target.value });
                    setSaved(false);
                  }}
                />
              </label>
            ))}
          </div>
        </fieldset>
      )}
      {!profile && !error && <p role="status">Загружаем профиль…</p>}
      {error && <p role="alert" className="error">{error}</p>}
      <div className="profile-actions">
        {profile && (
          <button type="submit" className="button orange" disabled={saving}>
            {saving ? 'Сохраняем…' : 'Сохранить'}
          </button>
        )}
        {onFinish && (
          <button type="button" className="button light" disabled={saving} onClick={onFinish}>
            Заполнить позже
          </button>
        )}
      </div>
      {saved && !onFinish && <p role="status">Профиль сохранён.</p>}
    </form>
  );

  if (!onFinish) return editor;
  return (
    <dialog
      ref={dialog}
      className="profile-setup"
      aria-labelledby="profile-setup-title"
      aria-describedby="profile-setup-description"
      onCancel={event => {
        event.preventDefault();
        if (!saving) onFinish();
      }}
    >
      <p className="profile-confirmed">Почта подтверждена</p>
      <h2 id="profile-setup-title" tabIndex={-1}>Заполните профиль</h2>
      <p id="profile-setup-description">
        Все поля необязательны. Изменить данные можно в разделе «Профиль».
      </p>
      {editor}
    </dialog>
  );
}

export default function ProfilePage({ email }: { email: string }) {
  return (
    <main className="container quote-page profile-page">
      <a className="profile-back" href="/quote">← Мои КП</a>
      <h1>Профиль</h1>
      <p className="profile-email">{email}</p>
      <ProfileEditor/>
    </main>
  );
}
