"""Bounded scheduler adapter; each attempt reuses the original probe unchanged RPCs."""
import json
import subprocess
import time
from pathlib import Path

from collectors.codex_errors import MARKER, process_failure
from dashboard.dashboard_data import read_document

NETWORK_RETRIES = 2
BACKOFF_SECONDS = (1, 2)
CHILD_CODE = (
    "import sys,json;from pathlib import Path;from collectors import codex_quota_probe as p;"
    "from collectors.codex_errors import classify_error,MARKER;p.OUTFILE=Path(sys.argv[1])\n"
    "try:p.main()\n"
    "except Exception as exc:\n"
    " print(MARKER+json.dumps(classify_error(exc)),file=sys.stderr);sys.exit(1)"
)


def query_codex(run, stage, timeout, *, retries=NETWORK_RETRIES, sleep=time.sleep):
    stage=Path(stage)
    attempts=[]
    began=time.monotonic()
    raw=None
    for index in range(min(max(retries,0),NETWORK_RETRIES)+1):
        stage.unlink(missing_ok=True)
        process=None;exception=None
        start=time.monotonic()
        remaining=timeout-(start-began)
        if remaining<=0:break
        try:
            process=run(["-c",CHILD_CODE,stage],min(remaining,90))
        except (OSError,subprocess.TimeoutExpired) as exc:
            exception=exc
        document,error=read_document(stage)
        success=exception is None and process.returncode==0 and not error and bool(document.get("limits"))
        detail={"category":"ok","reason":None,"retryable":False,"method":"account/rateLimits/read","http_status":None,"rpc_code":None} if success else process_failure(process,exception)
        if not success and exception is None and process.returncode==0:
            detail.update(category="parse",reason="invalid_response",retryable=False)
        detail.update(attempt=index+1,elapsed_seconds=round(time.monotonic()-start,3),return_code=process.returncode if process else None)
        attempts.append(detail)
        if success:
            raw=document
            break
        if not detail["retryable"] or index>=min(retries,NETWORK_RETRIES):break
        delay=BACKOFF_SECONDS[index]
        if time.monotonic()-began+delay>=timeout:break
        sleep(delay)
    stage.unlink(missing_ok=True)
    final=attempts[-1] if attempts else {"category":"timeout","reason":"budget_exhausted","retryable":False}
    return raw,{"attempts":attempts,"elapsed_seconds":round(time.monotonic()-began,3),"success":raw is not None,
        "category":final["category"],"http_status":final.get("http_status"),"retry_count":max(0,len(attempts)-1)},process if attempts else None
