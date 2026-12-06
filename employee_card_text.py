"""Local extraction of suggested employee-card values from pasted plain text."""
import re
from collections import defaultdict
from datetime import date

LABELS = {
    "name": ("full name", "name", "namn", "fullständigt namn", "фио", "имя и фамилия", "имя", "піб"),
    "personnummer": ("personnummer", "personnumer", "personummer", "person nummer", "personnr", "person nr", "pers.nr", "pnr", "персоннуммер", "персоннумер"),
    "identifier": ("персональный номер", "персональний номер", "personal identity number", "личный номер"),
    "samordningsnummer": ("samordningsnummer", "samordningsnr", "координационный номер"),
    "phone": ("phone number", "phone", "mobile", "mobilnummer", "mobil", "telefonnummer", "telefon", "tel",
              "номер телефона", "номер телефону", "телефон", "тел"),
    "email": ("e-postadress", "e-post", "e-mail", "email", "электронная почта", "почта", "пошта"),
    "address": ("street address", "home address", "address", "gatuadress", "adress", "адрес проживания", "живу по адресу", "адреса", "адрес"),
    "postal_code": ("postal code", "postnummer", "postnr", "zip code", "индекс", "індекс"),
    "city": ("postort", "stad", "city", "город", "місто"),
    "country": ("country", "land", "страна", "країна"),
    "bank_name": ("bank name", "banknamn", "bank", "название банка", "банк"),
    "account_holder": ("account holder", "kontohavare", "kontoinnehavare", "владелец счёта", "владелец счета"),
    "clearing": ("clearing number", "clearingnummer", "clearingnr", "clearing", "клиринг"),
    "account_number": ("bank account number", "account number", "bankkontonummer", "kontonummer", "kontonr", "konto",
                       "номер счёта", "номер счета", "номер рахунку"),
    "iban": ("iban",), "bic": ("bic/swift", "swift/bic", "bic", "swift"),
    "start_date": ("start date", "startdatum", "anställningsdatum", "дата начала работы", "дата приёма", "дата приема"),
    "end_date": ("end date", "slutdatum", "дата окончания работы", "дата увольнения"),
    "birth_date": ("дата рождения", "дата народження", "födelsedatum", "date of birth", "birth date", "dob"),
}
KEY = {label: key for key, labels in LABELS.items() for label in labels}
LABEL = re.compile(r"(?<![\w@.-])(" + "|".join(re.escape(s) for s in sorted(KEY, key=len, reverse=True))
                   + r")(?![\w@-]|\.\w)\.?[ \t]*(?P<separator>[:=]|[–—]|-[ \t])?[ \t]*", re.I)
