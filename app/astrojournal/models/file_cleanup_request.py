from sqlalchemy import Boolean, Column, ForeignKey, Integer, String, Text, false

from app.common.model_base import Base
from app.common.schema_sync import migration_managed_schema_info


class AstroFileCleanupRequest(Base):
    """One durable cleanup request for the current registration of an Astro file."""

    __tablename__ = "astro_file_cleanup_requests"
    __table_args__ = {"info": migration_managed_schema_info()}

    common_file_id = Column(Integer, ForeignKey("common_files.id", ondelete="CASCADE"), primary_key=True)
    token = Column(String(36), nullable=False)
    ready = Column(Boolean, nullable=False, server_default=false())
    original_path = Column(Text)
    preview_path = Column(Text)
    thumb_path = Column(Text)
    last_error = Column(Text)
