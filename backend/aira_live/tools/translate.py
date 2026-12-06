"""Translator mode by voice (AIRA_TRANSLATE=1): ``translate_start`` / ``translate_stop``.

The work is in ``aira_live.translate``; these two only start and stop it and return facts. Nothing here reads
or writes stock, orders or money, so neither asks for a confirmation.
"""
from aira_live import translate
from aira_live.session import get_session


def _supported() -> list[str]:
    return list(translate.LANGUAGES.values())


async def translate_start(customer_language: str) -> dict:
    """Start translator mode: the owner and a customer who speaks another language talk through the phone.

    Call this when the owner asks you to translate for a customer or says which language the customer speaks
    ("translate to Hindi", "this customer speaks Telugu"). customer_language is the customer's language: its
    name in any language or script ("Hindi", "हिंदी", "ஹிந்தி") or its code ("hi"). While the mode is on a
    separate translator hears the microphone and speaks both ways, and you hear nothing: say the result in one
    short sentence and then stay silent. If the result says the language is not supported, tell him that.
    """
    s = get_session()
    code = translate.resolve_language(customer_language)
    if code is None:
        return {"ok": False, "translating": False, "supported": False, "asked": customer_language,
                "supported_languages": _supported(),
                "say_en": f"Translation for {customer_language} is not supported. Supported: "
                          f"{', '.join(_supported())}."}
    owner = translate.owner_language(s)
    owner_name, customer_name = translate.language_name(owner), translate.language_name(code)
    if code == owner:
        return {"ok": False, "translating": False, "same_language": True, "owner_language": owner_name,
                "customer_language": customer_name,
                "say_en": f"The customer's language is {customer_name}, the same as the owner's: nothing to translate."}
    try:
        await translate.start(s, code)
    except translate.TranslateUnavailable as exc:
        return {"ok": False, "translating": False, "error": "translate_unavailable", "detail": str(exc)[:200],
                "customer_language": customer_name,
                "say_en": "Translator mode could not start right now. Nothing changed; he is still talking to you."}
    return {"ok": True, "translating": True, "owner_language": owner_name, "customer_language": customer_name,
            "stop_by": "saying 'stop translation' or a long press",
            "say_en": f"Translator mode is on: {owner_name} and {customer_name}. To end it he says "
                      "'stop translation' or long-presses the screen."}


async def translate_stop() -> dict:
    """Stop translator mode: the microphone comes back to you.

    Call this when the owner asks to end the translation and translator mode is on. Say the result in one
    short sentence.
    """
    facts = await translate.stop(get_session(), "tool")
    if facts is None:
        return {"ok": True, "translating": False, "was_on": False, "say_en": "Translator mode was not on."}
    return {"ok": True, "translating": False, "was_on": True, **facts,
            "say_en": "Translator mode is off. He is talking to you again."}
