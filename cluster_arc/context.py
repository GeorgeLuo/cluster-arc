"""Durable targeted messages. Mutations run under the host's transition lock."""
import re
import secrets

from .records import canonical, digest, directory, load, now, put, require


def _text(value, limit):
    require(isinstance(value, str) and value.strip() and "\0" not in value
            and len(value.encode()) <= limit, "Missing or oversized context text")


def _target(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value),
            "Invalid context target")


def _reference(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value),
            "Invalid context reference")


def check_delivery(target, key, delivery):
    require(isinstance(delivery, dict) and set(delivery) == {"delivery", "items"}
            and delivery["delivery"] == digest([target, key])
            and isinstance(delivery["items"], list), "Context delivery mismatch")
    seen = set()
    for item in delivery["items"]:
        require(isinstance(item, dict) and set(item) == {"id", "text"}, "Invalid context item")
        _reference(item["id"])
        _text(item["text"], 2048)
        require(item["id"] not in seen, "Duplicate context item")
        seen.add(item["id"])
    return seen


def receipts(ledger, identify):
    """Only committed result events can make an evidence record effective."""
    key = None
    for event, _ in ledger.events():
        kind, data = event["kind"], event["data"]
        if kind == "intent":
            key = data["id"]
        elif key and kind not in ("pause", "resume"):
            result = identify(kind, data)
            if result:
                yield key, *result
            key = None


class Context:
    """Private, immutable items, frozen deliveries and evidence of resolution.

    The host supplies a callable returning accepted (activation, target, return
    digest) triples. It must authenticate each return before committing it.
    """

    def __init__(self, root, accepted):
        self.root = root / "context"
        self.accepted = accepted

    def _folder(self, name):
        for folder in (self.root, self.root / name):
            directory(folder)
            require(not folder.stat().st_mode & 0o077, "Context must be private")
        return folder

    def _path(self, name, key):
        path = self.root / name / (key + ".json")
        require(path.resolve() == path, "Unsafe context path")
        return path

    def _save(self, name, key, data):
        self._folder(name)
        put(self._path(name, key), data)

    def add(self, target, text, *, timing=None):
        _target(target)
        _text(text, 2048)
        item = dict(id=secrets.token_hex(16), target=target, text=text, created=now())
        if timing is not None:
            item["timing"] = timing
        self._save("items", item["id"], item)
        return item

    def _closed(self):
        if not (self.root / "resolutions").exists():
            return {}
        result = {}
        for key, target, response in self.accepted():
            path = self._path("resolutions", digest([target, key, response]))
            if path.exists():
                record = load(path)
                require(record["response"] == response, "Resolution receipt changed")
                for item in self.validate(target, key, record["resolution"]):
                    result.setdefault(item["id"], dict(source="recipient", response=response,
                                                       evidence=item["evidence"]))
        return result

    def items(self, target=None, *, history=False):
        if target is not None:
            _target(target)
        closed = self._closed()
        items = []
        folder = self.root / "items"
        if not folder.exists():
            return items
        require(folder.resolve() == folder and folder.is_dir(), "Invalid context folder")
        for path in folder.glob("*.json"):
            item = load(path)
            _reference(item["id"])
            require(path.stem == item["id"], "Context item changed")
            if target is not None and item["target"] != target:
                continue
            manual = self._path("cleared", item["id"])
            resolution = load(manual) if manual.exists() else closed.get(item["id"])
            if history or resolution is None:
                items.append(dict(item, resolution=resolution))
        return sorted(items, key=lambda item: (item["created"], item["id"]))

    def clear(self, item_id, reason):
        _reference(item_id)
        _text(reason, 1024)
        require(any(item["id"] == item_id for item in self.items()), "No open item with this ID")
        entry = dict(source="operator", evidence=reason, at=now())
        self._save("cleared", item_id, entry)
        return dict(id=item_id, resolution=entry)

    def prepared(self, target, key):
        token = digest([target, key])
        path = self._path("deliveries", token)
        if not path.exists():
            return None
        record = load(path)
        require(record["target"] == target and record["key"] == key, "Wrong activation")
        check_delivery(target, key, record["context"])
        return record

    def prepare(self, target, key, render=None):
        """Freeze once, including empty deliveries. Never append to a prepared prompt."""
        _target(target)
        _text(key, 256)
        previous = self.prepared(target, key)
        if previous is not None:
            return previous
        items = [{"id": item["id"], "text": item["text"]} for item in self.items(target)]
        context = dict(delivery=digest([target, key]), items=items)
        require(len(canonical(context)) <= 32 << 10, "Too much pending context for one activation")
        message = render(context) if render else None
        record = dict(target=target, key=key, context=context, message=message)
        self._save("deliveries", context["delivery"], record)
        return record

    def validate(self, target, key, resolution):
        record = self.prepared(target, key)
        require(record is not None, "No delivery for this activation")
        delivery = record["context"]
        allowed = check_delivery(target, key, delivery)
        require(isinstance(resolution, dict) and set(resolution) == {"delivery", "items"}
                and resolution["delivery"] == delivery["delivery"]
                and isinstance(resolution["items"], list) and resolution["items"],
                "Invalid context resolution")
        for item in resolution["items"]:
            require(isinstance(item, dict) and set(item) == {"id", "evidence"},
                    "Invalid context evidence")
            _reference(item["id"])
            require(item["id"] in allowed, "Item not delivered in this activation")
            _text(item["evidence"], 1024)
            require(len(item["evidence"].split()) >= 3, "Give specific evidence of resolution")
            allowed.remove(item["id"])
        return resolution["items"]

    def stage(self, target, key, response, resolution):
        """A claim becomes effective only with its matching committed return."""
        self.validate(target, key, resolution)
        self._save("resolutions", digest([target, key, response]),
                   dict(response=response, resolution=resolution))
