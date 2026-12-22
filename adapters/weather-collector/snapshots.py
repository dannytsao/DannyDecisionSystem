"""Immutable JSON snapshot store with hash and append-only ledger."""
from __future__ import annotations
import json, os
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Protocol
from reliability import compute_content_hash

class IntegrityError(ValueError): pass
class SnapshotStore(Protocol):
    def put_if_absent(self, snapshot: dict[str,Any]) -> bool: ...
    def get(self, snapshot_id: str) -> dict[str,Any]: ...

def _with_hash(s):
    x={k:v for k,v in s.items() if k!="content_hash"}; x["content_hash"]=compute_content_hash(x); return x

class FileSnapshotStore:
    def __init__(self, root: str|Path): self.root=Path(root)
    def _case(self, case_id): return self.root/"cases"/case_id
    @staticmethod
    def _safe_case_id(case_id):
        if not isinstance(case_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", case_id): raise ValueError("invalid case_id")
        return case_id
    def put_spec(self, spec):
        self._safe_case_id(spec["case_id"])
        d=self._case(spec["case_id"]); d.mkdir(parents=True,exist_ok=True); p=d/"spec.json"
        if p.exists(): return False
        self._atomic(p,spec); return True
    def get_spec(self, case_id): self._safe_case_id(case_id); return json.loads((self._case(case_id)/"spec.json").read_text())
    def public_spec(self, case_id):
        spec = self.get_spec(case_id)
        out = dict(spec); resolved = dict(out.get("resolved") or {})
        for key in ("latitude", "longitude"):
            if key in resolved: resolved[key] = round(float(resolved[key]), 3)
        if "elevation_m" in resolved: resolved["elevation_m"] = round(float(resolved["elevation_m"]), 1)
        out["resolved"] = resolved
        return out
    def put_if_absent(self, snapshot):
        self._safe_case_id(snapshot["case_id"])
        s=_with_hash(snapshot); d=self._case(s["case_id"])/"snapshots"; d.mkdir(parents=True,exist_ok=True); p=d/(s["slot"]+".json")
        try:
            fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o444)
            with os.fdopen(fd,"w",encoding="utf-8") as f: json.dump(s,f,ensure_ascii=False,sort_keys=True)
            self.append_event(s["case_id"],{"type":"SNAPSHOT_STORED","snapshot_id":s["snapshot_id"],"content_hash":s["content_hash"]}); return True
        except FileExistsError: return False
    def get(self, snapshot_id):
        case,slot=snapshot_id.rsplit(":",1); p=self._case(case)/"snapshots"/(slot+".json")
        self._safe_case_id(case)
        if not p.exists(): raise KeyError(snapshot_id)
        s=json.loads(p.read_text()); expected=s.get("content_hash"); actual=compute_content_hash({k:v for k,v in s.items() if k!="content_hash"})
        if expected!=actual: raise IntegrityError(snapshot_id)
        return s
    def list(self, case_id):
        self._safe_case_id(case_id)
        d=self._case(case_id)/"snapshots"; return sorted([p.stem for p in d.glob("*.json")]) if d.exists() else []
    def append_event(self, case_id,event):
        self._safe_case_id(case_id)
        d=self._case(case_id); d.mkdir(parents=True,exist_ok=True); p=d/"ledger.jsonl"; prev=""
        if p.exists():
            last=p.read_text().splitlines(); prev=json.loads(last[-1]).get("event_hash","") if last else ""
        e=dict(event,prev_event_hash=prev); e["event_hash"]=compute_content_hash(e)
        with p.open("a",encoding="utf-8") as f: f.write(json.dumps(e,ensure_ascii=False,sort_keys=True)+"\n")
    def read_events(self,case_id):
        self._safe_case_id(case_id)
        p=self._case(case_id)/"ledger.jsonl"; return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
    def verify_case(self,case_id):
        try:
            self._safe_case_id(case_id)
            spec = self.get_spec(case_id)
            expected_spec_hash = compute_content_hash({k:v for k,v in spec.items() if k != "spec_hash"})
            if spec.get("spec_hash") != expected_spec_hash: return False
            stored = {}
            for e in self.read_events(case_id):
                if e.get("type") == "SNAPSHOT_STORED":
                    sid = e.get("snapshot_id"); stored[sid] = e.get("content_hash")
            for sid in self.list(case_id): self.get(case_id+":"+sid)
            disk = {case_id+":"+slot: self.get(case_id+":"+slot).get("content_hash") for slot in self.list(case_id)}
            if set(stored) != set(disk): return False
            if any(stored[sid] != digest for sid,digest in disk.items()): return False
            events=self.read_events(case_id); prev=""
            for e in events:
                if e.get("prev_event_hash","")!=prev or e.get("event_hash")!=compute_content_hash({k:v for k,v in e.items() if k!="event_hash"}): return False
                prev=e["event_hash"]
            return True
        except (IntegrityError,KeyError,FileNotFoundError,ValueError): return False
    @staticmethod
    def _atomic(p,obj): p.write_text(json.dumps(obj,ensure_ascii=False,sort_keys=True),encoding="utf-8"); os.chmod(p,0o444)
