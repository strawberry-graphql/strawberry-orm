"""Tortoise models for the required-column tests."""

from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class Desk(Model):
    id = fields.IntField(primary_key=True)

    class Meta:
        table = "rq_desk"


class Ticket(Model):
    id = fields.IntField(primary_key=True)
    title = fields.CharField(max_length=50)
    seats = fields.IntField()
    note = fields.CharField(max_length=50, null=True)
    status = fields.CharField(max_length=20, default="open")
    priority = fields.IntField(db_default=3)
    opened_at = fields.DatetimeField(auto_now_add=True)
    desk: fields.ForeignKeyRelation[Desk] = fields.ForeignKeyField(
        "models.Desk", related_name="tickets"
    )

    class Meta:
        table = "rq_ticket"


class Code(Model):
    value = fields.CharField(max_length=10, primary_key=True)
    used_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "rq_code"
