"""Temporary Railway regional HTTP probe. GET only, no accounts or orders."""
import json
import os
import statistics
import time
import urllib.error
import urllib.request

REGION = os.environ.get("RAILWAY_REPLICA_REGION", "unknown")
REPLICA = os.environ.get("RAILWAY_REPLICA_ID", "unknown")
SITES = {
    "kalshi": "https://external-api.kalshi.com/trade-api/v2/exchange/status",
    "polymarket": "https://clob.polymarket.com/time",
    "sxbet": "https://api.sx.bet/markets/active?limit=1",
}

def measure(name, url):
    metrics = []
    statuses = {}
    for i in range(13):
        req=urllib.request.Request(url,headers={"Accept":"application/json","User-Agent":"TrafulhaNetworkProbe/1.0"})
        start=time.perf_counter()
        status=0
        try:
            with urllib.request.urlopen(req,timeout=8) as resp:
                status=resp.status
                resp.read(512)
        except urllib.error.HTTPError as ex:
            status=ex.code
            ex.close()
        except (urllib.error.URLError,TimeoutError,OSError) as exc:
            status=type(exc).__name__
        ms=round((time.perf_counter()-start)*1000,1)
        statuses[str(status)]=statuses.get(str(status),0)+1
        if status==200 and i>0:
            metrics.append(ms)
        time.sleep(0.13)
    metrics.sort()
    return {
        "site":name,"region":REGION,"replica":REPLICA,
        "success_samples":len(metrics),"status_counts":statuses,
        "median_ms":round(statistics.median(metrics),1) if metrics else None,
        "p90_ms":metrics[max(0,min(len(metrics)-1,int(len(metrics)*.90)))] if metrics else None,
        "min_ms":metrics[0] if metrics else None,
        "max_ms":metrics[-1] if metrics else None,
    }

if __name__=="__main__":
    print("REGION_PROBE_START "+json.dumps({"region":REGION,"replica":REPLICA}),flush=True)
    for name,url in SITES.items():
        result=measure(name,url)
        print("REGION_PROBE_RESULT "+json.dumps(result,sort_keys=True),flush=True)
    print("REGION_PROBE_DONE "+json.dumps({"region":REGION,"replica":REPLICA}),flush=True)
    while True:
        time.sleep(600)
