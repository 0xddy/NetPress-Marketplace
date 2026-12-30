#!/usr/bin/env python3
"""NetPress 官方应用市场静态索引构建脚本（零外部依赖）。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_ICON_BYTES = 128 * 1024
MAX_ICON_DIMENSION = 512


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...]

    @classmethod
    def parse(cls, value: str) -> "SemVer":
        raw = value.strip().split("+", 1)[0]
        if "-" in raw:
            core, pre = raw.split("-", 1)
            pre_parts = tuple(pre.split("."))
        else:
            core = raw
            pre_parts = ()
        nums = core.split(".")
        if len(nums) != 3 or not all(n.isdigit() for n in nums):
            raise ValueError(f"非法语义化版本号：{value}")
        return cls(int(nums[0]), int(nums[1]), int(nums[2]), pre_parts)

    def normalized(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{'.'.join(self.prerelease)}" if self.prerelease else base

    def sort_key(self) -> tuple[Any, ...]:
        if not self.prerelease:
            return (self.major, self.minor, self.patch, 1, ())
        parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p.lower()) for p in self.prerelease)
        return (self.major, self.minor, self.patch, 0, parts)


def github_api_get(url: str, token: str | None = None) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "NetPress-Marketplace-Pages/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def list_github_releases(repo_slug: str, token: str | None) -> list[dict[str, Any]]:
    releases: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = github_api_get(f"https://api.github.com/repos/{repo_slug}/releases?per_page=100&page={page}", token)
        if not isinstance(batch, list) or not batch:
            break
        releases.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return releases


def is_safe_http_url(url: str | None) -> bool:
    if not url:
        return True
    lower = url.strip().lower()
    return lower.startswith("https://") or lower.startswith("http://")


def validate_png_icon(icon_path: Path) -> bytes:
    raw = icon_path.read_bytes()
    if len(raw) > MAX_ICON_BYTES:
        raise ValueError(f"图标文件超过 {MAX_ICON_BYTES} 字节：{icon_path}")
    if len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n" or raw[12:16] != b"IHDR":
        raise ValueError(f"市场图标仅接受 PNG 文件：{icon_path}")
    width, height = struct.unpack(">II", raw[16:24])
    if width <= 0 or height <= 0 or width > MAX_ICON_DIMENSION or height > MAX_ICON_DIMENSION:
        raise ValueError(f"PNG 图标尺寸超限：{width}x{height}")
    return raw


def cmd_fetch_manifests(args: argparse.Namespace) -> int:
    catalog = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    repo = args.repo or catalog["repository"]
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    releases = list_github_releases(repo, token)
    fetched = 0
    for rel in releases:
        tag = rel.get("tag_name", "")
        if not (tag.startswith("marketplace-") or tag.startswith("plugin-")):
            continue
        if rel.get("draft"):
            continue
        asset = next((a for a in rel.get("assets", []) if a.get("name") == "release-manifest.json"), None)
        if asset is None:
            continue
        manifest = github_api_get(asset["browser_download_url"], token)
        if manifest.get("tag") and manifest["tag"] != tag:
            raise SystemExit(f"ERROR: Release {tag} 的 release-manifest.json 声明了不匹配的 tag={manifest['tag']}")
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", tag)
        (out_dir / f"{safe_name}.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        fetched += 1

    print(f"已从 {repo} 拉取 {fetched} 份已发布的 release-manifest.json -> {out_dir}")
    return 0


def load_merged_catalog(catalog_path: Path) -> dict[str, Any]:
    base = json.loads(catalog_path.read_text(encoding="utf-8"))
    categories: list[dict[str, Any]] = list(base.get("categories") or [])
    category_ids = {str(c["id"]) for c in categories if isinstance(c, dict) and c.get("id")}
    plugins: list[dict[str, Any]] = []
    seen_plugin_ids: set[str] = set()

    for p in base.get("plugins") or []:
        if p.get("channel", "marketplace") != "marketplace":
            continue
        pid = str(p["id"])
        if pid in seen_plugin_ids:
            raise SystemExit(f"ERROR: 市场目录存在重复插件 ID：{pid}（{catalog_path}）")
        seen_plugin_ids.add(pid)
        plugins.append(dict(p))

    extra_dir = catalog_path.parent / "extra"
    if extra_dir.is_dir():
        for extra_file in sorted(extra_dir.glob("*.json")):
            extra = json.loads(extra_file.read_text(encoding="utf-8"))
            for c in extra.get("categories") or []:
                cid = str(c.get("id") or "")
                if cid and cid not in category_ids:
                    categories.append(dict(c))
                    category_ids.add(cid)
            default_repo = extra.get("sourceRepository") or extra.get("repository")
            has_default_verified = "verified" in extra
            default_verified = bool(extra.get("verified", True))
            for raw_p in extra.get("plugins") or []:
                if raw_p.get("channel", "marketplace") != "marketplace":
                    continue
                pid = str(raw_p["id"])
                if pid in seen_plugin_ids:
                    raise SystemExit(f"ERROR: 扩展市场目录存在重复插件 ID：{pid}（{extra_file}）")
                seen_plugin_ids.add(pid)
                entry = dict(raw_p)
                if not entry.get("repository") and default_repo:
                    entry["repository"] = default_repo
                if "verified" not in entry and has_default_verified:
                    entry["verified"] = default_verified
                plugins.append(entry)

    return {
        **base,
        "categories": categories,
        "plugins": plugins,
    }


def cmd_build_index(args: argparse.Namespace) -> int:
    catalog_path = Path(args.catalog)
    catalog = load_merged_catalog(catalog_path)
    valid_categories = {str(c["id"]) for c in catalog["categories"] if c.get("id")}
    meta_by_id = {p["id"]: p for p in catalog["plugins"] if p.get("channel", "marketplace") == "marketplace"}
    manifests_dir = Path(args.manifests_dir)
    out_dir = Path(args.output_dir)
    plugins_out = out_dir / "plugins"
    icons_out = out_dir / "icons"
    out_dir.mkdir(parents=True, exist_ok=True)
    plugins_out.mkdir(parents=True, exist_ok=True)
    icons_out.mkdir(parents=True, exist_ok=True)

    locked: dict[tuple[str, str, str], dict[str, Any]] = {}
    for manifest_file in sorted(manifests_dir.glob("*.json")):
        batch = json.loads(manifest_file.read_text(encoding="utf-8"))
        for item in batch.get("items", []):
            kind = item.get("kind", "plugin")
            pid = item["id"]
            ver = SemVer.parse(item["version"]).normalized()
            sha = item["sha256"].lower()
            dl = item["downloadUrl"]
            if not SHA256_RE.match(sha):
                raise SystemExit(f"ERROR: 非法 sha256 ({pid} {ver}): {sha}")
            if not dl.startswith("https://"):
                raise SystemExit(f"ERROR: downloadUrl 必须为 https ({pid} {ver}): {dl}")
            if "/releases/download/untagged-" in dl:
                raise SystemExit(f"ERROR: downloadUrl 包含失效的 Draft 路径 untagged-* ({pid} {ver}): {dl}")
            key = (kind, pid, ver)
            if key in locked:
                prev = locked[key]
                if prev["sha256"] != sha or prev["downloadUrl"] != dl:
                    raise SystemExit(f"ERROR: 不可变锁冲突：{key} 已存在不同资产摘要或地址！")
                continue
            locked[key] = item

    grouped: dict[str, list[dict[str, Any]]] = {}
    for (_kind, pid, _ver), item in locked.items():
        if pid not in meta_by_id:
            continue
        grouped.setdefault(pid, []).append(item)

    packages_index = []
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    generation = args.generation or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

    for pid in sorted(grouped):
        meta = meta_by_id[pid]
        category = str(meta.get("category") or "")
        if category not in valid_categories:
            raise SystemExit(f"ERROR: 插件 {pid} 使用了未定义的分类：{category}")
        versions_raw = sorted(grouped[pid], key=lambda x: SemVer.parse(x["version"]).sort_key(), reverse=True)
        latest_item = versions_raw[0]
        latest_manifest = latest_item["manifest"]

        repo_ref = str(meta.get("repository") or catalog["repository"])
        repo_url = repo_ref if repo_ref.startswith(("https://", "http://")) else f"https://github.com/{repo_ref}"
        if not is_safe_http_url(repo_url):
            raise SystemExit(f"ERROR: 不安全的 repository 地址 ({pid}): {repo_url}")

        homepage = latest_manifest.get("homepage") or meta.get("homepage") or repo_url
        if not is_safe_http_url(homepage):
            raise SystemExit(f"ERROR: 不安全的 homepage 地址 ({pid}): {homepage}")

        verified = bool(meta.get("verified", True))

        icon_rel: str | None = None
        if meta.get("icon"):
            icon_path = catalog_path.parent / meta["icon"]
            if not icon_path.is_file():
                icon_path = ROOT / "catalog" / meta["icon"]
            if icon_path.is_file():
                png_bytes = validate_png_icon(icon_path)
                icon_hash = hashlib.sha256(png_bytes).hexdigest()[:12]
                icon_name = f"{pid}.{icon_hash}.png"
                (icons_out / icon_name).write_bytes(png_bytes)
                icon_rel = f"icons/{icon_name}"

        index_versions = []
        detail_versions = []
        for item in versions_raw:
            m = item["manifest"]
            req_np = (m.get("requires") or {}).get("netpress")
            common = {
                "version": SemVer.parse(item["version"]).normalized(),
                "publishedAt": item.get("publishedAt", generated_at),
                "requiresNetPress": req_np,
                "downloadUrl": item["downloadUrl"],
                "sha256": item["sha256"].lower(),
                "size": int(item["size"]),
                "tag": item.get("tag"),
                "assetId": item.get("assetId"),
            }
            index_versions.append(common)
            detail_versions.append(
                {
                    **common,
                    "description": m.get("description") or "",
                    "descriptionEn": item.get("descriptionEn") or None,
                    "authors": m.get("authors") or [],
                    "license": m.get("license"),
                    "homepage": m.get("homepage") if is_safe_http_url(m.get("homepage")) else None,
                    "permissions": m.get("permissions") or [],
                    "dependencies": m.get("dependencies") or {},
                    "optionalDependencies": m.get("optionalDependencies") or {},
                    "conflicts": m.get("conflicts") or {},
                    "exports": m.get("exports") or [],
                    "replaces": m.get("replaces") or [],
                    "releaseNotes": item.get("releaseNotes") or "",
                }
            )

        detail_doc = {
            "schema": "netpress-marketplace-detail/v1",
            "id": pid,
            "kind": "plugin",
            "name": latest_manifest.get("name") or pid,
            "description": latest_manifest.get("description") or "",
            "descriptionEn": latest_item.get("descriptionEn") or None,
            "authors": latest_manifest.get("authors") or [],
            "license": latest_manifest.get("license"),
            "homepage": homepage,
            "repository": repo_url,
            "category": category,
            "tags": meta.get("tags") or [],
            "iconUrl": icon_rel,
            "verified": verified,
            "featured": bool(meta.get("featured", False)),
            "versions": detail_versions,
        }
        detail_bytes = (json.dumps(detail_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        detail_sha = hashlib.sha256(detail_bytes).hexdigest()
        detail_filename = f"{pid}.{detail_sha[:8]}.json"
        (plugins_out / detail_filename).write_bytes(detail_bytes)

        stable_versions = [v for v in index_versions if not SemVer.parse(v["version"]).prerelease]
        prerelease_versions = [v for v in index_versions if SemVer.parse(v["version"]).prerelease]
        packages_index.append(
            {
                "id": pid,
                "kind": "plugin",
                "name": detail_doc["name"],
                "description": detail_doc["description"],
                "descriptionEn": detail_doc["descriptionEn"],
                "authors": detail_doc["authors"],
                "license": detail_doc["license"],
                "homepage": homepage,
                "category": category,
                "tags": meta.get("tags") or [],
                "iconUrl": icon_rel,
                "verified": verified,
                "featured": bool(meta.get("featured", False)),
                "detailUrl": f"plugins/{detail_filename}",
                "detailSha256": detail_sha,
                "latest": stable_versions[0]["version"] if stable_versions else index_versions[0]["version"],
                "latestPrerelease": prerelease_versions[0]["version"] if prerelease_versions else None,
                "updatedAt": index_versions[0]["publishedAt"],
                "versions": index_versions,
            }
        )

    index_doc = {
        "schema": "netpress-marketplace/v1",
        "name": "NetPress 官方应用市场",
        "repository": catalog["repository"],
        "generation": generation,
        "generatedAt": generated_at,
        "categories": catalog["categories"],
        "packages": packages_index,
    }
    (out_dir / "index.json").write_text(json.dumps(index_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已生成市场索引：{len(packages_index)} 个插件，generation={generation} -> {out_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="NetPress 公开市场索引构建工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch-manifests")
    p_fetch.add_argument("--catalog", default="catalog/marketplace.json")
    p_fetch.add_argument("--repo")
    p_fetch.add_argument("--output-dir", required=True)
    p_fetch.set_defaults(func=cmd_fetch_manifests)

    p_build = sub.add_parser("build-index")
    p_build.add_argument("--catalog", default="catalog/marketplace.json")
    p_build.add_argument("--manifests-dir", required=True)
    p_build.add_argument("--output-dir", required=True)
    p_build.add_argument("--generation")
    p_build.set_defaults(func=cmd_build_index)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
