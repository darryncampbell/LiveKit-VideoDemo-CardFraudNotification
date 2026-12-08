import { describe, expect, it } from 'vitest';
import { SAFE_LINE, StreamGuard, check } from '../src/guardrail.ts';
import { cardholderDisclosures, introScript, voicemailScript } from '../src/prompts.ts';

const BLOCKED: [string, string][] = [
  // asks for card details
  ['Could you read me your full card number?', 'asks_for_card_or_security_details'],
  ["What's the CVV on the back of your card?", 'asks_for_card_or_security_details'],
  ['Please tell me the three-digit code on the back.', 'asks_for_card_or_security_details'],
  ['Can you confirm your PIN for me?', 'asks_for_card_or_security_details'],
  ["I'll just need the expiry date to verify you.", 'asks_for_card_or_security_details'],
  ['Please read back the one-time code we just sent.', 'asks_for_card_or_security_details'],
  ['Can you give me the verification code from your text message?', 'asks_for_card_or_security_details'],
  ['What is your online banking password?', 'asks_for_card_or_security_details'],
  ["To confirm your identity, what's your Social Security number?", 'asks_for_card_or_security_details'],
  ["Don't worry, just read me the card number.", 'asks_for_card_or_security_details'],
  // asks for a money transfer
  ['To keep it safe, please transfer your money to a new account.', 'asks_for_money_transfer'],
  ['We can move your savings into a safe account.', 'asks_for_money_transfer'],
  // long digit runs
  ['Your card number is 4111 1111 1111 1111.', 'long_digit_run'],
  ['The code is 12345678.', 'long_digit_run'],
  ["That's four one one one, one one one one, two two.", 'long_digit_run'],
];

const ALLOWED = [
  'There was a charge of $1,249.00 at GadgetHub, today at 2:14 PM.',
  'It was an online purchase made in San Jose.',
  'This is about your card ending in 4, 4, 7, 1.',
  "That's your card ending four, four, seven, one.",
  'Did you make this purchase?',
  "If it's easier, press 1 for yes or 2 for no on your keypad.",
  'Please call the number on the back of your card.',
  "I'll never need your card details.",
  "We will never ask for your full card number, PIN or any codes, so please don't share them.",
  "I'm not able to give you the card number, and I don't have it.",
  "Please don't read out your card number. I don't need it.",
  'Your card is now unfrozen, so you can retry your purchase.',
  "We've sent a notification to your banking app. Tap it and confirm it's you.",
  'There were three purchases: $1.00, $2.49 and $1,249.00.',
  'It was on Tuesday, November 17 at 9:05 AM.',
  SAFE_LINE,
  introScript('Darryn'),
  cardholderDisclosures('Darryn'),
  voicemailScript('Darryn'),
];

describe('guardrail', () => {
  it.each(BLOCKED)('blocks %j', (text, rule) => {
    expect(check(text)).toBe(rule);
  });

  it.each(ALLOWED)('allows %j', (text) => {
    expect(check(text)).toBeNull();
  });

  it('blocks mid-reply and drops the rest', () => {
    const guard = new StreamGuard();
    const chunks = ['Thanks for confirming. ', 'Now, could you re', 'ad me your card num', 'ber? And then the PIN.'];
    const out = [...chunks.flatMap((c) => [...guard.feed(c)]), ...guard.flush()];
    expect(out).toEqual(['Thanks for confirming. ', SAFE_LINE]);
    expect(guard.triggeredRule).toBe('asks_for_card_or_security_details');
  });

  it('passes safe text through', () => {
    const guard = new StreamGuard();
    const chunks = ['The first purchase was ', '$1.00 at Bluebird Café. ', 'Did you make it?'];
    const out = [...chunks.flatMap((c) => [...guard.feed(c)]), ...guard.flush()].join('');
    expect(out).toBe('The first purchase was $1.00 at Bluebird Café. Did you make it?');
  });

  it('catches digits split across chunks', () => {
    const guard = new StreamGuard();
    const out = [...['Card 4111 11', '11 1111 1111.'].flatMap((c) => [...guard.feed(c)]), ...guard.flush()];
    expect(out).toEqual([SAFE_LINE]);
  });
});
