from reportlab.pdfgen import canvas
from reportlab.graphics.barcode import code128
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch

# Barcode values
values = [f"TEAICED{i:05d}" for i in range(1, 7)]


# Avery 8167 dimensions
label_width = 1.75 * inch
label_height = 0.5 * inch
# left_margin = 0.28125 * inch
left_margin = 0.30 * inch
top_margin = 0.5 * inch
# horizontal_pitch = 2.0625 * inch
horizontal_pitch = 2.05 * inch
vertical_pitch = 0.50 * inch

c = canvas.Canvas("labels.pdf", pagesize=letter)

for i, value in enumerate(values):
    if i > 0 and i % 80 == 0:
        c.showPage()

    row, col = divmod(i % 80, 4)

    x = left_margin + col * horizontal_pitch
    y = letter[1] - top_margin - (row + 1) * label_height

    barcode = code128.Code128(
        value,
        # barHeight=0.22 * inch,
        barHeight=0.18 * inch,
        barWidth=0.0085 * inch,
        quiet=True,
        # lquiet=0.10 * inch,
        # rquiet=0.10 * inch
    )

    # center barcode horizontally
    bx = x + (label_width - barcode.width) / 2
    by = y + 0.20 * inch
    barcode.drawOn(c, bx, by)

    # center text horizontally
    font_size = 7
    c.setFont("Helvetica", font_size)
    text_width = c.stringWidth(value, "Helvetica", font_size)
    tx = x + (label_width - text_width) / 2
    ty = y + 0.07 * inch
    c.drawString(tx, ty, value)

    # barcode.drawOn(c, x, y + 0.22 * inch)
    c.rect(x, y, label_width, label_height)
    # c.setFont("Helvetica", 10)
    # c.drawString(x + barcode.lquiet, y + 0.06 * inch, value)

c.save()
