# ConversationEndDetector — affirmative / disconnect-request detection (Latin +
# Devanagari) and the silence-timeout logic that drives auto-disconnect.
import app
from datetime import datetime, timedelta


def test_affirmatives_latin_and_devanagari():
    d = app.ConversationEndDetector()
    for yes in ["haan ji", "हाँ जी", "हां जी", "ठीक है", "yes", "theek hai", "bilkul"]:
        assert d.check_user_affirmative(yes), f"should be affirmative: {yes}"


def test_non_affirmatives_rejected():
    d = app.ConversationEndDetector()
    for no in ["नहीं", "hello", "जी", "नहीं कोई सवाल नहीं है जी धन्यवाद", "kitne ka order hai"]:
        assert not d.check_user_affirmative(no), f"should NOT be affirmative: {no}"


def test_disconnect_request_detection():
    d = app.ConversationEndDetector()
    assert d.check_disconnect_request("kya main call disconnect kar sakti hoon")
    assert d.check_disconnect_request("क्या मैं आपका कॉल डिस्कनेक्ट कर सकती हूँ")
    assert not d.check_disconnect_request("aap aur kuch janna chahenge")


def test_silence_exceeded_only_after_request():
    d = app.ConversationEndDetector(timeout_seconds=7)
    assert d.silence_exceeded() is False            # not requested yet
    d.mark_disconnect_requested()
    d.last_activity_time = datetime.now() - timedelta(seconds=8)
    assert d.silence_exceeded() is True
    d.last_activity_time = datetime.now()           # fresh activity
    assert d.silence_exceeded() is False
