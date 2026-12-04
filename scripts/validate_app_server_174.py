#!/usr/bin/env python3
"""Offline exact schema and supported wire fixture checks for 0.174.0."""
import argparse
import hashlib
import json
from pathlib import Path
from jsonschema import Draft7Validator

ROOT=Path(__file__).resolve().parents[1]
FIXTURES=ROOT/"tests/fixtures"
THREAD="00000000-0000-4000-8000-000000000001"
TURN="00000000-0000-4000-8000-000000000002"
CWD="/tmp/synthetic-workspace"


def validate(folder):
    manifest=json.loads((FIXTURES/"app_server_0_174_schema.json").read_text())
    assert manifest["protocol"]=="codex-cli 0.174.0" and manifest["experimental"] is True
    schemas={}
    for name,digest in manifest["schema_sha256"].items():
        files=list(folder.rglob(name+".json"))
        if len(files)!=1 or hashlib.sha256(files[0].read_bytes()).hexdigest()!=digest:
            raise ValueError("schema fingerprint mismatch: "+name)
        schemas[name]=json.loads(files[0].read_text())
        Draft7Validator.check_schema(schemas[name])
    def check(name,value):
        Draft7Validator(schemas[name]).validate(value)
    for method,params in [
        ("initialize",{"clientInfo":{"name":"gway_agent_ops","title":"GWay AgentOps","version":"1"},"capabilities":{"experimentalApi":True,"requestAttestation":False}}),
        ("thread/start",{"cwd":CWD}),
        ("thread/resume",{"cwd":CWD,"threadId":THREAD,"excludeTurns":True}),
        ("thread/read",{"threadId":THREAD,"includeTurns":False}),
        ("thread/turns/list",{"threadId":THREAD,"limit":32,"sortDirection":"desc","itemsView":"notLoaded"}),
        ("turn/start",{"threadId":THREAD,"input":[{"type":"text","text":"synthetic","text_elements":[]}]}),
        ("turn/interrupt",{"threadId":THREAD,"turnId":TURN}),
        ("account/rateLimits/read",None),
    ]:
        check("ClientRequest",{"id":1,"method":method,**({"params":params} if params is not None else {})})
    legacy=json.loads((FIXTURES/"app_server_0_173_lifecycle.json").read_text())
    for key in ("error","retry","terminal"):
        check("ServerNotification",legacy[key])
    turn={**legacy["terminal"]["params"]["turn"],"itemsView":"notLoaded"}
    check("ThreadTurnsListResponse",{"data":[turn],"nextCursor":None})
    check("TurnStartResponse",{"turn":{"id":TURN,"items":[],"status":"inProgress"}})
    check("TurnInterruptResponse",{})
    for phase in ("commentary","partial_answer","final_answer"):
        check("ServerNotification",{"method":"item/completed","params":{"threadId":THREAD,"turnId":TURN,
            "completedAtMs":1,"item":{"type":"agentMessage","id":"synthetic","phase":phase,"text":"synthetic",
            "delivery":None,"questions":None,"moderation":{"moderated":False}}}})
    check("ServerNotification",{"method":"thread/closed","params":{"threadId":THREAD}})
    check("ServerNotification",{"method":"serverRequest/resolved","params":{"threadId":THREAD,"requestId":7}})
    check("ServerRequest",{"id":7,"method":"item/tool/requestUserInput","params":{"threadId":THREAD,"turnId":TURN,
        "itemId":"synthetic","isBlocking":True,"questions":[{"id":"target","header":"Target","question":"Choose",
        "isOther":False,"isSecret":False,"options":[{"label":"Hold","description":"Do not proceed"}]}]}})
    check("ToolRequestUserInputResponse",{"answers":{"target":{"answers":["Hold"]}}})
    bucket={"limitId":"codex","primary":{"usedPercent":15,"resetsAt":1800000000,"windowDurationMins":300},
            "secondary":{"usedPercent":30,"resetsAt":1800000000,"windowDurationMins":10080},
            "spendControlReached":False,"rateLimitReachedType":None}
    check("GetAccountRateLimitsResponse",{"accountId":"synthetic","ordinaryUsageAllowed":True,
        "rateLimits":bucket,"rateLimitsByLimitId":{"codex":bucket}})
    print(f"{len(schemas)} exact experimental schema fingerprints and supported synthetic wire fixtures validated")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schema_dir",type=Path)
    validate(parser.parse_args().schema_dir)
