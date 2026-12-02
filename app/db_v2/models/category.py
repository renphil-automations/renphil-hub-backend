"""Category tables — the categories given to flow blueprints and their tasks.

* ``categories`` — a category, owned by ``created_by``.
* ``flow_categories_relationship`` — one row per (flow blueprint, category).
* ``task_categories_relationship`` — one row per (blueprint task, category);
  a blueprint task only holds categories its flow blueprint holds.

No ORM ``relationship()`` — same rule as every other ``db_v2`` model.
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, ForeignKey, Identity, Integer, String, Text, func

from app.db_v2.database import BaseV2


class CategoryV2(BaseV2):
    __tablename__ = "categories"

    id = Column(Integer, Identity(always=True), primary_key=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id", name="created_by_constraint"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class FlowCategoryV2(BaseV2):
    """One (flow blueprint, category) link."""

    __tablename__ = "flow_categories_relationship"

    id = Column(Integer, Identity(always=True), primary_key=True)
    flow_id = Column(Integer, ForeignKey("flow_blueprints.id", name="flow_id_constraint"), nullable=False)
    category_id = Column(Integer, ForeignKey("categories.id", name="category_id_constraint"), nullable=False)


class TaskCategoryV2(BaseV2):
    """One (blueprint task, category) link."""

    __tablename__ = "task_categories_relationship"

    id = Column(Integer, Identity(always=True), primary_key=True)
    task_id = Column(Integer, ForeignKey("blueprint_tasks.id", name="task_id_constraint"), nullable=False)
    category_id = Column(Integer, ForeignKey("categories.id", name="category_id_constraint"), nullable=False)
