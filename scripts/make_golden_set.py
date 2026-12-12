"""Generate the synthetic golden set (implementation.md §7.4, Phase 8 task 8.3).

    docker compose run --rm --no-deps test python scripts/make_golden_set.py

Writes ``eval/golden/synthetic-v1/``: rendered documents plus ``labels.json`` with the ground truth.
The output is committed and frozen: a golden set that changes under you is not a baseline. Only
re-generate when deliberately cutting a new version (bump the directory name).

Synthetic, so it contains no customer data, but it is NOT a substitute for the labelled
production-like set (task 0.4). It is designed to exercise known-hard cases: non-ISO date formats,
lakh separators, multi-page totals, absent fields (null-correctness), scan noise, a non-invoice.
"""

import io
import json
import random
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path("eval/golden/synthetic-v1")
Page = list[tuple[str, int]]  # (text, font size); "" is a blank line

# Every document's `expected` lists all scalar invoice fields: null means "absent from the
# document" and is scored for null-correctness (the model must not invent a value).
_FIELDS = (
    "invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "vendor_name",
    "vendor_tax_id",
    "customer_name",
    "subtotal",
    "tax_amount",
    "total_amount",
)


def _doc(
    doc_id: str,
    fmt: str,
    pages: list[Page],
    expected: dict[str, Any],
    amounts: list[str],
    **kw: Any,
) -> dict[str, Any]:
    missing = set(_FIELDS) - expected.keys()
    if missing:
        raise ValueError(f"{doc_id}: expected is missing {sorted(missing)}")
    return {
        "id": doc_id,
        "format": fmt,
        "pages": pages,
        "expected": expected,
        "line_item_amounts": amounts,
        **kw,
    }


