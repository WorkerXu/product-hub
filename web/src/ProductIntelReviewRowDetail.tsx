import { useState } from "react";
import { ImageOff, RotateCw } from "lucide-react";
import { reviewPath, useReviewRequest, type ReviewCache } from "./productIntelReviewApi";
import type { Candidate, CandidateDetail, Sample } from "./productIntelReviewTypes";

export function voteLabel(summary: string, row: Candidate) {
  if (!summary || summary === "-") return "未投票";
  if (summary.startsWith("failed")) return "投票失败";
  if (summary === "abstain") return "弃权";
  if (summary === "reject") return "驳回";
  if (summary.startsWith("approve_alias")) {
    const target = summary.slice("approve_alias:".length);
    return target === row.suggestedTargetConceptId && row.suggestedTargetName
      ? row.suggestedTargetName : target ? "批准 · " + target : "批准";
  }
  return summary;
}

function safeImage(url: string) {
  return typeof url === "string" && (/^https:\/\//i.test(url) || url.startsWith("/test-fixtures/") || url.startsWith("data:image/"));
}

function SampleImage({ sample }: { sample: Sample }) {
  const images = (sample.imageRefs ?? []).filter(safeImage);
  const [index, setIndex] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [phase, setPhase] = useState("loading");
  const url = images[index];
  return (
    <div className="review-photo" data-state={url ? phase : "missing"}>
      {url && phase !== "error" ? (
        <img key={url + attempt} src={url} loading="lazy" decoding="async" referrerPolicy="no-referrer"
          alt={sample.rawSurface || "代表商品"} onLoad={() => setPhase("loaded")} onError={() => setPhase("error")} />
      ) : (
        <div className="review-placeholder">
          <ImageOff size={20} />
          {url ? "图片无法加载" : "暂无图片"}
          {url && <button onClick={() => { setPhase("loading"); setAttempt(n => n + 1); }}>
            <RotateCw size={12} /> 重试
          </button>}
        </div>
      )}
      {url && !url.startsWith("data:") &&
        <a href={url} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">原图 ↗</a>}
      {images.length > 1 && <button aria-label="下一张图片" onClick={() => {
        setPhase("loading");
        setIndex((index + 1) % images.length);
      }}>{index + 1}/{images.length} ›</button>}
    </div>
  );
}

export function fieldName(field: string) {
  const names: Record<string, string> = {
    title: "标题", sku_name: "商品名", series_name: "系列名", alias_name: "别名", description: "描述",
  };
  return names[field] || field;
}

function Snippet({ text, surface }: { text: string; surface: string }) {
  const index = surface ? text.indexOf(surface) : -1;
  if (index < 0) return text;
  return <>{text.slice(0, index)}<mark>{surface}</mark>{text.slice(index + surface.length)}</>;
}

function ProductSample({ sample, surface }: { sample: Sample; surface: string }) {
  const snippets = sample.fieldSnippets ?? {};
  const field = sample.sourceField ?? "";
  const text = snippets[field] || sample.span || sample.rawSurface || surface;
  const title = snippets.title || snippets.sku_name;
  return (
    <article data-testid="review-sample">
      <SampleImage key={JSON.stringify(sample.imageRefs)} sample={sample} />
      <div className="review-stack">
        <strong>{[sample.category, sample.sourceDataset].filter(Boolean).join(" · ")}</strong>
        <div>{field && <span className="review-muted">{fieldName(field)} · </span>}
          <Snippet text={String(text)} surface={surface} />
        </div>
        {title && title !== text && <div><Snippet text={title} surface={surface} /></div>}
      </div>
    </article>
  );
}

export function ReviewRowDetail({ profileId, row, cache, revision }: {
  profileId: string; row: Candidate; cache: ReviewCache; revision: number;
}) {
  const path = reviewPath("candidates/" + encodeURIComponent(row.id), profileId);
  const { data, error, retry, pending } = useReviewRequest<CandidateDetail>(path, { cache, revision });
  if (error) return <div role="alert">{error.message} <button onClick={retry}>重试</button></div>;
  if (!data) return <div role="status">正在加载代表商品…</div>;
  return (
    <div className="review-detail review-stack" data-testid="review-detail" aria-busy={pending}>
      {data.isTextOnlyAttr && <span className="review-muted">此属性仅以文字为准，图片供核对实物。</span>}
      <div className="review-votes">
        {(["9b", "4b"] as const).map(model => {
          const raw = data[`vote${model}`];
          const vote = raw?.vote ?? raw;
          return <section key={model}>
            <strong>{model.toUpperCase()} · {voteLabel(data[`vote${model}Summary`], data)}</strong>
            {vote?.reason && <p>{vote.reason}</p>}
            {vote?.evidence_quotes?.length ? <q>{vote.evidence_quotes.join("、")}</q> : null}
          </section>;
        })}
      </div>
      {data.representativeSamples.length ? (
        <div className="review-samples">
          {data.representativeSamples.slice(0, 5).map((sample, i) =>
            <ProductSample key={i} sample={sample} surface={sample.rawSurface || row.rawSurface} />)}
        </div>
      ) : <span>{pending ? "正在加载代表商品…" : "暂无代表商品"}</span>}
      {data.decisionOperator && <span className="review-muted">
        {data.decisionOperator} · {data.decidedAt && new Date(data.decidedAt).toLocaleString()} {data.decisionReason}
      </span>}
    </div>
  );
}
