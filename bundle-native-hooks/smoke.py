"""Exercise native Codex lifecycle events with a synthetic loopback Responses API."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread

MODEL = "gpt-5.4"
CONTEXT = {
    "UserPromptSubmit": "CI_USER_PROMPT_CONTEXT",
    "SubagentStart": "CI_SUBAGENT_START_CONTEXT",
}
HOOK = r'''
from pathlib import Path
import json
import sys

source = json.load(sys.stdin)
event = source["hook_event_name"]
context = {"UserPromptSubmit": "CI_USER_PROMPT_CONTEXT",
           "SubagentStart": "CI_SUBAGENT_START_CONTEXT"}
record = {"event": event}
for key in ("session_id", "turn_id", "agent_id"):
    if key in source:
        record[key] = source[key]
with Path(__file__).resolve().with_name("hook-events.jsonl").open("a") as output:
    output.write(json.dumps(record) + "\n")
print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context[event]}}))
'''


def make_fixture():
    first = Event()
    child = Event()
    parent_context = Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/responses":
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            tools = request.get("tools", [])
            agent_tool = next(
                ((namespace["name"], tool["name"])
                 for namespace in tools if namespace.get("type") == "namespace"
                 for tool in namespace.get("tools", [])
                 if tool.get("name") == "spawn_agent"),
                None,
            )
            context = json.dumps(request.get("input", []))
            if CONTEXT["SubagentStart"] in context:
                child.set()
            if agent_tool and not first.is_set():
                first.set()
                if CONTEXT["UserPromptSubmit"] in context:
                    parent_context.set()
                item = {
                    "type": "function_call", "id": "fc_ci_spawn", "status": "completed",
                    "call_id": "call_ci_spawn", "namespace": agent_tool[0], "name": agent_tool[1],
                    "arguments": json.dumps({"message": "Reply only. Do not run commands.", "agent_type": "default"}),
                }
                label = "spawn"
            else:
                if agent_tool:
                    child.wait(10)
                label = "child" if CONTEXT["SubagentStart"] in context else "parent"
                item = {
                    "type": "message", "id": f"msg_ci_{label}", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "Synthetic response complete.", "annotations": []}],
                }
            response = {
                "id": f"resp_ci_{label}", "object": "response", "created_at": 1760000000,
                "status": "completed", "model": MODEL, "output": [item],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            }
            events = (
                {"type": "response.created", "response": dict(response, status="in_progress", output=[])},
                {"type": "response.output_item.added", "output_index": 0, "item": item},
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed", "response": response},
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            for event in events:
                data = json.dumps(event)
                self.wfile.write(f'event: {event["type"]}\ndata: {data}\n\n'.encode())
            self.wfile.flush()

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler), parent_context, child


def read_lines(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def main():
    with TemporaryDirectory(prefix="codex-native-hooks-") as directory:
        project = Path(directory)
        subprocess.run(["git", "init", "-q", directory], check=True)
        (project / ".codex").mkdir()
        (project / "record_hook.py").write_text(HOOK, encoding="utf-8")
        (project / ".codex/hooks.json").write_text(json.dumps({
            "hooks": {
                event: [{"hooks": [{"type": "command", "command": "python3 record_hook.py", "timeout": 10}]}]
                for event in CONTEXT
            },
        }), encoding="utf-8")
        server, parent_context, child = make_fixture()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        # This child uses only the local fixture. It does not inherit model keys or proxy credentials.
        environment = {key: value for key, value in os.environ.items()
                       if key in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM", "TMPDIR")}
        try:
            command = [
                "codex", "-a", "never", "exec", "--ephemeral", "--trust",
                "--dangerously-bypass-hook-trust", "-C", directory, "-s", "workspace-write", "--json", "-m", MODEL,
                "-c", 'model_provider="local_hook_fixture"',
                "-c", 'model_providers.local_hook_fixture.name="Synthetic validation fixture"',
                "-c", f'model_providers.local_hook_fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
                "-c", 'model_providers.local_hook_fixture.wire_api="responses"',
                "Start one child agent. Do not run tools other than the native child startup.",
            ]
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    env=environment, timeout=90, check=False)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        journal = project / "events.jsonl"
        journal.write_text(result.stdout)
        if result.returncode:
            raise RuntimeError(f"Codex exited {result.returncode}\n{result.stderr}\n{result.stdout}")
        events = read_lines(journal)
        session = next(entry["thread_id"] for entry in events if entry["type"] == "thread.started")
        spawned = next(entry["item"]["receiver_thread_ids"][0] for entry in events
                       if entry["type"] == "item.completed"
                       and entry.get("item", {}).get("tool") == "spawn_agent"
                       and entry["item"].get("receiver_thread_ids"))
        hooks = read_lines(project / "hook-events.jsonl")
        assert any(event["event"] == "UserPromptSubmit" and event.get("session_id") == session
                   and not event.get("agent_id") for event in hooks)
        assert any(event["event"] == "SubagentStart" and event.get("session_id") == session
                   and event.get("agent_id") == spawned for event in hooks)
        assert parent_context.is_set(), "UserPromptSubmit context did not reach the fixture"
        assert child.is_set(), "SubagentStart context did not reach the fixture"
        assert any(entry["type"] == "turn.completed" for entry in events)
        print("UserPromptSubmit: native event and context verified")
        print("SubagentStart: native event, context, and matching spawned agent ID verified")
        print("CODEX_NATIVE_HOOKS_NO_SECRETS_PASS")


if __name__ == "__main__":
    main()
