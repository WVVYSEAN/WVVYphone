"""
Reading a spreadsheet somebody else made.

Manually loaded lists arrive in whatever shape the person who exported them
happened to use — a CRM export, a conference list, a broker's spreadsheet with
two header rows and a logo in cell A1. Nothing here tries to be clever about
what the columns mean; that is the mapping step, and a human does it. This
module's only job is to turn a file into a rectangle of strings and a list of
column names, and to be honest when it cannot.

The guessing that does happen is confined to `guess_mapping`, which reads the
header text and nothing else. It is a starting position for the person doing the
mapping, not an answer — a wrong guess they can see and correct costs less than
a dozen empty dropdowns.
"""
import csv
import io
import re

# Big enough for the lists these are in practice, small enough that a stray
# 400 MB export cannot take the web worker down with it.
MAX_BYTES = 12 * 1024 * 1024

# Rows past this are ignored. A file this long is a data migration, not a lead
# list, and every row costs a ZeroBounce credit.
MAX_ROWS = 20_000

# What the preview shows. Enough to recognise a column by its values when the
# header is unhelpful ("Field 7"), few enough to read at a glance.
SAMPLE_ROWS = 5

CSV_EXTENSIONS   = ('.csv', '.tsv', '.txt')
EXCEL_EXTENSIONS = ('.xlsx', '.xlsm')


class UnreadableFile(Exception):
    """The file cannot be turned into rows, with a reason worth showing."""


# The fields a column can be pointed at. Order is the order of the dropdown, so
# the ones every list has come first.
FIELDS = [
    ('name',               'Name'),
    ('first_name',         'First name'),
    ('last_name',          'Last name'),
    ('email',              'Email'),
    ('phone',              'Phone'),
    ('company',            'Company'),
    ('role',               'Job title'),
    ('location',           'Location'),
    ('industry',           'Industry'),
    ('company_domain',     'Company domain'),
    ('linkedin',           'LinkedIn URL'),
    ('relationship_owner', 'Owner'),
    ('notes',              'Notes'),
]
FIELD_KEYS = {key for key, _ in FIELDS}

# Header text → field. Matched against the header lowercased with everything
# that is not a letter or a digit removed, so "E-mail Address", "email_address"
# and "Email address" are all one key.
_HEADER_HINTS = {
    'name':                   'name',
    'fullname':               'name',
    'contactname':            'name',
    'contact':                'name',
    'leadname':               'name',
    'person':                 'name',
    'firstname':              'first_name',
    'fname':                  'first_name',
    'givenname':              'first_name',
    'first':                  'first_name',
    'lastname':               'last_name',
    'lname':                  'last_name',
    'surname':                'last_name',
    'familyname':             'last_name',
    'last':                   'last_name',
    'email':                  'email',
    'emailaddress':           'email',
    'emailaddresses':         'email',
    'workemail':              'email',
    'businessemail':          'email',
    'primaryemail':           'email',
    'mail':                   'email',
    'phone':                  'phone',
    'phonenumber':            'phone',
    'telephone':              'phone',
    'tel':                    'phone',
    'mobile':                 'phone',
    'mobilephone':            'phone',
    'cell':                   'phone',
    'cellphone':              'phone',
    'directdial':             'phone',
    'workphone':              'phone',
    'company':                'company',
    'companyname':            'company',
    'organization':           'company',
    'organisation':           'company',
    'organizationname':       'company',
    'account':                'company',
    'accountname':            'company',
    'employer':               'company',
    'business':               'company',
    'title':                  'role',
    'jobtitle':               'role',
    'role':                   'role',
    'position':               'role',
    'jobrole':                'role',
    'designation':            'role',
    'location':               'location',
    'city':                   'location',
    'address':                'location',
    'citystate':              'location',
    'region':                 'location',
    'country':                'location',
    'state':                  'location',
    'industry':               'industry',
    'sector':                 'industry',
    'vertical':               'industry',
    'domain':                 'company_domain',
    'companydomain':          'company_domain',
    'website':                'company_domain',
    'websiteurl':             'company_domain',
    'url':                    'company_domain',
    'companywebsite':         'company_domain',
    'linkedin':               'linkedin',
    'linkedinurl':            'linkedin',
    'linkedinprofile':        'linkedin',
    'profileurl':             'linkedin',
    'owner':                  'relationship_owner',
    'assignedto':             'relationship_owner',
    'accountowner':           'relationship_owner',
    'repname':                'relationship_owner',
    'rep':                    'relationship_owner',
    'notes':                  'notes',
    'note':                   'notes',
    'comments':               'notes',
    'comment':                'notes',
    'description':            'notes',
}


def _normalise_header(text):
    return re.sub(r'[^a-z0-9]', '', (text or '').strip().lower())


