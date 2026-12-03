"""Reprice a recovered offer without rebuilding its unknown contractual scope."""
import io

from openpyxl import load_workbook
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen.canvas import Canvas


def revise_archived_offer(original_pdf, original_excel, reference, quoted, agreed):
    """The accepted amount leads the project PDF; original pages follow as reference."""
    xl = load_workbook(io.BytesIO(original_excel))
    try:
        ws = xl['ODS']
        from payment_receipts import money
        if money(ws['E47'].value) != quoted or not 0 < agreed < quoted:
            raise ValueError("Le tarif de l’Excel archivé ne correspond pas au prix proposé.")
        if '_loi16' in xl.sheetnames:
            visible = ws['B24']
            original = f'{quoted:,.2f} $ CAD'
            if not isinstance(visible.value, str) or not visible.value.startswith(original):
                raise ValueError("Le tarif visible de l’Excel archivé n’a pas pu être vérifié.")
            visible.value = f'{agreed:,.2f} $ CAD' + visible.value[len(original):]
        elif (ws['D47'].value != 1 or str(ws['F47'].value or '').upper().replace(' ', '') != '=E47*D47'
              or str(ws['F48'].value or '').upper().replace(' ', '') != '=SUM(F47:F47)'):
            raise ValueError("Vérifiez le calcul des honoraires de l’Excel archivé avant conversion.")
        ws['E47'] = float(agreed)
        if xl.calculation is not None:
            xl.calculation.fullCalcOnLoad = True
        excel = io.BytesIO()
        xl.save(excel)
    finally:
        xl.close()

    front = io.BytesIO()
    canvas = Canvas(front, pagesize=letter)
    canvas.setFont('Helvetica-Bold', 15)
    canvas.drawString(54, 744, 'Metra Consultation Inc.')
    canvas.setFont('Helvetica-Bold', 13)
    canvas.drawString(54, 708, 'Honoraires convenus / Agreed fees')
    canvas.setFont('Helvetica', 11)
    lines = [
        f'Offre / Proposal: {reference}',
        f'Prix initial / Original quote: CAD {quoted:,.2f}',
        f'Rabais / Discount: CAD {quoted - agreed:,.2f}',
        f'Prix convenu avant taxes / Agreed fee before tax: CAD {agreed:,.2f}',
        '',
        'Ce montant remplace le prix figurant dans les pages d’origine ci-dessous.',
        'Les autres modalités de l’offre demeurent inchangées.',
        'This amount supersedes the price on the original pages below.',
        'All other proposal terms remain unchanged.',
    ]
    area = canvas.beginText(54, 681)
    area.setLeading(19)
    for line in lines:
        area.textLine(line)
    canvas.drawText(area)
    canvas.save()
    front.seek(0)
    reader = PdfReader(io.BytesIO(original_pdf))
    root = reader.trailer['/Root']
    fields = reader.get_fields() or {}
    if (root.get('/Perms') or root.get('/DSS')
            or any(field.get('/FT') == '/Sig' and field.get('/V') for field in fields.values())):
        raise ValueError("Le PDF original est signé. Joignez un avenant sans modifier le PDF signé.")
    if not reader.pages:
        raise ValueError("Le PDF original de l’offre ne contient aucune page.")
    writer = PdfWriter()
    writer.append(PdfReader(front), import_outline=False)
    writer.append(reader, import_outline=False)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue(), excel.getvalue()

