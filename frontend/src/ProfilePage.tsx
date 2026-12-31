import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError } from './api';
import { loadProfile, saveProfile, type AccountProfile } from './auth';
import AccountAccess from './AccountAccess';
import Icon from './WorkspaceIcon';
import PhoneInput from './PhoneInput';
import './profile.css';

type Field = {
  name: keyof AccountProfile;
  label: string;
  maxLength: number;
  type?: 'tel';
  autoComplete?: string;
  placeholder?: string;
};

const sections: { title: string; fields: Field[] }[] = [
  { title: 'Личные данные', fields: [
    { name: 'last_name', label: 'Фамилия', maxLength: 80, autoComplete: 'family-name' },
    { name: 'first_name', label: 'Имя', maxLength: 80, autoComplete: 'given-name' },
    { name: 'middle_name', label: 'Отчество', maxLength: 80, autoComplete: 'additional-name' },
  ] },
  { title: 'Контакты', fields: [
    { name: 'phone', label: 'Номер телефона', maxLength: 32, type: 'tel', autoComplete: 'tel', placeholder: '+7 (999) 123-45-67' },
    { name: 'telegram', label: 'Telegram', maxLength: 160, placeholder: '@username' },
    { name: 'max_contact', label: 'MAX', maxLength: 256, placeholder: '@username' },
  ] },
];

type FieldErrors = Partial<Record<keyof AccountProfile, string>>;

function profileFieldErrors(error: unknown): FieldErrors {
  if (!(error instanceof ApiError) || error.status !== 422 || !Array.isArray(error.detail)) return {};
  const errors: FieldErrors = {};
  for (const { name } of sections.flatMap(section => section.fields)) {
    const issue = error.detail.find(item => Array.isArray(item?.loc) && item.loc[0] === 'body' && item.loc[1] === name);
    if (typeof issue?.msg === 'string') {
      errors[name] = issue.type === 'value_error'
        ? issue.msg.replace(/^Value error, /, '')
        : 'Проверьте значение этого поля.';
    }
  }
  return errors;
}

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
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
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
    setFieldErrors({});
    setSaved(false);
    try {
      setProfile(await saveProfile(profile));
      setSaved(true);
      onFinish?.();
    } catch (error) {
      const invalid = profileFieldErrors(error);
      setFieldErrors(invalid);
      if (!Object.keys(invalid).length) {
        setError(profileError(error, 'Не удалось сохранить профиль. Попробуйте ещё раз.'));
      }
    } finally {
      setSaving(false);
    }
  }

  const editor = (
    <form className="profile-form" onSubmit={submit}>
      {profile && sections.map(({ title, fields }) => (
        <fieldset disabled={saving} key={title}>
          <legend>{title}</legend>
          <div className="profile-fields">
            {fields.map(({ name, label, ...input }) => {
              const invalid = fieldErrors[name];
              const props = {
                ...input,
                name,
                'aria-invalid': Boolean(invalid),
                'aria-describedby': invalid ? `profile-${name}-error` : undefined,
                value: profile[name] ?? '',
              };
              function change(value: string) {
                setProfile(current => current && { ...current, [name]: value });
                setFieldErrors(current => ({ ...current, [name]: undefined }));
                setSaved(false);
              }
              return (
                <label key={name}>
                  {label}
                  {name === 'phone'
                    ? <PhoneInput {...props} onValueChange={change}/>
                    : <input {...props} onChange={event => change(event.target.value)}/>}
                  {invalid && (
                    <span className="profile-field-error" id={`profile-${name}-error`} role="alert">{invalid}</span>
                  )}
                </label>
              );
            })}
          </div>
        </fieldset>
      ))}
      {!profile && !error && <p role="status">Загружаем профиль…</p>}
      {error && <p role="alert" className="error">{error}</p>}
      <div className="profile-actions">
        {saved && !onFinish && <p role="status"><Icon name="check"/> Профиль сохранён.</p>}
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
    <main className="workspace profile-page">
      <div className="container workspace-inner">
        <div className="workspace-heading"><h1>Профиль</h1></div>
        <div className="work-panel">
          <div className="profile-identity">
            <span aria-hidden="true">{email[0]?.toUpperCase()}</span>
            <div><p>Личный кабинет</p><strong>{email.includes('@') ? email : 'Вход через мессенджер'}</strong></div>
          </div>
          <ProfileEditor/>
          <AccountAccess/>
        </div>
      </div>
    </main>
  );
}
