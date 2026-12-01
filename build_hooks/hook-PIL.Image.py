# Summary cards open bundled PNGs and copy a BMP/DIB to the Windows clipboard.
# Pillow registers format plugins at import time. Keep these two available without
# collecting every optional ImagePlugin and its native codecs into the executable.
hiddenimports = ["PIL.BmpImagePlugin", "PIL.PngImagePlugin"]
