"""What the server keeps in memory: conversations and today's spend."""
import copy
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date

from ..llm import RAW_BLOCKS


@dataclass
class Conversation:
    db_id: str
    model: tuple                       # (provider, model) that produced the history
    messages: list = field(default_factory=list)
    evidence: dict = field(default_factory=dict)


class Conversations:
    """Oldest are dropped first. Restarting the server forgets them all."""

    def __init__(self, max_size: int = 200):
        self._items: OrderedDict[str, Conversation] = OrderedDict()
        self._max = max_size
        self._lock = threading.Lock()

    def load(self, cid: str | None, db_id: str, model: tuple) -> tuple[list | None, dict | None]:
        """A private copy, so a failed run can't damage the stored one."""
        with self._lock:
            c = self._items.get(cid) if cid else None
            if c is None or c.db_id != db_id:
                return None, None
            messages, evidence = copy.deepcopy(c.messages), dict(c.evidence)
        if c.model != model:   # another model can't read these
            for m in messages:
                m.pop(RAW_BLOCKS, None)
        return messages, evidence

    def save(self, cid: str | None, conversation: Conversation) -> str:
        with self._lock:
            if cid not in self._items or self._items[cid].db_id != conversation.db_id:
                cid = secrets.token_urlsafe(18)
            self._items[cid] = conversation
            self._items.move_to_end(cid)
            while len(self._items) > self._max:
                self._items.popitem(last=False)
            return cid


class DailyBudget:
    """
    Caps what visitors can spend on the server's own API key per day. The
    run's maximum is reserved up front and settled afterwards, so parallel
    runs can't slip past the cap together. 0 means no cap. In memory and per
    process: a restart resets it, so also set a limit with your provider.
    """

    def __init__(self, cap_usd: float):
        self.cap = cap_usd
        self._spent, self._day = 0.0, date.today()
        self._lock = threading.Lock()

    def reserve(self, amount: float) -> bool:
        with self._lock:
            if date.today() != self._day:
                self._spent, self._day = 0.0, date.today()
            if self.cap and self._spent + amount > self.cap:
                return False
            self._spent += amount
            return True

    def settle(self, reserved: float, actual: float) -> None:
        with self._lock:
            self._spent = max(0.0, self._spent + actual - reserved)
