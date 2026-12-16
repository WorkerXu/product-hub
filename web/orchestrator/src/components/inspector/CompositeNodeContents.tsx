import { Modal } from "@arco-design/web-react";
import { Layers } from "lucide-react";
import { useState } from "react";
import { useI18n } from "@/i18n";
import { Disclosure } from "@/components/ui/Disclosure";
import { StudioButton } from "@/components/ui/StudioButton";
import { JsonViewer } from "@/components/ui/JsonViewer";
import { checkedResponse } from "@/engine/nodePackages";
import { CompositeNodeDialog, type CompositeRevision } from "@/components/canvas/CompositeNodeDialog";
import type { CompositeDraft, DraftInput, DraftOutput } from "@/engine/compositeDraft";
import { nodeDisplayName, type GFlowWorkflow } from "@/protocol/types";
import { csrfFetch } from "@desktop/csrfClient";

export function CompositeNodeContents({ type }: { type: string }) {
  const { t, translateRuntimeMessage } = useI18n();
  const [installed, setInstalled] = useState<{
    graph: GFlowWorkflow;
    manifest: { id: string; version: string };
    node: Omit<CompositeRevision, "id" | "version"> & { entryId: string; exitId: string; params: DraftInput[]; outputs: DraftOutput[] };
  } | null>(null);
  const [revision, setRevision] = useState<{ draft: CompositeDraft; metadata: CompositeRevision } | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const open = async () => {
    setPending(true);
    setError("");
    try {
      const response = await checkedResponse(await csrfFetch(`/api/actuator/node-packages/${encodeURIComponent(type)}`));
      setInstalled(await response.json());
    } catch (cause) {
      setError(cause instanceof Error ? translateRuntimeMessage(cause.message) : t("无法读取内部编排。"));
    } finally {
      setPending(false);
    }
  };
  const graph = installed?.graph;
  const edit = () => {
    if (!installed) return;
    const { graph, node, manifest } = installed;
    const entry = graph.nodes.find(item => item.id === node.entryId);
    const exit = graph.nodes.find(item => item.id === node.exitId);
    if (!entry || !exit) return;
    const [major, minor, patch] = manifest.version.split(".").map(Number);
    setRevision({
      draft: { graph, workflow: graph, ids: new Set(graph.nodes.map(item => item.id)), entry, exit,
        inputs: node.params.map(input => ({ ...input, path: `$input.${input.key}` })), outputs: node.outputs },
      metadata: { id: manifest.id, version: `${major}.${minor}.${patch + 1}`, label: node.label,
        description: node.description, category: node.category, requiresPage: node.requiresPage },
    });
    setInstalled(null);
  };
  return <>
    <StudioButton className="studio-button" disabled={pending} onClick={() => void open()}>
      <Layers size={15} />{t("查看内部编排")}
    </StudioButton>
    {error && <p className="composite-error" role="alert">{error}</p>}
    {graph && <Modal visible title={graph.name} className="workbench-modal composite-dialog" footer={null} onCancel={() => setInstalled(null)}>
      <div className="composite-section">
        {graph.nodes.map(node => {
          const parentNode = node.parentId ? graph.nodes.find(item => item.id === node.parentId) : undefined;
          return (
            <Disclosure key={node.id} label={nodeDisplayName(node)}>
              <div className="composite-form">
                {parentNode && <span>{t("所在容器 · {label}", { label: nodeDisplayName(parentNode) })}</span>}
                <JsonViewer data={node.config} compact defaultExpandDepth={2} maxHeight={230} />
                {graph.edges.filter(edge => edge.source === node.id).map(edge => {
                  const targetNode = graph.nodes.find(item => item.id === edge.target);
                  return (
                    <span key={edge.id}>
                      {edge.sourceHandle} → {targetNode ? nodeDisplayName(targetNode) : ""}
                    </span>
                  );
                })}
              </div>
            </Disclosure>
          );
        })}
        <StudioButton className="studio-button" onClick={edit}>{t("编辑新版本")}</StudioButton>
      </div>
    </Modal>}
    {revision && <CompositeNodeDialog draft={revision.draft} revision={revision.metadata} close={() => setRevision(null)} />}
  </>;
}
