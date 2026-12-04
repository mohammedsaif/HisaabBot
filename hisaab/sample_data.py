"""Synthetic UPI 'app screenshots' (720x1280 PNG + .txt sidecar). All data is made up.

Each PNG also carries its text in a PNG tEXt chunk, so the offline reader can read
it even when it arrives as bytes over WhatsApp with no sidecar file.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from PIL.PngImagePlugin import PngInfo

from hisaab.config import SCREENSHOTS
from hisaab.pipeline import PNG_TEXT_KEY

W, H = 720, 1280
APP_COLORS = {
    "Google Pay": (26, 115, 232),
    "PhonePe": (95, 37, 159),
    "Paytm": (0, 186, 242),
    "WhatsApp": (7, 94, 84),
}
FONT_CANDIDATES = [
    "DejaVuSans.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/Nirmala.ttc",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
]


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _gpay_date(d: datetime) -> str:
    return d.strftime("%d %b %Y, %I:%M %p")


def _phonepe_date(d: datetime) -> str:
    return d.strftime("%I:%M %p on %d %b %Y")


def _paytm_date(d: datetime) -> str:
    return d.strftime("%d/%m/%Y %I:%M %p")


def cases(now: datetime) -> list[tuple[str, str, list[str]]]:
    """(file stem, app, lines). Dates are relative to `now`."""
    at = lambda days, hh, mm: (now - timedelta(days=days)).replace(  # noqa: E731
        hour=hh, minute=mm, second=0, microsecond=0
    )
    recent = (now - timedelta(hours=1)).replace(second=0, microsecond=0)
    gpay_ramesh = [
        "Google Pay",
        "₹4,500",
        "Completed",
        "To: SRI LAKSHMI TRADERS",
        "srilakshmitraders@okaxis",
        "From: Ramesh Kumar (HDFC Bank)",
        "ramesh.k@okhdfcbank",
        _gpay_date(at(1, 10, 42)),
        "UPI transaction ID: 418203957716",
    ]
    return [
        ("01_gpay_ramesh", "Google Pay", gpay_ramesh),
        ("02_phonepe_anitha", "PhonePe", [
            "PhonePe",
            "Transaction Successful",
            "Paid to",
            "Sri Lakshmi Traders",
            "9845012345@ybl",
            "₹12,000",
            "Debited from: Anitha Rao",
            "UTR: 527719034482",
            _phonepe_date(recent),
        ]),
        ("03_paytm_kiran", "Paytm", [
            "Paytm",
            "Payment Successful",
            "₹2,250",
            "To: Sri Lakshmi Traders",
            "srilakshmitraders@okaxis",
            "From: Kiran Hegde",
            "kiranhegde@paytm",
            "UPI Ref No: 633104928175",
            _paytm_date(at(2, 18, 5)),
        ]),
        ("04_gpay_ramesh_again", "Google Pay", list(gpay_ramesh)),
        ("05_phonepe_pending", "PhonePe", [
            "PhonePe",
            "Payment Pending",
            "Paid to",
            "Sri Lakshmi Traders",
            "9845012345@ybl",
            "₹8,000",
            "Debited from: Suresh Gowda",
            "UTR: 739120488813",
            "Your bank is processing this payment.",
            _phonepe_date(recent),
        ]),
        ("06_gpay_other_shop", "Google Pay", [
            "Google Pay",
            "₹3,100",
            "Completed",
            "To: Manjunath Hardware",
            "manjuhardware@okicici",
            "From: Ramesh Kumar (HDFC Bank)",
            "ramesh.k@okhdfcbank",
            _gpay_date(at(1, 16, 20)),
            "UPI transaction ID: 418299310652",
        ]),
        ("07_gpay_new_customer", "Google Pay", [
            "Google Pay",
            "₹1,800",
            "Completed",
            "To: SRI LAKSHMI TRADERS",
            "srilakshmitraders@okaxis",
            "From: Farhan Sheikh (State Bank of India)",
            "farhan.s@oksbi",
            _gpay_date(at(0, 9, 15) if now.hour >= 10 else recent),
            "UPI transaction ID: 418377120934",
        ]),
        ("08_paytm_old", "Paytm", [
            "Paytm",
            "Payment Successful",
            "₹6,000",
            "To: Sri Lakshmi Traders",
            "srilakshmitraders@okaxis",
            "From: Anitha Rao",
            "UPI Ref No: 633087712045",
            _paytm_date(at(70, 11, 30)),
        ]),
        ("09_chat_not_payment", "WhatsApp", [
            "WhatsApp",
            "Anna",
            "online",
            "Anna tomorrow I will send balance",
            "ok no problem",
            "11:02 AM",
        ]),
    ]


def draw(app: str, lines: list[str]) -> Image.Image:
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    color = APP_COLORS.get(app, (60, 60, 60))
    d.rectangle([0, 0, W, 140], fill=color)
    d.text((40, 45), lines[0], font=_font(44), fill=(255, 255, 255))
    y = 200
    for line in lines[1:]:
        if line.startswith("₹"):
            d.text((40, y), line, font=_font(96), fill=(20, 20, 20))
            y += 140
        else:
            d.text((40, y), line, font=_font(34), fill=(50, 50, 50))
            y += 64
    d.rectangle([0, H - 90, W, H], fill=(240, 240, 240))
    d.text((40, H - 65), "Synthetic sample · HisaabBot demo", font=_font(24), fill=(140, 140, 140))
    return img


def make_data(out_dir: Path | str = SCREENSHOTS, now: datetime | None = None) -> list[Path]:
    """Write the nine sample screenshots. Returns PNG paths in order."""
    now = now or datetime.now()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for stem, app, lines in cases(now):
        text = "\n".join(lines)
        meta = PngInfo()
        meta.add_text(PNG_TEXT_KEY, text)
        png = out / f"{stem}.png"
        draw(app, lines).save(png, pnginfo=meta)
        (out / f"{stem}.txt").write_text(text + "\n", encoding="utf-8")
        paths.append(png)
    return paths
