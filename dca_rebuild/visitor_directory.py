"""Stable private display numbers for the admin visitor directory."""
from datetime import datetime, timedelta
from sqlalchemy import Column, Integer, String, DateTime
from dca_rebuild.models import Base
from dca_rebuild.nomination_service import insert_for

class VisitorNumber(Base):
    __tablename__ = "vault_visitor_numbers"
    id = Column(Integer, primary_key=True, autoincrement=True)
    visitor_id = Column(String(64), unique=True, nullable=False, index=True)
    authenticated_until = Column(DateTime)

def display_number(number):
    return f"U{number:03d}" if number else "Unassigned"

def ensure_number(db, visitor_id):
    stmt = insert_for(db, VisitorNumber).values(visitor_id=visitor_id)
    db.execute(stmt.on_conflict_do_nothing(index_elements=["visitor_id"]))
    return db.query(VisitorNumber).filter_by(visitor_id=visitor_id).one()

def mark_authenticated(db, visitor_id):
    row = ensure_number(db, visitor_id)
    row.authenticated_until = datetime.utcnow() + timedelta(minutes=30)

def clear_authenticated(db, visitor_id):
    row = db.query(VisitorNumber).filter_by(visitor_id=visitor_id).first()
    if row:
        row.authenticated_until = None
