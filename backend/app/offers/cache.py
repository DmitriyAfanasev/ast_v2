"""Разделение результатов анализа по типу операции и модели."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256

from pydantic import JsonValue

from app.quotes.ports import Cache

type AnalysisPayload = Sequence[JsonValue | list[str] | list[dict[str, str]]]


def result_key(namespace: str, payload: str) -> str:
    """Версионирует назначение и скрывает входные данные за SHA-256.

    :param namespace: Пространство имён ключей кэша.
    :param payload: Параметры вызова для вычисления ключа.
    :returns: Ключ с хешем входных данных.
    """
    return namespace + ":" + sha256(payload.encode()).hexdigest()


@dataclass(frozen=True)
class AnalysisCache:
    """Разделяет анализ по модели, режиму, полному запросу и версии формата.

    :ivar storage: Хранилище данных.
    :ivar model: Название модели Codex.
    :ivar effort: Глубина рассуждений.
    """

    storage: Cache
    model: str
    effort: str

    def key(self, namespace: str, payload: AnalysisPayload) -> str:
        """Хеширует параметры вызова без сохранения исходных данных в ключе.

        :param namespace: Пространство имён ключей кэша.
        :param payload: Параметры вызова для вычисления ключа.
        :returns: Ключ кэша с учётом модели и параметров.
        """
        return result_key(namespace, json.dumps([self.model, self.effort, payload], sort_keys=True))
