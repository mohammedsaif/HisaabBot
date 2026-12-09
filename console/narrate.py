"""Generate the voiceover for the replay video with Kokoro (open-source TTS, runs locally).

    pip install kokoro-onnx soundfile
    # model files (GitHub releases of thewh1teagle/kokoro-onnx, model-files-v1.0):
    #   kokoro-v1.0.onnx, voices-v1.0.bin  -> pass their folder as the first argument
    python console/narrate.py path/to/kokoro-models

Writes console/assets/narration/*.wav and records each clip's length in replay.json, so the
console holds every scene at least as long as its narration. Run build_replay.py first.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import soundfile as sf

HERE = Path(__file__).resolve().parent
VOICE, SPEED = "af_heart", 1.05

# What the narrator says. Spelled for speech: amounts in words, acronyms spaced out.
LINES = {
    "intro": "This is HisaabBot. Customers forward their UPI payment screenshots on WhatsApp, and the agent keeps the shop's hisaab. Everything you'll see is a replay of a real run on Superlinked S I E.",
    "01_gpay_ramesh": "Ramesh pays four thousand five hundred rupees on Google Pay and forwards the screenshot. Light On OCR reads it. GLiNER Decide says it's a successful payment, and GLiNER two pulls out the amount, U T R and names. Python checks that every value is really on the receipt, and then it waits for the owner's OK.",
    "02_phonepe_anitha": "Anitha's PhonePe receipt goes through the same pipeline, matched by her phone number and name.",
    "03_paytm_kiran": "Kiran pays on Paytm, and is matched by the U P I I D already on file.",
    "04_gpay_ramesh_again": "Ramesh forwards the same screenshot again. Same U T R, so it's never counted twice.",
    "05_phonepe_pending": "This PhonePe screenshot says pending. It isn't a payment yet, so the customer is asked to send it again once it's successful.",
    "06_gpay_other_shop": "A real payment, but to Manjunath Hardware, not this shop. HisaabBot asks the owner instead of guessing.",
    "07_gpay_new_customer": "Farhan isn't a customer yet, so the owner is asked who he is.",
    "08_paytm_old": "This screenshot is seventy days old, and it's for more than Anitha owes. Two questions go to the owner.",
    "09_chat_not_payment": "Not every screenshot is a payment. Decide spots a chat, and the bot asks for the receipt.",
    "10_voice_kiran": "Whisper on S I E transcribes the voice note. Kieran Hedge still matches Kiran Hegde, and because there's no receipt, the owner is told to check the bank app first.",
    "11_text_suresh_hinglish": "Suresh writes in Hinglish that he sent eight thousand. The reply comes back in Hinglish.",
    "12_text_anitha_hindi": "Anitha writes in Hindi that she sent fifteen thousand rupees, but she owes nothing. A business rule holds it. Advance, or a mistake? Her reply is in Hindi.",
    "13_text_ramesh_unclear": "No amount and no U T R. There's nothing to record, so the owner gets a specific question.",
    "owner: waiting": "The owner asks what's waiting. Payments ready to approve come first, then the questions.",
    "owner: ok #1 #2 #3": "The owner replies, OK one, two, three. Only now does money move in the khata, and each customer is told in their own language. Every message was checked by Qwen three Guard before it went out.",
    "outro": "Sixty three model calls on Superlinked S I E. Twenty eight guarded replies, none blocked. A workflow where the steps are known, and an agent where they aren't. That's HisaabBot.",
}


def main() -> None:
    from kokoro_onnx import Kokoro

    models = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    tts = Kokoro(str(models / "kokoro-v1.0.onnx"), str(models / "voices-v1.0.bin"))
    out = HERE / "assets" / "narration"
    out.mkdir(parents=True, exist_ok=True)
    lengths = {}
    for key, text in LINES.items():
        samples, rate = tts.create(text, voice=VOICE, speed=SPEED, lang="en-us")
        name = key.replace(": ", "_").replace(" ", "").replace("#", "") + ".wav"
        sf.write(out / name, samples, rate)
        lengths[key] = {"file": f"assets/narration/{name}", "seconds": round(len(samples) / rate, 2)}
        print(f"{lengths[key]['seconds']:6.2f}s  {key}")

    replay_path = HERE / "replay.json"
    replay = json.loads(replay_path.read_text(encoding="utf-8"))
    replay["narration"] = lengths
    voice = next((p for p in (HERE / "assets").glob("*voice*.wav")), None)
    if voice:
        info = sf.info(voice)
        replay["voice_note_seconds"] = round(info.frames / info.samplerate, 2)
    replay_path.write_text(json.dumps(replay, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"narration for {len(lengths)} scenes written to replay.json")


if __name__ == "__main__":
    main()
