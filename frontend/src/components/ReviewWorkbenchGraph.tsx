import { useId, useMemo, useRef, useState } from "react";
import type { GraphTreeData, GraphTreeNode } from "../lib/materialsApi";
import type { ReviewKnowledgePoint, reviewStatusLabels } from "../lib/reviewWorkbench";

const importanceLabels: Record<string, string> = {
  must: "核心",
  freq: "常用",
  key: "重点",
  info: "补充",
  basic: "基础",
  high: "重点",
  medium: "常用",
  low: "拓展",
};

const ROW_HEIGHT = 116;
const MAX_PER_ROW = 4;

type GraphMode = "module" | "full";

/** 检测参与循环依赖（强连通分量大小 > 1 或自环）的知识点 ID 集合。 */
export function detectCycleNodes(
  graph: Array<[string, ReviewKnowledgePoint]>,
): Set<string> {
  const ids = new Set(graph.map(([id]) => id));
  const adj = new Map<string, string[]>();
  for (const [id, point] of graph) {
    adj.set(
      id,
      point.deps.filter((dep) => ids.has(dep)),
    );
  }

  let index = 0;
  const indices = new Map<string, number>();
  const lowlink = new Map<string, number>();
  const onStack = new Set<string>();
  const stack: string[] = [];
  const cycles = new Set<string>();

  function strongConnect(v: string) {
    indices.set(v, index);
    lowlink.set(v, index);
    index += 1;
    stack.push(v);
    onStack.add(v);

    for (const w of adj.get(v) ?? []) {
      if (w === v) {
        cycles.add(v);
      }
      if (!indices.has(w)) {
        strongConnect(w);
        lowlink.set(v, Math.min(lowlink.get(v)!, lowlink.get(w)!));
      } else if (onStack.has(w)) {
        lowlink.set(v, Math.min(lowlink.get(v)!, indices.get(w)!));
      }
    }

    if (lowlink.get(v) === indices.get(v)) {
      const scc: string[] = [];
      let w: string;
      do {
        w = stack.pop()!;
        onStack.delete(w);
        scc.push(w);
      } while (w !== v);
      if (scc.length > 1) {
        for (const node of scc) cycles.add(node);
      }
    }
  }

  for (const [id] of graph) {
    if (!indices.has(id)) strongConnect(id);
  }
  return cycles;
}

