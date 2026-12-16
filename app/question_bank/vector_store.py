"""Qdrant 向量存储封装（支持本地只读目录模式与独立 Qdrant 服务模式）。

设计约束：
- 本地目录模式（默认，``url=None``）沿用原单进程只读/构建行为；
- 独立服务模式（``url`` 非空）连接 Qdrant HTTP 服务，允许多个 API 进程并发查题，
  每个题库 ``build_id`` 对应独立可校验集合（``{prefix}_{safe_build_id}``）；
- 集合不可用、超时或版本不一致时抛 ``VectorIndexUnavailableError``，由上层
  ``QuestionBankService`` 自动降级为 BM25 关键词检索，并在服务恢复后自动重连。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
from typing import Any, Iterable, Sequence

from app.question_bank.errors import VectorIndexUnavailableError


def _point_id(fragment_id: str) -> int:
    return int(hashlib.sha256(fragment_id.encode("utf-8")).hexdigest()[:15], 16)


def collection_name_for_build(prefix: str, build_id: str) -> str:
    """将题库 build_id 映射为确定性的 Qdrant 集合名。"""

    clean_prefix = re.sub(r"[^a-zA-Z0-9_]+", "_", (prefix or "hhu_qbank").strip()).strip("_") or "hhu_qbank"
    clean_build = re.sub(r"[^a-zA-Z0-9_]+", "_", str(build_id).strip()).strip("_") or "default"
    return f"{clean_prefix}_{clean_build}"


class VectorStore:
    def __init__(
        self,
        path: Path | None,
        collection: str,
        dim: int,
        *,
        url: str | None = None,
        api_key: str | None = None,
        timeout: float = 3.0,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.collection = collection
        self.dim = dim
        self.url = url.rstrip("/") if url else None
        self.api_key = api_key
        self.timeout = max(0.2, float(timeout))
        self._client = None

    @property
    def is_remote(self) -> bool:
        return self.url is not None

    def open(self, *, require_collection: bool = True) -> "VectorStore":
        try:
            from qdrant_client import QdrantClient
        except ImportError as exc:  # pragma: no cover
            raise VectorIndexUnavailableError("未安装 qdrant-client") from exc
        try:
            if self.url is not None:
                self._client = QdrantClient(
                    url=self.url,
                    api_key=self.api_key,
                    timeout=self.timeout,
                    check_compatibility=False,
                    trust_env=False,
                )
            else:
                if self.path is None:
                    raise VectorIndexUnavailableError("未指定本地向量索引路径")
                self._client = QdrantClient(path=str(self.path))
            if require_collection and not self._client.collection_exists(self.collection):
                raise VectorIndexUnavailableError(f"向量集合不存在：{self.collection}")
        except VectorIndexUnavailableError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            if self.url is not None:
                raise VectorIndexUnavailableError(
                    f"无法连接 Qdrant 向量服务（{type(exc).__name__}）"
                ) from exc
            raise VectorIndexUnavailableError("向量索引无法打开（可能被其他客户端占用）") from exc
        return self

    @property
    def client(self):
        if self._client is None:
            raise VectorIndexUnavailableError("向量索引尚未打开")
        return self._client

    def create(self, points: int = 0) -> None:
        from qdrant_client.models import Distance, VectorParams

        self.client.create_collection(
            collection_name=self.collection,
            vectors_config=VectorParams(size=self.dim, distance=Distance.COSINE),
        )

    def recreate(self) -> None:
        if self.client.collection_exists(self.collection):
            self.client.delete_collection(self.collection)
        self.create()

    def delete_collection(self) -> None:
        """安全删除集合或别名（若是别名，则同时删除别名与其指向的底层物理集合）。"""

        if self.url is not None:
            from qdrant_client.models import DeleteAlias, DeleteAliasOperation

            alias_target = self.resolve_alias_target(self.collection)
            if alias_target is not None:
                self.client.update_collection_aliases(
                    change_aliases_operations=[
                        DeleteAliasOperation(delete_alias=DeleteAlias(alias_name=self.collection))
                    ]
                )
                if self.client.collection_exists(alias_target):
                    self.client.delete_collection(alias_target)
                return
        if self.client.collection_exists(self.collection):
            self.client.delete_collection(self.collection)

    def resolve_alias_target(self, alias_name: str) -> str | None:
        """若 alias_name 为远端 Qdrant 别名，返回其当前指向的物理集合名；否则返回 None。"""

        if self.url is None:
            return None
        try:
            aliases = self.client.get_aliases().aliases or []
        except Exception:
            return None
        for item in aliases:
            if getattr(item, "alias_name", None) == alias_name:
                return str(getattr(item, "collection_name", "")) or None
        return None

    def atomic_switch_alias(self, alias_name: str, new_physical_collection: str) -> str | None:
        """原子将逻辑集合别名切换到新物理集合，返回先前指向的旧物理集合名（如有）。

        - 若 ``alias_name`` 已是别名，在单次 ``update_collection_aliases`` 中完成 DeleteAlias + CreateAlias，
          切换期间读流量无缝平滑，不丢失数据；
        - 若 ``alias_name`` 是历史直连物理集合（非别名），先确保新集合已就绪，再移除同名旧集合并建立别名；
        - 若 ``alias_name`` 不存在，直接建立新别名。
        """

        from qdrant_client.models import (
            CreateAlias,
            CreateAliasOperation,
            DeleteAlias,
            DeleteAliasOperation,
        )

        old_target = self.resolve_alias_target(alias_name)
        if old_target is not None:
            if old_target == new_physical_collection:
                return None
            self.client.update_collection_aliases(
                change_aliases_operations=[
                    DeleteAliasOperation(delete_alias=DeleteAlias(alias_name=alias_name)),
                    CreateAliasOperation(
                        create_alias=CreateAlias(
                            collection_name=new_physical_collection,
                            alias_name=alias_name,
                        )
                    ),
                ]
            )
            return old_target

        # 兼容历史直连同名物理集合迁移为别名：此时新物理集合已完成全量上传和校验
        if self.client.collection_exists(alias_name):
            self.client.delete_collection(alias_name)
        self.client.update_collection_aliases(
            change_aliases_operations=[
                CreateAliasOperation(
                    create_alias=CreateAlias(
                        collection_name=new_physical_collection,
                        alias_name=alias_name,
                    )
                )
            ]
        )
        return None

    def count(self) -> int:
        try:
            return int(self.client.count(self.collection, exact=True).count)
        except Exception as exc:
            raise VectorIndexUnavailableError("读取向量集合计数失败") from exc

    def verify_collection_version(
        self,
        *,
        expected_build_id: str,
        expected_dim: int,
        expected_index_version: str | None = None,
    ) -> tuple[bool, str]:
        """核对远程/本地 Qdrant 集合的维度、非空与 build_id/index_version 一致性。"""

        try:
            if not self.client.collection_exists(self.collection):
                return False, f"向量集合不存在：{self.collection}"
            info = self.client.get_collection(self.collection)
            vec_cfg = getattr(getattr(info, "config", None), "params", None)
            vectors = getattr(vec_cfg, "vectors", None)
            actual_dim = getattr(vectors, "size", None)
            if actual_dim is not None and int(actual_dim) != int(expected_dim):
                return False, f"向量维度不匹配（期望 {expected_dim}，实际 {actual_dim}）"

            total = int(self.client.count(self.collection, exact=True).count)
            if total <= 0:
                return False, f"向量集合为空：{self.collection}"

            points, _ = self.client.scroll(
                collection_name=self.collection,
                limit=5,
                with_payload=True,
                with_vectors=False,
            )
            if not points:
                return False, f"向量集合无可读取片段：{self.collection}"
            for pt in points:
                pl = dict(pt.payload or {})
                got_build = pl.get("build_id")
                if got_build is not None and str(got_build) != str(expected_build_id):
                    return (
                        False,
                        f"向量集合版本不一致（期望 build={expected_build_id}，实际 {got_build}）",
                    )
                got_idx_ver = pl.get("index_version")
                if (
                    expected_index_version
                    and got_idx_ver is not None
                    and str(got_idx_ver) != str(expected_index_version)
                ):
                    return (
                        False,
                        f"向量集合索引版本不一致（期望 {expected_index_version}，实际 {got_idx_ver}）",
                    )
            return True, "ok"
        except Exception as exc:
            return False, f"向量集合校验失败（{type(exc).__name__}）"

    def healthy(self) -> bool:
        try:
            return bool(self.client.collection_exists(self.collection))
        except Exception:
            return False

    def payloads(self) -> list[dict[str, Any]]:
        """读取全部点 payload；供构建校验核对片段/父题对齐。"""
        results: list[dict[str, Any]] = []
        offset = None
        while True:
            points, offset = self.client.scroll(
                collection_name=self.collection,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for point in points:
                results.append(dict(point.payload or {}))
            if offset is None:
                break
        return results

    def scroll_with_vectors(self) -> list[tuple[int | str, list[float], dict[str, Any]]]:
        """读取全部点（含向量与 payload），供发布到独立 Qdrant 服务使用。"""
        results: list[tuple[int | str, list[float], dict[str, Any]]] = []
        offset = None
        while True:
            points, offset = self.client.scroll(
                collection_name=self.collection,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
            for point in points:
                vec = point.vector
                if isinstance(vec, dict):
                    vec = next(iter(vec.values()))
                results.append((point.id, list(vec), dict(point.payload or {})))
            if offset is None:
                break
        return results

    def upsert(
        self,
        fragments: Sequence[dict[str, Any]],
        vectors: Sequence[Sequence[float]],
        batch_size: int = 64,
    ) -> None:
        from qdrant_client.models import PointStruct

        if len(fragments) != len(vectors):
            raise ValueError("片段与向量数量不一致")
        points = [
            PointStruct(
                id=_point_id(str(fragment["fragment_id"])),
                vector=list(vector),
                payload=dict(fragment["payload"]),
            )
            for fragment, vector in zip(fragments, vectors)
        ]
        for start in range(0, len(points), batch_size):
            self.client.upsert(
                collection_name=self.collection,
                points=points[start : start + batch_size],
                wait=True,
            )

    def upsert_raw_points(
        self,
        raw_points: Sequence[tuple[int | str, Sequence[float], dict[str, Any]]],
        batch_size: int = 64,
    ) -> None:
        from qdrant_client.models import PointStruct

        points = [
            PointStruct(id=pid, vector=list(vec), payload=dict(pl))
            for pid, vec, pl in raw_points
        ]
        for start in range(0, len(points), batch_size):
            self.client.upsert(
                collection_name=self.collection,
                points=points[start : start + batch_size],
                wait=True,
            )

    @staticmethod
    def build_filter(
        *,
        course: str,
        question_type: str | None = None,
        exam_type: str | None = None,
        paper_id: str | None = None,
        knowledge_points: Iterable[str] = (),
        question_ids: Iterable[str] | None = None,
    ):
        from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

        must = [FieldCondition(key="course", match=MatchValue(value=course))]
        if question_type:
            must.append(FieldCondition(key="question_type", match=MatchValue(value=question_type)))
        if exam_type:
            must.append(FieldCondition(key="exam_type", match=MatchValue(value=exam_type)))
        if paper_id:
            must.append(FieldCondition(key="paper_id", match=MatchValue(value=paper_id)))
        for slug in knowledge_points:
            must.append(FieldCondition(key="kp_slugs", match=MatchValue(value=slug)))
        if question_ids is not None:
            # 必须在 Qdrant 取 top-k 之前限定审核范围：否则前 20 条可能全被
            # 未批准题占满，事后过滤会把真正获批的题漏掉。
            allowed = sorted({str(item) for item in question_ids})
            must.append(
                FieldCondition(
                    key="question_id",
                    match=MatchAny(any=allowed or ["__no_eligible_question__"]),
                )
            )
        return Filter(must=must)

    def search(self, vector: Sequence[float], query_filter, limit: int) -> list[dict[str, Any]]:
        try:
            response = self.client.query_points(
                collection_name=self.collection,
                query=list(vector),
                query_filter=query_filter,
                limit=limit,
                with_payload=True,
            )
        except Exception as exc:
            raise VectorIndexUnavailableError("向量检索失败") from exc
        results: list[dict[str, Any]] = []
        for point in response.points:
            payload = dict(point.payload or {})
            payload["score"] = float(point.score)
            results.append(payload)
        return results

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # pragma: no cover - 关闭失败不改变业务结果
                pass

    def __enter__(self) -> "VectorStore":
        return self.open()

    def __exit__(self, *exc_info) -> None:
        self.close()
