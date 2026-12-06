"""The official ranking stored when results are finalised or their points change."""

from models.base import GUID, db, new_id
from utils.dates import utcnow


class ResultSnapshot(db.Model):  # type: ignore[misc, name-defined]
    __tablename__ = "result_snapshots"
    __table_args__ = (
        db.UniqueConstraint("challenge_id", "stage_id", "created_at", name="uq_result_snapshot"),
    )

    id = db.Column(GUID, primary_key=True, default=new_id)
    challenge_id = db.Column(
        GUID, db.ForeignKey("challenges.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Null for the whole competition, else the stage that was finalised
    stage_id = db.Column(GUID, db.ForeignKey("stages.id", ondelete="CASCADE"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: utcnow())
    created_by = db.Column(GUID, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # "points" or "score": the value the ranks were assigned by
    ranked_by = db.Column(db.String(16), nullable=False)
    # Rows of user id, rank and values; no names, readers join the users
    payload = db.Column(db.JSON, nullable=False)
