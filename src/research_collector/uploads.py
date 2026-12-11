"""Strict parsing of small multipart/form-data bodies from the app's own forms.

Python 3.12 has no non-deprecated multipart parser in the standard library,
so this uses the email package, which handles MIME parts, and then checks
the result against an exact list of expected fields.
"""

from dataclasses import dataclass
from email import policy
from email.parser import BytesParser


class UploadError(ValueError):
    """The body is not a well-formed upload from the expected form."""


@dataclass(frozen=True)
class UploadedFile:
    filename: str
    data: bytes


def boundary_of(content_type: str) -> str | None:
    """Return the boundary of a multipart/form-data Content-Type, or None."""
    if not content_type.isascii():
        return None
    kind, _, parameters = content_type.partition(";")
    if kind.strip().lower() != "multipart/form-data":
        return None
    for parameter in parameters.split(";"):
        name, _, value = parameter.strip().partition("=")
        if name.lower() == "boundary":
            value = value.strip('"')
            if 1 <= len(value) <= 70 and value.isascii():
                return value
    return None


def parse_form_data(
    content_type: str, body: bytes, text_fields: set[str], file_fields: set[str],
    multi_file_fields: set[str] = frozenset(), max_files: int = 50,
) -> dict[str, str | UploadedFile | list[UploadedFile]]:
    """Parse a body that must hold each named field exactly once.

    A field in multi_file_fields (an input with the multiple attribute) may
    repeat up to max_files times and is returned as a list of files.
    """
    if boundary_of(content_type) is None:
        raise UploadError("not multipart/form-data")
    message = BytesParser(policy=policy.HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("ascii") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    )
    if not message.is_multipart() or message.defects:
        raise UploadError("malformed body")
    fields: dict = {name: [] for name in multi_file_fields}
    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data" or part.defects:
            raise UploadError("malformed part")
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str) or name in fields and name not in multi_file_fields:
            raise UploadError("unexpected or repeated field")
        payload = part.get_payload(decode=True) or b""
        if name in multi_file_fields:
            if len(fields[name]) >= max_files:
                raise UploadError("too many files")
            filename = part.get_filename() or ""
            if filename or payload:  # an empty part means no file was chosen
                fields[name].append(UploadedFile(filename[-200:], payload))
        elif name in file_fields:
            filename = part.get_filename() or ""
            fields[name] = UploadedFile(filename[-200:], payload)
        elif name in text_fields:
            try:
                fields[name] = payload.decode("utf-8")
            except UnicodeDecodeError as error:
                raise UploadError("text field is not UTF-8") from error
        else:
            raise UploadError("unexpected field")
    if set(fields) != text_fields | file_fields | multi_file_fields:
        raise UploadError("missing field")
    return fields
