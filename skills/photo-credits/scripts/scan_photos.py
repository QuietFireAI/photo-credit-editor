#!/usr/bin/env python3
# Copyright 2026 QuietFireAI / Jeff Phillips. Licensed under the Apache License, Version 2.0.
# SPDX-License-Identifier: Apache-2.0
"""Check that every picture in a website folder has a proper credit, and gather leads for the ones that do not.

Usage:
    python3 scan_photos.py SITE_FOLDER                 report only, changes nothing
    python3 scan_photos.py SITE_FOLDER --write         also add a blank entry for every unlisted picture
    python3 scan_photos.py SITE_FOLDER --check         exit with status 1 unless every picture is complete
    python3 scan_photos.py SITE_FOLDER --json          print the report as JSON

Options:
    --manifest PATH    photo-credits.json location (default: SITE_FOLDER/photo-credits.json)
    --exclude GLOB     skip pictures whose path matches, e.g. --exclude "icons/*" (repeatable)
    --min-kb N         skip pictures smaller than N kilobytes (default 0: skip nothing)
    --min-px N         set aside pictures whose longest side is under N pixels, such as tracking pixels,
                       spacers and small icons (default 100; 0 keeps every picture). Only pictures not yet
                       in photo-credits.json are set aside, and they are always listed, never hidden.

For each picture the scan reports one status:
    complete     has a credit and everything its license calls for
    incomplete   has a credit, but something a proper attribution needs is missing
    no credit    listed, credit blank
    not listed   not in photo-credits.json yet
    no credit needed   marked "skip": true (logo, icon, own graphic)
    too small    not listed, and smaller than --min-px: reported apart, not counted as needing work

An entry may also say where its credit is shown, with "show":
    (left out)   in a caption on the picture and on the credits page
    "page"       on the credits page only
    "none"       recorded but not shown anywhere. A Creative Commons license (other than CC0) requires
                 the credit to be shown, so such an entry counts as incomplete.

For every picture that is not complete it also reports leads: facts that help find the right credit.
    inside the file   author, copyright and similar fields stored in the picture file itself
    on the page       alt text and captions where the picture is used
    file name         a name that matches how a known picture site names its downloads

Leads are evidence for a person to confirm. This script never writes a credit.

Standard library only. Reads files inside SITE_FOLDER. Writes one file, the manifest, and only with --write.
With --write, existing entries are never changed or removed: new blank entries are added at the end.
No network access.
"""
import argparse
import errno
import fnmatch
import json
import os
import posixpath
import re
import stat
import struct
import sys
import tempfile
import zlib
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import unquote

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}
HTML_EXT = {".html", ".htm", ".php"}
TEXT_EXT = HTML_EXT | {
    ".css", ".scss", ".js", ".mjs", ".ts", ".jsx", ".tsx", ".vue", ".astro",
    ".svelte", ".json", ".xml", ".md", ".njk", ".liquid", ".hbs", ".ejs", ".twig", ".txt",
}
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 40 * 1024 * 1024
MAX_PNG_TEXT_CHUNK = 64 * 1024
MAX_PNG_TEXT_TOTAL = 256 * 1024
NOTE = ("Edit with the Photo Credit Editor. One entry per picture. "
        "A picture with a blank credit stays off the credits page.")
FIELDS = ("file", "title", "credit", "source", "license", "link")
REF_TOKEN = re.compile(r"[^\s\"'()<>=,;\\?#]+")
REF_EXTENSION = re.compile(r"\.(?:jpe?g|png|webp|gif|avif)", re.IGNORECASE)
TERMINAL_CONTROLS = {code: "\\x%02x" % code for code in (*range(32), *range(127, 160))}

# File names that match how a picture site names its downloads. A match is a lead, not proof.
NAME_HINTS = (
    (re.compile(r"^\d{2,4}px-", re.I), "Wikimedia Commons"),
    (re.compile(r"unsplash", re.I), "Unsplash"),
    (re.compile(r"pexels", re.I), "Pexels"),
    (re.compile(r"pixabay", re.I), "Pixabay"),
    (re.compile(r"istock", re.I), "iStock"),
    (re.compile(r"shutterstock", re.I), "Shutterstock"),
    (re.compile(r"gettyimages", re.I), "Getty Images"),
    (re.compile(r"adobestock", re.I), "Adobe Stock"),
    (re.compile(r"depositphotos", re.I), "Depositphotos"),
    (re.compile(r"dreamstime", re.I), "Dreamstime"),
    (re.compile(r"freepik", re.I), "Freepik"),
    (re.compile(r"flickr", re.I), "Flickr"),
)


