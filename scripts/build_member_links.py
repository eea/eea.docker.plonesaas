#!/usr/bin/env python3
"""Replace the /en/epanet/our-group member table with Link items + one listing.

The collective.exportimport transform converts the member table into a
`slateTable`. This script reads that transformed JSON and:

  * adds one Link item per table cell that holds an image, as a child of the
    page::

      title     = the cell's visible text (the country name)
      remoteUrl = the agency URL from the cell's link
      image     = the cell's Image item blob (lead image, base64)

  * replaces the `slateTable` block on the page with one `listing` block that
    lists the page's Link children sorted by title, as image-on-bottom cards in
    a four-column Gallery grid.

Editors then add a country by adding one Link under the page; it shows up in
alphabetical order. Nothing has to be re-ordered by hand.

The listing reuses the `imageOnBottom` card template with a lead image, the
same UniversalCard components the teaser cards used, so the cards keep their
look. The theme's `UniversalLink` sends anonymous visitors to the Link's
`remoteUrl`.

Usage:
    python scripts/build_member_links.py \
        --input fresh-test/epanet-transformed-fixed.json

    # also write just the Link items, to patch an existing site at
    # POST <subsite>/our-group/@@import_content
    python scripts/build_member_links.py \
        --input fresh-test/epanet-transformed-fixed.json \
        --target-root https://demo-www.eea.europa.eu/en/epanet \
        --links-only-out fresh-test/member-links.json
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("build_member_links")

DEFAULT_INPUT = (
    Path(__file__).parent.parent / "content-exports" / "epanet-transformed-fixed.json"
)
DEFAULT_PAGE = "/en/epanet/our-group"
DEFAULT_TARGET_ROOT = "http://localhost:8080/Plone/en/epanet"

# plone.app.querystring operation names used by the listing block
OP_PATH = "plone.app.querystring.operation.string.absolutePath"
OP_PORTAL_TYPE = "plone.app.querystring.operation.selection.any"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument(
        "--page",
        default=DEFAULT_PAGE,
        help="Site path of the page holding the member table (default: %(default)s)",
    )
    parser.add_argument(
        "--target-root",
        default=DEFAULT_TARGET_ROOT,
        help="Target subsite URL; the Links are created under it (default: %(default)s)",
    )
    parser.add_argument(
        "--links-only-out",
        type=Path,
        default=None,
        help="Also write just the Link items, for importing on the page itself",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def item_path(item: dict[str, Any]) -> str:
    raw = item.get("@id", "")
    return urlparse(raw).path or raw


# --------------------------------------------------------------------------- #
# slateTable walking
# --------------------------------------------------------------------------- #


def first_text(node: Any) -> str | None:
    """First non-empty text in document order (the cell's visible name)."""
    if isinstance(node, dict):
        text = node.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
        for child in node.get("children", []):
            found = first_text(child)
            if found:
                return found
    elif isinstance(node, list):
        for child in node:
            found = first_text(child)
            if found:
                return found
    return None


def find_image(node: Any, link: str | None = None) -> tuple[Any, str | None] | None:
    """Return (img_node, enclosing_link_url) for the first img in the tree."""
    if isinstance(node, dict):
        # the converter emits `link`; Slate's own inline link is `a`
        if node.get("type") in ("link", "a"):
            data = node.get("data") or {}
            link = data.get("url") or data.get("href") or link
        if node.get("type") == "img":
            return node, link
        for child in node.get("children", []):
            found = find_image(child, link)
            if found:
                return found
    elif isinstance(node, list):
        for child in node:
            found = find_image(child, link)
            if found:
                return found
    return None


def image_uid(url: str) -> str | None:
    match = re.search(r"resolveuid/([0-9a-f]+)", url or "")
    return match.group(1) if match else None


def resolve_link(url: str, uid_to_url: dict[str, str]) -> str:
    """Resolve a `resolveuid/<uid>` link to the target item's site path."""
    match = re.search(r"resolveuid/([0-9a-f]+)", url or "")
    if not match:
        return url
    target = uid_to_url.get(match.group(1))
    if not target:
        return url
    path = urlparse(target).path or target
    index = path.find("/en/")
    return path[index:] if index != -1 else target


def entries_from_table(
    table: dict[str, Any], uid_to_url: dict[str, str]
) -> list[dict[str, Any]]:
    """One entry per cell holding an image: {title, uid, external}."""
    entries: list[dict[str, Any]] = []
    rows = (table.get("table") or {}).get("rows", [])
    for row in rows:
        for cell in row.get("cells", []):
            value = cell.get("value", [])
            found = find_image(value)
            if not found:
                continue
            img, link = found
            uid = image_uid(img.get("url", ""))
            if not uid:
                logger.warning("  cell image without resolveuid, skipped")
                continue
            title = first_text(value) or img.get("title") or ""
            entries.append(
                {"title": title, "uid": uid, "external": resolve_link(link or "", uid_to_url)}
            )
    return entries


# --------------------------------------------------------------------------- #
# builders
# --------------------------------------------------------------------------- #


def slugify(value: str) -> str:
    ascii_value = (
        unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_value.lower()).strip("-")
    return slug or "member"


def image_blob(item: dict[str, Any] | None) -> dict[str, Any] | None:
    """The exported base64 image blob of an Image item, or None."""
    if not item:
        return None
    blob = item.get("image")
    if not isinstance(blob, dict):
        return None
    if not isinstance(blob.get("data"), str) or blob.get("encoding") != "base64":
        logger.warning(
            "  %s: image is not base64 blob data (export without blobs?)",
            item.get("@id"),
        )
        return None
    return {
        "filename": blob.get("filename") or Path(item_path(item)).name,
        "content-type": blob.get("content-type") or "image/png",
        "data": blob["data"],
        "encoding": "base64",
    }


def build_link(
    entry: dict[str, Any],
    slug: str,
    page_id: str,
    items_by_uid: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    blob = image_blob(items_by_uid.get(entry["uid"]))
    link: dict[str, Any] = {
        "@id": f"{page_id}/{slug}",
        "@type": "Link",
        "id": slug,
        "title": entry["title"],
        "remoteUrl": entry["external"],
        "exclude_from_nav": True,
        "review_state": "published",
        "language": "en",
        "parent": {"@id": page_id, "@type": "Document"},
    }
    if blob:
        link["image"] = blob
    else:
        logger.warning("  %s: no lead image", entry["title"])
    return link


def build_listing(page_site_path: str) -> dict[str, Any]:
    """The listing block: the page's Link children, title A-Z, 4-col Gallery."""
    return {
        "@type": "listing",
        "querystring": {
            "query": [
                {"i": "path", "o": OP_PATH, "v": page_site_path},
                {"i": "portal_type", "o": OP_PORTAL_TYPE, "v": ["Link"]},
            ],
            "sort_on": "sortable_title",
            "sort_order": "ascending",
            "limit": "1000",
            "b_size": "20",
        },
        "variation": "cardsGallery",
        "gridSize": "four",
        "itemModel": {
            "@type": "imageOnBottom",
            "hasLink": True,
            "maxTitle": 2,
            # logos keep their aspect ratio instead of being cropped
            "styles": {"objectFit": "contain"},
        },
    }


def unique_slugs(titles: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    slugs = []
    for title in titles:
        base = slugify(title)
        seen[base] = seen.get(base, 0) + 1
        slugs.append(base if seen[base] == 1 else f"{base}-{seen[base]}")
    return slugs


def main() -> int:
    args = parse_args()
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    output = args.output
    if output is None:
        output = args.input.with_name(args.input.stem + "-member-links.json")

    with args.input.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    logger.info("Read %d item(s) from %s", len(data), args.input)

    page = None
    for item in data:
        if isinstance(item, dict) and item_path(item).endswith(args.page):
            page = item
            break
    if page is None:
        logger.error("No item found for path %s", args.page)
        return 1
    logger.info("Found page %s", item_path(page))

    blocks = page.get("blocks") or {}
    layout = (page.get("blocks_layout") or {}).get("items", [])
    table_id = next(
        (uid for uid in layout if blocks.get(uid, {}).get("@type") == "slateTable"),
        None,
    )
    if table_id is None:
        logger.error("No slateTable block on %s", args.page)
        return 1

    uid_to_url = {
        item["UID"]: item.get("@id", "")
        for item in data
        if isinstance(item, dict) and item.get("UID")
    }
    items_by_uid = {
        item["UID"]: item
        for item in data
        if isinstance(item, dict) and item.get("UID")
    }
    entries = entries_from_table(blocks[table_id], uid_to_url)
    logger.info("Extracted %d entries from the table", len(entries))
    missing_link = [e for e in entries if not e["external"]]
    if missing_link:
        logger.warning("  %d entry(ies) without an external link", len(missing_link))
    missing_title = [e for e in entries if not e["title"]]
    if missing_title:
        logger.warning("  %d entry(ies) without a title", len(missing_title))

    page_id = args.target_root.rstrip("/") + args.page[
        len(urlparse(args.target_root).path.rstrip("/")) :
    ]
    page_id = page_id.rstrip("/")
    slugs = unique_slugs([e["title"] for e in entries])
    links = [
        build_link(entry, slug, page_id, items_by_uid)
        for entry, slug in zip(entries, slugs)
    ]
    logger.info("Built %d Link item(s) under %s", len(links), page_id)

    listing = build_listing(args.page)
    logger.info(
        "Listing block: %d Link children of %s, sortable_title ascending, "
        "cardsGallery/four, imageOnBottom",
        len(links),
        args.page,
    )

    if args.dry_run:
        logger.info(
            "Dry run: would replace slateTable %s with one listing block and "
            "add %d Link item(s)",
            table_id,
            len(links),
        )
        return 0

    new_blocks = dict(blocks)
    new_blocks[table_id] = listing
    transformed = []
    for item in data:
        if item is page:
            merged = dict(item)
            merged["blocks"] = new_blocks
            merged["blocks_layout"] = {"items": layout}
            transformed.append(merged)
        else:
            transformed.append(item)
    transformed.extend(links)

    with output.open("w", encoding="utf-8") as handle:
        json.dump(transformed, handle, ensure_ascii=False, indent=2)
    logger.info("Wrote %s", output)

    if args.links_only_out:
        with args.links_only_out.open("w", encoding="utf-8") as handle:
            json.dump(links, handle, ensure_ascii=False, indent=2)
        logger.info("Wrote %s (%d Link item(s))", args.links_only_out, len(links))

    return 0


if __name__ == "__main__":
    sys.exit(main())
