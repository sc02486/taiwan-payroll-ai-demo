"""House colours for every report (register Excel/PDF, payslip PDF) and the demo pages.

Muji-style: warm paper, charcoal text and one brand colour (seal red), used only where the eye
must go (the net pay, a draft title, something stopped). Change a colour here and every report
follows; the demo web page and overview PDF use the same values in their CSS.
Hex strings without '#', as openpyxl wants them."""

INK = "2B2B2B"          # text, rules
ACCENT = "B8322A"       # seal red: net pay band, draft title, totals line
ACCENT_TINT = "FBEDEA"  # light seal red: net pay box on the payslip
PAPER = "F7F4EE"        # warm paper: column headers
BAND = "EAE5DC"         # band header row (all bands but net pay)
SUBTOTAL = "F3EFE7"     # cost-centre subtotal rows
TOTAL = "E6DFD2"        # grand total row
LINE = "CFC9BE"         # grid lines
MUTED = "6B6B6B"        # notes


def hx(code: str) -> str:
    """'#RRGGBB' for reportlab."""
    return "#" + code