/** 完整依赖图分层 + 相邻层重心（barycenter）排序，减少连线交叉。 */
export function layoutFullGraph(graph: Array<[string, ReviewKnowledgePoint]>) {
  const validIds = new Set(graph.map(([id]) => id));
  const byId = new Map(graph);
  const pending = new Map(graph);
  const rawLayers: string[][] = [];

  while (pending.size > 0) {
    const ready = [...pending]
      .filter(([, point]) => point.deps.every((dep) => !pending.has(dep)))
      .map(([id]) => id);
    if (ready.length > 0) {
      rawLayers.push(ready);
      for (const id of ready) pending.delete(id);
    } else {
      // 存在环形依赖时，优先挑未排前置最少的节点破环分层，避免全部堆在同一行
      let minIn = Infinity;
      const picked: string[] = [];
      for (const [id, point] of pending) {
        const remainingDeps = point.deps.filter((dep) => pending.has(dep)).length;
        if (remainingDeps < minIn) {
          minIn = remainingDeps;
          picked.length = 0;
          picked.push(id);
        } else if (remainingDeps === minIn) {
          picked.push(id);
        }
      }
      rawLayers.push(picked);
      for (const id of picked) pending.delete(id);
    }
  }

  // 两轮上下重心排序（barycenter），尽量把有连线的节点排到相近水平位置
  const layers = rawLayers.map((layer) => [...layer]);
  const orderMap = () => {
    const pos = new Map<string, number>();
    for (const layer of layers) {
      const denom = Math.max(layer.length, 1);
      layer.forEach((id, idx) => pos.set(id, (idx + 0.5) / denom));
    }
    return pos;
  };

  for (let pass = 0; pass < 2; pass += 1) {
    // 自顶向下：按前置节点平均位置排序
    for (let i = 1; i < layers.length; i += 1) {
      const pos = orderMap();
      const current = layers[i];
      const baseIdx = new Map(current.map((id, idx) => [id, idx]));
      current.sort((a, b) => {
        const aDeps = (byId.get(a)?.deps ?? []).filter((d) => validIds.has(d) && pos.has(d));
        const bDeps = (byId.get(b)?.deps ?? []).filter((d) => validIds.has(d) && pos.has(d));
        const aScore = aDeps.length
          ? aDeps.reduce((sum, d) => sum + (pos.get(d) ?? 0.5), 0) / aDeps.length
          : (baseIdx.get(a) ?? 0) / Math.max(current.length, 1);
        const bScore = bDeps.length
          ? bDeps.reduce((sum, d) => sum + (pos.get(d) ?? 0.5), 0) / bDeps.length
          : (baseIdx.get(b) ?? 0) / Math.max(current.length, 1);
        if (Math.abs(aScore - bScore) > 1e-6) return aScore - bScore;
        return (baseIdx.get(a) ?? 0) - (baseIdx.get(b) ?? 0);
      });
    }
    // 自底向上：按后续节点平均位置排序
    for (let i = layers.length - 2; i >= 0; i -= 1) {
      const pos = orderMap();
      const current = layers[i];
      const baseIdx = new Map(current.map((id, idx) => [id, idx]));
      current.sort((a, b) => {
        const aNext = (byId.get(a)?.dependents ?? []).filter((d) => validIds.has(d) && pos.has(d));
        const bNext = (byId.get(b)?.dependents ?? []).filter((d) => validIds.has(d) && pos.has(d));
        const aScore = aNext.length
          ? aNext.reduce((sum, d) => sum + (pos.get(d) ?? 0.5), 0) / aNext.length
          : (baseIdx.get(a) ?? 0) / Math.max(current.length, 1);
        const bScore = bNext.length
          ? bNext.reduce((sum, d) => sum + (pos.get(d) ?? 0.5), 0) / bNext.length
          : (baseIdx.get(b) ?? 0) / Math.max(current.length, 1);
        if (Math.abs(aScore - bScore) > 1e-6) return aScore - bScore;
        return (baseIdx.get(a) ?? 0) - (baseIdx.get(b) ?? 0);
      });
    }
  }

  const positions = new Map<string, { x: number; y: number; width: number; layer: number }>();
  let row = 0;
  let maxCols = 1;
  layers.forEach((layer, layerIndex) => {
    for (let start = 0; start < layer.length; start += MAX_PER_ROW) {
      const group = layer.slice(start, start + MAX_PER_ROW);
      maxCols = Math.max(maxCols, group.length);
      group.forEach((id, index) => {
        positions.set(id, {
          x: ((index + 0.5) * 100) / group.length,
          y: row * ROW_HEIGHT + 52,
          width: Math.min(88 / group.length, 44),
          layer: layerIndex,
        });
      });
      row += 1;
    }
  });

  return {
    positions,
    height: Math.max(row * ROW_HEIGHT, ROW_HEIGHT),
    minWidth: Math.max(520, maxCols * 185),
  };
}

function StructureTree({ nodes }: { nodes: GraphTreeNode[] }) {
  return (
    <ul>
      {nodes.map((node) => (
        <li key={node.id}>
          {node.label}{" "}
          {node.summary && <small className="review-muted">{node.summary}</small>}
          {node.children?.length ? <StructureTree nodes={node.children} /> : null}
        </li>
      ))}
    </ul>
  );
}

