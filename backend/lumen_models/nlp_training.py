from typing import List

from sqlalchemy import Integer, String, Text, ForeignKey, JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship
from lumen_models.base import BaseModel


class NLPTrainingClassification(BaseModel):
    __tablename__ = "nlp_classification"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    keywords: Mapped[dict | None] = mapped_column(JSON, default=list)  # 关键词列表
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )

    annotations: Mapped[List["NLPAnnotation"]] = relationship(
        "NLPAnnotation", back_populates="classification", cascade="all, delete-orphan"
    )


class NLPAnnotation(BaseModel):
    __tablename__ = "nlp_annotation"

    content: Mapped[str] = mapped_column(Text, nullable=False)
    classification_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("nlp_classification.id"), nullable=False
    )
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )

    classification: Mapped["NLPTrainingClassification"] = relationship(
        "NLPTrainingClassification", back_populates="annotations"
    )


class NLPQA(BaseModel):
    __tablename__ = "nlp_qa"

    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )
