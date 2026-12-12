"""Isolated public-data acquisition pilot; no private data or arbitrary URL proxy."""
import json, os, time, threading, hashlib, io, re
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, urljoin, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from PIL import Image
TZ=timezone(timedelta(hours=8))
BASE="https://api.open-meteo.com/v1/forecast"
TT="https://www.tropicaltidbits.com/analysis/models/"
CWA="https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Observation/O-B0028-003.jpg"
FIELDS="temperature_2m,dew_point_2m,cloud_cover,cloud_cover_low,cloud_cover_mid,cloud_cover_high,precipitation,wind_speed_10m,wind_direction_10m,wind_gusts_10m".split(",")
LOCK=threading.Lock()
CACHE={}
IMAGES={}
LAST_GOOD={}
RETRY_AT={}
FAIL_COUNT={}
def now(): return datetime.now(timezone.utc).isoformat()
def fetch(url,limit=12_000_000):
    with urlopen(Request(url,headers={"User-Agent":"DDSWeatherCollector/0.1 (personal weather research)","Accept":"*/*"}),timeout=15) as r:
        b=r.read(limit+1)
        if len(b)>limit: raise ValueError("response too large")
        return b,{"url":r.url,"http_status":r.status,"content_type":r.headers.get("Content-Type"),"last_modified":r.headers.get("Last-Modified"),"retrieved_at":now(),"sha256":hashlib.sha256(b).hexdigest()}
def forecast(model):
    url=BASE+"?"+urlencode({"latitude":24.42,"longitude":120.87,"elevation":754,"hourly":",".join(FIELDS),"models":model,"timezone":"Asia/Taipei","wind_speed_unit":"ms","forecast_days":7})
    if time.monotonic()<RETRY_AT.get(model,0):
        return {**LAST_GOOD.get(model,{}),"status":"PARTIAL" if model in LAST_GOOD else "FAIL","model":model,"stale":True,"error":"rate-limit cooldown active","attempted_at":now()}
    try:
        b,meta=fetch(url); d=json.loads(b); h=d["hourly"]; ts=h["time"]
        if not ts or any(len(h.get(k,[]))!=len(ts) for k in FIELDS): raise ValueError("missing or mismatched hourly fields")
        target=[{ "time":t, **{k:h[k][i] for k in FIELDS}} for i,t in enumerate(ts) if "2026-12-14T20:00"<=t<="2026-12-15T05:00"]
        complete=len(target)==10 and all(all(row[k] is not None for k in FIELDS) for row in target)
        result={**meta,"status":"PASS" if complete else "PARTIAL","model":model,"model_init_utc":None,"location_note":"Approximate Dahu coordinates, elevation override; not surveyed rooftop","units":d.get("hourly_units"),"target":target,"hourly":h}
        if complete:
            LAST_GOOD[model]=result
            FAIL_COUNT.pop(model,None)
            RETRY_AT.pop(model,None)
        return result
    except Exception as e:
        if isinstance(e,HTTPError) and e.code==429:
            count=FAIL_COUNT.get(model,0)+1
            FAIL_COUNT[model]=count
            delay=min(21600,1800*2**min(count-1,4))
            retry=e.headers.get("Retry-After","") if e.headers else ""
            try: delay=max(delay,int(retry))
            except ValueError:
                try: delay=max(delay,(parsedate_to_datetime(retry)-datetime.now(timezone.utc)).total_seconds())
                except (ValueError,TypeError,OverflowError): pass
            RETRY_AT[model]=time.monotonic()+delay
        if model in LAST_GOOD:
            return {**LAST_GOOD[model],"status":"PARTIAL","stale":True,"attempted_at":now(),"error":str(e)}
        return {"status":"FAIL","model":model,"url":url,"retrieved_at":now(),"error":str(e)}
def image_result(name,url):
    try:
        b,meta=fetch(url)
        with Image.open(io.BytesIO(b)) as im:
            fmt=im.format; size=im.size; im.verify()
        if fmt not in ("PNG","JPEG") or min(size)<100: raise ValueError("unexpected image format or size")
        IMAGES[name]=(b,"image/png" if fmt=="PNG" else "image/jpeg")
        return {**meta,"status":"PARTIAL","format":fmt,"dimensions":size,"image_path":"/image/"+name,"note":"Bytes verified; observation/valid time and legend require visual verification"}
    except Exception as e: return {"status":"FAIL","url":url,"retrieved_at":now(),"error":str(e)}
