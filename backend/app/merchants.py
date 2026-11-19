"""Merchant presets.

The translation from a statement descriptor to a name a person recognises lives
here, in the backend, so the LLM never has to guess what "SQ *BLUEBIRD CAFE" means.

`where` is where the purchase happened (a store address for in-person purchases, the website or app for online
ones), as some banks provide. Addresses are made up for the demo.
"""

MERCHANT_PRESETS: dict[str, dict] = {
    "SQ *BLUEBIRD CAFE": {
        "display_merchant": "Bluebird Café, paid through Square",
        "city": "Portland",
        "channel": "in_person",
        "use": "Small card-testing charge",
        "where": "Bluebird Café, 412 Southeast Hawthorne Boulevard, Portland, Oregon",
    },
    "AMZN MKTP US*2K4RT": {
        "display_merchant": "Amazon Marketplace",
        "city": "Seattle",
        "channel": "online",
        "use": "Small card-testing charge",
        "where": "online, at amazon.com",
    },
    "GADGETHUB.COM": {
        "display_merchant": "GadgetHub",
        "city": "San Jose",
        "channel": "online",
        "use": "Large online purchase",
        "where": "online, at gadgethub.com",
    },
    "BESTBUY 00012345": {
        "display_merchant": "Best Buy",
        "city": "Miami",
        "channel": "in_person",
        "use": "Large in-person purchase",
        "where": "the Best Buy store at 1500 Biscayne Boulevard, Miami, Florida",
    },
    "UBER *TRIP": {
        "display_merchant": "Uber",
        "city": "New York",
        "channel": "online",
        "use": "Everyday genuine purchase",
        "where": "a ride in New York, booked in the Uber app",
    },
}

# The card's recent purchases: one at each merchant. They're seeded (and re-seeded on Reset) as ordinary
# purchases, so the banking app and the dashboard's scenario builder show the same list. "Freeze" flags the
# ticked ones as fraudulent. Only GadgetHub is ticked by default.
DEMO_PURCHASES: list[dict] = [
    {"descriptor": "SQ *BLUEBIRD CAFE", "amount_minor": 475, "minutes_ago": 95, "flagged": False},
    {"descriptor": "AMZN MKTP US*2K4RT", "amount_minor": 2399, "minutes_ago": 60, "flagged": False},
    {"descriptor": "UBER *TRIP", "amount_minor": 1840, "minutes_ago": 35, "flagged": False},
    {"descriptor": "BESTBUY 00012345", "amount_minor": 18999, "minutes_ago": 12, "flagged": False},
    {"descriptor": "GADGETHUB.COM", "amount_minor": 124900, "minutes_ago": 3, "flagged": True},
]

# Set-ups for the Appendix A test scenarios (simulations), selected by POST /test/scenarios/{name}/setup.
TEST_FILLS: dict[str, list[dict]] = {
    "card_testing": [
        {"descriptor": "SQ *BLUEBIRD CAFE", "amount_minor": 100, "currency": "USD", "minutes_ago": 14, "status": "posted"},
        {"descriptor": "AMZN MKTP US*2K4RT", "amount_minor": 249, "currency": "USD", "minutes_ago": 9, "status": "posted"},
        {"descriptor": "GADGETHUB.COM", "amount_minor": 124900, "currency": "USD", "minutes_ago": 3, "status": "declined"},
    ],
    "single_large": [
        {"descriptor": "BESTBUY 00012345", "amount_minor": 189999, "currency": "USD", "minutes_ago": 4, "status": "declined"},
    ],
    "everyday": [
        {"descriptor": "UBER *TRIP", "amount_minor": 4720, "currency": "USD", "minutes_ago": 6, "status": "declined"},
    ],
}
