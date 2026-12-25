"""Stand-in for `copilot --acp`: newline-delimited JSON-RPC on stdio, behaviour chosen by prompt words."""

import json
import os
import sys
import time


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def read():
    line = sys.stdin.readline()
    return json.loads(line) if line else None


def chunk(text):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": "s-1",
        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}},
    }})


def prompt_text(params):
    return "".join(block.get("text", "") for block in params["prompt"] if block.get("type") == "text")


def answer_prompt(request_id, text):
    if "NOISE" in text:
        sys.stdout.write("this line is not JSON\n")
        sys.stdout.flush()
    if "FAIL" in text:
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": "model unavailable"}})
        return
    if "PERMISSION" in text:
        send({"jsonrpc": "2.0", "id": "perm-1", "method": "session/request_permission", "params": {
            "sessionId": "s-1",
            "toolCall": {"toolCallId": "t-1", "title": "Run a command", "status": "pending"},
            "options": [
                {"optionId": "a1", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "r1", "name": "Reject once", "kind": "reject_once"},
            ],
        }})
        reply = read()
        chunk("outcome " + json.dumps(reply["result"]["outcome"]))
    elif "ECHO" in text:
        chunk("echo " + text)
    elif "ENV" in text:
        chunk("env " + ",".join(sorted(name for name in os.environ if "TOKEN" in name.upper())))
    elif "PARTIAL" in text:
        chunk(f"pid {os.getpid()}")
        while True:
            time.sleep(1)
    else:
        chunk("Hello")
        chunk(" world")
    send({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "end_turn"}})


def main():
    while True:
        message = read()
        if message is None:
            return
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"sessionId": "s-1"}})
        elif method == "session/prompt":
            answer_prompt(request_id, prompt_text(message["params"]))


if __name__ == "__main__":
    main()
