"""The Live session config per model: proactive audio, affective dialogue, thinking, and ADK's model check.

Gemini 4 Live (the default): proactive audio is always on and ``proactive_audio=false`` is an error,
``enable_affective_dialog`` is gone, ``thinking_budget`` is rejected. Gemini 3.8 Live (the rollback model) has
proactive audio and affective dialogue on by default and its guide says not to pass the legacy fields. So AIRA
sends none of them to either. Only a legacy 2.5 Live model (an AIRA_MODEL_LIVE override) still gets proactivity
asked for explicitly; AIRA_PROACTIVE_AUDIO=0 turns that request off.
"""
import pytest
from google.adk.agents.run_config import RunConfig
from google.genai import types

from aira_live import live_bridge, models, nav_session
from aira_live.live_bridge import live_extras, teach_adk_gemini_4_live, vad_extras


@pytest.fixture(autouse=True)
def default_live_model(monkeypatch):
    monkeypatch.delenv("AIRA_PROACTIVE_AUDIO", raising=False)
    monkeypatch.delenv("AIRA_MODEL_LIVE", raising=False)  # the default live model: gemini-4-live


def test_gemini_4_live_gets_no_legacy_proactivity_field():
    assert models.model_for("live") == "gemini-4-live"
    assert live_extras(types) == {}
    assert live_extras(types, model="gemini-4-live") == {}
    assert live_extras(types, model="gemini-4-live-preview") == {}


def test_the_rollback_model_gets_no_legacy_proactivity_field(monkeypatch):
    assert live_extras(types, model="gemini-3.8-live") == {}
    assert live_extras(types, model="gemini-3.8-live-extended-thinking") == {}
    monkeypatch.setenv("AIRA_MODEL_LIVE", "gemini-3.8-live")
    assert live_extras(types) == {}


def test_proactive_audio_is_never_switched_off_in_the_config(monkeypatch):
    """AIRA_PROACTIVE_AUDIO=0 omits the field; ``proactive_audio=False`` is an error on Gemini 4 Live."""
    monkeypatch.setenv("AIRA_PROACTIVE_AUDIO", "0")
    for model in ("gemini-4-live", "gemini-3.8-live", "gemini-live-2.5-flash-native-audio", "gemini-9-live"):
        assert "proactivity" not in live_extras(types, model=model)
        assert "enable_affective_dialog" not in live_extras(types, model=model)


def test_an_unknown_live_model_is_treated_as_a_modern_one():
    assert live_extras(types, model="gemini-5-live") == {}


def test_a_legacy_live_model_still_asks_for_proactive_audio():
    extras = live_extras(types, model="gemini-live-2.5-flash-native-audio")
    assert extras["proactivity"].proactive_audio is True
    RunConfig(response_modalities=["AUDIO"], **extras)  # ADK accepts it


def test_proactive_audio_request_can_be_switched_off_for_legacy_models(monkeypatch):
    monkeypatch.setenv("AIRA_PROACTIVE_AUDIO", "0")
    assert live_extras(types, model="gemini-live-2.5-flash-native-audio") == {}


def test_the_run_config_has_no_affective_dialog_no_proactivity_and_no_thinking():
    """The conversation session's RunConfig as AdkLiveBackend builds it, on the default model."""
    cfg = RunConfig(response_modalities=["AUDIO"], **live_extras(types), **vad_extras(types))
    assert cfg.enable_affective_dialog is None and cfg.proactivity is None
    assert "thinking_config" not in RunConfig.model_fields       # thinking can only come from the agent ...
    src = __import__("inspect").getsource(live_bridge.AdkLiveBackend.start)
    assert "generate_content_config" not in src and "planner" not in src   # ... and the agent sets none


def test_the_nav_session_config_has_no_affective_dialog_no_proactivity_and_no_thinking():
    cfg = nav_session._config(types, nav_session._nav_declaration(types))
    assert cfg.enable_affective_dialog is None and cfg.proactivity is None
    # Unset = the model default, thinking_level MINIMAL: the only level where a SILENT response is supported.
    assert cfg.thinking_config is None
    assert cfg.generation_config is None                          # no thinking_budget by the back door either
    assert cfg.context_window_compression.sliding_window.target_tokens == 16_000
    assert cfg.tools[0].function_declarations[0].behavior == types.Behavior.NON_BLOCKING


def test_thinking_level_shape_if_one_is_ever_set():
    """The shape the comment in live_bridge names: UPPERCASE level, no budget (google-genai accepts it)."""
    tc = types.ThinkingConfig(thinking_level="MINIMAL")
    assert tc.thinking_level == types.ThinkingLevel.MINIMAL and tc.thinking_budget is None
    assert {lv.value for lv in types.ThinkingLevel} >= {"MINIMAL", "LOW", "MEDIUM", "HIGH"}
    assert not hasattr(types.ThinkingLevel, "XHIGH")
    types.LiveConnectConfig(thinking_config=tc)


# ---------- google-adk's Live code path ----------
def test_adk_treats_gemini_4_live_as_a_gemini_3_x_live_model():
    from google.adk.utils import model_name_utils

    assert teach_adk_gemini_4_live() is True
    check = model_name_utils._is_gemini_3_x_live
    assert check("gemini-4-live") is True
    assert check("models/gemini-4-live") is True
    assert check("projects/p/locations/l/publishers/google/models/gemini-4-live") is True
    assert check("gemini-3.8-live") is True                       # ADK's own answer is kept
    assert check("gemini-live-2.5-flash-native-audio") is False   # legacy stays legacy
    assert check("gemini-3.5-live-translate") is False
    assert check("gemini-4-flash") is False and check("gemini-3.8-flash") is False
    assert check(None) is False and check("") is False


def test_teaching_adk_twice_wraps_the_check_once():
    from google.adk.utils import model_name_utils

    teach_adk_gemini_4_live()
    first = model_name_utils._is_gemini_3_x_live
    assert teach_adk_gemini_4_live() is True
    assert model_name_utils._is_gemini_3_x_live is first


def test_adk_strips_legacy_fields_and_opens_gemini_4_live_on_the_3_x_path():
    """The two places ADK asks: the connect config builder and the connection (both through the module)."""
    from google.adk.models.gemini_llm_connection import GeminiLlmConnection

    teach_adk_gemini_4_live()
    assert GeminiLlmConnection(object(), model_version="gemini-4-live")._is_gemini_3_x_live is True
    assert GeminiLlmConnection(object(), model_version="gemini-3.8-live")._is_gemini_3_x_live is True
    assert GeminiLlmConnection(object(), model_version="gemini-live-2.5-flash")._is_gemini_3_x_live is False


def test_teaching_adk_survives_an_adk_without_the_check(monkeypatch, caplog):
    from google.adk.utils import model_name_utils

    monkeypatch.delattr(model_name_utils, "_is_gemini_3_x_live")
    assert teach_adk_gemini_4_live() is False
    assert "legacy Live path" in caplog.text
