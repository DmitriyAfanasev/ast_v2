"""Показывает образцы сообщений Kafka без записи в базу и подтверждения чтения."""

import argparse
import json
import re
import sys
from collections.abc import Iterator
from dataclasses import asdict

from confluent_kafka import Consumer, KafkaError, KafkaException
from dishka import Provider, Scope, make_container, provide
from pydantic import JsonValue, ValidationError

from app.core.logging import configure_logging
from app.infra.kafka_preview import (
    KafkaSettings,
    TopicUnavailable,
    open_preview,
    preview_messages,
    read_ranges,
)

_PRIVATE = re.compile(r"password|secret|token|authorization|cookie|api[_-]?key", re.I)


class PreviewProvider(Provider):
    """Изолирует диагностику от подключений рабочих сервисов."""

    @provide(scope=Scope.APP)
    def settings(self) -> KafkaSettings:
        """Загружает настройки из окружения и локального .env."""
        return KafkaSettings()  # type: ignore[call-arg]

    @provide(scope=Scope.APP)
    def consumer(self, settings: KafkaSettings) -> Iterator[Consumer]:
        """Закрывает соединение при завершении, ошибке или прерывании команды."""
        client = open_preview(settings)
        try:
            yield client
        finally:
            client.close()


def json_preview(value: JsonValue, show_values: bool) -> JsonValue:
    """Скрывает значения по умолчанию и ограничивает размер вложенных коллекций."""
    if isinstance(value, dict):
        return {
            key: "***" if _PRIVATE.search(key) else json_preview(item, show_values)
            for key, item in list(value.items())[:100]
        }
    if isinstance(value, list):
        return [json_preview(item, show_values) for item in value[:3]]
    if not show_values:
        return type(value).__name__
    return value[:500] if isinstance(value, str) else value


def describe_value(raw: bytes | None, show_values: bool) -> JsonValue:
    """Различает отсутствие значения Kafka, JSON, обычный текст и бинарный формат."""
    if raw is None:
        return {"format": "tombstone"}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"format": "binary", "bytes": len(raw)}
    if text.startswith("\x00"):
        return {"format": "binary", "bytes": len(raw)}
    try:
        data = json_preview(json.loads(text), show_values)
    except (ValueError, RecursionError):
        return {"format": "text", "bytes": len(raw), "data": text[:500] if show_values else None}
    return {"format": "json", "data": data}


def inspect_topic(client: Consumer, topic: str, args: argparse.Namespace) -> None:
    """Печатает границы разделов и ограниченную выборку в формате JSON Lines."""
    ranges = read_ranges(client, topic)
    print(json.dumps({"topic": topic, "partitions": [asdict(r) for r in ranges]}), flush=True)
    if args.offsets_only:
        return
    count = 0
    for msg in preview_messages(
        client,
        topic,
        ranges,
        limit=args.limit,
        live=args.live,
        timeout=args.timeout,
    ):
        record = {
            "partition": msg.partition(),
            "offset": msg.offset(),
            "timestamp_ms": msg.timestamp()[1],
            "key": describe_value(msg.key(), args.values) if msg.key() is not None else None,
            "value": describe_value(msg.value(), args.values),
        }
        print(json.dumps(record, ensure_ascii=False), flush=True)
        count += 1
    if not count:
        print("Подключение установлено. За время ожидания сообщений не получено.", file=sys.stderr)


def positive_int(value: str) -> int:
    """Проверяет предел выборки и время ожидания до подключения."""
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Укажите положительное число")
    return number


def main() -> int:
    """Запускает разовую диагностику, исключая реквизиты из сообщений об ошибках."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Читать только новые сообщения")
    mode.add_argument(
        "--offsets-only",
        action="store_true",
        help="Показать только границы разделов",
    )
    parser.add_argument("--limit", type=positive_int, default=5, help="Лимит сообщений (5)")
    parser.add_argument("--timeout", type=positive_int, default=15, help="Секунды чтения (15)")
    parser.add_argument("--values", action="store_true", help="Показать также значения полей")
    args = parser.parse_args()
    try:
        with make_container(PreviewProvider()) as container:
            settings = container.get(KafkaSettings)
            inspect_topic(container.get(Consumer), settings.topic, args)
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_context=False):
            field = error["loc"]
            detail = f"KAFKA_{str(field[0]).upper()}" if field else error["msg"]
            print(f"Проверьте настройки Kafka — {detail}", file=sys.stderr)
        return 2
    except TopicUnavailable:
        print("Топик недоступен. Проверьте KAFKA_TOPIC и права чтения.", file=sys.stderr)
        return 1
    except KafkaException as exc:
        error = exc.args[0]
        code = error.name() if isinstance(error, KafkaError) else "KafkaException"
        print(f"Ошибка Kafka ({code}). Проверьте адреса брокеров, TLS и доступ.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    configure_logging("kafka_preview")
    raise SystemExit(main())
