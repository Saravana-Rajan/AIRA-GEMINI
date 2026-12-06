"""The economy voice switch as a tool (AIRA_ECONOMY=1; aira_live.economy, shared/docs/ops/economy-voice.md)."""
from aira_live.session import get_session

NOT_AVAILABLE_EN = "Economy voice is not available right now."


async def economy_mode(on: bool) -> dict:
    """Switch economy voice on or off when the owner asks ("economy mode", "save data", "cheaper voice",
    "சிக்கன முறை", "किफ़ायती मोड"; off: "normal voice", "live voice", "economy off"). Economy voice is cheaper and
    a little slower, and cannot use the camera; routine shop work (sales, stock, prices, orders) works the same.
    His own request is the consent: no confirm_action. After calling it say nothing: the new voice tells him."""
    from aira_live import economy

    voice = economy.voice_of(get_session().session_id)
    if voice is None:
        return {"ok": False, "economy": False, "error": "UNAVAILABLE", "say_en": NOT_AVAILABLE_EN}
    return voice.request(bool(on))