def checked_stat(path, is_type=stat.S_ISREG):
    """Accept regular files or directories reached without following links."""
    info = os.lstat(path)
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if (reparse or not is_type(info.st_mode)
            or os.path.normcase(os.path.realpath(path)) != os.path.normcase(path)):
        raise OSError(errno.EINVAL, "Expected an ordinary path without links", path)
    return info


def open_regular(path, mode, **kwargs):
    def opener(name, flags):
        before = checked_stat(name)
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(name, flags)
        try:
            actual = os.fstat(fd)
            if (not stat.S_ISREG(actual.st_mode) or not os.path.samestat(before, actual)
                    or not os.path.samestat(checked_stat(name), actual)):
                raise OSError(errno.EAGAIN, "File changed while opening", name)
        except BaseException:
            os.close(fd)
            raise
        return fd

    return open(path, mode, opener=opener, **kwargs)


# ---------------------------------------------------------------- facts stored inside a picture file

def _clean(value):
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            value = value.decode("latin-1")
    value = re.sub(r"\s+", " ", str(value).replace("\x00", " ")).strip()
    return value[:300]


def _put(out, key, value):
    value = _clean(value)
    if value and key not in out:
        out[key] = value


EXIF_ASCII = {0x010E: "description", 0x013B: "artist", 0x8298: "copyright"}
EXIF_UTF16 = {0x9C9B: "title", 0x9C9D: "artist"}      # the fields Windows writes from a file's Properties


def _tiff(data, out):
    """Author, copyright and description from an EXIF block."""
    order = {b"II": "<", b"MM": ">"}.get(data[:2])
    if not order or len(data) < 8:
        return
    try:
        if struct.unpack(order + "H", data[2:4])[0] != 42:
            return
        start = struct.unpack(order + "I", data[4:8])[0]
        count = struct.unpack(order + "H", data[start:start + 2])[0]
        for i in range(min(count, 300)):
            entry = data[start + 2 + i * 12:start + 14 + i * 12]
            if len(entry) < 12:
                break
            tag, kind, n = struct.unpack(order + "HHI", entry[:8])
            if not 0 < n < 8000:
                continue
            if n <= 4:
                raw = entry[8:8 + n]
            else:
                at = struct.unpack(order + "I", entry[8:12])[0]
                raw = data[at:at + n]
            if tag in EXIF_ASCII and kind == 2:
                _put(out, EXIF_ASCII[tag], raw)
            elif tag in EXIF_UTF16 and kind == 1:
                _put(out, EXIF_UTF16[tag], raw.decode("utf-16-le", "ignore"))
    except struct.error:
        return


IPTC = {(2, 80): "artist", (2, 110): "credit", (2, 115): "source", (2, 116): "copyright",
        (2, 105): "title", (2, 5): "title", (2, 120): "description"}


def _iptc(data, out):
    i = 0
    while i + 5 <= len(data):
        if data[i] != 0x1C:
            i += 1
            continue
        record, dataset = data[i + 1], data[i + 2]
        length = struct.unpack(">H", data[i + 3:i + 5])[0]
        if length & 0x8000:
            break
        key = IPTC.get((record, dataset))
        if key:
            _put(out, key, data[i + 5:i + 5 + length])
        i += 5 + length


def _photoshop(data, out):
    """The IPTC block inside a JPEG's Photoshop segment."""
    i = 0
    while i + 12 <= len(data) and data[i:i + 4] == b"8BIM":
        resource = struct.unpack(">H", data[i + 4:i + 6])[0]
        name_size = 1 + data[i + 6]
        name_size += name_size % 2
        at = i + 6 + name_size
        if at + 4 > len(data):
            break
        size = struct.unpack(">I", data[at:at + 4])[0]
        body = data[at + 4:at + 4 + size]
        if resource == 0x0404:
            _iptc(body, out)
        i = at + 4 + size + (size % 2)


RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
XMP_FIELDS = {
    "{http://purl.org/dc/elements/1.1/}creator": "artist",
    "{http://purl.org/dc/elements/1.1/}rights": "copyright",
    "{http://purl.org/dc/elements/1.1/}title": "title",
    "{http://purl.org/dc/elements/1.1/}description": "description",
    "{http://purl.org/dc/elements/1.1/}source": "source",
    "{http://ns.adobe.com/photoshop/1.0/}Credit": "credit",
    "{http://ns.adobe.com/photoshop/1.0/}Source": "source",
    "{http://ns.adobe.com/xap/1.0/rights/}UsageTerms": "license",
    "{http://ns.adobe.com/xap/1.0/rights/}WebStatement": "license_link",
    "{http://creativecommons.org/ns#}license": "license_link",
    "{http://creativecommons.org/ns#}attributionName": "artist",
    "{http://creativecommons.org/ns#}attributionURL": "source_link",
}


def _xmp(packet, out):
    try:
        root = ET.fromstring(packet)
    except ET.ParseError:
        return
    for el in root.iter():
        for name, value in el.attrib.items():          # fields written as attributes
            if name in XMP_FIELDS:
                _put(out, XMP_FIELDS[name], value)
        key = XMP_FIELDS.get(el.tag)
        if not key:
            continue
        items = [li.text for li in el.iter(RDF + "li") if li.text and li.text.strip()]
        value = ", ".join(items) if items else (el.text or el.attrib.get(RDF + "resource", ""))
        _put(out, key, value)


def _xmp_anywhere(data, out):
    start = data.find(b"<x:xmpmeta")
    end = data.find(b"</x:xmpmeta>", start)
    if start != -1 and end != -1:
        _xmp(data[start:end + 12], out)


PNG_KEYS = {"author": "artist", "artist": "artist", "copyright": "copyright", "title": "title",
            "description": "description", "source": "source", "credit": "credit"}


def _png(data, out):
    i = 8
    remaining = MAX_PNG_TEXT_TOTAL
    while i + 8 <= len(data):
        size = struct.unpack(">I", data[i:i + 4])[0]
        kind = data[i + 4:i + 8]
        body = data[i + 8:i + 8 + size]
        i += 12 + size
        if kind == b"eXIf":
            _tiff(body, out)
            continue
        if not remaining or kind not in (b"tEXt", b"zTXt", b"iTXt"):
            continue
        key_end = body.find(b"\x00", 0, 80)
        if key_end <= 0:
            continue
        key = body[:key_end]
        field = PNG_KEYS.get(key.decode("latin-1").lower())
        is_xmp = key == b"XML:com.adobe.xmp"
        if not (field or is_xmp):
            continue
        raw = body[key_end + 1:]
        packed = kind == b"zTXt"
        if packed:
            if raw[:1] != b"\x00":
                continue
            raw = raw[1:]
        elif kind == b"iTXt":
            if raw[:2] not in (b"\x00\x00", b"\x01\x00"):
                continue
            packed = raw[0] == 1
            _, language_end, rest = raw[2:].partition(b"\x00")
            _, keyword_end, raw = rest.partition(b"\x00")
            if not language_end or not keyword_end:
                continue
        limit = min(remaining, MAX_PNG_TEXT_CHUNK)
        if packed:
            try:
                inflater = zlib.decompressobj()
                raw = inflater.decompress(raw, limit + 1)
            except zlib.error:
                remaining -= limit
                continue
            if not inflater.eof:
                remaining -= limit
                continue
        remaining -= min(limit, len(raw))
        if len(raw) > limit:
            continue
        text = raw.decode("utf-8", "ignore") if kind == b"iTXt" else raw.decode("latin-1")
        if is_xmp:
            _xmp(text.encode("utf-8"), out)
        else:
            _put(out, field, text)


def _jpeg(data, out):
    i = 2
    xmp = {}
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker == 0xDA:                                 # picture data starts: no more metadata
            break
        size = struct.unpack(">H", data[i + 2:i + 4])[0]
        body = data[i + 4:i + 2 + size]
        if marker == 0xE1 and body[:6] == b"Exif\x00\x00":
            _tiff(body[6:], out)
        elif marker == 0xE1 and body[:29] == b"http://ns.adobe.com/xap/1.0/\x00":
            _xmp(body[29:], xmp)
        elif marker == 0xED and body[:14] == b"Photoshop 3.0\x00":
            _photoshop(body[14:], out)
        i += 2 + size
    out.update(xmp)


def _webp(data, out):
    i = 12
    while i + 8 <= len(data):
        kind = data[i:i + 4]
        size = struct.unpack("<I", data[i + 4:i + 8])[0]
        body = data[i + 8:i + 8 + size]
        if kind == b"EXIF":
            _tiff(body[6:] if body[:6] == b"Exif\x00\x00" else body, out)
        elif kind == b"XMP ":
            _xmp(body, out)
        i += 8 + size + (size % 2)


