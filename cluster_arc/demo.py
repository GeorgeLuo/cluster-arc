"""Scripted agents that need no model, account or network.

They use the real contract: conversations with memory, progress messages,
decision lines and a shared working directory. The review team needs two
rounds, because its first candidate leaves something out.
"""
import secrets

from .adapters import Adapter, Done
from .records import Hold, directory, load, put


class Demo(Adapter):
    def history_path(self, role, profile, path):
        return str(path)

    def run(self, turn, say):
        handle = turn.session or f"{turn.role}-{secrets.token_hex(4)}"
        path = directory(self.storage / "demo") / (handle + ".json")
        history = load(path) if turn.session else []
        say(f"Reading the request ({len(turn.prompt.split())} words).")
        text = getattr(self, "_" + turn.kind)(turn, history)
        history.append([turn.kind, turn.number])
        put(path, history, change=True)
        words = len(turn.prompt.split())
        return Done(session=handle, profile=turn.profile, text=text, position=len(history),
                    usage={"scope": "delta", "total": {"input": words, "output": len(text.split())}},
                    proof={"turns": len(history)})

    def inspect(self, turn):
        raise Hold("Demo agents leave no evidence to inspect")

    def fork(self, role, session, position, target, new_role):
        handle = f"{new_role}-{secrets.token_hex(4)}"
        copy = directory(target / "adapter" / "demo") / (handle + ".json")
        put(copy, load(self.storage / "demo" / (session + ".json")), mode=0o600)
        return handle, position

    @staticmethod
    def _say(turn, choice, *lines):
        return "\n".join([f"ARC {choice.upper()} {turn.code}", *lines])

    def _step(self, turn, history):
        return self._say(turn, turn.choices[0],
                         f"{turn.role} finished step {turn.number} after {len(history)} earlier turns.")

    def _ask(self, turn, history):
        asked = sum(kind == "ask" for kind, _ in history)
        return (f"This is {turn.role}. I remember {len(history)} earlier turns, {asked} of them "
                f"questions. You asked: {turn.prompt.decode().strip()}")

    def _decision(self, turn, history):
        if "wait" in turn.choices:
            return self._say(turn, "wait", "I will wait for the writer's report.")
        poem = turn.work / "poem.txt"
        lines = poem.read_text().splitlines() if poem.exists() else []
        if turn.role == "arbiter":
            if "approve" in turn.choices and len(lines) == 4:
                return self._say(turn, "approve", "poem.txt has four lines. The goal is met.")
            if lines:
                return self._say(turn, "dispatch", f"poem.txt has {len(lines)} lines and needs four.",
                                 "Add the missing lines and keep the others.")
            return self._say(turn, "dispatch", "Write poem.txt with four lines about the sea.")
        if "candidate" in turn.choices:
            return self._say(turn, "candidate", f"poem.txt is ready with {len(lines)} lines.")
        if "assign" not in turn.choices:
            return self._say(turn, "stop", "A worker stopped.")
        return self._say(turn, "assign", f"ARC TASK writer {turn.code}",
                         "Continue poem.txt. Write two more lines.")

    def _work(self, turn, history):
        poem = turn.work / "poem.txt"
        verses = ["The harbour keeps a lantern lit,", "the tide comes in to look at it.",
                  "By morning both have gone to sea,", "and left the quay to you and me."]
        done = len(poem.read_text().splitlines()) if poem.exists() else 0
        poem.write_text("\n".join(verses[:done + 2]) + "\n")
        return f"Wrote lines {done + 1} and {done + 2} of poem.txt."
