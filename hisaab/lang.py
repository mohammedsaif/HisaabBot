"""Language detection (pure Python) and customer reply templates.

Live tests showed GLiNER2.5-Decide is unreliable at telling Hindi from Kannada, so the
language comes from the script the message is written in, plus a small Hinglish word list.
Customer replies are fixed, pre-written templates (never machine-translated), so the
wording about money is always right. Every reply still goes through the SIE guard.
"""

from __future__ import annotations

import re

EN, HI, HINGLISH, KN = "en", "hi", "hinglish", "kn"
LANG_NAMES = {EN: "English", HI: "Hindi", HINGLISH: "Hinglish", KN: "Kannada"}

HINGLISH_WORDS = set("""
bhaiya bhai bhaisaab maine mene humne kar kiya kiye diya diye bhej bheja bheje bhejdiya hai hain ka ki ke
ji kya nahi nahin aap aapka mera meri paisa paise kitna kitne baaki baki kal aaj haan theek thik ho gaya
gayi raha rahe lo lena dena hua hogaya karo kardo kardiya wala wali sahab abhi jaldi dekho dekh lijiye
""".split())


def detect_lang(text: str) -> str:
    """'hi' (Devanagari), 'kn' (Kannada script), 'hinglish' (Hindi in Latin letters) or 'en'."""
    text = text or ""
    deva = len(re.findall(r"[ऀ-ॿ]", text))
    kann = len(re.findall(r"[ಀ-೿]", text))
    if deva or kann:
        return HI if deva >= kann else KN
    words = re.findall(r"[a-z]+", text.lower())
    hits = sum(w in HINGLISH_WORDS for w in words)
    if hits >= 2 or (words and hits / len(words) >= 0.25):
        return HINGLISH
    return EN


# {status: {lang: template}}. Placeholders: {amount} {utr} {balance} {ref}
TEMPLATES: dict[str, dict[str, str]] = {
    "pending": {
        EN: "🙏 Thanks! We got your payment of {amount}{utr}. We'll confirm it shortly.",
        HI: "🙏 धन्यवाद! आपका {amount} का भुगतान{utr} मिल गया है। हम जल्द ही पुष्टि करेंगे।",
        HINGLISH: "🙏 Dhanyavaad! Aapka {amount} ka payment{utr} mil gaya hai. Hum jaldi confirm karenge.",
    },
    "booked": {
        EN: "✅ Payment of {amount} received, thank you! Balance due: {balance}.",
        HI: "✅ {amount} का भुगतान मिल गया, धन्यवाद! बाकी राशि: {balance}।",
        HINGLISH: "✅ {amount} ka payment mil gaya, dhanyavaad! Baaki: {balance}.",
    },
    "duplicate": {
        EN: "👍 We already have this payment.",
        HI: "👍 यह भुगतान हमारे पास पहले से दर्ज है।",
        HINGLISH: "👍 Yeh payment pehle se record hai.",
    },
    "question": {
        EN: "🙏 Thanks! We'll check this payment and get back to you.",
        HI: "🙏 धन्यवाद! हम इस भुगतान की जाँच करके आपको बताएँगे।",
        HINGLISH: "🙏 Dhanyavaad! Hum yeh payment check karke aapko batate hain.",
    },
    "need_details": {
        EN: "🙏 Please send the amount and the UTR number, or a screenshot of the payment.",
        HI: "🙏 कृपया राशि और UTR नंबर भेजें, या भुगतान का स्क्रीनशॉट भेजें।",
        HINGLISH: "🙏 Kripya amount aur UTR number bhejiye, ya payment ka screenshot bhejiye.",
    },
    "rejected": {
        EN: "⚠️ This doesn't look like a successful payment. Please send the receipt again once it shows Successful.",
        HI: "⚠️ यह सफल भुगतान नहीं लग रहा है। भुगतान सफल होने पर रसीद दोबारा भेजें।",
        HINGLISH: "⚠️ Yeh successful payment nahi lag raha. Payment successful hone par receipt dobara bhejiye.",
    },
    "not_payment": {
        EN: "🙏 Hi! Please send your UPI payment screenshot here and we'll record it.",
        HI: "🙏 नमस्ते! अपने UPI भुगतान का स्क्रीनशॉट यहाँ भेजें, हम उसे दर्ज कर लेंगे।",
        HINGLISH: "🙏 Namaste! Apne UPI payment ka screenshot yahan bhejiye, hum record kar lenge.",
    },
    "rejected_by_owner": {
        EN: "🙏 We couldn't confirm your payment{utr}. Please send the payment screenshot or call us.",
        HI: "🙏 हम आपके भुगतान{utr} की पुष्टि नहीं कर पाए। कृपया भुगतान का स्क्रीनशॉट भेजें या हमें कॉल करें।",
        HINGLISH: "🙏 Hum aapke payment{utr} ko confirm nahi kar paaye. Kripya screenshot bhejiye ya call kijiye.",
    },
}


def customer_reply(status: str, lang: str, amount: str = "", utr: str | None = None,
                   balance: str = "", ref: int | None = None) -> str:
    """Fixed template in the customer's language. Kannada falls back to English: the live
    translation test changed the meaning ('payment is ready'), so no Kannada money text is sent."""
    table = TEMPLATES.get(status, TEMPLATES["question"])
    template = table.get(lang) or table[EN]
    utr_part = f" (UTR {utr})" if utr else ""
    return template.format(amount=amount, utr=utr_part, balance=balance, ref=ref or "")
