"""Explicit bounded XMP packets and read-only embedded packets; no image writes."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.dom import Node, minidom
from xml.parsers import expat

from .catalog import CatalogError, digest, read_bytes

XMP_NS = "http://ns.adobe.com/xap/1.0/"
ACDSEE_NS = "http://ns.acdsee.com/iptc/1.0/"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
XMLNS_NS = "http://www.w3.org/2000/xmlns/"
MAX_XMP_BYTES = 1024 * 1024


class XmpError(CatalogError):
    pass


def parse_rating(value: str) -> int:
    try:
        numeric = Decimal(value.strip())
    except InvalidOperation as exc:
        raise XmpError("XMP 評分不是有效數值") from exc
    if not numeric.is_finite() or numeric < -1 or numeric > 5:
        raise XmpError("XMP 評分必須是 -1（拒絕）或 0..5")
    if numeric != numeric.to_integral_value():
        raise XmpError("SEE 尚不支援小數 XMP 評分；未四捨五入或改寫資料")
    return int(numeric)


def secure_document(raw: bytes) -> minidom.Document:
    if len(raw) > MAX_XMP_BYTES:
        raise XmpError("XMP 超過 1 MiB 上限")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError as exc:
        raise XmpError("XMP 僅支援 UTF-8；其他編碼未改寫") from exc
    if "\0" in text:
        raise XmpError("XMP 僅支援 UTF-8；不支援 UTF-16/32 或 NUL")
    declaration = re.match(r"\s*<\?xml\s+[^?]*encoding\s*=\s*['\"]([^'\"]+)['\"]", text, re.I)
    if declaration and declaration.group(1).lower().replace("_", "-") != "utf-8":
        raise XmpError("XMP 宣告的編碼不是 UTF-8")
    parser = expat.ParserCreate()
    depth = count = 0

    def forbidden(*args):
        raise XmpError("XMP 不接受 DTD 或實體宣告")

    def start(*args):
        nonlocal depth, count
        depth += 1
        count += 1
        if depth > 64 or count > 10000:
            raise XmpError("XMP 結構過深或節點過多")

    def end(*args):
        nonlocal depth
        depth -= 1

    parser.StartDoctypeDeclHandler = forbidden
    parser.EntityDeclHandler = forbidden
    parser.ExternalEntityRefHandler = forbidden
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(text, True)
        return minidom.parseString(text.encode("utf-8"))
    except (expat.ExpatError, ValueError) as exc:
        if isinstance(exc, XmpError):
            raise
        raise XmpError(f"XMP XML 損壞：{exc}") from exc


@dataclass
class XmpPacket:
    document: minidom.Document
    descriptions: list
    rating: int | None
    label: str | None

    def fields(self) -> dict:
        result = {}
        if self.rating is not None:
            result["rating"] = self.rating
        if self.label is not None:
            result["label"] = self.label
        return result

    def references(self, namespace: str, name: str) -> list:
        found = []
        for description in self.descriptions:
            attr = description.getAttributeNodeNS(namespace, name)
            if attr is not None:
                found.append(attr)
            found.extend(child for child in description.childNodes if child.nodeType == Node.ELEMENT_NODE and child.namespaceURI == namespace and child.localName == name)
        if len(found) > 1:
            raise XmpError(f"XMP 有重複且不明確的欄位：{name}")
        return found


def scalar(reference) -> str:
    if reference.nodeType == Node.ATTRIBUTE_NODE:
        return reference.value
    if any(attr.namespaceURI == RDF_NS for attr in reference.attributes.values()):
        raise XmpError("XMP 評分／標記含 RDF 結構屬性，尚不支援")
    if any(child.nodeType == Node.ELEMENT_NODE for child in reference.childNodes):
        raise XmpError("XMP 評分／標記的結構化值尚不支援")
    return "".join(child.data for child in reference.childNodes if child.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE))


def parse_packet(raw: bytes) -> XmpPacket:
    document = secure_document(raw)
    rdf = document.getElementsByTagNameNS(RDF_NS, "RDF")
    if len(rdf) != 1:
        raise XmpError("XMP 必須包含唯一 RDF 資料區")
    descriptions = [node for node in rdf[0].childNodes if node.nodeType == Node.ELEMENT_NODE and node.namespaceURI == RDF_NS and node.localName == "Description"]
    if not descriptions:
        raise XmpError("XMP 缺少 RDF Description")
    if any(any(attr.namespaceURI == RDF_NS and attr.localName != "about" for attr in node.attributes.values()) for node in descriptions):
        raise XmpError("XMP 主體含不支援的 RDF 識別屬性，未自動對應")
    subjects = {node.getAttributeNS(RDF_NS, "about") for node in descriptions}
    if len(subjects) != 1:
        raise XmpError("XMP 包含多個不同主體，無法自動對應檔案")
    packet = XmpPacket(document, descriptions, None, None)
    standard = packet.references(XMP_NS, "Rating")
    private = packet.references(ACDSEE_NS, "rating")
    first = parse_rating(scalar(standard[0])) if standard else None
    second = parse_rating(scalar(private[0])) if private else None
    if first is not None and second is not None and first != second:
        raise XmpError("標準 xmp:Rating 與 ACDSee rating 衝突；未選擇覆蓋任一值")
    packet.rating = first if first is not None else second
    label = packet.references(XMP_NS, "Label")
    packet.label = scalar(label[0]) if label else None
    return packet


def set_scalar(reference, value: str) -> None:
    if reference.nodeType == Node.ATTRIBUTE_NODE:
        reference.value = value
        return
    for child in list(reference.childNodes):
        if child.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE):
            reference.removeChild(child)
    reference.appendChild(reference.ownerDocument.createTextNode(value))


def updated_packet(raw: bytes | None, rating: int | None = None, label: str | None = None) -> bytes:
    if rating is not None:
        parse_rating(str(rating))
    if label is not None and not isinstance(label, str):
        raise XmpError("XMP 標記必須是文字")
    if raw is None:
        raw = (f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF_NS}"><rdf:Description rdf:about=""/></rdf:RDF></x:xmpmeta>').encode("utf-8")
    packet = parse_packet(raw)
    description = packet.descriptions[0]
    # Fresh prefix avoids changing any namespace-qualified unknown string values.
    prefixes = {attr.localName for node in packet.document.getElementsByTagName("*") for attr in node.attributes.values() if attr.namespaceURI == XMLNS_NS}
    prefix = "seeXmp"
    while prefix in prefixes:
        prefix += "_"
    for namespace, name, value, create in ((XMP_NS, "Rating", str(rating) if rating is not None else None, True), (XMP_NS, "Label", label, True), (ACDSEE_NS, "rating", str(rating) if rating is not None else None, False)):
        if value is None:
            continue
        references = packet.references(namespace, name)
        if references:
            set_scalar(references[0], value)
        elif create:
            description.setAttributeNS(XMLNS_NS, f"xmlns:{prefix}", XMP_NS)
            description.setAttributeNS(namespace, f"{prefix}:{name}", value)
    result = packet.document.toxml(encoding="utf-8")
    parse_packet(result)  # Validate the serialized output, including size and controls.
    return result


def regular_asset(path: Path) -> None:
    if path.suffix.lower() == ".xmp" or not path.is_file() or path.is_symlink() or (getattr(path.lstat(), "st_file_attributes", 0) & 0x400):
        raise XmpError(f"只支援一般來源檔，不能選資料夾、連結或 XMP 本身：{path}")


def sidecar_for(path: Path) -> Path | None:
    regular_asset(path)
    qualified = path.with_name(path.name + ".xmp")
    stem = path.with_suffix(".xmp")
    existing = [candidate for candidate in (qualified, stem) if candidate.exists()]
    if len(existing) > 1:
        raise XmpError(f"同時存在兩個 XMP 候選，請先釐清關聯：{qualified.name} / {stem.name}")
    if not existing:
        return None
    candidate = existing[0]
    if candidate == stem:
        siblings = [sibling for sibling in path.parent.iterdir() if sibling.is_file() and sibling.suffix.lower() != ".xmp" and sibling.stem.casefold() == path.stem.casefold()]
        if len(siblings) != 1:
            raise XmpError(f"共用檔名 {path.stem}.xmp 對應多個檔案（例如 RAW/JPEG）；未自動套用")
    read_bytes(candidate, MAX_XMP_BYTES)  # Reject links/reparse files before use.
    return candidate


def sidecar_bytes(path: Path) -> bytes:
    raw = read_bytes(path, MAX_XMP_BYTES)
    if raw is None:
        raise XmpError(f"XMP 已不存在：{path}")
    return raw


def verify_guards(guards: dict[Path, str]) -> None:
    for path, expected in guards.items():
        if digest(read_bytes(path, MAX_XMP_BYTES)) != expected:
            raise XmpError(f"XMP 在預覽後已改變；原操作已取消：{path}")


def embedded_packet(path: Path) -> bytes | None:
    """Read an existing JPEG/PNG/TIFF packet; never decode or write image pixels."""
    regular_asset(path)
    if path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".tif", ".tiff"):
        return None
    from PIL import Image
    try:
        with Image.open(path) as image:
            raw = image.info.get("xmp") or image.info.get("XML:com.adobe.xmp")
            if raw is None and image.format == "TIFF":
                raw = image.tag_v2.get(700)
    except Exception as exc:
        raise XmpError(f"無法唯讀取得內嵌 XMP：{path.name}：{exc}") from exc
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not isinstance(raw, bytes) or len(raw) > MAX_XMP_BYTES:
        raise XmpError(f"內嵌 XMP 格式或容量不受支援：{path.name}")
    parse_packet(raw)
    return raw
