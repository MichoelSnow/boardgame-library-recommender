from reportlab.pdfgen import canvas
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.graphics import renderPDF
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.pdfbase.pdfmetrics import getAscentDescent

# QR code values
values = [f"TEAHOT{i:05d}" for i in range(1, 481)]

skip_labels = 0

# Avery 8167 dimensions
label_width = 1.75 * inch
label_height = 0.50 * inch
left_margin = 0.30 * inch
top_margin = 0.50 * inch
horizontal_pitch = 2.05 * inch
vertical_pitch = 0.50 * inch

# QR code settings
qr_size = 0.42 * inch
qr_left_margin = 0.04 * inch
font_size = 9
font_name = "Helvetica"

# Draw label boundaries for debugging
debug = False

c = canvas.Canvas("labels_qr.pdf", pagesize=letter)

for i, value in enumerate(values, start=skip_labels):
    if i > skip_labels and i % 80 == 0:
        c.showPage()

    row, col = divmod(i % 80, 4)

    x = left_margin + col * horizontal_pitch
    y = letter[1] - top_margin - row * vertical_pitch - label_height

    # Generate QR code
    qr = QrCodeWidget(
        value, barLevel="M", barBorder=4, barWidth=qr_size, barHeight=qr_size
    )

    drawing = Drawing(qr_size, qr_size)
    drawing.add(qr)

    # Position QR code on the left, vertically centered
    qx = x + qr_left_margin
    qy = y + (label_height - qr_size) / 2

    renderPDF.draw(drawing, c, qx, qy)

    # Center text in the remaining space
    text_left = qx + qr_size
    text_right = x + label_width
    tx = (text_left + text_right) / 2

    # Vertically center text
    ascent, descent = getAscentDescent(font_name, font_size)
    ty = y + label_height / 2 - (ascent + descent) / 2

    c.setFont(font_name, font_size)
    c.drawCentredString(tx, ty, value)

    # Optional label boundary
    if debug:
        c.rect(x, y, label_width, label_height)

c.save()
