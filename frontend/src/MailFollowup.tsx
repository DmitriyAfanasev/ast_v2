import Icon from './WorkspaceIcon';

const labels = {
  waiting: 'Ожидает напоминания',
  first: 'Напоминание отправлено',
  second: 'Два напоминания (архив)',
  answered: 'Ответ получен',
  replacement: 'Запрошена замена',
  correction: 'Исправить КП',
  stopped: 'Остановлено',
  error: 'Ошибка сопровождения',
};

export const followupFilters = {
  all: 'Все с сопровождением',
  ...labels,
  unanswered: 'Нет ответа',
};

export type Followup = {
  status: keyof typeof labels;
  first_at: string | null;
  second_at: string | null;
  answer_at: string | null;
  replacement_at: string | null;
  answer: string | null;
  next_at: string | null;
  stop_reason: string | null;
  stopped_at: string | null;
  error: string | null;
  error_at: string | null;
};

const reasons: Record<string, string> = {
  closed: 'Заявка закрыта',
  declined: 'Получен отказ',
  agreed: 'Согласован срок',
  mismatch: 'КП требует исправления',
  foreign: 'Ответ с другого адреса',
  bounce: 'Письмо не доставлено',
  review: 'Требуется проверка',
};

const date = new Intl.DateTimeFormat('ru-RU', {
  timeZone: 'Europe/Samara', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
});

export function FollowupBadge({ value }: { value: Followup }) {
  return <span className={`mail-followup-badge is-${value.status}`}>{labels[value.status]}</span>;
}

function nextStep(data: Followup) {
  if (data.answer_at) return null;
  if (data.status === 'first' && data.next_at) return 'Если менеджер не ответит, заявку включим в утренний список звонков.';
  if (data.status === 'second') return 'Нет ответа. Оба напоминания отправлены.';
  if (data.status === 'correction') return 'Напоминания остановлены до проверки КП.';
  if (data.status === 'stopped') return 'Напоминания остановлены';
  if (data.status === 'error' && data.stop_reason) return 'Напоминания остановлены';
  if (data.status === 'error') {
    return data.error === 'SMTP не подтверждён' ? 'Повторная отправка отключена' : 'Ожидается повторная проверка';
  }
  return null;
}

type EventItem = { at: string; label: string; kind: 'sent' | 'reply' | 'problem' | 'planned' };

function events(data: Followup, sentAt: string): EventItem[] {
  const list: EventItem[] = [{at: sentAt, label: 'КП отправлено', kind: 'sent'}];
  if (data.first_at) list.push({at: data.first_at, label: 'Напоминание отправлено', kind: 'sent'});
  if (data.second_at) list.push({at: data.second_at, label: 'Второе напоминание отправлено', kind: 'sent'});
  if (data.answer_at) list.push({at: data.answer_at, label: 'Получен ответ', kind: 'reply'});
  if (data.replacement_at && data.replacement_at !== data.answer_at) {
    list.push({at: data.replacement_at, label: 'Запрошена замена', kind: 'reply'});
  }
  if (data.error_at && data.error) list.push({at: data.error_at, label: data.error, kind: 'problem'});
  if (data.stopped_at && data.stop_reason && data.stop_reason !== 'answered' && !(data.error && data.stop_reason === 'review')) {
    list.push({at: data.stopped_at, label: reasons[data.stop_reason] ?? 'Сопровождение остановлено', kind: 'problem'});
  }
  if (data.next_at) list.push({at: data.next_at, label: data.first_at ? 'Список звонков по плану' : 'Напоминание по плану', kind: 'planned'});
  return list.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
}

export default function MailFollowup({ value, sentAt }: { value: Followup; sentAt: string }) {
  const note = nextStep(value);
  return <section className="mail-followup" aria-label="Сопровождение КП">
    <div className="mail-followup-title"><h3>Сопровождение КП</h3><span>Самара · UTC+4</span></div>
    <ol>{events(value, sentAt).map(({at, label, kind}) => (
      <li key={label} className={`is-${kind}`}>
        <time dateTime={at}>{date.format(new Date(at)).replace(',', ' ·')}</time>
        <span>{label}</span>
      </li>
    ))}</ol>
    {value.answer && <blockquote>{value.answer}</blockquote>}
    {note && <p><Icon name="info"/>{note}</p>}
  </section>;
}
