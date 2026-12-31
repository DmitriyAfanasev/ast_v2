import { useId, useState } from 'react';

type Props = {
  name: 'password' | 'password_confirmation';
  newPassword: boolean;
  disabled: boolean;
  onForgot?: () => void;
};

export default function PasswordField({ name, newPassword, disabled, onForgot }: Props) {
  const [visible, setVisible] = useState(false);
  const inputId = useId();
  const confirmation = name === 'password_confirmation';
  const action = visible ? 'Скрыть' : 'Показать';

  return (
    <div className="auth-field">
      <div className="password-heading">
        <label htmlFor={inputId}>{confirmation ? 'Повторите пароль' : 'Пароль'}</label>
        {onForgot && (
          <button type="button" className="auth-link auth-link-secondary" disabled={disabled} onClick={onForgot}>
            Забыли пароль?
          </button>
        )}
      </div>
      <div className="auth-password">
        <input
          id={inputId}
          name={name}
          type={visible ? 'text' : 'password'}
          autoComplete={newPassword ? 'new-password' : 'current-password'}
          autoCapitalize="none"
          autoCorrect="off"
          spellCheck={false}
          placeholder={confirmation ? undefined : newPassword ? 'Не менее 12 символов' : 'Введите пароль'}
          minLength={newPassword ? 12 : undefined}
          maxLength={1024}
          required
          disabled={disabled}
        />
        <button
          type="button"
          className="auth-password-toggle"
          aria-controls={inputId}
          aria-label={`${action} ${confirmation ? 'подтверждение пароля' : 'пароль'}`}
          disabled={disabled}
          onClick={() => setVisible(current => !current)}
        >
          <svg
            aria-hidden="true"
            viewBox="0 0 24 24"
            width="20"
            height="20"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.7"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            {visible ? (
              <path d="M3 3l18 18M10.7 6.1c.4-.1.9-.1 1.3-.1 6 0 10 6 10 6s-1 1.6-2.7 3.2M6.4 7.7C3.6 9.5 2 12 2 12s4 6 10 6c1.7 0 3.2-.5 4.6-1.2M10 10a2.8 2.8 0 0 0 4 4"/>
            ) : (
              <>
                <path d="M2 12s4-6 10-6 10 6 10 6-4 6-10 6-10-6-10-6Z"/>
                <circle cx="12" cy="12" r="2.75"/>
              </>
            )}
          </svg>
        </button>
      </div>
    </div>
  );
}
