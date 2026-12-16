class TtdlError(Exception):
    pass


class InputError(TtdlError):
    pass


class DependencyError(TtdlError):
    pass


class BrowserError(TtdlError):
    pass


class ScraperError(TtdlError):
    pass


class ScraperRejectionError(ScraperError):
    pass


class DownloadError(TtdlError):
    pass


class LiveStreamError(TtdlError):
    pass
