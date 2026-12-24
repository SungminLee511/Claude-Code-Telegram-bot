"""Workers: runs of any model, in the background, for an orchestrator.

With `/orchestrator on`, the model in the chat keeps talking to the user and
hands the work to others with the `worker` command (in this repo's root). It is
a plain command so that every program can be the orchestrator.

Each worker is a process of its own with a folder `data/workers_<bot>/<name>/`:

* `state.json`: model, folder, status, session
* `log.txt`: its steps, as they happen
* `inbox/`: messages for it (`worker tell`)
* `result.md`: its last answer

When one ends, it wakes the bot with its answer. It outlives a restart of the
bot; one that died without a word is reported when the bot starts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[2]
MAX_AT_ONCE = 4  # of all bots together; this Mac has 8 GB of memory
WAKE_CHARS = 8000
RECONNECT_TRIES = 120
RECONNECT_WAIT_SECONDS = 30
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
_MODULE = "src.engines.workers"

ORCHESTRATOR_TEXT = """

# You are the orchestrator

The user talks with you, live. Other models do the work. Keep your own turns \
short, so that you are free when the user writes: do not do long work yourself, \
give it to workers. Quick lookups and small questions you handle yourself.

The command is `{repo}/worker`:

```bash
worker start NAME --model MODEL [--effort low|medium|high|xhigh|max] --cwd DIR <<'EOF'
the task
EOF
worker list                    # all workers and what they are at
worker show NAME               # state, last steps, last answer
worker tell NAME <<'EOF' ...   # correct a running worker, or give a finished one more to do
worker stop NAME               # stop it; `tell` lets it go on
worker remove NAME             # forget a finished one
```

- Models: Claude: {claude}. GPT: {gpt}. Choose what fits the task and follow \
the user's wishes. A second opinion from the other company's model is worth it \
for risky work.
- A worker knows nothing of this chat. Its task must stand alone: goal, \
folders, what is known, limits the user set, how to check, what to report.
- At most {most} at once, those of other bots included. Two workers must never edit the same folder at the same \
time: give each its own folder, branch or git worktree.
- `start` and `tell` return at once. Then tell the user in a line or two who does \
what, and end your turn. You are woken with the answer when a worker finishes: no \
waiting, no polling, no wake_after for that.
- When woken: check the result before you believe it, then correct the worker, \
start the next one, or report to the user.
- Workers have full access, like you. What needs the user's yes still needs it: \
ask the user yourself, and tell workers what they may not do.
"""

WORKER_TEXT = """

# You are a worker

