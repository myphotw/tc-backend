from sqlalchemy import Column, String, Text

from app.common.model_base import Base
from app.common.schema_sync import migration_managed_schema_info


class AstroIncomingCleanupRequest(Base):
    """Incoming asset whose AstroJournal UploadJob was removed by Reset."""

    __tablename__ = "astro_incoming_cleanup_requests"
    __table_args__ = {"info": migration_managed_schema_info()}

    upload_job_id = Column(String(36), primary_key=True)
    incoming_path = Column(Text, nullable=False)
    last_error = Column(Text)
