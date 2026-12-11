import { useLayoutEffect, useRef, type ChangeEvent, type InputHTMLAttributes } from 'react';

function digitsOf(value: string) {
  return value.replace(/[^0-9]/g, '');
}

export function formatPhone(value: string) {
  if (!/^\+?[0-9 .()\-\u00a0\u202f]*$/.test(value)) return value;
  const digits = digitsOf(value);
  if (!digits) return value.startsWith('+') ? '+' : '';
  if (value.startsWith('+') && !digits.startsWith('7')) return value;

  const hasPrefix = value.startsWith('+') || /^[78]$|^[78][0-9]{10}$/.test(digits);
  const national = hasPrefix ? digits.slice(1) : digits;
  if (national.length > 10) return value;
  if (!national) return '+7';
  const area = national.slice(0, 3);
  if (area.length < 3) return `+7 (${area}`;
  const rest = [national.slice(3, 6), national.slice(6, 8), national.slice(8)].filter(Boolean).join('-');
  return `+7 (${area})${rest ? ` ${rest}` : ''}`;
}

function caretAfterDigits(value: string, count: number) {
  let position = 0;
  while (position < value.length && count > 0) {
    if (/[0-9]/.test(value[position])) count -= 1;
    position += 1;
  }
  return position;
}

type Props = Omit<InputHTMLAttributes<HTMLInputElement>, 'type' | 'value' | 'onChange'> & {
  value: string;
  onValueChange: (value: string) => void;
};

export default function PhoneInput({ value, onValueChange, ...props }: Props) {
  const inputRef = useRef<HTMLInputElement>(null);
  const caret = useRef<number | null>(null);
  const formatted = formatPhone(value);

  useLayoutEffect(() => {
    if (caret.current !== null) {
      inputRef.current?.setSelectionRange(caret.current, caret.current);
      caret.current = null;
    }
  });

  function change(event: ChangeEvent<HTMLInputElement>) {
    const input = event.currentTarget;
    let raw = input.value;
    let cursor = input.selectionStart ?? raw.length;
    const action = (event.nativeEvent as InputEvent).inputType;
    const backspace = action === 'deleteContentBackward';
    const forwardDelete = action === 'deleteContentForward';
    // Удаление разделителя должно удалить соседнюю цифру, иначе маска вернёт разделитель.
    if ((backspace || forwardDelete) && formatted.startsWith('+7 (') && digitsOf(raw) === digitsOf(formatted)) {
      let index = backspace ? cursor - 1 : cursor;
      while (index >= 0 && index < raw.length && !/[0-9]/.test(raw[index])) {
        index += backspace ? -1 : 1;
      }
      if (index > 1 && index < raw.length) {
        raw = raw.slice(0, index) + raw.slice(index + 1);
        if (backspace) cursor = index;
      }
    }
    const next = formatPhone(raw);
    if (next !== input.value) {
      const count = digitsOf(raw.slice(0, cursor)).length + digitsOf(next).length - digitsOf(raw).length;
      caret.current = cursor >= raw.length ? next.length : caretAfterDigits(next, count);
    }
    onValueChange(next);
  }

  return <input {...props} ref={inputRef} type="tel" value={formatted} onChange={change}/>;
}
