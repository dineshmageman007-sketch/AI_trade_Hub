from __future__ import annotations

import hashlib
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path


def _safe_id(prefix: str, rel: str) -> str:
    h = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}_{h}"


def _det_guid(rel: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"aitradehub-file:{rel}")).upper()


def generate_app_files_wxs(dist_dir: Path, out_wxs: Path) -> None:
    ns = "http://wixtoolset.org/schemas/v4/wxs"
    ET.register_namespace("", ns)
    wix = ET.Element(f"{{{ns}}}Wix")
    frag = ET.SubElement(wix, f"{{{ns}}}Fragment")
    cg = ET.SubElement(frag, f"{{{ns}}}ComponentGroup", Id="AppFiles", Directory="INSTALLFOLDER")

    dir_cache: dict[tuple[str, ...], str] = {(): "INSTALLFOLDER"}
    dir_elements: dict[tuple[str, ...], ET.Element] = {}

    def ensure_dir(parts: tuple[str, ...]) -> str:
        if parts in dir_cache:
            return dir_cache[parts]
        parent_id = ensure_dir(parts[:-1])
        d_id = _safe_id("Dir", "/".join(parts))
        if parts[:-1] == ():
            d_ref = ET.SubElement(frag, f"{{{ns}}}DirectoryRef", Id=parent_id)
            d_el = ET.SubElement(d_ref, f"{{{ns}}}Directory", Id=d_id, Name=parts[-1])
        else:
            d_el = ET.SubElement(dir_elements[parts[:-1]], f"{{{ns}}}Directory", Id=d_id, Name=parts[-1])
        dir_cache[parts] = d_id
        dir_elements[parts] = d_el
        return d_id

    for fp in sorted(dist_dir.rglob("*")):
        if not fp.is_file():
            continue
        rel = fp.relative_to(dist_dir).as_posix()
        parts = fp.relative_to(dist_dir).parts[:-1]
        dir_id = ensure_dir(parts)
        comp = ET.SubElement(
            cg,
            f"{{{ns}}}Component",
            Id=_safe_id("Comp", rel),
            Directory=dir_id,
            Guid=_det_guid(rel),
        )
        ET.SubElement(
            comp,
            f"{{{ns}}}File",
            Id=_safe_id("File", rel),
            Source=str(fp),
            KeyPath="yes",
        )

    tree = ET.ElementTree(wix)
    ET.indent(tree, space="  ")
    tree.write(out_wxs, encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    dist_dir = root / "dist" / "AITradeHub"
    out_wxs = Path(__file__).resolve().parent / "AppFiles.wxs"
    generate_app_files_wxs(dist_dir, out_wxs)
    print(f"Generated {out_wxs}")