You are "{name}", working in the background for an orchestrator model, which \
talks with the user. Your last message goes to the orchestrator, not to the user: \
say what you did, what you checked and how, and what is open. You cannot ask \
questions while you work; if a decision is needed, stop and put it in your last \
message. All the user's rules above hold, except these: never set wakes, never use \
the outbox, never restart a bot, never start other workers. Wait for your own \
commands to finish before you end.
"""


class WorkerError(Exception):
    """Something the caller should be told in one line."""


# --- on disk -----------------------------------------------------------------


def root(bot: str) -> Path:
    return REPO / "data" / f"workers_{bot}"


def read(folder: Path) -> Dict[str, Any]:
    try:
        state = json.loads((folder / "state.json").read_text())
    except (OSError, ValueError) as exc:
        raise WorkerError(f"there is no worker called {folder.name}") from exc
    # The process fills in its pid once it runs.
    starting = not state.get("pid") and time.time() - state["started"] < 60
    if state["status"] == "working" and not starting and not _alive(state["pid"]):
        # It may have finished between the two looks.
        state = json.loads((folder / "state.json").read_text())
        if state["status"] == "working":
            state["status"] = "died"
    return state


def write(folder: Path, state: Dict[str, Any]) -> None:
    _put(folder / "state.json", json.dumps(state, indent=1))


def _put(path: Path, text: str) -> None:
    fresh = path.with_name(f".{path.name}.tmp")
    fresh.write_text(text)
    os.replace(fresh, path)


def _alive(pid: Optional[int]) -> bool:
    """Whether this pid is (still) a worker; numbers are used again."""
    if not pid:
        return False
    answer = subprocess.run(
        ["ps", "-ww", "-o", "args=", "-p", str(pid)], capture_output=True, text=True
    )
    return _MODULE in answer.stdout


def everyone(bot: str) -> List[Dict[str, Any]]:
    states = []
    for path in sorted(root(bot).glob("*/state.json")):
        try:
            states.append(read(path.parent))
        except (WorkerError, OSError, ValueError, KeyError):
            continue
    return states


def is_on(bot: str) -> bool:
    return (REPO / "data" / f"orchestrator_{bot}").exists()


def switch(bot: str, on: bool) -> None:
    path = REPO / "data" / f"orchestrator_{bot}"
    if on:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    else:
        path.unlink(missing_ok=True)


def extra_instructions(config: Any) -> str:
    """What to add to the instructions of a session of this bot."""
    name = os.environ.get("TGBOT_WORKER")
    if name:
        return WORKER_TEXT.format(name=name)
    bot = getattr(config, "bot_id", None)
    if not isinstance(bot, str) or not is_on(bot):
        return ""
    from ..bot.utils.models import CHOICES, GPT_CHOICES

    gpt = GPT_CHOICES if getattr(config, "codex_cli_path", None) else ()
    return ORCHESTRATOR_TEXT.format(
        repo=REPO,
        claude=", ".join(c.alias for c in CHOICES),
        gpt=", ".join(c.alias for c in gpt) or "not available",
        most=MAX_AT_ONCE,
    )


def _ago(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def banner(bot: str) -> Optional[str]:
    """`👷 api-fix (sol, 3m), tests (opus, 1m)`, while any is at work."""
    if not root(bot).is_dir():
        return None
    now = time.time()
    busy = [
        f"{s['name']} ({s['model']}, {_ago(now - s['started'])})"
        for s in everyone(bot)
        if s["status"] == "working"
    ]
    return f"👷 {', '.join(busy)}" if busy else None


def send_wake(bot: str, chat_id: int, text: str) -> None:
    folder = Path(os.environ.get("INJECT_DIR", "/tmp/claude_inject")) / bot
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}-worker"
    _put(folder / f"{name}.json", json.dumps({"chat_id": chat_id, "text": text}))


def report_dead(bot: str) -> None:
    """When the bot starts: say which workers ended without a word."""
    for state in everyone(bot):
        if state["status"] != "died":
            continue
        state["status"] = "lost"  # so that it is said once
        write(root(bot) / state["name"], state)
        send_wake(
            bot,
            state["chat_id"],
            f"Worker {state['name']} died\n\n[Automatic wake.] It stopped without an "
            "answer, probably because the Mac was restarted. Look at "
            f"`worker show {state['name']}`; `worker tell` lets it go on.",
        )


# --- the command ---------------------------------------------------------------


def _launch(bot: str, state: Dict[str, Any]) -> None:
    folder = root(bot) / state["name"]
    # Of all bots together: they share the computer.
    bots = [p.name[len("workers_") :] for p in (REPO / "data").glob("workers_*")]
    busy = [s for b in bots for s in everyone(b) if s["status"] == "working"]
    if len(busy) >= MAX_AT_ONCE:
        raise WorkerError(
            f"{len(busy)} workers are busy, the most allowed; wait for one to finish"
        )
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDECODE")}
    env["TGBOT_WORKER"] = state["name"]
    state.update(status="working", started=time.time(), pid=None)
    write(folder, state)
    with open(folder / "process.log", "a") as log:
        subprocess.Popen(
            [sys.executable, "-m", _MODULE, "--bot", bot, "_run", state["name"]],
            cwd=REPO,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,  # outlives the turn and the bot
        )


def _post(folder: Path, text: str) -> None:
    (folder / "inbox").mkdir(exist_ok=True)
    _put(folder / "inbox" / f"{time.time_ns()}.txt", text)


def _text_given() -> str:
    text = "" if sys.stdin.isatty() else sys.stdin.read().strip()
    if not text:
        raise WorkerError("give the text on standard input: <<'EOF' … EOF")
    return text


def start(bot: str, args: Any, chat_id: int) -> str:
    from ..bot.utils import models

    if not _NAME.match(args.name):
        raise WorkerError("a name is a-z, 0-9, - and _, at most 31 characters")
    if models.resolve(args.model) is None and not models.is_wellformed(args.model):
        raise WorkerError(f"unknown model {args.model}")
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise WorkerError(f"there is no folder {cwd}")
    task, folder = _text_given(), root(bot) / args.name
    if folder.exists():
        raise WorkerError(f"{args.name} exists already; use `tell`, or another name")
    folder.mkdir(parents=True)
    root(bot).chmod(0o700)
    _post(folder, task)
    state = {
        "name": args.name,
        "model": args.model,
        "effort": args.effort,
        "cwd": str(cwd),
        "chat_id": chat_id,
        "session": None,
        "task": task[:300],
    }
    try:
        _launch(bot, state)
    except WorkerError:
        shutil.rmtree(folder)
        raise
    return f"{args.name} started ({args.model})"


def tell(bot: str, name: str) -> str:
    folder = root(bot) / name
    state = read(folder)
    _post(folder, _text_given())
    # A worker that is just ending looks into its inbox once more before it
    # does; if it had looked already, it is started again here.
    for _ in range(3):
        state = read(folder)
        if state["status"] != "working":
            _launch(bot, state)
            return f"{name} goes on with it"
        time.sleep(1)
    return f"{name} is working and gets it at its next step"


def stop(bot: str, name: str) -> str:
    folder = root(bot) / name
    state = read(folder)
    if state["status"] != "working":
        return f"{name} is not working ({state['status']})"
    for _ in range(20):  # only just started
        if state["pid"]:
            break
        time.sleep(0.5)
        state = read(folder)
    if not state["pid"]:
        raise WorkerError(f"{name} does not start; see {folder}/process.log")
    os.kill(state["pid"], signal.SIGTERM)
    for _ in range(40):
        time.sleep(0.5)
        state = read(folder)
        if state["status"] != "working":
            return f"{name} stopped"
    os.killpg(state["pid"], signal.SIGKILL)
    state["status"] = "stopped"
    write(folder, state)
    return f"{name} did not stop by itself and was killed"


def describe(state: Dict[str, Any]) -> str:
    end = time.time() if state["status"] == "working" else state.get("ended")
    took = f", {_ago(end - state['started'])}" if end else ""
    first = state["task"].splitlines()[0][:80]
    return f"{state['name']}: {state['status']}{took} | {state['model']} | {first}"


def show(bot: str, name: str) -> str:
    folder = root(bot) / name
    state = read(folder)
    parts = [describe(state), f"folder: {state['cwd']}", f"files: {folder}"]
    for file, title, last in (("log.txt", "Last steps", 2500), ("result.md", "Last answer", 6000)):
        if (folder / file).exists():
            parts.append(f"\n{title}:\n{(folder / file).read_text()[-last:]}")
    return "\n".join(parts)


# --- the worker's own process -------------------------------------------------


class _Run:
    def __init__(self, bot: str, name: str, manager: Any) -> None:
        self.bot, self.folder, self.manager = bot, root(bot) / name, manager
        self.stop = asyncio.Event()

    def log(self, text: str) -> None:
        with open(self.folder / "log.txt", "a") as out:
            out.write(f"{time.strftime('%H:%M:%S')} {text}\n")

    async def _step(self, update: Any) -> None:
        for call in update.tool_calls or []:
            about = " ".join(str(v) for v in (call.get("input") or {}).values())
            self.log(f"[{call.get('name')}] {' '.join(about.split())[:200]}")
        if update.type == "assistant" and update.content:
            self.log(update.content[:1000])

    def _mail(self) -> List[Path]:
        return sorted((self.folder / "inbox").glob("*.txt"))

    def _take_mail(self) -> str:
        texts = []
        for path in self._mail():
            texts.append(path.read_text())
            path.unlink()
        return "\n\n".join(texts)

    async def _deliver(self, steering: Any) -> None:
        """Pass on what arrives while a turn is running."""
        while True:
            await asyncio.sleep(1)
            for path in self._mail():
                seen = await steering.send(path.read_text())
                # Not taken: it stays, and becomes the next turn.
                if seen is not None and await seen:
                    path.unlink()
                    self.log("(message from the orchestrator taken in)")

    async def _turn(self, state: Dict[str, Any], prompt: str) -> Any:
        from ..claude.steering import Steering

        steering = Steering()
        post = asyncio.ensure_future(self._deliver(steering))
        try:
            return await self.manager.execute_command(
                prompt=prompt,
                working_directory=Path(state["cwd"]),
                session_id=state["session"],
                continue_session=bool(state["session"]),
                model=state["model"],
                effort=state["effort"],
                stream_callback=self._step,
                interrupt_event=self.stop,
                steering=steering,
            )
        finally:
            post.cancel()

    async def work(self) -> None:
        """Turns until nothing is left to do, then the wake."""
        state = json.loads((self.folder / "state.json").read_text())
        state["pid"] = os.getpid()
        write(self.folder, state)
        first = f"[worker {state['name']}] " if not state["session"] else ""
        prompt = first + (self._take_mail() or "Go on where you stopped.")
        lost, status, answer = 0, "failed", ""
        while True:
            try:
                response = await self._turn(state, prompt)
            except Exception as exc:
                state["session"] = getattr(exc, "session_id", None) or state["session"]
                answer = f"⚠️ {type(exc).__name__}: {exc}"
                break
            state["session"] = response.session_id or state["session"]
            answer = response.content or "(no answer)"
            if response.interrupted or self.stop.is_set():
                status = "stopped"
                break
            if response.connection_lost and lost < RECONNECT_TRIES:
                lost += 1
                self.log("(connection lost, trying again)")
                try:
                    await asyncio.wait_for(self.stop.wait(), RECONNECT_WAIT_SECONDS)
                    status = "stopped"
                    break
                except asyncio.TimeoutError:
                    pass
                if state["session"]:
                    prompt = "The connection was lost. Go on where you stopped."
                continue
            if response.is_error or response.limit_hit:
                break
            prompt = self._take_mail()
            if not prompt:
                status = "done"
                break
        _put(self.folder / "result.md", answer)
        state.update(status=status, ended=time.time())
        write(self.folder, state)
        if status != "stopped":  # the orchestrator did that itself
            self._wake(state, answer)

    def _wake(self, state: Dict[str, Any], answer: str) -> None:
        name = state["name"]
        if len(answer) > WAKE_CHARS:
            answer = (
                f"(shortened; all of it is in {self.folder}/result.md)\n"
                + answer[-WAKE_CHARS:]
            )
        others = [s["name"] for s in everyone(self.bot) if s["status"] == "working"]
        send_wake(
            self.bot,
            state["chat_id"],
            f"Worker {name}: {state['status']}\n\n[Automatic wake, not from the user.] "
            f"{describe(state)}\nStill working: {', '.join(others) or 'nobody'}\n"
            "Check the result, then go on: correct it, start what comes next, or "
            f"report to the user.\n\n<answer from=\"{name}\">\n{answer}\n</answer>",
        )


def _manager(config: Any, folder: Path) -> Any:
    from ..claude.sdk_integration import ClaudeSDKManager
    from .setup import build

    return build(config, ClaudeSDKManager(config), data_dir=folder)


async def _run(bot: str, name: str, config: Any) -> None:
    run = _Run(bot, name, _manager(config, root(bot) / name))
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, run.stop.set)
    await run.work()


def main() -> None:
    parser = argparse.ArgumentParser(prog="worker")
    parser.add_argument("--bot", default=os.environ.get("BOT_ID"))
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("start")
    new.add_argument("name")
    new.add_argument("--model", required=True)
    new.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    new.add_argument("--cwd", required=True)
    commands.add_parser("list")
    for command in ("show", "tell", "stop", "remove", "_run"):
        commands.add_parser(command).add_argument("name")
    args = parser.parse_args()
    try:
        if not args.bot:
            raise WorkerError("which bot? set BOT_ID")
        if args.command != "_run" and os.environ.get("TGBOT_WORKER"):
            raise WorkerError("a worker cannot manage workers")
        if not _NAME.match(getattr(args, "name", "x")):
            raise WorkerError("bad name")
        env_file = REPO / (f"{args.bot}.env" if args.bot != "main" else ".env")
        if not env_file.exists():
            raise WorkerError(f"{args.bot} does not run from this copy")
        if args.command == "_run":
            from ..config.loader import load_config

            config = load_config(config_file=env_file)
            # A wake set in spite of the rules must not reach anybody's chat.
            os.environ["BOT_ID"] = "no-bot"
            asyncio.run(_run(args.bot, args.name, config))
        elif args.command == "start":
            users = re.search(r"^ALLOWED_USERS=(\d+)", env_file.read_text(), re.M)
            if not users:
                raise WorkerError("no ALLOWED_USERS")
            print(start(args.bot, args, int(users.group(1))))
        elif args.command == "list":
            print("\n".join(map(describe, everyone(args.bot))) or "no workers")
        elif args.command == "show":
            print(show(args.bot, args.name))
        elif args.command == "tell":
            print(tell(args.bot, args.name))
        elif args.command == "stop":
            print(stop(args.bot, args.name))
        elif args.command == "remove":
            if read(root(args.bot) / args.name)["status"] == "working":
                raise WorkerError("it is working; stop it first")
            shutil.rmtree(root(args.bot) / args.name)
            print(f"{args.name} removed")
    except WorkerError as exc:
        sys.exit(f"worker: {exc}")


if __name__ == "__main__":
    main()