DOCS: list[dict[str, Any]] = [
    _doc(
        "eur-clean",
        "png",
        [
            [
                ("Nordwind Logistics GmbH", 36),
                ("Hafenstrasse 12, 20457 Hamburg  -  USt-IdNr. DE298374651", 20),
                ("", 20),
                ("INVOICE", 44),
                ("Invoice no.: INV-2026-0417", 24),
                ("Invoice date: 14 October 2026", 24),
                ("Due date: 13 November 2026", 24),
                ("", 20),
                ("Bill to: Helios Retail BV, Keizersgracht 88, Amsterdam", 22),
                ("", 20),
                ("Description                        Qty     Unit price      Amount", 22),
                ("Pallet transport HAM-AMS              5       EUR 200.00    EUR 1,000.00", 22),
                ("Customs documentation                 1       EUR 250.00      EUR 250.00", 22),
                ("", 20),
                ("Subtotal                                                EUR 1,250.00", 24),
                ("VAT 19%                                                   EUR 237.50", 24),
                ("TOTAL DUE                                               EUR 1,487.50", 30),
            ]
        ],
        {
            "invoice_number": "INV-2026-0417",
            "invoice_date": "2026-10-14",
            "due_date": "2026-11-13",
            "currency": "EUR",
            "vendor_name": "Nordwind Logistics GmbH",
            "vendor_tax_id": "DE298374651",
            "customer_name": "Helios Retail BV",
            "subtotal": "1250.00",
            "tax_amount": "237.50",
            "total_amount": "1487.50",
        },
        ["1000.00", "250.00"],
    ),
    _doc(
        "usd-us-dates",
        "png",
        [
            [
                ("BRIGHTLINE SOFTWARE, INC.", 34),
                ("400 Market Street, Suite 900, San Francisco, CA 94105   EIN 84-3920175", 18),
                ("", 20),
                ("Invoice # 10482", 30),
                ("Date: 03/15/2026          Terms: Net 30          Due: 04/14/2026", 22),
                ("", 20),
                ("Sold to:  Cascade Outfitters LLC", 22),
                ("          1200 Pine Ave, Portland, OR 97205", 20),
                ("", 20),
                ("Item                                  Hours    Rate        Amount", 22),
                ("Platform subscription (annual)           1   $8,400.00   $8,400.00", 22),
                ("Onboarding workshop                     12     $150.00   $1,800.00", 22),
                ("", 20),
                ("Subtotal                                                $10,200.00", 24),
                ("Sales tax (8.5%)                                           $867.00", 24),
                ("Total                                                   $11,067.00", 30),
            ]
        ],
        {
            "invoice_number": "10482",
            "invoice_date": "2026-03-15",
            "due_date": "2026-04-14",
            "currency": "USD",
            "vendor_name": "Brightline Software, Inc.",
            "vendor_tax_id": "84-3920175",
            "customer_name": "Cascade Outfitters LLC",
            "subtotal": "10200.00",
            "tax_amount": "867.00",
            "total_amount": "11067.00",
        },
        ["8400.00", "1800.00"],
    ),
    _doc(
        "inr-gst-lakh",
        "png",
        [
            [
                ("Shakti Industrial Supplies Pvt. Ltd.", 32),
                ("Plot 44, MIDC Bhosari, Pune 411026", 20),
                ("GSTIN: 27AAPCS1234F1Z5", 22),
                ("", 20),
                ("TAX INVOICE", 40),
                ("Invoice No: SIS/25-26/0912", 24),
                ("Invoice Date: 21-Jan-2026", 24),
                ("Payment due by: 20-Feb-2026", 24),
                ("", 20),
                ("Buyer: Deccan Auto Components Ltd, Chakan, Pune", 22),
                ("", 20),
                ("Particulars                     Qty      Rate (INR)       Amount (INR)", 22),
                ("Hydraulic pump HP-220            10        8,500.00          85,000.00", 22),
                ("Seal kit SK-14                  150          420.00          63,000.00", 22),
                ("", 20),
                ("Taxable value                                             1,48,000.00", 24),
                ("IGST @ 18%                                                  26,640.00", 24),
                ("Grand Total (INR)                                         1,74,640.00", 30),
            ]
        ],
        {
            "invoice_number": "SIS/25-26/0912",
            "invoice_date": "2026-01-21",
            "due_date": "2026-02-20",
            "currency": "INR",
            "vendor_name": "Shakti Industrial Supplies Pvt. Ltd.",
            "vendor_tax_id": "27AAPCS1234F1Z5",
            "customer_name": "Deccan Auto Components Ltd",
            "subtotal": "148000.00",
            "tax_amount": "26640.00",
            "total_amount": "174640.00",
        },
        ["85000.00", "63000.00"],
    ),
    _doc(
        "gbp-missing-fields",
        "png",
        [
            [
                ("Ashworth & Pike Joinery", 34),
                ("Unit 3, Canal Works, Leeds LS11 5QR", 20),
                ("", 20),
                ("Invoice AP-0077", 30),
                ("Issued 2 September 2026", 24),
                ("", 20),
                ("To: Marlowe Property Management", 22),
                ("", 20),
                ("Supply and fit oak staircase                         GBP 4,200.00", 22),
                ("Remove and dispose of old staircase                    GBP 350.00", 22),
                ("", 20),
                ("Amount payable                                       GBP 4,550.00", 30),
                ("", 20),
                ("Not VAT registered. Thank you for your business.", 20),
            ]
        ],
        {
            "invoice_number": "AP-0077",
            "invoice_date": "2026-09-02",
            "due_date": None,
            "currency": "GBP",
            "vendor_name": "Ashworth & Pike Joinery",
            "vendor_tax_id": None,
            "customer_name": "Marlowe Property Management",
            "subtotal": None,
            "tax_amount": None,
            "total_amount": "4550.00",
        },
        ["4200.00", "350.00"],
    ),
    _doc(
        "eur-3page-pdf",
        "pdf",
        [
            [
                ("Vertex Maschinenbau AG", 36),
                ("Industriestrasse 7, 8400 Winterthur, Switzerland", 20),
                ("UID: CHE-114.892.657 MWST", 20),
                ("", 20),
                ("RECHNUNG / INVOICE", 40),
                ("Rechnungsnummer: VM-2026-3381", 24),
                ("Rechnungsdatum: 05.08.2026", 24),
                ("Zahlbar bis: 04.09.2026", 24),
                ("", 20),
                ("Kunde: Alpenkraft Energie GmbH, Innsbruck", 22),
                ("", 20),
                ("Positions follow on the next page.", 22),
            ],
            [
                ("Pos  Beschreibung                    Menge    Preis EUR     Betrag EUR", 22),
                ("1    Turbine bearing assembly          4     2,950.00      11,800.00", 22),
                ("2    Shaft coupling SC-90              8       610.00       4,880.00", 22),
                ("3    Installation (hours)             24        95.00       2,280.00", 22),
                ("4    Commissioning visit               1     1,040.00       1,040.00", 22),
                ("", 20),
                ("Continued on page 3.", 22),
            ],
            [
                ("Summary", 30),
                ("", 20),
                ("Zwischensumme (subtotal)                          EUR 20,000.00", 24),
                ("MWST 8.1%                                          EUR 1,620.00", 24),
                ("Gesamtbetrag (total)                              EUR 21,620.00", 30),
                ("", 20),
                ("Bank: IBAN CH93 0076 2011 6238 5295 7", 20),
            ],
        ],
        {
            "invoice_number": "VM-2026-3381",
            "invoice_date": "2026-08-05",
            "due_date": "2026-09-04",
            "currency": "EUR",
            "vendor_name": "Vertex Maschinenbau AG",
            "vendor_tax_id": "CHE-114.892.657",
            "customer_name": "Alpenkraft Energie GmbH",
            "subtotal": "20000.00",
            "tax_amount": "1620.00",
            "total_amount": "21620.00",
        },
        ["11800.00", "4880.00", "2280.00", "1040.00"],
    ),
    _doc(
        "usd-noisy-scan",
        "jpeg",
        [
            [
                ("Riverside Print & Sign Co.", 34),
                ("88 Water St, Burlington VT 05401", 20),
                ("", 20),
                ("INVOICE NO. RPS-5521", 30),
                ("Invoice date: July 9, 2026", 24),
                ("Due date: August 8, 2026", 24),
                ("", 20),
                ("Customer: Green Mountain Brewing", 22),
                ("", 20),
                ("Vinyl banners 3x8 ft             6 @ $85.00        $510.00", 22),
                ("Window decals                   20 @ $12.50        $250.00", 22),
                ("Design fee                       1 @ $140.00       $140.00", 22),
                ("", 20),
                ("Subtotal                                           $900.00", 24),
                ("VT sales tax 6%                                     $54.00", 24),
                ("TOTAL                                              $954.00", 30),
            ]
        ],
        {
            "invoice_number": "RPS-5521",
            "invoice_date": "2026-07-09",
            "due_date": "2026-08-08",
            "currency": "USD",
            "vendor_name": "Riverside Print & Sign Co.",
            "vendor_tax_id": None,
            "customer_name": "Green Mountain Brewing",
            "subtotal": "900.00",
            "tax_amount": "54.00",
            "total_amount": "954.00",
        },
        ["510.00", "250.00", "140.00"],
        noisy=True,
    ),
    _doc(
        "jpy-no-decimals",
        "png",
        [
            [
                ("Sakura Office Solutions K.K.", 34),
                ("2-4-1 Marunouchi, Chiyoda-ku, Tokyo", 20),
                ("Registration No. T8010401123456", 20),
                ("", 20),
                ("INVOICE", 40),
                ("Invoice No.: SOS-26-0448", 24),
                ("Date of issue: 2026-06-30", 24),
                ("Payment deadline: 2026-07-31", 24),
                ("", 20),
                ("Billed to: Kobe Harbor Trading Co., Ltd.", 22),
                ("", 20),
                ("Office chairs (model K-2)            12    JPY 18,000    JPY 216,000", 22),
                ("Standing desks                        4    JPY 42,500    JPY 170,000", 22),
                ("", 20),
                ("Subtotal                                               JPY 386,000", 24),
                ("Consumption tax 10%                                     JPY 38,600", 24),
                ("Total amount due                                       JPY 424,600", 30),
            ]
        ],
        {
            "invoice_number": "SOS-26-0448",
            "invoice_date": "2026-06-30",
            "due_date": "2026-07-31",
            "currency": "JPY",
            "vendor_name": "Sakura Office Solutions K.K.",
            "vendor_tax_id": "T8010401123456",
            "customer_name": "Kobe Harbor Trading Co., Ltd.",
            "subtotal": "386000.00",
            "tax_amount": "38600.00",
            "total_amount": "424600.00",
        },
        ["216000.00", "170000.00"],
    ),
    _doc(
        "eur-ship-vs-bill",
        "png",
        [
            [
                ("Fabbrica Lucchese S.r.l.", 34),
                ("Via del Brennero 210, 55100 Lucca  -  P.IVA IT01987650463", 20),
                ("", 20),
                ("FATTURA N. 2026/118", 30),
                ("Data: 11/05/2026", 24),
                ("Scadenza: 10/06/2026", 24),
                ("", 20),
                ("Ship to: Warehouse 4, Porto di Livorno", 22),
                ("Bill to: Mercato Verde S.p.A., Milano", 22),
                ("", 20),
                ("Olive oil, 5 L tins                    60    EUR 38.00    EUR 2,280.00", 22),
                ("Balsamic vinegar, 500 ml              120     EUR 6.50      EUR 780.00", 22),
                ("Discount 5%                                                -EUR 153.00", 22),
                ("", 20),
                ("Imponibile (subtotal)                                    EUR 2,907.00", 24),
                ("IVA 10%                                                    EUR 290.70", 24),
                ("Totale fattura                                           EUR 3,197.70", 30),
            ]
        ],
        {
            "invoice_number": "2026/118",
            "invoice_date": "2026-05-11",
            "due_date": "2026-06-10",
            "currency": "EUR",
            "vendor_name": "Fabbrica Lucchese S.r.l.",
            "vendor_tax_id": "IT01987650463",
            "customer_name": "Mercato Verde S.p.A.",
            "subtotal": "2907.00",
            "tax_amount": "290.70",
            "total_amount": "3197.70",
        },
        ["2280.00", "780.00", "-153.00"],
    ),
    _doc(
        "aud-total-only",
        "png",
        [
            [
                ("Bondi Bike Repairs", 34),
                ("ABN 51 824 753 556", 20),
                ("", 20),
                ("Tax invoice  #BB-2291", 30),
                ("29 November 2026", 24),
                ("", 20),
                ("Customer: Liam Chen", 22),
                ("", 20),
                ("Full service, new chain and brake pads", 22),
                ("", 20),
                ("Total (incl. GST)                                   AUD 385.00", 30),
            ]
        ],
        {
            "invoice_number": "BB-2291",
            "invoice_date": "2026-11-29",
            "due_date": None,
            "currency": "AUD",
            "vendor_name": "Bondi Bike Repairs",
            "vendor_tax_id": "51 824 753 556",
            "customer_name": "Liam Chen",
            "subtotal": None,
            "tax_amount": None,
            "total_amount": "385.00",
        },
        # One billed service whose only printed amount is the total: an AP clerk keys it as a
        # single line at 385.00 (relabelled after review of eval run 1; see journal, Phase 8).
        ["385.00"],
    ),
    _doc(
        "not-an-invoice",
        "png",
        [
            [
                ("Harbourview Community Library", 34),
                ("", 20),
                ("Newsletter - Autumn 2026", 30),
                ("", 20),
                ("Our reading room reopens on 1 October after renovation.", 22),
                ("Volunteers meet every Thursday at 6 pm in the annex.", 22),
                ("The book sale raised funds for 40 new children's titles.", 22),
                ("", 20),
                ("Thank you to everyone who supported us this year.", 22),
            ]
        ],
        dict.fromkeys(_FIELDS),
        [],
        is_invoice=False,
    ),
]


