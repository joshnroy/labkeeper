"""The HTTP API's checks, called directly (no sockets)."""

import json
import time
from datetime import timedelta

from labtest import SECRET, new_test_monitor

from labkeeper.api import Server, encode_json, sign
from labkeeper.state import Pause


def server(tmp_path):
    mon, lab = new_test_monitor(tmp_path, "alpha")
    srv = Server(mon.cfg, mon, mon.store, SECRET, b"pw")
    sent = []
    srv.send = lambda req: sent.append(req.full_url) or 200
    return srv, sent


def call(srv, path, body, headers=None, method="POST"):
    raw = json.dumps(body).encode() if not isinstance(body, bytes) else body
    code, _, out = srv.handle(method, path, headers or {}, lambda: raw)
    return code, json.loads(out)


def signed(path, body, ts=None, secret=SECRET):
    raw = json.dumps(body).encode()
    ts = str(int(time.time()) if ts is None else ts)
    return raw, {"X-Labkeeper-Time": ts, "X-Labkeeper-Sig": sign(secret, ts, "POST", path, raw)}


def test_writes_need_auth(tmp_path):
    srv, _ = server(tmp_path)
    assert call(srv, "/api/pause", {"machine": "alpha", "for": "1h"}) == (403, {"error": "this needs the lab password"})
    code, res = call(srv, "/api/pause", {"machine": "alpha", "for": "1h"}, {"X-Labkeeper-Password": "nope"})
    assert (code, res["error"]) == (403, "wrong lab password")
    code, res = call(srv, "/api/pause", {}, method="GET")
    assert (code, res["error"]) == (405, "POST only")


def test_signatures(tmp_path):
    srv, _ = server(tmp_path)
    raw, h = signed("/api/resume", {"machine": "alpha"}, secret=b"another secret!!")
    assert call(srv, "/api/resume", raw, h)[1]["error"] == "bad signature (are the secret files the same?)"
    raw, h = signed("/api/resume", {"machine": "alpha"}, ts=int(time.time()) - 600)
    assert call(srv, "/api/resume", raw, h)[1]["error"] == "clock skew over 2 minutes; check NTP"
    raw, h = signed("/api/resume", {"machine": "alpha"})
    h["X-Labkeeper-Time"] = "soon"
    assert call(srv, "/api/resume", raw, h)[1]["error"] == "bad time"
    raw, h = signed("/api/resume", {"machine": "alpha"})
    assert call(srv, "/api/resume", raw, h)[0] == 200


def test_pause_is_checked_and_passed_on(tmp_path):
    srv, sent = server(tmp_path)
    pw = {"X-Labkeeper-Password": "pw"}
    assert call(srv, "/api/pause", {"machine": "alpha"}, pw)[1]["error"] == "pause needs a length, like 8h"
    assert call(srv, "/api/pause", {"machine": "alpha", "for": "721h"}, pw)[1]["error"] == \
        "pauses are at most 30 days (720h)"
    assert call(srv, "/api/pause", {"machine": "nope", "for": "1h"}, pw)[1]["error"] == 'no machine "nope"'
    code, res = call(srv, "/api/pause", {"machine": "node-1", "for": "8h", "by": "  ", "reason": "x" * 300}, pw)
    assert code == 200
    assert res["pause"]["by"] == "someone" and len(res["pause"]["reason"]) == 200
    assert res["told"] == ["far", "node-1", "node-2"] and res["not_reached"] is None
    assert sorted(sent) == ["http://10.0.0.2:7171/api/pause", "http://10.0.0.3:7171/api/pause",
                            "http://10.9.0.4:7171/api/pause"]
    assert srv.store.paused_until("node-1", srv.now()) is not None


def test_gossip_only_from_agents(tmp_path):
    srv, sent = server(tmp_path)
    now = srv.now()
    p = Pause(machine="node-1", until=now + timedelta(hours=2), set_at=now, by="tester")
    body = json.loads(encode_json({"gossip": p}))
    code, res = call(srv, "/api/pause", body, {"X-Labkeeper-Password": "pw"})
    assert (code, res["error"]) == (403, "only agents pass pauses along")
    raw, h = signed("/api/pause", body)
    assert call(srv, "/api/pause", raw, h) == (200, {"ok": "alpha"})
    assert sent == [], "a pause learned from another agent is not passed on again"
    assert srv.store.paused_until("node-1", now).by == "tester"


def test_cluster_json(tmp_path):
    srv, _ = server(tmp_path)
    srv.store.add_event("alpha", "start", "first")
    srv.store.add_event("alpha", "start", "second")
    code, hdrs, out = srv.handle("GET", "/api/cluster", {}, lambda: b"")
    cr = json.loads(out)
    assert code == 200 and hdrs["Cache-Control"] == "no-store"
    assert list(cr) == ["lab", "self", "dry_run", "now", "machines", "events", "version", "features"]
    assert cr["self"] == "alpha" and [m["name"] for m in cr["machines"]] == ["alpha", "far", "node-1", "node-2"]
    assert [e["text"] for e in cr["events"]][:2] == ["second", "first"], "newest event first"
    assert srv.handle("GET", "/nope", {}, lambda: b"")[0] == 404
