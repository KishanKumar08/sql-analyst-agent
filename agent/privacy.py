"""Finding and masking contact details (email addresses, phone numbers)."""
import re

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"\+\d[\d\s().-]{7,}\d")
ASKS_FOR_CONTACT = re.compile(r"\b(e-?mail|phone|contact|address|fax)", re.I)


def find_contacts(text: str) -> list[str]:
    return EMAIL.findall(text) + PHONE.findall(text)


def mask_contacts(value):
    """For sample rows: the model needs to see that a column holds emails, not whose."""
    if not isinstance(value, str):
        return value
    return PHONE.sub("<phone>", EMAIL.sub("<email>", value))
