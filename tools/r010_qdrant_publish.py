"""R010 C：将本地题库 build 的向量索引发布到独立 Qdrant 服务并核对版本一致性。

用法：
    uv run python tools/r010_qdrant_publish.py --bank-root data/question_bank --qdrant-url http://127.0.0.1:6333
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

from datetime import datetime, timezone
import uuid
from app.question_bank.paths import BankPaths, read_current, write_current
from app.question_bank.repository import QuestionRepository
from app.question_bank.vector_store import VectorStore, collection_name_for_build


def publish_build_to_qdrant(
    *,
    bank_root: Path,
    qdrant_url: str,
    build_id: str | None = None,
    collection_prefix: str = "hhu_qbank",
    api_key: str | None = None,
    timeout: float = 10.0,
    _before_switch_hook: Any | None = None,
) -> dict[str, Any]:
    """零停机发布指定题库 build 到独立 Qdrant 集合并执行全量校验。

    先写入全新代次物理集合（``{alias}__g{hex}``），完成版本、维度、题目 ID 与精确点数
    全量核对后再原子切换 Qdrant Alias（``{prefix}_{build_id}``）并清理旧物理集合。
    上传或校验中途发生任何异常时仅清理未启用的新物理集合，原正在服务的集合毫发无损。
    """

    paths = BankPaths(Path(bank_root))
    if build_id is None:
        current = read_current(paths)
        if current is None:
            raise RuntimeError("题库 current.json 不存在，无法确定待发布 build。")
        build_id = str(current["build_id"])

    build_dir = paths.build_dir(build_id)
    repo = QuestionRepository(build_dir)
    try:
        build = repo.build
        dim = int(build["model"]["dim"])
        local_collection = str(build.get("collection") or "question_fragments")
        index_version = str(build.get("index_version") or "")
        repo_question_ids = set(repo.question_hashes().keys())
    finally:
        repo.close()

    local_qdrant_dir = build_dir / "qdrant"
    if not local_qdrant_dir.is_dir():
        raise RuntimeError(f"本地向量目录不存在：{local_qdrant_dir}")

    local_store = VectorStore(local_qdrant_dir, local_collection, dim)
    with local_store:
        raw_points = local_store.scroll_with_vectors()

    enriched_points: list[tuple[int | str, list[float], dict[str, Any]]] = []
    for pid, vec, payload in raw_points:
        pl = dict(payload)
        pl["build_id"] = build_id
        if index_version:
            pl["index_version"] = index_version
        enriched_points.append((pid, vec, pl))

    remote_alias = collection_name_for_build(collection_prefix, build_id)
    staging_collection = f"{remote_alias}__g{uuid.uuid4().hex[:8]}"
    staging_store = VectorStore(
        None,
        staging_collection,
        dim,
        url=qdrant_url,
        api_key=api_key,
        timeout=timeout,
    )
    staging_store.open(require_collection=False)
    switched = False
    old_physical: str | None = None
    try:
        staging_store.create()
        staging_store.upsert_raw_points(enriched_points)
        if _before_switch_hook is not None:
            _before_switch_hook(staging_store)
        ok, msg = staging_store.verify_collection_version(
            expected_build_id=build_id,
            expected_dim=dim,
            expected_index_version=index_version or None,
        )
        if not ok:
            raise RuntimeError(f"发布后校验失败：{msg}")
        remote_payloads = staging_store.payloads()
        remote_qids = {
            str(pl["question_id"]) for pl in remote_payloads if pl.get("question_id")
        }
        missing_in_repo = sorted(remote_qids - repo_question_ids)
        if missing_in_repo:
            raise RuntimeError(
                f"发布校验失败：集合中存在事实库未知的题目 ID：{missing_in_repo[:5]}"
            )
        remote_count = staging_store.count()
        if remote_count != len(enriched_points):
            raise RuntimeError(
                f"发布校验失败：点数不一致（期望 {len(enriched_points)}，实际 {remote_count}）"
            )
        old_physical = staging_store.atomic_switch_alias(remote_alias, staging_collection)
        switched = True
        if old_physical and old_physical != staging_collection:
            try:
                if staging_store.client.collection_exists(old_physical):
                    staging_store.client.delete_collection(old_physical)
            except Exception:
                pass
    except BaseException:
        if not switched:
            try:
                if staging_store.client.collection_exists(staging_collection):
                    staging_store.client.delete_collection(staging_collection)
            except Exception:
                pass
        raise
    finally:
        staging_store.close()

    return {
        "build_id": build_id,
        "index_version": index_version,
        "collection": remote_alias,
        "physical_collection": staging_collection,
        "replaced_collection": old_physical,
        "dim": dim,
        "points_published": len(enriched_points),
        "distinct_questions": len(remote_qids),
        "verified": True,
    }


def switch_current_build(
    bank_root: Path,
    target_build_id: str,
    *,
    qdrant_url: str | None = None,
    collection_prefix: str = "hhu_qbank",
    api_key: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """将题库 current.json 原子切换到指定已存在的 build 目录（支持升级与回退）。

    当提供 ``qdrant_url`` 时，切换前会先连接远端 Qdrant 核对目标 ``target_build_id`` 对应集合
    存在且维度、``build_id`` 与 ``index_version`` 一致；远端集合缺失或不匹配时拒绝切换。
    """

    paths = BankPaths(Path(bank_root))
    build_dir = paths.build_dir(target_build_id)
    build_json = build_dir / "build.json"
    if not build_json.is_file():
        raise RuntimeError(f"目标 build 不存在：{target_build_id}")
    build = json.loads(build_json.read_text(encoding="utf-8"))

    remote_verified = False
    remote_collection: str | None = None
    if qdrant_url:
        dim = int((build.get("model") or {}).get("dim") or 0)
        index_version = str(build.get("index_version") or "")
        remote_collection = collection_name_for_build(collection_prefix, target_build_id)
        remote_store = VectorStore(
            None,
            remote_collection,
            dim,
            url=qdrant_url,
            api_key=api_key,
            timeout=timeout,
        )
        remote_store.open(require_collection=False)
        try:
            ok, msg = remote_store.verify_collection_version(
                expected_build_id=target_build_id,
                expected_dim=dim,
                expected_index_version=index_version or None,
            )
            if not ok:
                raise RuntimeError(
                    f"远端 Qdrant 集合未就绪或版本不匹配，已拒绝切换 current.json：{msg}"
                )
            remote_verified = True
        finally:
            remote_store.close()

    prev = read_current(paths)
    prev_build_id = str(prev["build_id"]) if prev and prev.get("build_id") != target_build_id else None
    activated_at = datetime.now(timezone.utc).isoformat()
    write_current(
        paths,
        build_id=str(build["build_id"]),
        source_version=str(build["source_version"]),
        index_version=str(build["index_version"]),
        previous_build_id=prev_build_id,
        activated_at=activated_at,
    )
    return {
        "build_id": str(build["build_id"]),
        "index_version": str(build["index_version"]),
        "source_version": str(build["source_version"]),
        "previous_build_id": prev_build_id,
        "activated_at": activated_at,
        "remote_verified": remote_verified,
        "remote_collection": remote_collection,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="R010 C：发布题库向量索引到独立 Qdrant 服务")
    parser.add_argument("--bank-root", required=True, help="题库根目录")
    parser.add_argument("--qdrant-url", required=True, help="独立 Qdrant 服务地址（如 http://127.0.0.1:6333）")
    parser.add_argument("--build-id", default=None, help="指定发布的 build_id（默认读取 current.json）")
    parser.add_argument("--collection-prefix", default="hhu_qbank", help="集合名前缀")
    parser.add_argument("--api-key", default=None, help="可选 Qdrant API Key")
    args = parser.parse_args()
    result = publish_build_to_qdrant(
        bank_root=Path(args.bank_root),
        qdrant_url=args.qdrant_url,
        build_id=args.build_id,
        collection_prefix=args.collection_prefix,
        api_key=args.api_key,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
