"""Разделение документации Python и описаний внешних контрактов."""

from pydantic.json_schema import JsonSchemaValue


def keep_public_description(schema: JsonSchemaValue) -> None:
    """Убирает из описания схемы поля reST, предназначенные для разработчиков.

    :param schema: Изменяемая схема одной модели или перечисления. Описания
        свойств остаются без изменений.
    """
    description = schema.get("description")
    if isinstance(description, str):
        schema["description"] = description.partition("\n\n:ivar ")[0].partition("\n\n:cvar ")[0]
