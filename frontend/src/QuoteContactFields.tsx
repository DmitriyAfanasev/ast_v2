import './quote-contacts.css';
import { useState } from 'react';
import { contactError, formatManagerPhone } from './quoteContacts';

export type QuoteContacts = {
  manager_name: string | null;
  manager_phone: string | null;
  manager_email: string | null;
};

export const emptyQuoteContacts: QuoteContacts = {
  manager_name: null,
  manager_phone: null,
  manager_email: null,
};

type Props = {
  contacts: QuoteContacts;
  disabled?: boolean;
  onChange: (contacts: QuoteContacts) => void;
};

const fields = [
  { name: 'manager_name', label: 'Имя', type: 'text', maxLength: 100 },
  { name: 'manager_phone', label: 'Телефон', type: 'tel', maxLength: 32, placeholder: '+7 (999) 123-45-67' },
  { name: 'manager_email', label: 'Почта', type: 'email', maxLength: 254, placeholder: 'name@example.ru' },
] as const;

export default function QuoteContactFields({ contacts, disabled, onChange }: Props) {
  const [touched, setTouched] = useState<Partial<Record<keyof QuoteContacts, boolean>>>({});
  return (
    <div className="quote-contact-fields">
      {fields.map(({ name, label, ...input }) => (
        <label key={name}>
          {label}
          <input
            {...input}
            name={name}
            autoComplete="off"
            disabled={disabled}
            value={contacts[name] ?? ''}
            aria-invalid={Boolean(touched[name] && contactError(name, contacts[name] ?? ''))}
            aria-describedby={`contact-${name}-error`}
            ref={element => { element?.setCustomValidity(contactError(name, contacts[name] ?? '')); }}
            onChange={event => {
              event.target.setCustomValidity(contactError(name, event.target.value));
              onChange({ ...contacts, [name]: event.target.value });
            }}
            onBlur={event => {
              setTouched(current => ({ ...current, [name]: true }));
              const value = name === 'manager_phone' ? formatManagerPhone(event.target.value) : event.target.value.trim();
              onChange({ ...contacts, [name]: value });
            }}
            onInvalid={event => {
              const section = event.currentTarget.closest('details');
              if (section) section.open = true;
              setTouched(current => ({ ...current, [name]: true }));
            }}
          />
          <span id={`contact-${name}-error`} className="quote-contact-error" aria-live="polite">
            {touched[name] ? contactError(name, contacts[name] ?? '') : ''}
          </span>
        </label>
      ))}
    </div>
  );
}
