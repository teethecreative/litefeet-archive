"""Private, consent-aware records of completed public interactions."""
from datetime import datetime
import logging
from flask import request
from sqlalchemy import Column, Integer, String, DateTime, UniqueConstraint
from dca_rebuild.models import Base

class VisitorAction(Base):
    __tablename__ = "vault_visitor_actions"
    id = Column(Integer, primary_key=True)
    visitor_id = Column(String(64), nullable=False, index=True)
    action = Column(String(60), nullable=False, index=True)
    occurred_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)

class DailyTrafficAggregate(Base):
    __tablename__ = "vault_daily_traffic_aggregates"
    day = Column(String(10), primary_key=True)
    path = Column(String(500), primary_key=True)
    traffic_type = Column(String(24), primary_key=True)
    views = Column(Integer, nullable=False)
    visits = Column(Integer, nullable=False)

def record_action(factory, action):
    """Analytics failures must never interrupt a successful user action."""
    from dca_rebuild.traffic_classification import classify_traffic
    visitor = request.cookies.get("lf_ledger_visitor", "")
    if len(visitor) != 32 or any(c not in "0123456789abcdef" for c in visitor):
        return
    if request.cookies.get("lfv_shared_browser") == "1":
        return
    traffic, _ = classify_traffic(request.headers.get("User-Agent"))
    if traffic != "human":
        return
    try:
        from flask import current_app
        if current_app and action:
            with factory.begin() as db:
                db.add(VisitorAction(visitor_id=visitor, action=action))
    except Exception:
        logging.getLogger(__name__).exception("Visitor action recording failed")
