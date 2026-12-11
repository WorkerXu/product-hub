import type { ComponentPropsWithRef } from "react";

export function StudioButton({ type = "button", className = "", title, ...props }: ComponentPropsWithRef<"button">) {
  const hint = title ?? (className.includes("studio-icon-button") ? props["aria-label"] : undefined);
  return <button data-tooltip={hint} {...props} type={type} className={`geefox-button ${className}`} />;
}
