type Props = {
  page: number;
  hasNext: boolean;
  disabled: boolean;
  onPrevious: () => void;
  onNext: () => void;
};

export default function HistoryPagination({ page, hasNext, disabled, onPrevious, onNext }: Props) {
  if (page === 1 && !hasNext) return null;

  return <nav className="history-more history-pagination" aria-label="Страницы истории">
    <button type="button" disabled={disabled || page === 1} onClick={onPrevious}>Назад</button>
    <span role="status">Страница {page}</span>
    <button type="button" disabled={disabled || !hasNext} onClick={onNext}>Вперёд</button>
  </nav>;
}
