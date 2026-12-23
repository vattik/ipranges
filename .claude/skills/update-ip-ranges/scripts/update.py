#!/usr/bin/env python3
"""Fetch and update IP range lists in this repository.

Uses only the Python standard library. Sources are described in sources.json,
so adding or removing a service does not require changing this script (unless
the service uses a new source format). All sources are fetched, parsed and
validated before any file is written.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "sources.json"


class UpdateError(RuntimeError):
    pass


def fetch(url: str, *, browser_ua: bool = False) -> bytes:
    headers = {"Accept": "*/*"}
    if browser_ua:
        headers["User-Agent"] = BROWSER_UA
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read()
    except Exception as exc:
        raise UpdateError(f"не удалось скачать {url}: {exc}") from exc


def fetch_text(url: str, *, browser_ua: bool = False) -> str:
    try:
        return fetch(url, browser_ua=browser_ua).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UpdateError(f"неожиданная кодировка ответа от {url}: {exc}") from exc


def parse_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def parse_google_cloud(text: str) -> list[str]:
    try:
        data = json.loads(text)
        prefixes = data["prefixes"]
    except (ValueError, KeyError, TypeError) as exc:
        raise UpdateError(f"неожиданная структура cloud.json: {exc}") from exc

    ipv4 = [item["ipv4Prefix"] for item in prefixes if item.get("ipv4Prefix")]
    ipv6 = [item["ipv6Prefix"] for item in prefixes if item.get("ipv6Prefix")]
    if not ipv4 and not ipv6:
        raise UpdateError("в cloud.json не найдено ни одного префикса")
    return ipv4 + ipv6


def parse_he_net(html: str, asn: str) -> list[str]:
    entries: list[str] = []
    for table_id in ("table_prefixes4", "table_prefixes6"):
        match = re.search(
            rf"<table[^>]*\bid\s*=\s*['\"]{table_id}['\"][^>]*>(.*?)</table>",
            html,
            re.S | re.I,
        )
        if not match:
            continue
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", match.group(1), re.S | re.I):
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
            if not cells:
                continue
            value = re.sub(r"<[^>]+>", "", cells[0]).strip()
            if value:
                entries.append(value)
    if not entries:
        raise UpdateError(f"на странице bgp.he.net/{asn} не найдено таблиц с префиксами")
    return entries


def validate_entries(path: str, entries: list[str]) -> None:
    if not entries:
        raise UpdateError(f"пустой список для {path}")
    for value in entries:
        try:
            ipaddress.ip_network(value, strict=False)
        except ValueError as exc:
            raise UpdateError(f"некорректный префикс {value!r} в {path}") from exc


def load_config(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data["lists"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UpdateError(f"не удалось прочитать конфиг {path}: {exc}") from exc

    if not isinstance(entries, list) or not entries:
        raise UpdateError(f"в конфиге {path} нет списка источников")

    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, dict) or not item.get("path") or not item.get("type"):
            raise UpdateError(f"в конфиге {path} некорректная запись: {item!r}")
        relative = item["path"]
        if relative in seen:
            raise UpdateError(f"путь {relative} указан в конфиге дважды")
        seen.add(relative)
        kind = item["type"]
        if kind in ("text", "google-cloud") and not item.get("url"):
            raise UpdateError(f"для {relative} (тип {kind}) не указан url")
        if kind == "he-net" and not item.get("asn"):
            raise UpdateError(f"для {relative} (тип he-net) не указан asn")
    return entries


def fetch_entries(item: dict[str, Any]) -> list[str]:
    relative = item["path"]
    kind = item["type"]
    if kind == "text":
        return parse_lines(fetch_text(item["url"]))
    if kind == "google-cloud":
        return parse_google_cloud(fetch_text(item["url"]))
    if kind == "he-net":
        asn = item["asn"]
        html = fetch_text(f"https://bgp.he.net/{asn}", browser_ua=True)
        return parse_he_net(html, asn)
    raise UpdateError(f"неизвестный тип источника {kind!r} для {relative}")


def build_lists(
    root: Path, config: list[dict[str, Any]]
) -> tuple[dict[str, list[str]], list[str]]:
    lists: dict[str, list[str]] = {}
    stale: list[str] = []

    for item in config:
        relative = item["path"]
        if not (root / relative).exists():
            stale.append(relative)
            continue
        entries = fetch_entries(item)
        validate_entries(relative, entries)
        lists[relative] = entries

    if not lists:
        raise UpdateError(
            "ни один файл из sources.json не найден в проекте; проверьте конфиг или корень проекта"
        )
    return lists, stale


def discover_unconfigured_txt(root: Path, config: list[dict[str, Any]]) -> list[str]:
    configured = {item["path"] for item in config}
    found: list[str] = []
    for path in root.rglob("*.txt"):
        relative = path.relative_to(root)
        if any(part.startswith(".") for part in relative.parts):
            continue
        relative_text = relative.as_posix()
        if relative_text not in configured:
            found.append(relative_text)
    return sorted(found)


def read_old_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def update_readme_date(text: str, date_value: str) -> str:
    return re.sub(
        r"\*\*Latest update:\*\*\s*\d{4}-\d{2}-\d{2}",
        f"**Latest update:** {date_value}",
        text,
        count=1,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Update IP range lists in this repository")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="repository root (default: current working directory)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="path to sources.json (default: next to the skill)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and show changes without writing files",
    )
    args = parser.parse_args()

    root = args.root.resolve()
    if not (root / "README.md").exists():
        print(
            f"Ошибка: {root} не похож на корень проекта (нет README.md).",
            file=sys.stderr,
        )
        return 1

    try:
        config = load_config(args.config.resolve())
        new_lists, stale = build_lists(root, config)
    except UpdateError as exc:
        print(f"Ошибка: {exc}\nФайлы не изменены.", file=sys.stderr)
        return 1

    if stale:
        print(
            "Внимание: в sources.json есть записи для отсутствующих файлов "
            "(сервис удалён?): " + ", ".join(stale),
            file=sys.stderr,
        )

    unconfigured = discover_unconfigured_txt(root, config)
    if unconfigured:
        print(
            "Внимание: найдены txt-списки без источника в sources.json "
            "(новый сервис?): " + ", ".join(unconfigured),
            file=sys.stderr,
        )

    changed = 0
    for relative, entries in new_lists.items():
        path = root / relative
        old_entries = read_old_lines(path)
        old_set, new_set = set(old_entries), set(entries)
        added = len(new_set - old_set)
        removed = len(old_set - new_set)
        status = "изменён" if old_entries != entries else "без изменений"
        print(f"{relative}: {len(old_entries)} -> {len(entries)} (+{added}, -{removed}), {status}")
        if old_entries != entries:
            changed += 1
            if not args.dry_run:
                path.write_text("\n".join(entries) + "\n", encoding="utf-8")

    readme_path = root / "README.md"
    old_readme = readme_path.read_text(encoding="utf-8")
    new_readme = update_readme_date(old_readme, dt.date.today().isoformat())
    if new_readme != old_readme:
        print(f"README.md: дата обновления изменена на {dt.date.today().isoformat()}")
        changed += 1
        if not args.dry_run:
            readme_path.write_text(new_readme, encoding="utf-8")
    else:
        print("README.md: дата уже актуальна")

    if args.dry_run:
        print(f"Dry-run: файлов к изменению — {changed}, ничего не записано.")
    else:
        print(f"Готово: обновлено файлов — {changed}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
