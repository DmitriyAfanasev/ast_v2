"""Проверки диагностики объявлений без подключения к внешней Kafka."""

import json
import sys
from pathlib import Path

import pytest
from app.cli.kafka_preview import describe_value, main
from app.infra.kafka_preview import KafkaSettings, open_preview, preview_messages, read_ranges
from confluent_kafka import OFFSET_INVALID, Producer, TopicPartition


def test_missing_sasl_password_hides_settings(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Неполные реквизиты останавливают запуск без вывода секретов из окружения."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["kafka_preview"])
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")
    monkeypatch.setenv("KAFKA_TOPIC", "cars")
    monkeypatch.setenv("KAFKA_SECURITY_PROTOCOL", "SASL_SSL")
    monkeypatch.setenv("KAFKA_SASL_USERNAME", "private-user")
    monkeypatch.setenv("KAFKA_SASL_PASSWORD", "")
    assert main() == 2
    error = capsys.readouterr().err
    assert "KAFKA_SASL_PASSWORD" in error
    assert "private-user" not in error


def test_preview_preserves_message_format_and_hides_values() -> None:
    """Пустое значение Kafka отличается от JSON null, бинарные данные не ломают вывод."""
    raw = b'{"car":{"model":"Camry","api_token":"secret"}}'
    assert describe_value(raw, False) == {
        "format": "json",
        "data": {"car": {"model": "str", "api_token": "***"}},
    }
    assert describe_value(raw, True) == {
        "format": "json",
        "data": {"car": {"model": "Camry", "api_token": "***"}},
    }
    assert describe_value(None, True) == {"format": "tombstone"}
    assert describe_value(b"null", True) == {"format": "json", "data": None}
    assert describe_value(b"\x00\xff", True) == {"format": "binary", "bytes": 2}


def test_preview_on_local_broker(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Проверяет хвост, границу новых событий и отсутствие подтверждений на брокере librdkafka."""
    monkeypatch.chdir(tmp_path)
    producer = Producer({"test.mock.num.brokers": 1, "log_level": 0})
    broker = next(iter(producer.list_topics(timeout=5).brokers.values()))
    address = f"{broker.host}:{broker.port}"
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", address)
    monkeypatch.setenv("KAFKA_TOPIC", "cars")
    monkeypatch.setenv("KAFKA_SECURITY_PROTOCOL", "PLAINTEXT")
    monkeypatch.setattr(sys, "argv", ["kafka_preview", "--limit", "1", "--values"])
    for price in (100, 200):
        producer.produce("cars", key="car", value=json.dumps({"price": price}), partition=0)
    assert producer.flush(5) == 0
    assert main() == 0
    bounds, sample = map(json.loads, capsys.readouterr().out.splitlines())
    assert bounds["partitions"][0] == {"partition": 0, "low": 0, "end": 2}
    assert sample["value"]["data"] == {"price": 200}

    settings = KafkaSettings(bootstrap_servers=address, topic="cars")
    with open_preview(settings) as reader:
        assert reader.committed([TopicPartition("cars", 0)], timeout=5)[0].offset == OFFSET_INVALID
        ranges = read_ranges(reader, "cars")
        producer.produce("cars", key="car", value=None, partition=0)
        assert producer.flush(5) == 0
        messages = list(
            preview_messages(reader, "cars", ranges, limit=1, live=True, timeout=5),
        )
        assert [(item.offset(), item.value()) for item in messages] == [(2, None)]
