import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ChevronLeft,
  ChevronRight,
  Eye,
  EyeOff,
  Image as ImageIcon,
  Maximize2,
  Scan,
  X,
} from "lucide-react";
import type {
  ParsedItemVisualCanvas,
  ParsedItemVisualSlot,
  ParsedVisualBbox,
} from "./productIntelParsedItemsTypes";

interface ContainRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

export function computeContainRect(
  containerW: number,
  containerH: number,
  naturalW: number,
  naturalH: number,
): ContainRect | null {
  if (containerW <= 0 || containerH <= 0 || naturalW <= 0 || naturalH <= 0) return null;
  const scale = Math.min(containerW / naturalW, containerH / naturalH);
  const width = naturalW * scale;
  const height = naturalH * scale;
  return {
    left: (containerW - width) / 2,
    top: (containerH - height) / 2,
    width,
    height,
  };
}

function clampCoord(val: number): number {
  if (!Number.isFinite(val)) return 0;
  return Math.max(0, Math.min(1000, val));
}

function computeBoxRect(bbox: ParsedVisualBbox, rect: ContainRect) {
  const x1 = clampCoord(bbox[0]);
  const y1 = clampCoord(bbox[1]);
  const x2 = clampCoord(bbox[2]);
  const y2 = clampCoord(bbox[3]);
  const left = Math.min(x1, x2);
  const right = Math.max(x1, x2);
  const top = Math.min(y1, y2);
  const bottom = Math.max(y1, y2);
  if (right - left <= 0 || bottom - top <= 0) return null;
  return {
    left: rect.left + (left / 1000) * rect.width,
    top: rect.top + (top / 1000) * rect.height,
    width: ((right - left) / 1000) * rect.width,
    height: ((bottom - top) / 1000) * rect.height,
  };
}

type BoxTone = "adopted-primary" | "adopted-teal" | "adopted-indigo" | "abstain" | "muted";

function buildSlotToneMap(slots: ParsedItemVisualSlot[]): Map<string, BoxTone> {
  const adoptedTones: BoxTone[] = ["adopted-primary", "adopted-teal", "adopted-indigo"];
  let adoptedIdx = 0;
  const map = new Map<string, BoxTone>();
  for (const s of slots) {
    if (s.outcome === "adopted") {
      map.set(s.attrCode, adoptedTones[adoptedIdx % adoptedTones.length]);
      adoptedIdx += 1;
    } else if (s.outcome === "abstained") {
      map.set(s.attrCode, "abstain");
    } else {
      map.set(s.attrCode, "muted");
    }
  }
  return map;
}

function formatSlotOutcomeLabel(outcome: string): string {
  if (outcome === "adopted") return "看图采纳";
  if (outcome === "abstained") return "看图弃权";
  if (outcome === "text_satisfied") return "文本已取";
  return "未触发";
}

function formatBoxTag(slot: ParsedItemVisualSlot): string {
  const part = slot.partLabel || slot.attrLabel;
  if (slot.outcome === "adopted") {
    const val = slot.finalValue || slot.candidateValue;
    return val ? `${part} · ${val}` : `${part} · 采纳`;
  }
  if (slot.outcome === "abstained") {
    return `${part} · 弃权`;
  }
  return part;
}

interface ImageBboxStageProps {
  imageUrl: string | null;
  alt: string;
  showBoxes: boolean;
  isOnVisualImage: boolean;
  boxSlots: ParsedItemVisualSlot[];
  toneMap: Map<string, BoxTone>;
  selectedAttrCode: string | null;
  hoveredAttrCode: string | null;
  onSelectAttr: (code: string) => void;
  onHoverAttr: (code: string | null) => void;
  onOpenLightbox?: () => void;
  variant: "inline" | "lightbox";
}

