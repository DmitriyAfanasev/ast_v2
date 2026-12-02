"""HTTP schemas for auth."""

from pydantic import BaseModel, Field


class LoginBody(BaseModel):
    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)
