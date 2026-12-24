#!/usr/bin/env python3
"""Stands in for `codex app-server`: same messages, no network.

What a turn does is decided by words in its prompt.
"""
import json
import os
import sys
import time
from pathlib import Path

HOME = Path(os.environ["CODEX_HOME"])
LOG = HOME / "calls.jsonl"


def send(**message):
    print(json.dumps(message), flush=True)


def note(method, **params):
    send(method=method, params=params)


def done(thread, status="completed", error=None):
    note("turn/completed", threadId=thread, turn={"id": "t1", "status": status, "error": error})


def say(thread, text):
    item = {"type": "agentMessage", "text": text, "phase": "final_answer", "id": "m"}
    note("item/completed", threadId=thread, item=item)


LIMITS = {
    "limitId": "codex",
    "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 4000000000},
    "secondary": {"usedPercent": 4, "windowDurationMins": 10080, "resetsAt": 4100000000},
}


def turn(thread, prompt):
    note("item/completed", threadId="another", item={"type": "agentMessage", "text": "NOISE"})
    if "limit" in prompt:
        note("account/rateLimits/updated", rateLimits=LIMITS)
        done(thread, "failed", {"message": "used up", "codexErrorInfo": "usageLimitExceeded"})
    elif "netdown" in prompt:
        info = {"responseStreamDisconnected": {"httpStatusCode": None}}
        done(thread, "failed", {"message": "no net", "codexErrorInfo": info})
    elif "die" in prompt:
        sys.exit(3)
    elif "hang" in prompt:
        pass
    elif "choose" in prompt:
        question = {"id": "q", "question": "Which?", "options": [{"label": "Red"}, {"label": "Blue"}]}
        send(id=900, method="item/tool/requestUserInput", params={"threadId": thread, "questions": [question]})
    else:
        command = {"type": "commandExecution", "command": "/bin/zsh -lc 'ls'", "id": "c"}
        note("item/started", threadId=thread, item=command)
        note("item/agentMessage/delta", threadId=thread, delta="he")
        note("thread/tokenUsage/updated", threadId=thread, tokenUsage={"last": {"totalTokens": 77}})
        say(thread, "answer")
        done(thread)


current = None
for line in sys.stdin:
    message = json.loads(line)
    with LOG.open("a") as out:
        out.write(json.dumps(message) + "\n")
    method, number, params = message.get("method"), message.get("id"), message.get("params") or {}
    if method is None:  # our question was answered
        say(current, message["result"]["answers"]["q"]["answers"][0])
        done(current)
    elif method == "initialized":
        continue
    elif method == "model/list":
        names = ["gpt-6.3-astra", "gpt-6.10-astra", "gpt-6-luna", "gpt-5.6-luna"]
        send(id=number, result={"data": [{"model": n} for n in names], "nextCursor": None})
    elif method == "account/rateLimits/read":
        send(id=number, result={"rateLimits": LIMITS})
    elif method in ("thread/start", "thread/fork"):
        current = f"thread-{time.time_ns()}"
        (HOME / current).touch()
        send(id=number, result={"thread": {"id": current}})
    elif method == "thread/resume":
        current = params["threadId"]
        if (HOME / current).exists():
            send(id=number, result={"thread": {"id": current}})
        else:
            send(id=number, error={"message": f"no rollout found for thread id {current}"})
    elif method == "turn/start":
        send(id=number, result={"turn": {"id": "t1"}})
        turn(current, params["input"][0]["text"])
    elif method == "turn/interrupt":
        send(id=number, result={})
        done(current, "interrupted")
    elif method == "turn/steer":
        send(id=number, result={})
        note("item/completed", threadId=current, item={"type": "userMessage", "clientId": params["clientUserMessageId"]})
        say(current, "steered: " + params["input"][0]["text"])
        done(current)
    else:
        send(id=number, result={})