def _render_page(lines: Page, *, noisy: bool, seed: int) -> Image.Image:
    image = Image.new("RGB", (1240, 1754), "white")  # A4 @ 150 dpi
    draw = ImageDraw.Draw(image)
    y = 80
    for text, size in lines:
        draw.text((80, y), text, fill="black", font=ImageFont.load_default(size=size))
        y += int(size * 1.9)
    if noisy:  # phone-scan look: slight rotation, blur, speckle, grey paper
        rng = random.Random(seed)  # noqa: S311 - deterministic scan noise, not security
        image = image.rotate(1.2, fillcolor="white", resample=Image.Resampling.BICUBIC)
        image = image.filter(ImageFilter.GaussianBlur(0.8))
        pixels = image.load()
        if pixels is None:
            raise RuntimeError("PIL returned no pixel access")
        for _ in range(12_000):
            x, yy = rng.randrange(image.width), rng.randrange(image.height)
            shade = rng.randrange(120, 230)
            pixels[x, yy] = (shade, shade, shade)
        image = Image.blend(image, Image.new("RGB", image.size, (236, 232, 222)), 0.12)
    return image


def render(doc: dict[str, Any]) -> tuple[bytes, str, str]:
    pages = [
        _render_page(p, noisy=doc.get("noisy", False), seed=i) for i, p in enumerate(doc["pages"])
    ]
    buf = io.BytesIO()
    fmt = doc["format"]
    if fmt == "pdf":
        pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:], resolution=150)
        return buf.getvalue(), "pdf", "application/pdf"
    if fmt == "jpeg":
        pages[0].save(buf, format="JPEG", quality=70)
        return buf.getvalue(), "jpg", "image/jpeg"
    pages[0].save(buf, format="PNG")
    return buf.getvalue(), "png", "image/png"


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    entries = []
    for doc in DOCS:
        data, ext, mime = render(doc)
        name = f"{doc['id']}.{ext}"
        (OUT / name).write_bytes(data)
        entries.append(
            {
                "id": doc["id"],
                "file": name,
                "mime_type": mime,
                "pages": len(doc["pages"]),
                "is_invoice": doc.get("is_invoice", True),
                "expected": doc["expected"],
                "line_item_amounts": doc["line_item_amounts"],
            }
        )
        print(f"{name:28} {len(data):>9,} B  {len(doc['pages'])} page(s)")
    labels = {"version": 1, "schema_id": "invoice.v1", "synthetic": True, "documents": entries}
    (OUT / "labels.json").write_text(json.dumps(labels, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(entries)} documents + labels.json to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
