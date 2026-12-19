"""Offline paired microbenchmarks. Run with the project installed."""

import json
import statistics
import subprocess
import sys
import time


def sample(fn, repetitions=100):
    assert fn()
    times = []
    for _ in range(repetitions):
        start = time.perf_counter_ns()
        ok = fn()
        times.append((time.perf_counter_ns() - start) / 1000)
        assert ok
    return [round(statistics.median(times), 2), round(sorted(times)[int(0.95 * repetitions) - 1], 2)]


def probe():
    from patchwork_use.agents.mcp_v2 import PatchworkMcpV2Server

    def read(params):
        return {"ok": True, "value": 42}

    with PatchworkMcpV2Server() as server:
        session = server.host.open_session(domain="probe")
        router = session.channel_router
        router.register("probe.read", read, side_effect="read_only")
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "act",
                "arguments": {"session_id": session.session_id, "capability": "probe.read"},
            },
        }

        def mcp():
            response = server.handle_message(json.loads(json.dumps(request)))
            return not json.loads(json.dumps(response))["result"]["isError"]

        return {
            "direct": sample(lambda: read({})["ok"]),
            "router": sample(lambda: router.route("probe.read").ok),
            "session": sample(lambda: session.act("probe.read").ok),
            "code_mode": sample(lambda: session.run('pw.act("probe.read", {})' + chr(10) + "return 42").ok),
            "mcp_in_process_json": sample(mcp),
        }


def media():
    from PIL import Image, ImageDraw

    from patchwork_use.live.frame_pipeline import mad_frame_diff

    base = Image.new("RGB", (640, 360))
    result = {}
    for size in (4, 16, 64, 128):
        changed = base.copy()
        ImageDraw.Draw(changed).rectangle((0, 0, size - 1, size - 1), fill="white")
        score = mad_frame_diff(base, changed)
        # Single-frame insertion at each of 30 possible offsets.
        counts = {"direct_hits": 0, "stride6_hits": 0, "mad_gate_1_hits": 0}
        for offset in range(30):
            frames = [base] * 30
            frames[offset] = changed
            counts["direct_hits"] += changed in frames
            counts["stride6_hits"] += changed in frames[::6]
            counts["mad_gate_1_hits"] += any(mad_frame_diff(base, frame) >= 1 for frame in frames)
        result[size] = {"mad": round(score, 4), **counts}
    return result


def cold(module):
    code = """import importlib,json,sys,threading,time
events=[]
def audit(name,args):
    if name in ("socket.connect","os.mkdir") or (name=="open" and args[2] & 3):
        events.append(name)
sys.addaudithook(audit)
before=set(sys.modules)
t=time.perf_counter()
importlib.import_module(sys.argv[1])
print(json.dumps([round((time.perf_counter()-t)*1000,2),len(set(sys.modules)-before),
                  threading.active_count(),sorted(set(events))]))"""
    return [json.loads(subprocess.check_output([sys.executable, "-B", "-c", code, module])) for _ in range(3)]


if __name__ == "__main__":
    print(
        json.dumps(
            {
                "imports_ms_modules_threads_events": {
                    m: cold(m)
                    for m in (
                        "patchwork_use",
                        "patchwork_use.preflight",
                        "patchwork_use.runtime.channel_router",
                        "patchwork_use.runtime.session",
                        "patchwork_use.cli",
                    )
                },
                "warm_us_median_p95": [probe() for _ in range(3)],
                "synthetic_media": media(),
            },
            indent=2,
        )
    )
