from uuid import UUID

from sqlalchemy import ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class QuoteVehicle(Base):
    """Содержит марку, модель и год автомобиля из объявления.

    :cvar __tablename__: Имя таблицы в базе данных.
    :ivar quote_id: Идентификатор заявки на КП.
    :ivar make: Марка автомобиля.
    :ivar model: Модель автомобиля.
    :ivar year: Год выпуска автомобиля.
    """

    __tablename__ = "quote_vehicles"
    quote_id: Mapped[UUID] = mapped_column(
        ForeignKey("quotes.id", ondelete="CASCADE"), primary_key=True
    )
    make: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    year: Mapped[int | None] = mapped_column(Integer)
