"""Persisted vocabulary for migration 001. Checked against the SQL in tests."""
from enum import Enum


class PositionStatus(str, Enum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"


class IdentityStatus(str, Enum):
    NORMAL = "NORMAL"
    UNVERIFIED = "UNVERIFIED"
    CONFLICT = "CONFLICT"


class QualityStatus(str, Enum):
    VALID = "VALID"
    TEXT_ONLY = "TEXT_ONLY"
    INVALID = "INVALID"


class SyncStatus(str, Enum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    QUARANTINED = "QUARANTINED"


class FailureKind(str, Enum):
    TRANSIENT = "TRANSIENT"
    PERMANENT = "PERMANENT"
    AMBIGUOUS = "AMBIGUOUS"
    DEPENDENCY = "DEPENDENCY"
    REMOTE_UNKNOWN = "REMOTE_UNKNOWN"


class FetchStatus(str, Enum):
    PENDING = "PENDING"
    FETCHING = "FETCHING"
    FETCHED = "FETCHED"
    FAILED = "FAILED"


class ScanStatus(str, Enum):
    PENDING = "PENDING"
    PROBING = "PROBING"
    NO_ATTACHMENT = "NO_ATTACHMENT"
    HANDED_OFF = "HANDED_OFF"
    SOURCE_MISSING = "SOURCE_MISSING"
    FAILED = "FAILED"
    OVERSIZE = "OVERSIZE"
    QUARANTINED = "QUARANTINED"


class ApplicationStatus(str, Enum):
    PENDING = "PENDING"
    RECORDED = "RECORDED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    VOID = "VOID"


class SubmittedAtSource(str, Enum):
    PLATFORM = "PLATFORM"
    MAIL_DATE = "MAIL_DATE"
    MAIL_RECEIVED = "MAIL_RECEIVED"
    COLLECTED = "COLLECTED"


class AttachmentType(str, Enum):
    UNCLASSIFIED = "UNCLASSIFIED"
    RESUME = "RESUME"
    SUPPORTING = "SUPPORTING"
    NON_RESUME = "NON_RESUME"
    UNKNOWN = "UNKNOWN"


class ProcessStatus(str, Enum):
    COLLECTED = "COLLECTED"
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    EXCLUDED = "EXCLUDED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class ProcessStage(str, Enum):
    CLASSIFICATION = "CLASSIFICATION"
    TEXT_EXTRACTION = "TEXT_EXTRACTION"
    STRUCTURED_EXTRACTION = "STRUCTURED_EXTRACTION"
    VALIDATION = "VALIDATION"
    PERSISTENCE = "PERSISTENCE"
    DONE = "DONE"


class StorageStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    DELETED = "DELETED"
    MISSING = "MISSING"
    DELETE_PENDING = "DELETE_PENDING"