EMAIL = re.compile(r"[\w.!#$%&'*+/=?^_{}|~-]+@[\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"\+?[\d(][\d ()-]{5,23}\d")
ID_NUMBER = re.compile(r"(?<!\w)((?:(?:19|20)\d{2}|\d{2})[-.]?\d{2}[-.]?\d{2})[ \t]*([-+]?)[ \t]*(\d{4})(?!\w)")
POST_CITY = re.compile(r"(?:SE-)?(\d{3} ?\d{2})[ ,]+([^\W\d_][^\d,;:@]{0,60})", re.I)
STREET = re.compile(r"[\w .'-]*(?:gatan|vägen|vagen|gränd|grand|stigen|torget|backen|plan|allé|allén|väg|gata)\s+\d+[A-Za-z]?\b(?:[ ,]+lgh\.?\s*\d{4}\b)?", re.I)
BANK_NAME = re.compile(r"Swedbank|SEB|Handelsbanken|Nordea|Danske Bank|Länsförsäkringar Bank|ICA Banken|Skandiabanken|Lunar(?: Bank)?", re.I)
BANK_NUMBERS = r"(?P<clearing>\d{4}(?:-?\d)?)\b[\s,;]+(?P<account>\d{6,12})"
BANK_FIRST = re.compile(rf"(?<!\w)(?P<bank>{BANK_NAME.pattern})[\s,:;]+{BANK_NUMBERS}(?![\w-])", re.I)
BANK_LAST = re.compile(rf"(?<![\w+-]){BANK_NUMBERS}[\s,;]+(?P<bank>{BANK_NAME.pattern})(?!\w)", re.I)
NAME_WORD = r"[^\W\d_]+(?:[-’'][^\W\d_]+)*"
FULL_NAME = re.compile(rf"{NAME_WORD}(?: +{NAME_WORD}){{1,3}}")
STAMP_DATE = r"\d{1,4}[-./]\d{1,2}[-./]\d{1,4}"
STAMP_TIME = r"\d\d?:\d\d(?::\d\d)?"
CHAT_PREFIX = re.compile(rf"^\[?(?:{STAMP_DATE},?\s+{STAMP_TIME}|{STAMP_TIME},?\s+{STAMP_DATE})\]?\s*[-–]?\s*[^:\n]{{1,60}}:\s*")


def personal_number(match, *, labelled):
    birth = re.sub(r"\D", "", match[1])
    number = birth + match[2] + match[3]
    if labelled:
        return number
    yy, mm, dd = birth[-6:-4], birth[-4:-2], int(birth[-2:])
    try:
        date(int(birth[:-4]) if len(birth) == 8 else 2000 + int(yy), int(mm), dd - 60 if dd > 60 else dd)
    except ValueError:
        return None
    if len(birth) == 6 and birth.startswith("07"):
        return None
    if len(birth) == 6 and not match[2]:
        # A plain ten-digit sequence can also be an account or phone number.
        digits = [int(n) for n in birth + match[3]]
        products = [n * (2 if i % 2 == 0 else 1) for i, n in enumerate(digits)]
        if sum(p // 10 + p % 10 for p in products) % 10:
            return None
    return number


def comparable_phone(number):
    digits = re.sub(r"\D", "", number)
    if number.startswith("+46"):
        return "0" + digits[2:]
    if digits.startswith("0046"):
        return "0" + digits[4:]
    return digits if not number.startswith("+") else "+" + digits


def contract_fields(lines):
    """Translate the two Swedish contract layouts into labelled employee fields.

    None means ordinary pasted text. An unrecognised contract layout yields
    no fields so company details cannot leak into the employee suggestions.
    """
    rows = [" ".join(line.rstrip().rstrip("\\").split()) for line in lines]
    headings = [row.casefold().rstrip(":") for row in rows]
    if "anställningsavtal" not in headings and not (
            "arbetsgivare" in headings and "anställd" in headings):
        return None
    if headings.count("anställningsavtal") > 1:
        return []

    fields = []
    date_value = r"\d{4}-\d{2}-\d{2}"
    if "namn personnummer" in headings or "namn samordningsnummer" in headings:
        # A copied Fortnox-style PDF lists column headings first, then values.
        # Only the name/identity row identifies the start of the employee block.
        identities = []
        for index, row in enumerate(rows):
            name, sep, number = row.rpartition(" ")
            match = ID_NUMBER.fullmatch(number)
            if sep and FULL_NAME.fullmatch(name) and match and personal_number(match, labelled=False):
                identities.append((index, name, match))
        if len(identities) != 1:
            return []
        index, name, identity = identities[0]
        id_type = "samordningsnummer" if int(identity[1][-2:]) > 60 else "personnummer"
        fields.extend([("name", name), (id_type, identity[0])])
        for row in rows[index + 1:index + 3]:
            bank = re.search(rf"(?<!\S)({BANK_NAME.pattern})$", row, re.I)
            address = row[:bank.start()].rstrip() if bank else row
            if bank:
                fields.append(("bank_name", bank[1]))
            if STREET.fullmatch(address):
                fields.append(("address", address))
            numbers = re.search(rf"(?<!\S){BANK_NUMBERS}$", row)
            post = row[:numbers.start()].rstrip() if numbers else row
            if POST_CITY.fullmatch(post):
                fields.append(("postal_code", post))
                if numbers:
                    fields.extend([("clearing", numbers["clearing"]), ("account_number", numbers["account"])])
        # The role and hire date form one row. Other dates may be signatures
        # or the start/end of a trial period and must not set employment dates.
        if "anställning/befattning tillträdesdatum" in headings:
            for idx in range(index + 1, len(rows)):
                next_row = headings[idx + 1] if idx + 1 < len(rows) else ""
                if headings[idx - 1] == "kontonr" or next_row.startswith(("den anställde är anställd", "anställningen gäller")):
                    role_date = re.fullmatch(rf"{NAME_WORD}(?:[ /-]+{NAME_WORD})* ({date_value})", rows[idx])
                    if role_date:
                        fields.append(("start_date", role_date[1]))
        return fields

    # SmartReport's own PDF uses labelled values under a separate employee heading.
    if headings.count("anställd") != 1:
        return []
    section = headings.index("anställd") + 1
    labels = {"namn": "name", "personnummer": "personnummer", "samordningsnummer": "samordningsnummer",
              "adress": "address", "postadress": "postal_code", "bank": "bank_name", "telefon": "phone",
              "e-post": "email", "clearingnr": "clearing", "kontonr": "account_number",
              "clearingnr / bic": "clearing", "kontonr / iban": "account_number"}
    for row in rows[section:]:
        label, sep, value = row.partition(":")
        key = label.casefold().strip()
        if not sep or key not in labels:
            break
        value = value.strip()
        if not value.strip("_ "):
            continue
        field = labels[key]
        if key == "clearingnr / bic" and value[0].isalpha():
            field = "bic"
        elif key == "kontonr / iban" and value[0].isalpha():
            field = "iban"
        fields.append((field, value))
    for idx, row in enumerate(rows[section:], section):
        if headings[idx] == "tillträdesdatum" and idx + 1 < len(rows):
            fields.append(("start_date", rows[idx + 1]))
        elif match := re.fullmatch(rf"Tillträdesdatum[: ]+\s*({date_value})", row, re.I):
            fields.append(("start_date", match[1]))
    return fields


def extract_employee_text(text):
    """Return unique proposals and names of ambiguous fields. Never persist input."""
    found = defaultdict(set)

    def add(key, value):
        value = value.strip(" \t,;")
        if key == "phone" and any(comparable_phone(previous) == comparable_phone(value)
                                  for previous in found[key]):
            return
        if value and len(value) <= (500 if key == "address" else 200):
            found[key].add(value)

    def postal(value):
        match = POST_CITY.fullmatch(value.strip())
        if match:
            add("postal_code", match[1])
            add("city", match[2])
        return bool(match)

    def read(key, value):
        value = value.strip(" \t,;")
        if key in ("identifier", "personnummer", "samordningsnummer"):
            for match in ID_NUMBER.finditer(value):
                add("identifier", personal_number(match, labelled=True))
                if key != "identifier":
                    add("identifier_type", key)
        elif key == "email":
            for mail in EMAIL.findall(value):
                add(key, mail)
        elif key == "phone":
            if PHONE.fullmatch(value) and 7 <= len(re.sub(r"\D", "", value)) <= 15:
                add(key, value)
        elif key in ("clearing", "account_number"):
            digits = re.sub(r"\D", "", value)
            valid_length = len(digits) in (4, 5) if key == "clearing" else 4 <= len(digits) <= 30
            if re.fullmatch(r"\d[\d -]*", value) and valid_length:
                add(key, value)
        elif key in ("iban", "bic"):
            compact = value.replace(" ", "").upper()
            pattern = r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}" if key == "iban" else r"[A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?"
            if re.fullmatch(pattern, compact):
                add(key, compact)
        elif key in ("start_date", "end_date", "birth_date"):
            match = re.fullmatch(r"(\d{2})[./](\d{2})[./](\d{4})", value)
            if match:
                value = "-".join((match[3], match[2], match[1]))
            try:
                add(key, date.fromisoformat(value).isoformat())
            except ValueError:
                pass
        elif key == "address":
            match = re.search(r"[ ,]+((?:SE-)?\d{3} ?\d{2}[ ,]+[^\d,;:@]+)$", value, re.I)
            if match and postal(match[1]):
                value = value[:match.start()]
            add(key, value)
        elif key == "postal_code":
            if not postal(value) and re.fullmatch(r"[\w -]{2,12}", value):
                add(key, value)
        else:
            add(key, value)

    def unlabelled(line):
        # Clear e-mails before parsing the surrounding address or telephone.
        line = EMAIL.sub(" ", line).strip(" \t,;")
        if not line:
            return
        number = ID_NUMBER.fullmatch(line)
        if number and (value := personal_number(number, labelled=False)):
            add("identifier", value)
            return
        if re.match(r"^(?:\+|07|0046)", line) and not re.fullmatch(r"\d{6}[-+]\d{4}", line):
            read("phone", line)
        if BANK_NAME.fullmatch(line):
            add("bank_name", line)
        if postal(line):
            return
        street = STREET.match(line)
        if street:
            tail = line[street.end():].strip(" ,")
            if not tail or postal(tail):
                add("address", " ".join(street[0].split()))
        elif re.match(r"^[A-Z]{2}\d{2}", line, re.I):
            read("iban", line)

    def bank_group(match):
        add("bank_name", match["bank"])
        add("clearing", match["clearing"])
        add("account_number", match["account"])
        return ";"

    pending = None
    lines = [raw for raw in text.splitlines() if raw.strip()]
    contract = contract_fields(lines)
    if contract is not None:
        for key, value in contract:
            read(key, value)
        lines = []
    for index, raw in enumerate(lines):
        line = CHAT_PREFIX.sub("", raw.strip()).translate(str.maketrans("‑–−\xa0\u202f", "---  ")).strip()
        line = re.sub(r"^[-•*]\s+", "", line)
        if not line:
            continue
        if line.startswith(">") or re.match(r"^(?:from|to|cc|sent|subject|от|кому|тема|från|till|ämne):", line, re.I):
            pending = None
            continue
        for mail in EMAIL.findall(line):
            add("email", mail)
        if (index == 0 and len(lines) > 1 and FULL_NAME.fullmatch(line)
                and all(part[0].isupper() for part in line.split())
                and not BANK_NAME.fullmatch(line)
                and (PHONE.fullmatch(lines[1].strip()) or EMAIL.fullmatch(lines[1].strip()))):
            add("name", line)
            continue
        line = BANK_LAST.sub(bank_group, BANK_FIRST.sub(bank_group, line)).strip(" \t,;")
        if not line:
            pending = None
            continue
        matches = [m for m in LABEL.finditer(line) if not line[:m.start()].strip()
                   or m["separator"] or line[:m.start()].rstrip().endswith((",", ";"))
                   or (m.end() < len(line) and line[m.end()] in "+0123456789")]
        if matches:
            unlabelled(line[:matches[0].start()].strip(" \t,;"))
            pending = None
            for i, match in enumerate(matches):
                key = KEY[match[1].lower()]
                value = line[match.end():matches[i + 1].start() if i + 1 < len(matches) else None].strip(" \t,;")
                if value:
                    read(key, value)
                else:
                    pending = key if i == len(matches) - 1 else None
        elif pending:
            read(pending, line)
            pending = None
        else:
            unlabelled(line)
    ambiguous = {key for key, values in found.items() if len(values) > 1}
    if ambiguous & {"identifier", "identifier_type"}:
        ambiguous.update(("identifier", "identifier_type"))
    suggestions = {k: next(iter(v)) for k, v in found.items() if k not in ambiguous}
    return suggestions, ambiguous
