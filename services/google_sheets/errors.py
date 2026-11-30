from services.storage.errors import StorageSchemaBrokenError


class SheetSchemaBrokenError(StorageSchemaBrokenError):
    """Raised when a required column (or the transactions tab) can't be found."""


class SpreadsheetMissingError(Exception):
    """Raised when the user's spreadsheet was deleted or trashed."""