function ImageBboxStage({
  imageUrl,
  alt,
  showBoxes,
  isOnVisualImage,
  boxSlots,
  toneMap,
  selectedAttrCode,
  hoveredAttrCode,
  onSelectAttr,
  onHoverAttr,
  onOpenLightbox,
  variant,
}: ImageBboxStageProps) {
  const stageRef = useRef<HTMLDivElement>(null);
  const imgRef = useRef<HTMLImageElement>(null);
  const [naturalSize, setNaturalSize] = useState<{ w: number; h: number } | null>(null);
  const [stageSize, setStageSize] = useState<{ w: number; h: number }>({ w: 0, h: 0 });
  const [loadState, setLoadState] = useState<"idle" | "loaded" | "error">(imageUrl ? "idle" : "error");

  useEffect(() => {
    setLoadState(imageUrl ? "idle" : "error");
    setNaturalSize(null);
  }, [imageUrl]);

  const measureImage = useCallback(() => {
    const img = imgRef.current;
    if (img && img.complete && img.naturalWidth > 0 && img.naturalHeight > 0) {
      setNaturalSize({ w: img.naturalWidth, h: img.naturalHeight });
      setLoadState("loaded");
    }
  }, []);

  useLayoutEffect(() => {
    measureImage();
  }, [imageUrl, measureImage]);

  useEffect(() => {
    const el = stageRef.current;
    if (!el) return;
    const update = () => {
      const rect = el.getBoundingClientRect();
      setStageSize({ w: rect.width, h: rect.height });
    };
    update();
    if (typeof ResizeObserver === "undefined") {
      window.addEventListener("resize", update);
      return () => window.removeEventListener("resize", update);
    }
    const ro = new ResizeObserver(() => update());
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const containRect = useMemo(() => {
    if (!naturalSize) return null;
    return computeContainRect(stageSize.w, stageSize.h, naturalSize.w, naturalSize.h);
  }, [naturalSize, stageSize.w, stageSize.h]);

  const focusCode = hoveredAttrCode ?? (
    selectedAttrCode && boxSlots.some((s) => s.attrCode === selectedAttrCode)
      ? selectedAttrCode
      : null
  );

  const canRenderBoxes = showBoxes && isOnVisualImage && loadState === "loaded" && containRect !== null && boxSlots.length > 0;

  return (
    <div
      ref={stageRef}
      className={`pi-vis-stage ${variant === "lightbox" ? "is-lightbox" : ""}`}
      data-testid={variant === "inline" ? "pi-visual-stage" : "pi-lightbox-stage"}
      onClick={() => {
        if (variant === "inline" && imageUrl && loadState === "loaded" && onOpenLightbox) {
          onOpenLightbox();
        }
      }}
    >
      {imageUrl && loadState !== "error" ? (
        <img
          key={imageUrl}
          ref={imgRef}
          src={imageUrl}
          alt={alt}
          referrerPolicy="no-referrer"
          className="pi-vis-img"
          draggable={false}
          onLoad={measureImage}
          onError={() => setLoadState("error")}
        />
      ) : (
        <div className="pi-vis-empty" role="status">
          <ImageIcon size={24} aria-hidden="true" />
          <span>{imageUrl ? "图片加载失败" : "暂无商品图片"}</span>
        </div>
      )}

      {canRenderBoxes && containRect && (
        <div className="pi-vis-overlay-layer" aria-label="视觉识别框图层">
          {boxSlots.map((slot) => {
            if (!slot.bbox) return null;
            const px = computeBoxRect(slot.bbox, containRect);
            if (!px) return null;
            const tone = toneMap.get(slot.attrCode) ?? "muted";
            const isActive = focusCode === slot.attrCode;
            const isDimmed = Boolean(focusCode && !isActive);
            const placeTagInside = px.top < 26;
            return (
              <button
                key={slot.attrCode}
                type="button"
                className={`pi-vis-bbox tone-${tone} ${isActive ? "is-active" : ""} ${isDimmed ? "is-dimmed" : ""}`}
                data-testid={`pi-visual-bbox-${slot.attrCode}`}
                data-attr-code={slot.attrCode}
                data-outcome={slot.outcome}
                data-active={isActive ? "true" : "false"}
                aria-label={`${slot.attrLabel} ${formatBoxTag(slot)}`}
                style={{
                  left: `${px.left}px`,
                  top: `${px.top}px`,
                  width: `${px.width}px`,
                  height: `${px.height}px`,
                }}
                onMouseEnter={() => onHoverAttr(slot.attrCode)}
                onMouseLeave={() => onHoverAttr(null)}
                onClick={(e) => {
                  e.stopPropagation();
                  onSelectAttr(slot.attrCode);
                }}
              >
                <span className={`pi-vis-bbox-tag ${placeTagInside ? "is-inside" : ""}`}>
                  {formatBoxTag(slot)}
                </span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

export interface ProductIntelVisualCanvasProps {
  itemId: string;
  title: string;
  images: string[];
  routeMethod: string | null;
  visualCanvas: ParsedItemVisualCanvas;
  selectedAttrCode: string | null;
  hoveredAttrCode: string | null;
  onSelectAttr: (code: string) => void;
  onHoverAttr: (code: string | null) => void;
}

export function ProductIntelVisualCanvas({
  itemId,
  title,
  images,
  routeMethod,
  visualCanvas,
  selectedAttrCode,
  hoveredAttrCode,
  onSelectAttr,
  onHoverAttr,
}: ProductIntelVisualCanvasProps) {
  const visualImageIndex = images.length > 0
    ? Math.max(0, Math.min(visualCanvas.imageIndex || 0, images.length - 1))
    : 0;

  const boxSlots = useMemo(() => {
    const withBox = visualCanvas.slots.filter((s) => Array.isArray(s.bbox) && s.bbox.length === 4);
    const areaOf = (s: ParsedItemVisualSlot) => {
      if (!s.bbox) return 0;
      return Math.abs(s.bbox[2] - s.bbox[0]) * Math.abs(s.bbox[3] - s.bbox[1]);
    };
    return [...withBox].sort((a, b) => areaOf(b) - areaOf(a));
  }, [visualCanvas.slots]);
  const hasBoxes = boxSlots.length > 0;
  const toneMap = useMemo(() => buildSlotToneMap(visualCanvas.slots), [visualCanvas.slots]);

  const [activeImageIdx, setActiveImageIdx] = useState<number>(visualImageIndex);
  const [showBoxes, setShowBoxes] = useState<boolean>(hasBoxes);
  const [lightboxOpen, setLightboxOpen] = useState<boolean>(false);

  useEffect(() => {
    setActiveImageIdx(visualImageIndex);
    setShowBoxes(hasBoxes);
    setLightboxOpen(false);
  }, [itemId, visualImageIndex, hasBoxes]);

  useEffect(() => {
    if (!lightboxOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        setLightboxOpen(false);
      } else if (e.key === "ArrowLeft" && images.length > 1) {
        e.preventDefault();
        setActiveImageIdx((prev) => (prev - 1 + images.length) % images.length);
      } else if (e.key === "ArrowRight" && images.length > 1) {
        e.preventDefault();
        setActiveImageIdx((prev) => (prev + 1) % images.length);
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [lightboxOpen, images.length]);

  const activeImageUrl = images[activeImageIdx] ?? visualCanvas.imageUrl ?? null;
  const isOnVisualImage = activeImageIdx === visualImageIndex;

  const summarySlots = useMemo(() => {
    const rank = (outcome: string) => {
      if (outcome === "adopted") return 0;
      if (outcome === "abstained") return 1;
      if (outcome === "text_satisfied") return 2;
      return 3;
    };
    const evaluated = visualCanvas.slots.filter((s) => s.outcome !== "not_invoked");
    const list = evaluated.length > 0 ? evaluated : visualCanvas.slots;
    return [...list].sort((a, b) => rank(a.outcome) - rank(b.outcome));
  }, [visualCanvas.slots]);

  const showRecognitionCard = Boolean(
    (visualCanvas.attempted || visualCanvas.hasVisualEvaluation) &&
      (summarySlots.length > 0 || routeMethod === "4b_image"),
  );

  return (
    <div className="pi-vis-column" data-testid="pi-visual-column">
      <div className="pi-vis-card">
        <div className="pi-vis-canvas-wrap">
          <ImageBboxStage
            imageUrl={activeImageUrl}
            alt={title}
            showBoxes={showBoxes}
            isOnVisualImage={isOnVisualImage}
            boxSlots={boxSlots}
            toneMap={toneMap}
            selectedAttrCode={selectedAttrCode}
            hoveredAttrCode={hoveredAttrCode}
            onSelectAttr={onSelectAttr}
            onHoverAttr={onHoverAttr}
            onOpenLightbox={() => setLightboxOpen(true)}
            variant="inline"
          />

          <div className="pi-vis-floating-top">
            <div className="pi-vis-floating-left">
              {images.length > 1 && (
                <span className="pi-vis-pill tabular-nums">
                  {activeImageIdx + 1} / {images.length}
                </span>
              )}
              {hasBoxes && isOnVisualImage && (
                <span className="pi-vis-pill is-accent tabular-nums">
                  <Scan size={11} aria-hidden="true" />
                  <span>{boxSlots.length} 识别框</span>
                </span>
              )}
            </div>
            <div className="pi-vis-floating-right">
              {hasBoxes && !isOnVisualImage && (
                <button
                  type="button"
                  className="pi-vis-ctrl-btn is-hint"
                  onClick={() => setActiveImageIdx(visualImageIndex)}
                  title="切回主判读图查看识别框"
                >
                  <Scan size={12} aria-hidden="true" />
                  <span>框在主图</span>
                </button>
              )}
              {hasBoxes && isOnVisualImage && (
                <button
                  type="button"
                  className={`pi-vis-ctrl-btn ${showBoxes ? "is-on" : ""}`}
                  aria-pressed={showBoxes}
                  aria-label="切换识别框显示"
                  onClick={() => setShowBoxes((v) => !v)}
                >
                  {showBoxes ? <Eye size={12} aria-hidden="true" /> : <EyeOff size={12} aria-hidden="true" />}
                  <span>识别框</span>
                </button>
              )}
              {activeImageUrl && (
                <button
                  type="button"
                  className="pi-vis-ctrl-btn"
                  aria-label="查看大图"
                  title="查看大图"
                  onClick={() => setLightboxOpen(true)}
                >
                  <Maximize2 size={12} aria-hidden="true" />
                </button>
              )}
            </div>
          </div>
        </div>

        {images.length > 1 && (
          <div className="pi-vis-thumbs" role="list" aria-label="商品图片切换">
            {images.map((url, idx) => (
              <button
                key={`${url}-${idx}`}
                type="button"
                role="listitem"
                className={`pi-vis-thumb ${idx === activeImageIdx ? "is-active" : ""}`}
                aria-label={`查看第 ${idx + 1} 张图片`}
                aria-pressed={idx === activeImageIdx}
                onClick={() => setActiveImageIdx(idx)}
              >
                <img src={url} alt="" referrerPolicy="no-referrer" />
                {hasBoxes && idx === visualImageIndex && <span className="pi-vis-thumb-dot" title="视觉判读主图" />}
              </button>
            ))}
          </div>
        )}
      </div>

      {showRecognitionCard && (
        <section className="pi-vis-summary-card" data-testid="pi-visual-recognition-summary" aria-label="图像识别结果">
          <header className="pi-vis-summary-head">
            <div className="pi-vis-summary-title">
              <Scan size={13} aria-hidden="true" />
              <span>图像识别结果</span>
            </div>
            <div className="pi-vis-summary-meta tabular-nums">
              {visualCanvas.processedSize && (
                <span>
                  {visualCanvas.processedSize[0]}×{visualCanvas.processedSize[1]}
                </span>
              )}
              {routeMethod === "4b_image" && <span className="pi-chip-mini is-accent">4B 看图路由</span>}
            </div>
          </header>

          {summarySlots.length > 0 ? (
            <div className="pi-vis-slot-list" role="list">
              {summarySlots.map((slot) => {
                const tone = toneMap.get(slot.attrCode) ?? "muted";
                const isSelected = selectedAttrCode === slot.attrCode;
                const isHovered = hoveredAttrCode === slot.attrCode;
                const displayVal =
                  slot.outcome === "abstained"
                    ? "看图弃权"
                    : slot.finalValue || slot.candidateValue || "未检出";
                const obsLine =
                  slot.outcome === "text_satisfied"
                    ? null
                    : slot.observation
                      ? slot.outcome === "abstained" && slot.reasonLabel
                        ? `${slot.reasonLabel} · ${slot.observation}`
                        : slot.observation
                      : slot.reasonLabel;
                return (
                  <button
                    key={slot.attrCode}
                    type="button"
                    role="listitem"
                    className={`pi-vis-slot-row ${isSelected ? "is-selected" : ""} ${isHovered ? "is-hovered" : ""}`}
                    data-testid={`pi-visual-slot-${slot.attrCode}`}
                    data-outcome={slot.outcome}
                    onMouseEnter={() => onHoverAttr(slot.attrCode)}
                    onMouseLeave={() => onHoverAttr(null)}
                    onClick={() => onSelectAttr(slot.attrCode)}
                  >
                    <div className="pi-vis-slot-main">
                      <span className={`pi-vis-tone-dot tone-${tone}`} aria-hidden="true" />
                      <span className="pi-vis-slot-name">{slot.attrLabel}</span>
                      <span className="pi-vis-slot-part">{slot.partLabel}</span>
                      <span className={`pi-vis-slot-value is-${slot.outcome}`}>{displayVal}</span>
                      <span className={`pi-vis-outcome-badge is-${slot.outcome}`}>
                        {formatSlotOutcomeLabel(slot.outcome)}
                      </span>
                    </div>
                    {obsLine && <div className="pi-vis-slot-obs">{obsLine}</div>}
                  </button>
                );
              })}
            </div>
          ) : (
            <div className="pi-vis-summary-note">一级品类经 4B 看图确认，未触发属性级视觉补抽</div>
          )}
        </section>
      )}

      {lightboxOpen &&
        typeof document !== "undefined" &&
        createPortal(
          <div
            className="pi-lightbox-backdrop"
            role="dialog"
            aria-modal="true"
            aria-label="商品大图与视觉识别框"
            onClick={() => setLightboxOpen(false)}
          >
            <div className="pi-lightbox-shell" onClick={(e) => e.stopPropagation()}>
              <header className="pi-lightbox-head">
                <div className="pi-lightbox-title">{title}</div>
                <div className="pi-lightbox-actions">
                  {hasBoxes && isOnVisualImage && (
                    <button
                      type="button"
                      className={`pi-vis-ctrl-btn ${showBoxes ? "is-on" : ""}`}
                      aria-pressed={showBoxes}
                      onClick={() => setShowBoxes((v) => !v)}
                    >
                      {showBoxes ? <Eye size={13} aria-hidden="true" /> : <EyeOff size={13} aria-hidden="true" />}
                      <span>识别框</span>
                    </button>
                  )}
                  {hasBoxes && !isOnVisualImage && (
                    <button
                      type="button"
                      className="pi-vis-ctrl-btn is-hint"
                      onClick={() => setActiveImageIdx(visualImageIndex)}
                    >
                      <Scan size={13} aria-hidden="true" />
                      <span>切回主判读图</span>
                    </button>
                  )}
                  <button
                    type="button"
                    className="pi-lightbox-close"
                    aria-label="关闭大图"
                    onClick={() => setLightboxOpen(false)}
                  >
                    <X size={16} aria-hidden="true" />
                  </button>
                </div>
              </header>

              <div className="pi-lightbox-body">
                {images.length > 1 && (
                  <button
                    type="button"
                    className="pi-lightbox-nav is-prev"
                    aria-label="上一张图"
                    onClick={() => setActiveImageIdx((prev) => (prev - 1 + images.length) % images.length)}
                  >
                    <ChevronLeft size={18} aria-hidden="true" />
                  </button>
                )}
                <ImageBboxStage
                  imageUrl={activeImageUrl}
                  alt={title}
                  showBoxes={showBoxes}
                  isOnVisualImage={isOnVisualImage}
                  boxSlots={boxSlots}
                  toneMap={toneMap}
                  selectedAttrCode={selectedAttrCode}
                  hoveredAttrCode={hoveredAttrCode}
                  onSelectAttr={onSelectAttr}
                  onHoverAttr={onHoverAttr}
                  variant="lightbox"
                />
                {images.length > 1 && (
                  <button
                    type="button"
                    className="pi-lightbox-nav is-next"
                    aria-label="下一张图"
                    onClick={() => setActiveImageIdx((prev) => (prev + 1) % images.length)}
                  >
                    <ChevronRight size={18} aria-hidden="true" />
                  </button>
                )}
              </div>

              {boxSlots.length > 0 && (
                <footer className="pi-lightbox-legend">
                  {boxSlots.map((slot) => {
                    const tone = toneMap.get(slot.attrCode) ?? "muted";
                    const isSelected = selectedAttrCode === slot.attrCode;
                    return (
                      <button
                        key={slot.attrCode}
                        type="button"
                        className={`pi-lightbox-chip ${isSelected ? "is-selected" : ""}`}
                        onMouseEnter={() => onHoverAttr(slot.attrCode)}
                        onMouseLeave={() => onHoverAttr(null)}
                        onClick={() => onSelectAttr(slot.attrCode)}
                      >
                        <span className={`pi-vis-tone-dot tone-${tone}`} aria-hidden="true" />
                        <span>{slot.attrLabel}</span>
                        <span className="pi-lightbox-chip-val">
                          {slot.outcome === "abstained" ? "弃权" : slot.finalValue || slot.candidateValue || "采纳"}
                        </span>
                      </button>
                    );
                  })}
                </footer>
              )}
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}