export function ReviewGraph({
  index,
  selected,
  statuses,
  onSelect,
  go,
  annotation,
  summary,
  legacyTree,
}: {
  index: Record<string, ReviewKnowledgePoint>;
  selected?: string;
  statuses: Record<string, keyof typeof reviewStatusLabels>;
  onSelect: (kcId?: string) => void;
  go: (kcId: string, view: "notes" | "quiz") => void;
  annotation: (kcId: string) => React.ReactNode;
  summary?: string;
  legacyTree: GraphTreeData | null;
}) {
  const markerId = useId();
  const [mode, setMode] = useState<GraphMode>("module");
  const [scale, setScale] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const dragRef = useRef<{ active: boolean; startX: number; startY: number; origX: number; origY: number } | null>(null);

  const graph = useMemo(
    () => Object.entries(index).filter(([, point]) => point.graph_node_id),
    [index],
  );
  const validIds = useMemo(() => new Set(graph.map(([kcId]) => kcId)), [graph]);
  const cycleNodes = useMemo(() => detectCycleNodes(graph), [graph]);
  const fullLayout = useMemo(() => layoutFullGraph(graph), [graph]);

  const moduleGroups = useMemo(() => {
    const groups = new Map<string, Array<[string, ReviewKnowledgePoint]>>();
    for (const entry of graph) {
      const mod = entry[1].module?.trim() || "核心知识点";
      const list = groups.get(mod) ?? [];
      list.push(entry);
      groups.set(mod, list);
    }
    return [...groups.entries()];
  }, [graph]);

  const active = selected && validIds.has(selected) ? selected : undefined;
  const point = active ? index[active] : null;
  const directDeps = useMemo(
    () =>
      point
        ? point.deps.filter((dep) => validIds.has(dep) && dep !== active)
        : [],
    [point, validIds, active],
  );
  const directDependents = useMemo(
    () =>
      point
        ? point.dependents.filter((dep) => validIds.has(dep) && dep !== active)
        : [],
    [point, validIds, active],
  );
  const directDepSet = useMemo(() => new Set(directDeps), [directDeps]);
  const directDependentSet = useMemo(
    () => new Set(directDependents),
    [directDependents],
  );

  if (graph.length === 0) {
    return (
      <div className="review-graph">
        <h2>知识图谱</h2>
        {legacyTree?.nodes?.length ? (
          <StructureTree nodes={legacyTree.nodes} />
        ) : (
          <p>暂无可用的图谱节点。</p>
        )}
      </div>
    );
  }

  return (
    <div className="review-graph">
      <div className="review-graph-header">
        <div>
          <h2>知识图谱</h2>
          <p className="review-muted">
            {mode === "module"
              ? "按模块顺序浏览。点击知识点查看前置与后续，可在详情卡中直达笔记或做题。"
              : "完整依赖图按先后层次排布。支持拖拽平移与缩放，点击节点查看详情。"}
          </p>
        </div>
        <div
          className="review-graph-mode-switch"
          role="group"
          aria-label="知识图谱视图模式"
        >
          <button
            type="button"
            className="review-button"
            aria-pressed={mode === "module"}
            onClick={() => setMode("module")}
          >
            按模块浏览
          </button>
          <button
            type="button"
            className="review-button"
            aria-pressed={mode === "full"}
            onClick={() => setMode("full")}
          >
            完整依赖图
          </button>
        </div>
      </div>

      {cycleNodes.size > 0 && (
        <div className="review-graph-cycle-banner" role="note">
          检测到 {cycleNodes.size} 个知识点存在循环依赖（待核对），相关节点已标注，建议结合原页核对学习顺序。
        </div>
      )}

      {point && active && (
        <section
          className="review-graph-relations"
          aria-label="当前知识点的直接前置与后续"
        >
          <div className="review-graph-relation-col">
            <span className="review-graph-relation-label">直接前置</span>
            {directDeps.length > 0 ? (
              <div className="review-graph-relation-chips">
                {directDeps.map((depId) => (
                  <button
                    key={depId}
                    type="button"
                    className="review-graph-chip is-dep"
                    onClick={() => onSelect(depId)}
                  >
                    {index[depId].label}
                  </button>
                ))}
              </div>
            ) : (
              <span className="review-muted">无前置知识点</span>
            )}
          </div>
          <div className="review-graph-relation-col">
            <span className="review-graph-relation-label">直接后续</span>
            {directDependents.length > 0 ? (
              <div className="review-graph-relation-chips">
                {directDependents.map((nextId) => (
                  <button
                    key={nextId}
                    type="button"
                    className="review-graph-chip is-dependent"
                    onClick={() => onSelect(nextId)}
                  >
                    {index[nextId].label}
                  </button>
                ))}
              </div>
            ) : (
              <span className="review-muted">无后续知识点</span>
            )}
          </div>
        </section>
      )}

      {mode === "module" ? (
        <div className="review-graph-modules" data-graph-mode="module">
          {moduleGroups.map(([moduleName, entries], groupIndex) => (
            <section
              key={moduleName}
              className="review-graph-module"
              aria-label={`模块 ${moduleName}`}
            >
              <header className="review-graph-module-header">
                <span className="review-graph-module-index">
                  {String(groupIndex + 1).padStart(2, "0")}
                </span>
                <h3>{moduleName}</h3>
                <span className="review-muted">{entries.length} 个知识点</span>
              </header>
              <div className="review-graph-module-grid">
                {entries.map(([kcId, item]) => {
                  const isSelected = active === kcId;
                  const isDep = directDepSet.has(kcId);
                  const isDependent = directDependentSet.has(kcId);
                  const isDim = Boolean(active) && !isSelected && !isDep && !isDependent;
                  const inCycle = cycleNodes.has(kcId);
                  const validDepCount = item.deps.filter((d) => validIds.has(d) && d !== kcId).length;
                  const validNextCount = item.dependents.filter((d) => validIds.has(d) && d !== kcId).length;
                  return (
                    <button
                      key={kcId}
                      type="button"
                      data-review-graph-node={kcId}
                      data-review-status={statuses[kcId]}
                      data-relation={
                        isSelected
                          ? "selected"
                          : isDep
                            ? "dep"
                            : isDependent
                              ? "dependent"
                              : undefined
                      }
                      aria-pressed={isSelected}
                      title={item.label}
                      className={`review-graph-card${isDim ? " is-dim" : ""}${inCycle ? " is-cycle" : ""}`}
                      onClick={() => onSelect(kcId)}
                      onDoubleClick={() => item.note_anchor && go(kcId, "notes")}
                    >
                      <span className="review-graph-card-title">{item.label}</span>
                      <span className="review-graph-card-meta">
                        {item.importance && (
                          <span>{importanceLabels[item.importance] ?? item.importance}</span>
                        )}
                        {validDepCount > 0 && <span>前置 {validDepCount}</span>}
                        {validNextCount > 0 && <span>后续 {validNextCount}</span>}
                        {isDep && <span className="review-graph-tag is-dep">直接前置</span>}
                        {isDependent && (
                          <span className="review-graph-tag is-dependent">直接后续</span>
                        )}
                        {inCycle && (
                          <span className="review-graph-tag is-cycle">循环依赖·待核对</span>
                        )}
                      </span>
                    </button>
                  );
                })}
              </div>
            </section>
          ))}
        </div>
      ) : (
        <div className="review-graph-full-wrap" data-graph-mode="full">
          <div className="review-graph-zoom-bar" role="group" aria-label="图谱缩放控制">
            <button
              type="button"
              className="review-button"
              aria-label="缩小图谱"
              onClick={() => setScale((s) => Math.max(0.55, Number((s - 0.15).toFixed(2))))}
            >
              −
            </button>
            <span className="review-muted">{Math.round(scale * 100)}%</span>
            <button
              type="button"
              className="review-button"
              aria-label="放大图谱"
              onClick={() => setScale((s) => Math.min(1.8, Number((s + 0.15).toFixed(2))))}
            >
              ＋
            </button>
            <button
              type="button"
              className="review-button"
              onClick={() => { setScale(1); setPan({ x: 0, y: 0 }); }}
            >
              重置视角
            </button>
          </div>
          <div
            className="review-graph-scroll"
            style={{ touchAction: "none", cursor: "grab" }}
            onPointerDown={(event) => {
              if ((event.target as HTMLElement).closest("button")) return;
              dragRef.current = {
                active: true,
                startX: event.clientX,
                startY: event.clientY,
                origX: pan.x,
                origY: pan.y,
              };
              event.currentTarget.setPointerCapture?.(event.pointerId);
            }}
            onPointerMove={(event) => {
              if (!dragRef.current?.active) return;
              const dx = event.clientX - dragRef.current.startX;
              const dy = event.clientY - dragRef.current.startY;
              setPan({ x: dragRef.current.origX + dx, y: dragRef.current.origY + dy });
            }}
            onPointerUp={() => {
              if (dragRef.current) dragRef.current.active = false;
            }}
            onPointerCancel={() => {
              if (dragRef.current) dragRef.current.active = false;
            }}
          >
            <div
              className="review-graph-canvas"
              style={{
                height: fullLayout.height,
                minWidth: fullLayout.minWidth,
                transform: `translate(${pan.x}px, ${pan.y}px) scale(${scale})`,
                transformOrigin: "top left",
              }}
            >
            <svg
              viewBox={`0 0 100 ${fullLayout.height}`}
              preserveAspectRatio="none"
              aria-hidden="true"
            >
              <defs>
                <marker
                  id={markerId}
                  viewBox="0 0 6 6"
                  refX="5"
                  refY="3"
                  markerWidth="5"
                  markerHeight="5"
                  orient="auto"
                >
                  <path d="M0 0L6 3L0 6Z" fill="context-stroke" />
                </marker>
              </defs>
              {graph.flatMap(([to, item]) =>
                item.deps.map((from) => {
                  const a = fullLayout.positions.get(from);
                  const b = fullLayout.positions.get(to);
                  if (!a || !b || from === to) return null;
                  const isCycleEdge = cycleNodes.has(from) && cycleNodes.has(to);
                  const isDirect =
                    (active === to && directDepSet.has(from)) ||
                    (active === from && directDependentSet.has(to));
                  const goingDown = b.y >= a.y;
                  const y1 = goingDown ? a.y + 34 : a.y - 34;
                  const y2 = goingDown ? b.y - 35 : b.y + 35;
                  const mid = (y1 + y2) / 2;
                  const classes = [
                    isDirect ? "is-related" : active ? "is-dim" : "",
                    isCycleEdge ? "is-cycle-edge" : "",
                  ]
                    .filter(Boolean)
                    .join(" ");
                  return (
                    <path
                      key={`${from}:${to}`}
                      d={`M${a.x},${y1} C${a.x},${mid} ${b.x},${mid} ${b.x},${y2}`}
                      className={classes || undefined}
                      vectorEffect="non-scaling-stroke"
                      markerEnd={`url(#${markerId})`}
                    />
                  );
                }),
              )}
            </svg>
            {graph.map(([kcId, item]) => {
              const pos = fullLayout.positions.get(kcId)!;
              const isSelected = active === kcId;
              const isDep = directDepSet.has(kcId);
              const isDependent = directDependentSet.has(kcId);
              const isDim = Boolean(active) && !isSelected && !isDep && !isDependent;
              const inCycle = cycleNodes.has(kcId);
              return (
                <button
                  key={kcId}
                  type="button"
                  data-review-graph-node={kcId}
                  data-review-status={statuses[kcId]}
                  data-relation={
                    isSelected
                      ? "selected"
                      : isDep
                        ? "dep"
                        : isDependent
                          ? "dependent"
                          : undefined
                  }
                  aria-pressed={isSelected}
                  title={item.label}
                  className={`${isDim ? "is-dim" : ""}${inCycle ? " is-cycle" : ""}`.trim() || undefined}
                  style={{ left: `${pos.x}%`, top: pos.y, width: `${pos.width}%` }}
                  onClick={() => onSelect(kcId)}
                  onDoubleClick={() => item.note_anchor && go(kcId, "notes")}
                >
                  <span>{item.label}</span>
                  <small>
                    {item.importance ? (importanceLabels[item.importance] ?? item.importance) : ""}
                    {inCycle ? " · 循环待核对" : ""}
                  </small>
                </button>
              );
            })}
          </div>
          </div>
        </div>
      )}

      {point && active && (
        <aside className="review-graph-detail" aria-label="知识点详情">
          <div className="review-result-heading">
            <strong>{point.label}</strong>
            <button
              type="button"
              className="review-button"
              onClick={() => onSelect(undefined)}
            >
              关闭详情
            </button>
          </div>
          {cycleNodes.has(active) && (
            <p className="review-graph-cycle-note">
              该知识点位于循环依赖中（待核对），建议对照原页确认推导顺序。
            </p>
          )}
          {summary && (
            <div
              className="epa-notes-article review-graph-summary"
              dangerouslySetInnerHTML={{ __html: summary }}
            />
          )}
          {directDeps.length > 0 && (
            <p className="review-crosslinks">
              前置：
              {directDeps.map((dep) => (
                <button
                  type="button"
                  key={dep}
                  className="review-link"
                  onClick={() => onSelect(dep)}
                >
                  {index[dep].label}
                </button>
              ))}
            </p>
          )}
          {directDependents.length > 0 && (
            <p className="review-crosslinks">
              后续：
              {directDependents.map((next) => (
                <button
                  type="button"
                  key={next}
                  className="review-link"
                  onClick={() => onSelect(next)}
                >
                  {index[next].label}
                </button>
              ))}
            </p>
          )}
          <div className="review-result-links">
            {point.note_anchor && (
              <button
                type="button"
                className="review-primary"
                onClick={() => go(active, "notes")}
              >
                读这一节笔记
              </button>
            )}
            {point.question_ids.length > 0 && (
              <button
                type="button"
                className="review-button"
                onClick={() => go(active, "quiz")}
              >
                做题
              </button>
            )}
          </div>
          {annotation(active)}
        </aside>
      )}
    </div>
  );
}
