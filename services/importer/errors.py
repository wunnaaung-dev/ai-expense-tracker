"""Domain errors for the import flow; mapped to typed bodies in core/errors.py."""


class ImportParseError(Exception):
    """The upload isn't a readable .xlsx/.csv (400 import_unreadable)."""


class ImportUnsupportedFormatError(Exception):
    """The upload's extension isn't .xlsx or .csv — .xls included (415 import_unsupported_format)."""


class ImportTooLargeError(Exception):
    """The upload is bigger than MAX_IMPORT_BYTES (413 import_too_large)."""

    def __init__(self, limit: int):
        super().__init__(f"File is larger than the {limit} byte limit")
        self.max = limit


class ImportTooManyRowsError(Exception):
    """The sheet holds more than MAX_IMPORT_ROWS data rows (413 import_too_many_rows)."""

    def __init__(self, limit: int):
        super().__init__(f"File has more than {limit} rows")
        self.max = limit


class ImportNoHeaderError(Exception):
    """No row in the file looks like a header (422 import_no_header)."""


class ImportInvalidMappingError(Exception):
    """The client's mapping is malformed or points outside the file (422 import_invalid_mapping)."""


class ImportDuplicateRowError(Exception):
    """The same row hash appears twice in one commit payload (422 import_duplicate_row)."""
