"""Ожидаемые отказы приложения, не зависящие от HTTP и очередей."""


class ApplicationError(Exception):
    """Ожидаемый отказ, который можно безопасно показать вызывающей стороне."""


class AuthenticationFailed(ApplicationError):
    """Учётные данные сервиса отсутствуют или недействительны."""


class AccessDenied(ApplicationError):
    """Действующее лицо не имеет права на эту операцию."""


class EntityNotFound(ApplicationError):
    """Запрошенная сущность не существует в доступной области."""


class StateConflict(ApplicationError):
    """Операция противоречит текущему сохранённому состоянию."""


class InvalidInput(ApplicationError, ValueError):
    """Входные данные непригодны для запрошенной операции."""


class InvalidProviderFilters(InvalidInput):
    """Фильтры нельзя истолковать для этого источника без догадок."""


class InvalidListing(InvalidInput):
    """Ссылка, идентификатор или представление объявления некорректны."""


class ListingExcluded(InvalidListing):
    """Сообщает безопасную для истории причину исключения проверенной карточки."""


class InvalidPricingPolicy(InvalidInput):
    """Политика не может дать корректный расчёт стоимости."""


class UnsupportedPricingScenario(InvalidInput):
    """Для этой категории покупателя и цели покупки нет утверждённой политики."""


class InvalidDocument(InvalidInput):
    """Предложение или ключ его хранения нарушает инварианты документа."""


class InvalidModelResponse(InvalidInput):
    """Языковая модель вернула непригодный ответ."""


class QueueUnavailable(ApplicationError):
    """Публикация не удалась; затронутые задания источника можно повторить."""