def _clean(value):
    """One cell as a trimmed string. Excel hands back dates, ints and None."""
    if value is None:
        return ''
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float) and value.is_integer():
        # Phone numbers and postcodes come back as floats from Excel, and
        # "5551234567.0" is not a phone number.
        return str(int(value))
    return str(value).strip()


def _trim_trailing_blanks(rows):
    while rows and not any(cell for cell in rows[-1]):
        rows.pop()
    return rows


def _read_csv(raw):
    # Excel on Windows writes cp1252 and calls it nothing; a BOM means utf-8.
    for encoding in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise UnreadableFile('That file is not text this can read.')

    # Sniffing on a slice: a comma inside a quoted address on row 900 should not
    # get a vote, and the first few lines are where the delimiter is decidable.
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t|')
    except csv.Error:
        dialect = csv.excel

    rows = []
    for row in csv.reader(io.StringIO(text), dialect):
        rows.append([_clean(cell) for cell in row])
        if len(rows) > MAX_ROWS + 1:
            break
    return _trim_trailing_blanks(rows)


def _read_excel(raw):
    try:
        from openpyxl import load_workbook
    except ImportError:                                    # pragma: no cover
        raise UnreadableFile('Excel files cannot be read on this server.')

    try:
        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:
        raise UnreadableFile(f'That workbook could not be opened ({exc}).')

    try:
        # The first sheet holding anything. Exports routinely lead with an empty
        # "Instructions" or "Cover" tab.
        for sheet in book.worksheets:
            rows = []
            for row in sheet.iter_rows(values_only=True):
                rows.append([_clean(cell) for cell in row])
                if len(rows) > MAX_ROWS + 1:
                    break
            rows = _trim_trailing_blanks(rows)
            if rows:
                return rows
        return []
    finally:
        book.close()


def read(upload):
    """
    Rows of strings from an uploaded CSV or Excel file.

    Returns a list of lists, ragged rows padded to the widest one. Raises
    `UnreadableFile` with something worth showing the user.
    """
    name = (getattr(upload, 'name', '') or '').lower()
    raw  = upload.read() if hasattr(upload, 'read') else upload

    if not raw:
        raise UnreadableFile('That file is empty.')
    if len(raw) > MAX_BYTES:
        raise UnreadableFile(
            f'That file is {len(raw) / 1024 / 1024:.0f} MB — the limit is '
            f'{MAX_BYTES // 1024 // 1024} MB.'
        )

    if name.endswith(EXCEL_EXTENSIONS):
        rows = _read_excel(raw)
    elif name.endswith(CSV_EXTENSIONS):
        rows = _read_csv(raw)
    elif name.endswith('.xls'):
        raise UnreadableFile(
            'That is the old .xls format. Open it in Excel and save it as .xlsx, '
            'or export it as CSV.'
        )
    else:
        raise UnreadableFile('Upload a .csv or .xlsx file.')

    if not rows:
        raise UnreadableFile('That file has no rows in it.')

    width = max(len(row) for row in rows)
    return [row + [''] * (width - len(row)) for row in rows]


def describe(rows, has_header=True):
    """
    Column names and a preview, given the rows and whether row one is a header.

    Without a header the columns are named by position, because "Column 3" is
    still something a person can point at a dropdown next to.
    """
    if not rows:
        return [], [], 0

    width = len(rows[0])
    if has_header:
        columns = [
            (rows[0][i] or f'Column {i + 1}').strip()[:120] or f'Column {i + 1}'
            for i in range(width)
        ]
        body = rows[1:]
    else:
        columns = [f'Column {i + 1}' for i in range(width)]
        body = rows

    return columns, body[:SAMPLE_ROWS], len(body)


def guess_mapping(columns):
    """
    A first pass at column → field, from the header text alone.

    Exact matches only, and each field is claimed once — the first column called
    something like "email" wins, and a later "Personal Email" is left unmapped
    rather than silently overwriting it.
    """
    mapping = {}
    claimed = set()
    for index, column in enumerate(columns):
        field = _HEADER_HINTS.get(_normalise_header(column))
        if field and field not in claimed:
            mapping[str(index)] = field
            claimed.add(field)
    return mapping


def apply_mapping(row, mapping):
    """
    One row of the file as contact fields.

    `mapping` is {column index as a string: field key}. Two columns pointed at
    the same field are joined with a space, which is how a file with separate
    First and Last columns becomes a name.
    """
    out = {}
    for index_str, field in mapping.items():
        if field not in FIELD_KEYS:
            continue
        try:
            value = row[int(index_str)]
        except (ValueError, IndexError):
            continue
        value = (value or '').strip()
        if not value:
            continue
        out[field] = f'{out[field]} {value}'.strip() if field in out else value

    # First and last are a convenience of the mapping UI, not fields on a
    # contact. A name given outright wins over one assembled from parts.
    parts = ' '.join(p for p in (out.pop('first_name', ''), out.pop('last_name', '')) if p)
    if parts and not out.get('name'):
        out['name'] = parts

    return out
