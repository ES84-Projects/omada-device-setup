"""Atomic public progress reports with bounded Windows file-lock retries."""
import json
from pathlib import Path
import time


def save(path,value,*,sleep=time.sleep,attempts=40):
    path=Path(path)
    temporary=path.with_suffix('.tmp')
    payload=json.dumps(value,indent=2,ensure_ascii=True)+'\n'
    # Retry only local filesystem operations. This function never submits or
    # repeats controller requests, even when a previous mutation has completed.
    for attempt in range(attempts):
        try:
            temporary.write_text(payload,encoding='utf-8')
            temporary.replace(path)
            return
        except PermissionError:
            if attempt+1==attempts:raise
            sleep(.25)
