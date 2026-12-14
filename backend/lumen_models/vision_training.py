from typing import List

from sqlalchemy import Integer, String, ForeignKey, JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship
from lumen_models.base import BaseModel


class VisionClassification(BaseModel):
    __tablename__ = "vision_classification"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(String(500))
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )

    images: Mapped[List["VisionImage"]] = relationship(
        "VisionImage", back_populates="classification", cascade="all, delete-orphan"
    )


class VisionImage(BaseModel):
    __tablename__ = "vision_image"

    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    classification_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("vision_classification.id"), nullable=False, index=True
    )
    features: Mapped[dict | None] = mapped_column(JSON)  # 特征向量
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )

    classification: Mapped["VisionClassification"] = relationship(
        "VisionClassification", back_populates="images"
    )
