"""Clipboard sync via NSPasteboard."""

import logging

from AppKit import (
    NSPasteboard,
    NSPasteboardTypePNG,
    NSPasteboardTypeString,
    NSPasteboardTypeTIFF,
)

log = logging.getLogger(__name__)


def read_clipboard() -> tuple[str, bytes] | None:
    """Read the current clipboard contents.

    Returns (content_type, data) or None if clipboard is empty.
    content_type is "text" or "image".
    """
    pb = NSPasteboard.generalPasteboard()

    # Try text first
    text = pb.stringForType_(NSPasteboardTypeString)
    if text:
        return ("text", text.encode("utf-8"))

    # Try image (PNG preferred, fall back to TIFF)
    png_data = pb.dataForType_(NSPasteboardTypePNG)
    if png_data:
        return ("image", bytes(png_data))

    tiff_data = pb.dataForType_(NSPasteboardTypeTIFF)
    if tiff_data:
        return ("image", bytes(tiff_data))

    return None


def write_clipboard(content_type: str, data: bytes) -> bool:
    """Write data to the clipboard.

    Args:
        content_type: "text" or "image"
        data: The raw bytes to write.

    Returns True if successful.
    """
    pb = NSPasteboard.generalPasteboard()
    pb.clearContents()

    if content_type == "text":
        text = data.decode("utf-8")
        success = pb.setString_forType_(text, NSPasteboardTypeString)
        if success:
            log.debug("Wrote %d chars to clipboard", len(text))
        return bool(success)

    if content_type == "image":
        # Write as PNG
        ns_data = __import__("Foundation").NSData.dataWithBytes_length_(data, len(data))
        success = pb.setData_forType_(ns_data, NSPasteboardTypePNG)
        if success:
            log.debug("Wrote %d bytes image to clipboard", len(data))
        return bool(success)

    log.warning("Unknown clipboard content type: %s", content_type)
    return False
