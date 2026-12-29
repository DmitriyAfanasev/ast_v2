"""Подключение для диагностики потока объявлений без записи позиций в Kafka."""

from collections.abc import Iterator
from dataclasses import dataclass
from time import monotonic
from typing import Literal, Self

from confluent_kafka import Consumer, KafkaException, Message, TopicPartition
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class KafkaSettings(BaseSettings):
    """Читает параметры отдельного подключения только при запуске диагностики."""

    model_config = SettingsConfigDict(
        env_prefix="KAFKA_",
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
    )
    bootstrap_servers: str = Field(pattern=r"^[^\s/@,]+:\d+(,[^\s/@,]+:\d+)*$")
    topic: str = Field(pattern=r"^[a-zA-Z0-9._-]+$", max_length=249)
    security_protocol: Literal["SASL_SSL", "SSL", "PLAINTEXT", "SASL_PLAINTEXT"] = "SASL_SSL"
    sasl_mechanism: Literal["PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512"] = "SCRAM-SHA-512"
    sasl_username: str = ""
    sasl_password: SecretStr | None = None
    ssl_ca_pem: str = ""

    @model_validator(mode="after")
    def check_credentials(self) -> Self:
        """Отклоняет неполные реквизиты SASL до первого сетевого запроса."""
        if self.security_protocol.startswith("SASL") and not (
            self.sasl_username and self.sasl_password
        ):
            raise ValueError("Для SASL нужны KAFKA_SASL_USERNAME и KAFKA_SASL_PASSWORD")
        return self


def open_preview(settings: KafkaSettings) -> Consumer:
    """Отключает автосоздание топиков, запись позиций и вывод реквизитов из librdkafka."""
    config: dict[str, str | bool | int] = {
        "bootstrap.servers": settings.bootstrap_servers,
        "security.protocol": settings.security_protocol,
        "group.id": "ast-listings-preview",
        "enable.auto.commit": False,
        "enable.auto.offset.store": False,
        "allow.auto.create.topics": False,
        "auto.offset.reset": "error",
        "isolation.level": "read_committed",
        "log_level": 0,
    }
    if settings.security_protocol.startswith("SASL") and settings.sasl_password:
        config.update(
            {
                "sasl.mechanism": settings.sasl_mechanism,
                "sasl.username": settings.sasl_username,
                "sasl.password": settings.sasl_password.get_secret_value(),
            },
        )
    if settings.ssl_ca_pem and settings.security_protocol.endswith("SSL"):
        config["ssl.ca.pem"] = settings.ssl_ca_pem
    return Consumer(config)


class TopicUnavailable(Exception):
    """Топик отсутствует или его разделы не видны текущему пользователю."""


@dataclass(frozen=True)
class PartitionRange:
    """Описывает границы раздела, где end указывает на следующую позицию записи."""

    partition: int
    low: int
    end: int


def read_ranges(consumer: Consumer, topic: str) -> list[PartitionRange]:
    """Запрашивает границы без создания топика при опечатке в его имени."""
    metadata = consumer.list_topics(timeout=10).topics.get(topic)
    if metadata is None:
        raise TopicUnavailable
    if metadata.error:
        raise KafkaException(metadata.error)
    if not metadata.partitions:
        raise TopicUnavailable
    ranges = []
    for partition in sorted(metadata.partitions):
        low, end = consumer.get_watermark_offsets(TopicPartition(topic, partition), timeout=10)
        ranges.append(PartitionRange(partition, low, end))
    return ranges


def preview_messages(
    consumer: Consumer,
    topic: str,
    ranges: list[PartitionRange],
    *,
    limit: int,
    live: bool,
    timeout: int,
) -> Iterator[Message]:
    """Читает до limit сообщений за timeout секунд без участия в распределении разделов."""
    positions = []
    for part in ranges:
        start = part.end if live else max(part.low, part.end - limit)
        positions.append(TopicPartition(topic, part.partition, start))
    consumer.assign(positions)
    deadline = monotonic() + timeout
    remaining = limit
    while remaining and (wait := deadline - monotonic()) > 0:
        message = consumer.poll(min(1.0, wait))
        if message is None:
            continue
        if error := message.error():
            raise KafkaException(error)
        yield message
        remaining -= 1
