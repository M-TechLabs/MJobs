"""Synthetic rendered custom form image for local OCR tests; no applicant data."""
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont


FORM_LABELS = ("Application form", "Email address", "Full name", "Portfolio link")


def custom_rendered_form(labels=FORM_LABELS, *, width=1200, height=720):
    """Render synthetic form labels into one bounded PNG image."""
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=44)
    top = 80
    for label in labels:
        draw.text((90, top), label, fill="black", font=font)
        top += 130
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