def read_embedded(path):
    """Author, copyright, title and similar facts stored inside a picture file. Empty when there are none."""
    out = {}
    try:
        with open_regular(path, "rb") as fh:
            if os.fstat(fh.fileno()).st_size > MAX_IMAGE_BYTES:
                return out
            data = fh.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            return out
    except OSError:
        return out
    try:
        if data[:2] == b"\xff\xd8":
            _jpeg(data, out)
        elif data[:8] == b"\x89PNG\r\n\x1a\n":
            _png(data, out)
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            _webp(data, out)
        if not out:
            _xmp_anywhere(data, out)                       # GIF, AVIF and anything unusual
    except (struct.error, IndexError, ValueError):
        pass
    return out


def _box_dims(data, start, end, depth=0):
    """Width and height from an AVIF/HEIF 'ispe' box, searching the meta box tree."""
    i = start
    while i + 8 <= end and depth < 6:
        size, kind = struct.unpack(">I4s", data[i:i + 8])
        head = 8
        if size == 1 and i + 16 <= end:
            size = struct.unpack(">Q", data[i + 8:i + 16])[0]
            head = 16
        elif size == 0:
            size = end - i
        if size < head:
            return None
        if kind == b"ispe" and i + head + 12 <= end:
            return struct.unpack(">II", data[i + head + 4:i + head + 12])
        if kind in (b"meta", b"iprp", b"ipco"):
            inner = i + head + (4 if kind == b"meta" else 0)       # meta carries a version and flags
            found = _box_dims(data, inner, min(i + size, end), depth + 1)
            if found:
                return found
        i += size
    return None


SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def read_dims(path):
    """(width, height) in pixels read from the file header, or None when it cannot be read."""
    try:
        with open_regular(path, "rb") as fh:
            data = fh.read(512 * 1024)
    except OSError:
        return None
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            return struct.unpack(">II", data[16:24])
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", data[6:10])
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if kind == b"VP8L" and data[20] == 0x2F:
                b = data[21:25]
                w = 1 + (((b[1] & 0x3F) << 8) | b[0])
                h = 1 + (((b[3] & 0x0F) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
                return w, h
            if kind == b"VP8X":
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return w, h
            return None
        if data[:2] == b"\xff\xd8":
            i = 2
            while i + 9 <= len(data):
                if data[i] != 0xFF:
                    return None
                marker = data[i + 1]
                if marker == 0xFF:
                    i += 1
                    continue
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                size = struct.unpack(">H", data[i + 2:i + 4])[0]
                if marker in SOF:
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return w, h
                i += 2 + size
            return None
        if data[4:8] == b"ftyp":
            return _box_dims(data, 0, len(data))
    except (struct.error, IndexError):
        return None
    return None


def name_hints(rel):
    base = os.path.basename(rel)
    return [site for pattern, site in NAME_HINTS if pattern.search(base)]


# ---------------------------------------------------------------- what the pages say about a picture

class _Page(HTMLParser):
    """Collects the alt text, title and figure caption of each picture on a page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = []            # (file name, alt, caption)
        self._figure = None        # pictures seen inside the open <figure>
        self._caption = None       # text collected inside the open <figcaption>
        self._captions = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "figure":
            self._figure, self._captions = [], []
        elif tag == "figcaption":
            self._caption = []
        elif tag == "img":
            name = (a.get("src") or a.get("data-src") or "").split("?")[0].split("#")[0].strip()
            if name:
                alt = _clean(a.get("alt") or a.get("title") or "")
                if self._figure is not None:
                    self._figure.append((name, alt))
                else:
                    self.found.append((name, alt, ""))

    def handle_endtag(self, tag):
        if tag == "figcaption" and self._caption is not None:
            self._captions.append(_clean(" ".join(self._caption)))
            self._caption = None
        elif tag == "figure" and self._figure is not None:
            caption = " ".join(c for c in self._captions if c)
            self.found.extend((name, alt, caption) for name, alt in self._figure)
            self._figure = None

    def handle_data(self, data):
        if self._caption is not None:
            self._caption.append(data)

    def close(self):
        if self._figure:
            self.found.extend((name, alt, "") for name, alt in self._figure)
        super().close()


def exact_path(path):
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("./") or p.startswith("/"):
        p = p[2:] if p.startswith("./") else p[1:]
    return p


def norm(path):
    return exact_path(path).lower()


def stem(key):
    """Group alternate extensions for legacy manifest entries."""
    return os.path.splitext(key)[0]


def count(n, word, width=0):
    return "%*d %s%s" % (width, n, word, "" if n == 1 else "s")


def natural(text):
    """Sort photo2 before photo10."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


def walk(site):
    images, texts = [], []
    for root, dirs, files in os.walk(site):
        safe_dirs = []
        for directory in dirs:
            if directory.startswith(".") or directory == "node_modules":
                continue
            try:
                checked_stat(os.path.join(root, directory), stat.S_ISDIR)
            except OSError:
                continue
            safe_dirs.append(directory)
        dirs[:] = sorted(safe_dirs, key=natural)
        for name in sorted(files, key=natural):
            if name.startswith("."):
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, site).replace(os.sep, "/")
            ext = os.path.splitext(name)[1].lower()
            if ext not in IMAGE_EXT and ext not in TEXT_EXT:
                continue
            try:
                checked_stat(full)
            except OSError:
                continue
            if ext in IMAGE_EXT:
                images.append((rel, full))
            else:
                texts.append((rel, full))
    return images, texts


class Pictures:
    """Works out which picture an address written in a page, stylesheet or script points at."""

    def __init__(self, images, picture_key):
        self.exact = {}
        self.by_path = {}
        self.by_name = {}
        for rel, _ in images:
            key = picture_key(rel)
            self.exact[exact_path(rel)] = key
            if key[0] == "legacy":
                self.by_path[key[1]] = key
                self.by_name.setdefault(posixpath.basename(key[1]), set()).add(key)

    def find(self, address, written_in, sure_only=False):
        """The pictures an address may mean. With sure_only, an address that fits several pictures fits none."""
        a = unquote(address).replace("\\", "/")
        a = re.sub(r"^(?:[a-z][a-z0-9+.-]*:)?//[^/]*", "", a, flags=re.I)      # drop the site name, if any
        tail = re.sub(r"^(?:\.\.?/)+", "", a.lstrip("/"))
        tries = [a.lstrip("/")] if a.startswith("/") else [posixpath.join(posixpath.dirname(written_in), a), tail]
        normalized = [posixpath.normpath(t) for t in tries]
        for t in normalized:
            if exact_path(t) in self.exact:
                return [self.exact[exact_path(t)]]
        for t in normalized:
            key = stem(norm(t))
            if key in self.by_path:
                return [self.by_path[key]]
        key = stem(norm(posixpath.normpath(tail)))
        if "/" in key:                                     # 2. the end of a path
            hits = [value for path, value in self.by_path.items() if path.endswith("/" + key)]
        else:                                              # 3. a bare file name
            hits = sorted(self.by_name.get(key, ()))
        if len(hits) == 1 or (hits and not sure_only):
            return hits
        return []


def image_references(body):
    for token in REF_TOKEN.finditer(body):
        start, end = token.span()
        # Match the original greedy path rule by keeping the last image extension in each token.
        last_end = start
        for extension in REF_EXTENSION.finditer(body, start + 1, end):
            last_end = extension.end()
        if last_end > start:
            yield body[start:last_end]


def read_site_text(texts, manifest_abs, pictures):
    """Which site files mention each picture, and what the pages say about it."""
    refs, context = {}, {}
    for rel, full in texts:
        if os.path.abspath(full) == manifest_abs:
            continue
        try:
            with open_regular(full, "rb") as fh:
                if os.fstat(fh.fileno()).st_size > MAX_TEXT_BYTES:
                    continue
                raw = fh.read(MAX_TEXT_BYTES + 1)
            if len(raw) > MAX_TEXT_BYTES:
                continue
            body = raw.decode("utf-8", errors="ignore")
        except OSError:
            continue
        for hit in set(image_references(body)):
            for key in pictures.find(hit, rel):
                refs.setdefault(key, set()).add(rel)
        if os.path.splitext(rel)[1].lower() in HTML_EXT:
            page = _Page()
            try:
                page.feed(body)
                page.close()
            except Exception:                              # a badly broken page must not stop the scan
                continue
            for address, alt, caption in page.found:
                if not (alt or caption):
                    continue
                item = {"page": rel}
                if alt:
                    item["alt"] = alt
                if caption:
                    item["caption"] = caption
                # Alt text and captions are leads, so they go only to the one picture the address surely means.
                for key in pictures.find(address, rel, sure_only=True):
                    bucket = context.setdefault(key, [])
                    if item not in bucket:
                        bucket.append(item)
    return refs, context


# ---------------------------------------------------------------- what a proper attribution needs

def license_family(text):
    t = str(text or "").lower()
    if not t.strip():
        return ""
    if re.search(r"\bcc0\b|public domain|no known copyright", t):
        return "public domain"
    if re.search(r"\bcc[ -]?by\b|creative commons", t):
        return "creative commons"
    return "other"


def show_mode(entry):
    """Where a credit is shown: "all" (caption and credits page), "page" (credits page only) or "none"."""
    value = str(entry.get("show") or "").strip().lower()
    return value if value in ("page", "none") else "all"


def problems(entry):
    """What a credited entry still lacks. An empty list means the attribution is complete.

    Creative Commons rules follow the Creative Commons guidance on attribution: credit the author,
    link to the source, and name the license. A title is required for versions 3.0 and earlier.
    """
    out = []
    lic = str(entry.get("license") or "").strip()
    link = str(entry.get("link") or "").strip()
    family = license_family(lic)
    if not lic:
        out.append("no license or permission recorded")
    if family == "creative commons" and show_mode(entry) == "none":
        out.append("a Creative Commons license requires the credit to be shown; it is set to show nowhere")
    if family == "creative commons":
        if not re.match(r"https?://", link, re.I):
            out.append("a Creative Commons license needs a link to the source page")
        version = re.search(r"(\d)\.\d", lic)
        if not version:
            out.append("the license version is missing, for example 4.0")
        elif int(version.group(1)) <= 3 and not str(entry.get("title") or "").strip():
            out.append("Creative Commons versions 3.0 and earlier need the title of the work")
    return out


def load_manifest(path):
    try:
        handle = open_regular(path, "r", encoding="utf-8-sig")
    except FileNotFoundError:
        return {"note": NOTE, "photos": []}, None
    with handle as fh:
        info = os.fstat(fh.fileno())
        data = json.load(fh)
    if isinstance(data, list):
        data = {"note": NOTE, "photos": data}
    if not isinstance(data, dict) or not isinstance(data.get("photos"), list):
        raise ValueError('expected an object with a "photos" list')
    data["photos"] = [p for p in data["photos"] if isinstance(p, dict)]
    return data, info


def save_manifest(path, manifest, original):
    directory = os.path.dirname(path)
    directory_info = checked_stat(directory, stat.S_ISDIR)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=directory, prefix=".photo-credits-", delete=False) as fh:
            temporary = fh.name
            if original is not None and hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), stat.S_IMODE(original.st_mode) & 0o777)
            json.dump(manifest, fh, indent=1, ensure_ascii=False)
            fh.write("\n")
        try:
            current = checked_stat(path)
        except FileNotFoundError:
            current = None
        directory_changed = not os.path.samestat(directory_info, checked_stat(directory, stat.S_ISDIR))
        manifest_changed = (current is None) != (original is None)
        if current is not None and original is not None:
            manifest_changed = (not os.path.samestat(current, original)
                                or current.st_mtime_ns != original.st_mtime_ns
                                or current.st_size != original.st_size)
        if directory_changed or manifest_changed:
            raise OSError(errno.EAGAIN, "Manifest changed during scan", path)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def terminal_text(value):
    return str(value).translate(TERMINAL_CONTROLS)