def tropical():
    url=TT+"?model=gfs&region=ea&pkg=mslp_pcpn_frzn"
    try:
        b,meta=fetch(url); html=b.decode("utf-8","replace")
        candidates=[]
        for raw in re.findall(r"""(?:https?://[^"' <>\s]+|(?:\.\./|/)?(?:analysis/)?models/[^"' <>\s]+)\.png(?:\?[^"' <>\s]*)?""",html,re.I):
            u=urljoin(url,raw)
            if urlparse(u).hostname in ("www.tropicaltidbits.com","tropicaltidbits.com") and u not in candidates: candidates.append(u)
        # Only use actual page-provided candidate URLs; never bypass access controls.
        results=[image_result("tt-"+str(i),u) for i,u in enumerate(candidates[:3])]
        return {**meta,"status":"PARTIAL","candidates":candidates[:10],"images":results,"note":"No target-run or legend validation; dynamic JS/Playwright fallback not implemented in this pilot"}
    except Exception as e: return {"status":"FAIL","url":url,"retrieved_at":now(),"error":str(e)}
def collect():
    with LOCK:
        if CACHE and time.monotonic()-CACHE["monotonic"]<900: return CACHE["data"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            fs=[pool.submit(forecast,m) for m in ("gfs_seamless","ecmwf_ifs025")]
            sat=pool.submit(image_result,"cwa",CWA); tt=pool.submit(tropical)
            data={"schema":"dds.weather.pilot.v1","retrieved_at":now(),"forecasts":[f.result() for f in fs],"cwa_satellite":sat.result(),"tropical_tidbits":tt.result(),"limitations":["No CWA town API credentials configured","No model run metadata verified","No historical persistence; cache is ephemeral","No automated image interpretation or Playwright yet"]}
        # Bounded public forecast evidence for the DDS Render log adapter.
        for forecast_data in data["forecasts"]:
            print(json.dumps({"event":"dds_forecast_evidence","retrieved_at":forecast_data.get("retrieved_at"),"model":forecast_data["model"],"status":forecast_data["status"],"url":forecast_data.get("url"),"sha256":forecast_data.get("sha256"),"model_init_utc":forecast_data.get("model_init_utc"),"units":forecast_data.get("units"),"target":forecast_data.get("target"),"error":forecast_data.get("error")},ensure_ascii=False,allow_nan=False),flush=True)
        CACHE.update(monotonic=time.monotonic(),data=data)
        print(json.dumps({"event":"collection","retrieved_at":data["retrieved_at"],"forecasts":[{"model":x["model"],"status":x["status"],"error":x.get("error")} for x in data["forecasts"]],"cwa":data["cwa_satellite"],"tt":data["tropical_tidbits"]},ensure_ascii=False),flush=True)
        return data
class Handler(BaseHTTPRequestHandler):
    def send(self,status,body,mime):
        self.send_response(status); self.send_header("Content-Type",mime); self.send_header("Content-Length",str(len(body))); self.send_header("Cache-Control","no-store"); self.end_headers(); self.wfile.write(body)
    def do_HEAD(self):
        p=urlparse(self.path).path
        self.send_response(200 if p in ("/","/health","/forecast") else 404)
        self.send_header("Cache-Control","no-store")
        self.end_headers()
    def do_GET(self):
        p=urlparse(self.path).path
        if p=="/health": return self.send(200,b'{"status":"ok","pilot":true}',"application/json")
        if p in ("/","/forecast"):
            return self.send(200,json.dumps(collect(),ensure_ascii=False,allow_nan=False).encode(),"application/json")
        if p=="/image/cwa":
            collect()
            if "cwa" in IMAGES and CACHE["data"]["cwa_satellite"]["status"]!="FAIL": return self.send(200,*IMAGES["cwa"])
        # TT third-party images are not redistributed through the public service.
        return self.send(404,b'{"error":"not found"}',"application/json")
if __name__=="__main__":
    # Collect once on startup and periodically while the free instance is awake.
    def refresh():
        while True:
            try: collect()
            except Exception as e: print(json.dumps({"event":"refresh_error","error":str(e)}),flush=True)
            time.sleep(1800)
    threading.Thread(target=refresh,daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("PORT","10000"))),Handler).serve_forever()
