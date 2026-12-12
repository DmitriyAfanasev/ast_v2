import { useEffect, useState } from 'react';
import Icon from './WorkspaceIcon';

export type QuoteToastMessage = {
  title: string;
  detail?: string;
};

type Props = {
  message: QuoteToastMessage | null;
  onDismiss: () => void;
};

export default function QuoteToast({ message, onDismiss }: Props) {
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);

  useEffect(() => {
    if (!message || hovered || focused) return;
    const timer = window.setTimeout(onDismiss, 6000);
    return () => window.clearTimeout(timer);
  }, [message, hovered, focused, onDismiss]);

  return (
    <div
      className="quote-toast"
      data-visible={message ? 'true' : undefined}
      onPointerEnter={event => {
        if (event.pointerType === 'mouse') setHovered(true);
      }}
      onPointerLeave={() => setHovered(false)}
      onFocus={() => setFocused(true)}
      onBlur={() => setFocused(false)}
    >
      {message && <span className="quote-toast-icon"><Icon name="check"/></span>}
      <div role="status" aria-atomic="true" className="quote-toast-copy">
        {message && <>
          <strong>{message.title}</strong>
          {message.detail && <p>{message.detail}</p>}
        </>}
      </div>
      {message && <button
        type="button"
        className="quote-toast-close"
        aria-label="Закрыть уведомление"
        onClick={() => {
          setHovered(false);
          setFocused(false);
          onDismiss();
        }}
      ><Icon name="close"/></button>}
    </div>
  );
}
