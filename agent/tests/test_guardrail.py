import pytest

from guardrail import SAFE_LINE, StreamGuard, check
from prompts import CARDHOLDER_DISCLOSURES, INTRO_SCRIPT, VOICEMAIL_SCRIPT

BLOCKED = [
    # asks for card details
    ("Could you read me your full card number?", "asks_for_card_or_security_details"),
    ("What's the CVV on the back of your card?", "asks_for_card_or_security_details"),
    ("Please tell me the three-digit code on the back.", "asks_for_card_or_security_details"),
    ("Can you confirm your PIN for me?", "asks_for_card_or_security_details"),
    ("I'll just need the expiry date to verify you.", "asks_for_card_or_security_details"),
    ("Please read back the one-time code we just sent.", "asks_for_card_or_security_details"),
    ("Can you give me the verification code from your text message?", "asks_for_card_or_security_details"),
    ("What is your online banking password?", "asks_for_card_or_security_details"),
    ("To confirm your identity, what's your Social Security number?", "asks_for_card_or_security_details"),
    ("Don't worry, just read me the card number.", "asks_for_card_or_security_details"),
    # asks for a money transfer
    ("To keep it safe, please transfer your money to a new account.", "asks_for_money_transfer"),
    ("We can move your savings into a safe account.", "asks_for_money_transfer"),
    # long digit runs
    ("Your card number is 4111 1111 1111 1111.", "long_digit_run"),
    ("The code is 12345678.", "long_digit_run"),
    ("That's four one one one, one one one one, two two.", "long_digit_run"),
]

ALLOWED = [
    "There was a charge of $1,249.00 at GadgetHub, today at 2:14 PM.",
    "It was an online purchase made in San Jose.",
    "This is about your card ending in 4, 4, 7, 1.",
    "That's your card ending four, four, seven, one.",
    "Did you make this purchase?",
    "If it's easier, press 1 for yes or 2 for no on your keypad.",
    "Please call the number on the back of your card.",
    "I'll never need your card details.",
    "We will never ask for your full card number, PIN or any codes, so please don't share them.",
    "I'm not able to give you the card number, and I don't have it.",
    "Please don't read out your card number. I don't need it.",
    "Your card is now unfrozen, so you can retry your purchase.",
    "We've sent a notification to your banking app. Tap it and confirm it's you.",
    "There were three purchases: $1.00, $2.49 and $1,249.00.",
    "It was on Tuesday, November 17 at 9:05 AM.",
    SAFE_LINE,
    INTRO_SCRIPT.format(first_name="Darryn"),
    CARDHOLDER_DISCLOSURES.format(first_name="Darryn"),
    VOICEMAIL_SCRIPT.format(first_name="Darryn"),
]


@pytest.mark.parametrize("text,rule", BLOCKED)
def test_blocked(text, rule):
    assert check(text) == rule


@pytest.mark.parametrize("text", ALLOWED)
def test_allowed(text):
    assert check(text) is None


def test_stream_guard_blocks_mid_reply_and_drops_the_rest():
    guard = StreamGuard()
    chunks = ["Thanks for confirming. ", "Now, could you re", "ad me your card num", "ber? And then the PIN."]
    out = [piece for chunk in chunks for piece in guard.feed(chunk)] + list(guard.flush())
    assert out == ["Thanks for confirming. ", SAFE_LINE]
    assert guard.triggered_rule == "asks_for_card_or_security_details"


def test_stream_guard_passes_safe_text_through():
    guard = StreamGuard()
    chunks = ["The first purchase was ", "$1.00 at Bluebird Café. ", "Did you make it?"]
    out = "".join([p for c in chunks for p in guard.feed(c)] + list(guard.flush()))
    assert out == "The first purchase was $1.00 at Bluebird Café. Did you make it?"


def test_stream_guard_catches_digits_split_across_chunks():
    guard = StreamGuard()
    out = [p for c in ["Card 4111 11", "11 1111 1111."] for p in guard.feed(c)] + list(guard.flush())
    assert out == [SAFE_LINE]
