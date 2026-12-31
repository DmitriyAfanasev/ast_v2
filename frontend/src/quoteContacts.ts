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

export function formatManagerPhone(value: string): string {
  if (!/^[+\d\s().-]*$/.test(value)) return value;
  let digits = value.replace(/\D/g, '');
  if (digits.length === 10 && !value.startsWith('+')) digits = `7${digits}`;
  if (digits.length === 11 && /^[78]/.test(digits)) {
    return `+7 (${digits.slice(1, 4)}) ${digits.slice(4, 7)}-${digits.slice(7, 9)}-${digits.slice(9)}`;
  }
  return value.trim();
}

export function contactError(name: keyof QuoteContacts, raw: string): string {
  const value = raw.trim();
  if (!value) return '';
  if (name === 'manager_name') {
    return value.length <= 100 && /^[\p{L}\p{M}]+(?:[ '\u2019-][\p{L}\p{M}]+)*$/u.test(value)
      ? '' : 'Введите имя буквами. Можно указать фамилию, пробел, дефис или апостроф.';
  }
  if (name === 'manager_email') {
    return value.length <= 254 && /^[^\s@<>(),:;"\[\]\\]+@(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$/i.test(value)
      ? '' : 'Введите почту в формате name@example.ru.';
  }
  const formatted = formatManagerPhone(value);
  const digits = formatted.replace(/\D/g, '');
  const valid = /^\+?[\d\s().-]+$/.test(formatted) && digits.length >= 7 && digits.length <= 15
    && !/^0+$/.test(digits) && (!/^[78]/.test(digits) || digits.length === 11);
  return valid ? '' : 'Введите номер: +7 (999) 123-45-67 или международный номер из 7–15 цифр.';
}
