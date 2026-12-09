import threading

CUT_NOTE = (
    "[whyred: output cut here because the log byte budget is used up. "
    "Do not call more tools; answer now with the evidence you have.]"
)
STOP_MESSAGE = (
    "[whyred: the log byte budget is used up, so this tool returned nothing. "
    "Do not call more tools; answer now with the evidence you have, and lower your confidence if it is incomplete.]"
)


class LogBudget:
    """How many bytes of tool output the agent may still read. One budget is shared by every tool call."""

    def __init__(self, max_bytes: int):
        if max_bytes <= 0:
            raise ValueError(f"max_bytes must be above 0, not {max_bytes}")
        self.max_bytes = max_bytes
        self._used = 0
        # Strands runs tool calls at the same time, in threads, so spend() must not race.
        self._lock = threading.Lock()

    @property
    def used(self) -> int:
        return self._used

    @property
    def remaining(self) -> int:
        return self.max_bytes - self._used

    def spend(self, text: str) -> str:
        """Charge `text` (UTF-8 bytes) and return what the agent may see: all of it, a cut copy, or a stop message."""
        kept, note = self.take(text)
        return "\n".join(part for part in (kept, note) if part)

    def take(self, text: str) -> tuple[str, str | None]:
        """Charge `text` like spend(), but return the part that fits and whyred's note (CUT_NOTE, STOP_MESSAGE) apart."""
        with self._lock:
            remaining = self.max_bytes - self._used
            if remaining <= 0:
                return "", STOP_MESSAGE

            size = len(text.encode("utf-8"))
            if size <= remaining:
                self._used += size
                return text, None

            self._used = self.max_bytes
            return _cut_to_bytes(text, remaining), CUT_NOTE


def _cut_to_bytes(text: str, max_bytes: int) -> str:
    kept = text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    last_line_end = kept.rfind("\n")
    return kept[:last_line_end] if last_line_end > 0 else kept
