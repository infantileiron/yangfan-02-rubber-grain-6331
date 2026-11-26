from enum import Enum


class Role(str, Enum):
    ANALYST = "analyst"
    REVIEWER = "reviewer"
    VIEWER = "viewer"


class Stage(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Decision(str, Enum):
    APPROVE = "approve"
    HOLD = "hold"


class InspectionDecision(str, Enum):
    QUALIFIED = "合格"
    FAILED = "未通过"


class Invalidation(str, Enum):
    CHANGED = "changed"
    PENDING_RETEST = "pending_retest"
    SUPERSEDED = "superseded"
