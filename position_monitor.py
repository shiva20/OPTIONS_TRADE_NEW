"""Broker-position retrieval used by the WebSocket monitor's REST resync."""


def get_live_positions(kite):
    """The broker's positions are the source of truth - not whatever the bot
    thinks it did. Always check here, not just internal counters."""
    return kite.positions()["net"]
