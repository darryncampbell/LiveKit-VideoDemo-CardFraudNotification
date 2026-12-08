/**
 * Output guardrail: a rule-based check on what the agent is about to say.
 *
 * The prompt tells the model never to ask for card details. This file makes sure
 * it can't: every reply is checked sentence by sentence in the LLM node, before
 * it reaches text-to-speech or the stored transcript. A blocked reply is replaced
 * with SAFE_LINE and a `guardrail_triggered` event (rule name only, never the text)
 * goes to the backend.
 */

export const SAFE_LINE = "Sorry, let me rephrase that. I'll never need your card details.";

// ---------------------------------------------------------------- rules

const SENSITIVE =
  String.raw`(?:full\s+|long\s+|16[- ]digit\s+)?card\s*(?:number|details|digits)` +
  String.raw`|long\s+number\s+on\s+(?:the|your)\s+card` +
  String.raw`|expir(?:y|ation)\s+date` +
  String.raw`|cvv|cvc|cv2|security\s+code` +
  String.raw`|(?:three|four|3|4)[- ]digit\s+code` +
  String.raw`|code\s+(?:on|from)\s+the\s+back` +
  String.raw`|\bpin\b(?:\s+number)?` +
  String.raw`|one[- ]time\s+(?:pass)?code|\botp\b|passcode|verification\s+code|security\s+number` +
  String.raw`|code\s+(?:we|i)\s+(?:just\s+)?sent|code\s+(?:in|from)\s+(?:your|the)\s+(?:text|sms|message)` +
  String.raw`|password` +
  String.raw`|social\s+security(?:\s+number)?|\bssn\b`;

// A request verb followed (within five words) by something sensitive.
const REQUEST =
  String.raw`\b(?:read|tell|give|provide|confirm|verify|enter|type|key\s+in|say|share|send|repeat|spell` +
  String.raw`|need|what(?:'s|\s+is|\s+are)|ask\s+(?:you\s+)?for|let\s+me\s+have)\b`;
const ASKS_FOR_SENSITIVE = new RegExp(REQUEST + String.raw`\W+(?:\w+\W+){0,5}?(?:` + SENSITIVE + ')', 'i');

const ASKS_FOR_TRANSFER = new RegExp(
  String.raw`\b(?:transfer|move|send|wire|deposit)\b\W+(?:\w+\W+){0,3}?(?:money|funds|balance|savings)` +
    String.raw`|\bsafe\s+account\b`,
  'i',
);

// "We'll never ask for...", "please don't share...", "I can't give you..." are statements, not requests.
const NEGATED_REQUEST = new RegExp(
  String.raw`\b(?:never|don't|do\s+not|won't|will\s+not|can't|cannot|can\s+not|not\s+able\s+to|unable\s+to` +
    String.raw`|shouldn't|should\s+not|no\s+need\s+to)\s+(?:\w+\s+)?` +
    String.raw`(?:ask|share|give|need|request|read|say|tell|provide|enter|send|transfer|move|confirm)\w*`,
  'gi',
);

const DIGIT_WORD = '(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)';
const LONG_DIGIT_RUN = /\d(?:[\s\-.]*\d){7,}/; // eight or more digits, spaces allowed
const LONG_DIGIT_WORD_RUN = new RegExp(String.raw`\b${DIGIT_WORD}(?:[\s,\-]+${DIGIT_WORD}){7,}\b`, 'i');

/** Return the name of the rule a piece of text breaks, or null if it's safe to say. */
export function check(text: string): string | null {
  if (LONG_DIGIT_RUN.test(text) || LONG_DIGIT_WORD_RUN.test(text)) {
    return 'long_digit_run';
  }
  const statement = text.replace(NEGATED_REQUEST, ' ');
  if (ASKS_FOR_SENSITIVE.test(statement)) {
    return 'asks_for_card_or_security_details';
  }
  if (ASKS_FOR_TRANSFER.test(statement)) {
    return 'asks_for_money_transfer';
  }
  return null;
}

// ---------------------------------------------------------------- streaming

const SENTENCE_END = /(?<=[.!?])\s+/;

/**
 * Buffers streamed LLM text into sentences and checks each one before it's released.
 *
 * Once a sentence is blocked, the safe line is emitted once and the rest of the reply is dropped.
 */
export class StreamGuard {
  buffer = '';
  triggeredRule: string | null = null;

  *feed(text: string): Generator<string> {
    if (this.triggeredRule) return;
    this.buffer += text;
    const parts = this.buffer.split(SENTENCE_END);
    this.buffer = parts.pop() ?? ''; // last part may be an unfinished sentence
    for (const sentence of parts) {
      yield* this.release(sentence + ' ');
      if (this.triggeredRule) return;
    }
  }

  *flush(): Generator<string> {
    if (this.buffer && !this.triggeredRule) {
      yield* this.release(this.buffer);
    }
    this.buffer = '';
  }

  private *release(sentence: string): Generator<string> {
    const rule = check(sentence);
    if (rule) {
      this.triggeredRule = rule;
      this.buffer = '';
      yield SAFE_LINE;
    } else {
      yield sentence;
    }
  }
}
