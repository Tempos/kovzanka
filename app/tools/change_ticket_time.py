from datetime import datetime, timedelta, timezone
from app.db import SessionLocal
from app.models import QueueItem

db = SessionLocal()
try:
    item = db.query(QueueItem).filter(QueueItem.ticket_number == 228).first()
    item.session_end = datetime.now(timezone.utc) + timedelta(minutes=10, seconds=10)
    item.overtime_stopped_at = None
    item.reminder_sent = False
    db.commit()
    print('Updated session_end to:', item.session_end)
finally:
    db.close()
