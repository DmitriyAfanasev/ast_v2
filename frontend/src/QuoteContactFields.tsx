import './quote-contacts.css';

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

const emailPattern = String.raw`.+@[^@]+\.[^@]+`;
const phonePattern = String.raw`\+?(?:[ \(\).\-]*[0-9]){7,15}[ \(\).\-]*`;

const fields = [
  { name: 'manager_name', label: 'Имя', type: 'text', maxLength: 100 },
  { name: 'manager_phone', label: 'Телефон', type: 'tel', pattern: phonePattern, maxLength: 32, title: 'От 7 до 15 цифр' },
  { name: 'manager_email', label: 'Почта', type: 'email', pattern: emailPattern, maxLength: 254 },
] as const;

export default function QuoteContactFields({ contacts, disabled, onChange }: Props) {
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
            onChange={event => onChange({ ...contacts, [name]: event.target.value })}
          />
        </label>
      ))}
    </div>
  );
}
