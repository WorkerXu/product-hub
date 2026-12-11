import { useId, useState, type ReactNode } from "react";
import { ChevronDown } from "lucide-react";
import { StudioButton } from "./StudioButton";

export function DisclosureIndicator() {
  return <ChevronDown className="disclosure-indicator" size={14} strokeWidth={1.8} aria-hidden="true" />;
}

export function DisclosureContent({ open, id, children }: { open: boolean; id?: string; children: ReactNode }) {
  return <div id={id} className="disclosure-content" data-open={open} inert={!open}>
    <div className="disclosure-inner">{children}</div>
  </div>;
}

export function Disclosure({ label, children, defaultOpen = false, className = "" }: {
  label: ReactNode; children: ReactNode; defaultOpen?: boolean; className?: string;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const id = useId();
  return <div className={`studio-disclosure ${className}`}>
    <StudioButton className="disclosure-trigger" aria-controls={id} aria-expanded={open} onClick={() => setOpen(!open)}>
      <span className="disclosure-label">{label}</span><DisclosureIndicator />
    </StudioButton>
    <DisclosureContent id={id} open={open}>
      <div className="disclosure-body">{children}</div>
    </DisclosureContent>
  </div>;
}
