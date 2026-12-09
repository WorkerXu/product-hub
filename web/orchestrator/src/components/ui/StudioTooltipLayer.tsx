import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

const tooltipId = "studio-tooltip";

function tooltipTrigger(target: EventTarget | null) {
  if (!(target instanceof Element)) return null;
  return target.closest<HTMLElement>("[data-tooltip]")
    ?? target.closest(".arco-select")?.querySelector<HTMLElement>("[data-tooltip-select-value]") ?? null;
}

export function StudioTooltipLayer() {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const tooltip = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let hovered: HTMLElement | null = null;
    let focused: HTMLElement | null = null;
    let timer = 0;
    const reveal = (target: HTMLElement | null, delay: number) => {
      window.clearTimeout(timer);
      if (!target?.dataset.tooltip?.trim()) {
        setAnchor(null);
        return;
      }
      setAnchor((current) => current === target ? current : null);
      timer = window.setTimeout(() => setAnchor(target), delay);
    };
    const enter = (event: PointerEvent) => {
      if (event.pointerType === "touch") return;
      if (tooltip.current?.contains(event.target as Node)) {
        window.clearTimeout(timer);
        return;
      }
      const target = tooltipTrigger(event.target);
      if (target === hovered) return;
      hovered = target;
      reveal(hovered ?? focused, 375);
    };
    const leave = (event: PointerEvent) => {
      if (event.pointerType === "touch" || (hovered && tooltipTrigger(event.relatedTarget) === hovered)) return;
      if (event.relatedTarget instanceof Node && tooltip.current?.contains(event.relatedTarget)) return;
      if (!hovered && !tooltip.current?.contains(event.target as Node)) return;
      hovered = null;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => setAnchor(focused), 110);
    };
    const focus = (event: FocusEvent) => {
      focused = event.target instanceof HTMLElement && event.target.matches(":focus-visible") ? tooltipTrigger(event.target) : null;
      reveal(focused ?? hovered, 180);
    };
    const blur = () => {
      focused = null;
      reveal(hovered, 375);
    };
    const dismiss = () => {
      window.clearTimeout(timer);
      hovered = null;
      focused = null;
      setAnchor(null);
    };
    const keyDown = (event: KeyboardEvent) => { if (event.key === "Escape") dismiss(); };
    document.addEventListener("pointerover", enter);
    document.addEventListener("pointerout", leave);
    document.addEventListener("pointerdown", dismiss, true);
    document.addEventListener("focusin", focus);
    document.addEventListener("focusout", blur);
    document.addEventListener("keydown", keyDown);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("pointerover", enter);
      document.removeEventListener("pointerout", leave);
      document.removeEventListener("pointerdown", dismiss, true);
      document.removeEventListener("focusin", focus);
      document.removeEventListener("focusout", blur);
      document.removeEventListener("keydown", keyDown);
    };
  }, []);

  useLayoutEffect(() => {
    const popup = tooltip.current;
    if (!anchor || !popup) return;
    const place = () => {
      if (!anchor.isConnected || !anchor.getClientRects().length) {
        setAnchor(null);
        return;
      }
      const rect = anchor.getBoundingClientRect();
      const { innerWidth, innerHeight } = window;
      if (rect.bottom < 0 || rect.top > innerHeight || rect.right < 0 || rect.left > innerWidth) {
        setAnchor(null);
        return;
      }
      const { width, height } = popup.getBoundingClientRect();
      const gap = 7;
      const above = rect.top - height - gap;
      const y = above >= gap ? above : rect.bottom + gap;
      popup.style.left = `${Math.max(gap, Math.min(rect.left + (rect.width - width) / 2, innerWidth - width - gap))}px`;
      popup.style.top = `${Math.max(gap, Math.min(y, innerHeight - height - gap))}px`;
    };
    place();
    const trigger = anchor.closest('[role="combobox"]') ?? anchor;
    const descriptions = (trigger.getAttribute("aria-describedby") ?? "").split(/\s+/).filter(Boolean);
    trigger.setAttribute("aria-describedby", [...descriptions, tooltipId].join(" "));
    const resize = new ResizeObserver(place);
    resize.observe(anchor);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      resize.disconnect();
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
      const remaining = (trigger.getAttribute("aria-describedby") ?? "").split(/\s+/).filter((id) => id && id !== tooltipId);
      if (remaining.length) trigger.setAttribute("aria-describedby", remaining.join(" "));
      else trigger.removeAttribute("aria-describedby");
    };
  }, [anchor]);

  return anchor && createPortal(
    <div className="studio-tooltip" ref={tooltip} id={tooltipId} role="tooltip">{anchor.dataset.tooltip}</div>, document.body,
  );
}