def main():
    ap = argparse.ArgumentParser(
        description="Check that every picture in a website folder has a proper credit, and gather leads.")
    ap.add_argument("site", help="the top folder of the website")
    ap.add_argument("--manifest", help="credits file to use instead of SITE/photo-credits.json")
    ap.add_argument("--write", action="store_true", help="add a blank entry for each unlisted picture; never changes existing entries")
    ap.add_argument("--check", action="store_true", help="exit with status 1 unless every picture is complete or marked no credit needed")
    ap.add_argument("--json", action="store_true", dest="as_json", help="print the report as JSON, leads included")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB", help="leave out pictures whose path matches, such as \"icons/*\"; repeatable")
    ap.add_argument("--min-kb", type=float, default=0, metavar="N", help="leave out pictures smaller than N kilobytes")
    ap.add_argument("--min-px", type=int, default=100, metavar="N", help="set aside unlisted pictures whose longest side is under N pixels (default 100; 0 keeps all)")
    args = ap.parse_args()

    site = os.path.realpath(args.site)
    if not os.path.isdir(site):
        print("Not a folder: %s" % terminal_text(args.site), file=sys.stderr)
        return 2
    if args.manifest:
        parent, name = os.path.split(os.path.abspath(args.manifest))
        manifest_path = os.path.join(os.path.realpath(parent), name)
    else:
        manifest_path = os.path.join(site, "photo-credits.json")

    try:
        manifest, original_manifest = load_manifest(manifest_path)
    except (ValueError, OSError) as exc:
        print("Could not read %s: %s" % (terminal_text(manifest_path), terminal_text(exc)), file=sys.stderr)
        return 2
    existed = original_manifest is not None

    exact_files = {exact_path(p.get("file")) for p in manifest["photos"] if p.get("exactFile") is True and p.get("file")}

    def picture_key(path):
        literal = exact_path(path)
        return ("exact", literal) if literal in exact_files else ("legacy", stem(norm(path)))

    images, texts = walk(site)
    refs, context = read_site_text(texts, manifest_path, Pictures(images, picture_key))
    full_path = dict(images)

    excluded = 0
    kept = []
    for rel, full in images:
        if any(fnmatch.fnmatch(rel.lower(), g.lower()) for g in args.exclude):
            excluded += 1
            continue
        try:
            size = checked_stat(full).st_size
        except OSError:
            continue
        if args.min_kb and size < args.min_kb * 1024:
            excluded += 1
            continue
        kept.append((rel, size))

    all_on_disk = {picture_key(rel) for rel, _ in images}
    listed = {}
    for p in manifest["photos"]:
        file = p.get("file")
        k = ("exact", exact_path(file)) if p.get("exactFile") is True else ("legacy", stem(norm(file)))
        if k[1] and k not in listed:
            listed[k] = p

    files_found = len(kept)
    groups = {}
    for rel, size in kept:
        groups.setdefault(picture_key(rel), []).append((rel, size))
    kept = []
    for k, members in groups.items():
        entry = listed.get(k)
        named = [m for m in members if entry and norm(m[0]) == norm(entry.get("file"))]
        kept.append((named or members)[0])

    def used_on(rel):
        return sorted(refs.get(picture_key(rel), ()))

    dims = {rel: read_dims(full_path[rel]) for rel, _ in kept}

    def px(rel):
        d = dims.get(rel)
        return "%dx%d" % d if d else "unknown"

    def leads(rel):
        found = {}
        embedded = read_embedded(full_path[rel])
        if embedded:
            found["inside_the_file"] = embedded
        on_page = context.get(picture_key(rel))
        if on_page:
            found["on_the_page"] = on_page
        hints = name_hints(rel)
        if hints:
            found["file_name"] = hints
        return found

    complete, incomplete, skipped, blank, unlisted, small = [], [], [], [], [], []
    for rel, size in kept:
        entry = listed.get(picture_key(rel))
        row = {"file": rel, "kb": round(size / 1024, 1), "px": px(rel), "used_on": used_on(rel)}
        d = dims.get(rel)
        if entry is None and args.min_px and d and max(d) < args.min_px:
            small.append(row)                             # unlisted and tiny: reported apart, never written
            continue
        if entry is not None and show_mode(entry) != "all":
            row["show"] = show_mode(entry)
        if entry is not None and entry.get("skip"):
            skipped.append(row)
            continue
        credit = str(entry.get("credit") or "").strip() if entry is not None else ""
        if credit:
            missing = problems(entry)
            if not missing:
                complete.append(row)
                continue
            row["credit"] = credit
            row["missing"] = missing
            row["leads"] = leads(rel)
            incomplete.append(row)
        else:
            row["leads"] = leads(rel)
            (unlisted if entry is None else blank).append(row)
    missing_files = [p.get("file") for k, p in listed.items() if k not in all_on_disk]

    added = 0
    if args.write:
        for row in unlisted:
            manifest["photos"].append({f: (row["file"] if f == "file" else "") for f in FIELDS})
            added += 1
        if added or not existed:
            manifest.setdefault("note", NOTE)
            ordered = {"note": manifest["note"]}
            ordered.update({k: v for k, v in manifest.items() if k not in ("note", "photos")})
            ordered["photos"] = manifest["photos"]
            try:
                save_manifest(manifest_path, ordered, original_manifest)
            except (ValueError, OSError) as exc:
                print("Could not write %s: %s" % (terminal_text(manifest_path), terminal_text(exc)), file=sys.stderr)
                return 2
        blank.extend(unlisted)
        unlisted = []

    need = len(incomplete) + len(blank) + len(unlisted)
    report = {
        "site": site,
        "manifest": manifest_path,
        "manifest_existed": existed,
        "pictures_found": len(kept) - len(small),
        "picture_files_found": files_found,
        "excluded": excluded,
        "complete": complete,
        "incomplete": incomplete,
        "no_credit_needed": skipped,
        "too_small": small,
        "min_px": args.min_px,
        "no_credit": blank,
        "not_listed": unlisted,
        "listed_but_file_missing": missing_files,
        "entries_added": added,
        "need_work": need,
    }

    if args.as_json:
        print(json.dumps(report, indent=1, ensure_ascii=False))
        return 1 if (args.check and need) else 0

    print("Photo credit scan: %s" % terminal_text(site))
    print("Manifest: %s%s" % (terminal_text(manifest_path), "" if existed else "  (did not exist)"))
    print()
    notes = []
    if files_found != len(kept):
        notes.append("%s; legacy entries can group alternate file types" % count(files_found, "file"))
    if excluded:
        notes.append("%d more excluded" % excluded)
    if small:
        notes.append("%d smaller than %d px set aside" % (len(small), args.min_px))
    print("%s found%s" % (count(len(kept) - len(small), "picture", 5), (" (%s)" % "; ".join(notes)) if notes else ""))
    print("%5d complete" % len(complete))
    print("%5d credited but incomplete" % len(incomplete))
    print("%5d no credit" % len(blank))
    print("%5d not in photo-credits.json yet" % len(unlisted))
    print("%5d marked no credit needed" % len(skipped))
    print("%5d listed, but the file is not in the folder" % len(missing_files))
    if added:
        print("\nAdded %s to the manifest." % count(added, "blank entry").replace("entrys", "entries"))

    def show(title, rows):
        if not rows:
            return
        print("\n%s" % title)
        for r in rows:
            print("  %s  (%s px)" % (terminal_text(r["file"]), r["px"]))
            if r.get("show"):
                print("      shown: %s" % ("on the credits page only" if r["show"] == "page" else "nowhere"))
            if r.get("credit"):
                print("      credit: %s" % terminal_text(r["credit"]))
            for m in r.get("missing", ()):
                print("      missing: %s" % m)
            where = ", ".join(r["used_on"][:4]) + (" ..." if len(r["used_on"]) > 4 else "")
            print("      used on: %s" % (terminal_text(where) or "no mention found in site files"))
            found = r.get("leads", {})
            inside = found.get("inside_the_file")
            if inside:
                fields = ('%s "%s"' % (k.replace("_", " "), terminal_text(v)) for k, v in inside.items())
                print("      inside the file: %s" % "; ".join(fields))
            for item in found.get("on_the_page", ())[:3]:
                parts = ['%s "%s"' % (k, terminal_text(item[k])) for k in ("alt", "caption") if k in item]
                print("      on the page (%s): %s" % (terminal_text(item["page"]), "; ".join(parts)))
            for site_name in found.get("file_name", ()):
                print("      file name: matches how %s names its files" % site_name)
            if not found:
                print("      no leads found")

    show("Credited but incomplete:", incomplete)
    show("No credit:", blank)
    show("Not in photo-credits.json yet (run again with --write to add them):", unlisted)
    if small:
        print("\nSet aside as smaller than %d px on the longest side (icons, spacers, tracking pixels)." % args.min_px)
        print("Not counted as needing work. Run with --min-px 0 to include them:")
        for r in small[:10]:
            print("  %s  (%s px)" % (terminal_text(r["file"]), r["px"]))
        if len(small) > 10:
            print("  ... and %d more" % (len(small) - 10))
    if missing_files:
        print("\nListed, but the file is not in the folder:")
        for f in missing_files:
            print("  %s" % terminal_text(f))
    if need:
        print("\nLeads are evidence to confirm, not credits. 'No mention found' means no page, stylesheet or "
              "script names that file; a script that builds file names in code can still load it.")
    print("\n%s" % ("Every picture has a complete credit or is marked no credit needed." if not need
                    else "%s still %s work." % (count(need, "picture"), "needs" if need == 1 else "need")))

    return 1 if (args.check and need) else 0


if __name__ == "__main__":
    sys.exit(main())
