"""Display populated seller fields and a signature line in an offer draft."""

from docx import Document


def apply_seller(path, seller):
    document = Document(path)
    first = document.paragraphs[0]
    if not seller:
        first.insert_paragraph_before("Реквизиты не заполнены")
    for key, label in (("company", ""), ("phone", "Телефон — "), ("email", "Эл. почта — ")):
        if value := seller.get(key):
            paragraph = first.insert_paragraph_before(f"{label}{value}")
            if key == "company":
                paragraph.runs[0].bold = True
    if person := seller.get("signer"):
        title = seller.get("title")
        signing = f"{title}, {person}" if title else person
        document.add_paragraph(f"Подпись ____________________  {signing}")
    document.save(path)
