"""Local-only desktop shutdown accounting for the server process being closed."""
import json
from pathlib import Path
from luojia.db import Database
from luojia.daily_organization import DailyOrganization


def cancel_owned(directory,pid):
    path=Path(directory)/'luojia.db'
    if not path.is_file():return []
    db=Database(path)
    try:
        service=DailyOrganization(db)
        if not service.available():return []
        rows=db.query("SELECT value FROM app_settings WHERE key LIKE ? AND json_extract(value,'$.owner_pid')=? AND json_extract(value,'$.state') IN ('preparing','authorized','running')",(service.PREFIX+'%',pid))
        ids=[]
        for row in rows:
            state=json.loads(row[0]);service.cancel(state['id']);ids.append(state['id'])
        return ids
    finally:db.conn.close()


def finalize_owned(directory,pid,identifiers):
    """The caller's Popen has exited; in-flight results can no longer arrive locally."""
    if not identifiers:return
    db=Database(Path(directory)/'luojia.db')
    try:
        service=DailyOrganization(db)
        for identifier in identifiers:
            state=service.state(identifier)
            if state.get('owner_pid')==pid:
                service.recover_saved_results(identifier,confirmed=True)
                service.mark_interrupted(identifier)
    finally:db.conn.close()
