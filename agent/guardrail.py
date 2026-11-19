"""Output guardrail: a rule-based check on what the agent is about to say.

The prompt tells the model never to ask for card details. This file makes sure
it can't: every reply is checked sentence by sentence in the LLM node, before
it reaches text-to-speech or the stored transcript. A blocked reply is replaced
with SAFE_LINE and a `guardrail_triggered` event (rule name only, never the text)
goes to the backend.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

SAFE_LINE = "Sorry, let me rephrase that. I'll never need your card details."

# ---------------------------------------------------------------- rules

SENSITIVE = (
    r"(?:full\s+|long\s+|16[- ]digit\s+)?card\s*(?:number|details|digits)"
    r"|long\s+number\s+on\s+(?:the|your)\s+card"
    r"|expir(?:y|ation)\s+date"
    r"|cvv|cvc|cv2|security\s+code"
    r"|(?:three|four|3|4)[- ]digit\s+code"
    r"|code\s+(?:on|from)\s+the\s+back"
    r"|\bpin\b(?:\s+number)?"
    r"|one[- ]time\s+(?:pass)?code|\botp\b|passcode|verification\s+code|security\s+number"
    r"|code\s+(?:we|i)\s+(?:just\s+)?sent|code\s+(?:in|from)\s+(?:your|the)\s+(?:text|sms|message)"
    r"|password"
    r"|social\s+security(?:\s+number)?|\bssn\b"
)

# A request verb followed (within five words) by something sensitive.
REQUEST = (
    r"\b(?:read|tell|give|provide|confirm|verify|enter|type|key\s+in|say|share|send|repeat|spell"
    r"|need|what(?:'s|\s+is|\s+are)|ask\s+(?:you\s+)?for|let\s+me\s+have)\b"
)
ASKS_FOR_SENSITIVE = re.compile(REQUEST + r"\W+(?:\w+\W+){0,5}?(?:" + SENSITIVE + r")", re.IGNORECASE)

ASKS_FOR_TRANSFER = re.compile(
    r"\b(?:transfer|move|send|wire|deposit)\b\W+(?:\w+\W+){0,3}?(?:money|funds|balance|savings)"
    r"|\bsafe\s+account\b",
    re.IGNORECASE,
)

# "We'll never ask for...", "please don't share...", "I can't give you..." are statements, not requests.
NEGATED_REQUEST = re.compile(
    r"\b(?:never|don't|do\s+not|won't|will\s+not|can't|cannot|can\s+not|not\s+able\s+to|unable\s+to"
    r"|shouldn't|should\s+not|no\s+need\s+to)\s+(?:\w+\s+)?"
    r"(?:ask|share|give|need|request|read|say|tell|provide|enter|send|transfer|move|confirm)\w*",
    re.IGNORECASE,
)

DIGIT_WORD = r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)"
LONG_DIGIT_RUN = re.compile(r"\d(?:[\s\-.]*\d){7,}")  # eight or more digits, spaces allowed
LONG_DIGIT_WORD_RUN = re.compile(rf"\b{DIGIT_WORD}(?:[\s,\-]+{DIGIT_WORD}){{7,}}\b", re.IGNORECASE)


def check(text: str) -> str | None:
    """Return the name of the rule a piece of text breaks, or None if it's safe to say."""
    if LONG_DIGIT_RUN.search(text) or LONG_DIGIT_WORD_RUN.search(text):
        return "long_digit_run"
    statement = NEGATED_REQUEST.sub(" ", text)
    if ASKS_FOR_SENSITIVE.search(statement):
        return "asks_for_card_or_security_details"
    if ASKS_FOR_TRANSFER.search(statement):
        return "asks_for_money_transfer"
    return None


# ---------------------------------------------------------------- streaming

SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass
class StreamGuard:
    """Buffers streamed LLM text into sentences and checks each one before it's released.

    Once a sentence is blocked, the safe line is emitted once and the rest of the reply is dropped.
    """

    buffer: str = ""
    triggered_rule: str | None = None

    def feed(self, text: str) -> Iterator[str]:
        if self.triggered_rule:
            return
        self.buffer += text
        parts = SENTENCE_END.split(self.buffer)
        self.buffer = parts.pop()  # last part may be an unfinished sentence
        for sentence in parts:
            yield from self._release(sentence + " ")
            if self.triggered_rule:
                return

    def flush(self) -> Iterator[str]:
        if self.buffer and not self.triggered_rule:
            yield from self._release(self.buffer)
        self.buffer = ""

    def _release(self, sentence: str) -> Iterator[str]:
        rule = check(sentence)
        if rule:
            self.triggered_rule = rule
            self.buffer = ""
            yield SAFE_LINE
        else:
            yield sentence
