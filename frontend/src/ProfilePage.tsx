import { useEffect, useState, type FormEvent } from 'react';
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

export default function ProfilePage({ email }: { email: string }) {
  const [profile, setProfile] = useState<AccountProfile | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    let active = true;
    loadProfile()
      .then(data => { if (active) setProfile(data); })
      .catch(error => {
        if (active) setError(profileError(error, 'Не удалось загрузить профиль. Обновите страницу.'));
      });
    return () => { active = false; };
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
    } catch (error) {
      setError(profileError(error, 'Не удалось сохранить профиль. Попробуйте ещё раз.'));
    } finally {
      setSaving(false);
    }
  }

  return (
    <main className="container quote-page profile-page">
      <a className="profile-back" href="/quote">← Мои КП</a>
      <h1>Профиль</h1>
      <p className="profile-email">{email}</p>
      {profile && (
        <form className="profile-form" onSubmit={submit}>
          <fieldset disabled={saving}>
            <legend>Имя и контакты</legend>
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
          <button type="submit" className="button orange" disabled={saving}>
            {saving ? 'Сохраняем…' : 'Сохранить'}
          </button>
        </form>
      )}
      {!profile && !error && <p role="status">Загружаем профиль…</p>}
      {saved && <p role="status">Профиль сохранён.</p>}
      {error && <p role="alert" className="error">{error}</p>}
    </main>
  );
}
